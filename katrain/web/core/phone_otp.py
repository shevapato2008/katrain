"""Private phone authentication and transactional, persistent SMS budgets."""

import hashlib
import hmac
import ipaddress
import math
import re
import secrets
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from sqlalchemy import or_, select, update
from sqlalchemy.exc import IntegrityError

from . import billing, models_db, sms
from .auth import get_password_hash, verify_password
from .config import INSECURE_DEFAULT_SECRET_KEY
from .phone import mask_phone, normalize_phone
from .public_identity import is_generated_phone_username, validate_public_username, validate_signup_password


_SHANGHAI = ZoneInfo("Asia/Shanghai")
_FLOW = re.compile(r"[A-Za-z0-9_-]{22,128}\Z", re.ASCII)
_CHALLENGE_ID = re.compile(r"[A-Za-z0-9_-]{1,64}\Z", re.ASCII)
_CODE = re.compile(r"[0-9]{6}\Z", re.ASCII)
_TTL = 300
_COOLDOWN = 60
_ERROR_LIMIT = 5
_LOCK_SECONDS = 900
_SIGNUP_CREDITS = 2000


def _now():
    return datetime.now(timezone.utc)


def _utc(value):
    # SQLite drops timezone information; PostgreSQL preserves the UTC instant.
    return value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value.astimezone(timezone.utc)


def _retry_until(end, now):
    return max(1, math.ceil((_utc(end) - now).total_seconds()))


class PhoneOtpError(Exception):
    def __init__(self, code: str, status_code: int, retry_after: int | None = None, *, mode: str | None = None):
        self.code = code
        self.status_code = status_code
        self.retry_after = retry_after
        self.mode = mode
        super().__init__(code)


class PhoneOtpService:
    def __init__(self, session_factory, config, *, sender_factory=None):
        self.session_factory = session_factory
        self.config = config
        self.sender_factory = sender_factory or sms.sender_from_settings

    def _ensure_available(self):
        limit = getattr(self.config, "KATRAIN_SMS_DAILY_LIMIT", 0)
        cap = 50 if getattr(self.config, "KATRAIN_ENVIRONMENT", "production") == "production" else 10
        secret = getattr(self.config, "SECRET_KEY", "")
        if (
            getattr(self.config, "KATRAIN_SMS_ENABLED", False) is not True
            or type(limit) is not int
            or not 1 <= limit <= cap
            or not isinstance(secret, str)
            or len(secret.strip()) < 32
            or secret == INSECURE_DEFAULT_SECRET_KEY
        ):
            raise PhoneOtpError("sms_unavailable", 503)

    def _flow_digest(self, flow_id):
        if not isinstance(flow_id, str) or not _FLOW.fullmatch(flow_id):
            raise PhoneOtpError("challenge_invalid", 400)
        return hashlib.sha256(flow_id.encode("ascii")).hexdigest()

    def _code_digest(self, challenge_id, purpose, phone, flow_digest, code):
        message = "\0".join(("katrain-phone-otp-v1", challenge_id, purpose, phone, flow_digest, code))
        return hmac.new(self.config.SECRET_KEY.encode("utf-8"), message.encode("utf-8"), hashlib.sha256).hexdigest()

    @staticmethod
    def _upsert(db, model, values):
        dialect = db.get_bind().dialect.name
        if dialect == "postgresql":
            from sqlalchemy.dialects.postgresql import insert
        elif dialect == "sqlite":
            from sqlalchemy.dialects.sqlite import insert
        else:
            raise PhoneOtpError("sms_unavailable", 503)
        db.execute(insert(model).values(**values).on_conflict_do_nothing())

    def _lock_phone(self, db, phone):
        # INSERT ON CONFLICT waits for a concurrent first insert before we take
        # the row lock; no count-then-insert hole on a previously unseen phone.
        self._upsert(db, models_db.SmsPhoneState, {"phone_e164": phone, "error_count": 0})
        return db.execute(
            select(models_db.SmsPhoneState).where(models_db.SmsPhoneState.phone_e164 == phone).with_for_update()
        ).scalar_one()

    @staticmethod
    def _check_lock(state, now):
        if state.blocked_until is None:
            return
        if _utc(state.blocked_until) > now:
            raise PhoneOtpError("otp_locked", 429, _retry_until(state.blocked_until, now))
        # Resending/success does not clear failed attempts; only lock expiry can.
        state.error_count = 0
        state.blocked_until = None

    @staticmethod
    def _bind_actor(db, actor_id, *, require_unbound=True):
        user = db.get(models_db.User, actor_id) if type(actor_id) is int else None
        username = (user.username if user else "").strip().lower()
        if (
            user is None
            or user.is_admin
            or username in {"guest", "admin"}
            or username.startswith("admin:")
            or user.hashed_password == "SHADOW_USER_NO_LOCAL_AUTH"
        ):
            raise PhoneOtpError("bind_not_allowed", 403)
        if require_unbound and (
            db.execute(
                select(models_db.PhoneIdentity).where(models_db.PhoneIdentity.user_id == actor_id)
            ).scalar_one_or_none()
            is not None
        ):
            raise PhoneOtpError("phone_in_use", 409)
        return user

    def _reserve_bucket(self, db, *, kind, key, start, end, limit, now, error_code="sms_limited"):
        values = {"kind": kind, "key": key, "window_start": start, "count": 0}
        self._upsert(db, models_db.SmsSendBucket, values)
        result = db.execute(
            update(models_db.SmsSendBucket)
            .where(
                models_db.SmsSendBucket.kind == kind,
                models_db.SmsSendBucket.key == key,
                models_db.SmsSendBucket.window_start == start,
                models_db.SmsSendBucket.count < limit,
            )
            .values(count=models_db.SmsSendBucket.count + 1)
        )
        if result.rowcount != 1:
            raise PhoneOtpError(error_code, 429, _retry_until(end, now))

    async def request_challenge(self, *, phone, purpose, flow_id, client_ip, actor_id=None):
        try:
            normalized = normalize_phone(phone)
        except (ValueError, TypeError):
            raise PhoneOtpError("invalid_phone", 400) from None
        flow_digest = self._flow_digest(flow_id)
        if purpose not in {"login", "bind", "reset"} or (purpose in {"login", "reset"} and actor_id is not None):
            raise PhoneOtpError("challenge_invalid", 400)
        try:
            peer = str(ipaddress.ip_address(client_ip))
        except (ValueError, TypeError):
            raise PhoneOtpError("sms_unavailable", 503) from None
        self._ensure_available()
        try:
            sender = self.sender_factory(self.config)
        except sms.SmsUnavailable:
            raise PhoneOtpError("sms_unavailable", 503) from None

        now = _now()
        day = now.astimezone(_SHANGHAI).replace(hour=0, minute=0, second=0, microsecond=0)
        day_start, day_end = day.astimezone(timezone.utc), (day + timedelta(days=1)).astimezone(timezone.utc)
        hour_start = now.replace(minute=0, second=0, microsecond=0)
        challenge_id = secrets.token_hex(24)
        code = f"{secrets.randbelow(1_000_000):06d}"
        with self.session_factory() as db, db.begin():
            state = self._lock_phone(db, normalized)
            self._check_lock(state, now)
            if purpose == "bind":
                self._bind_actor(db, actor_id)
            if state.last_send_at and (_utc(state.last_send_at) + timedelta(seconds=_COOLDOWN)) > now:
                raise PhoneOtpError(
                    "sms_limited", 429, _retry_until(_utc(state.last_send_at) + timedelta(seconds=_COOLDOWN), now)
                )
            # Global lock order: phone state -> phone/day -> peer/hour -> global/day.
            self._reserve_bucket(db, kind="phone_day", key=normalized, start=day_start, end=day_end, limit=5, now=now)
            self._reserve_bucket(
                db, kind="ip_hour", key=peer, start=hour_start, end=hour_start + timedelta(hours=1), limit=20, now=now
            )
            self._reserve_bucket(
                db,
                kind="global_day",
                key="all",
                start=day_start,
                end=day_end,
                limit=self.config.KATRAIN_SMS_DAILY_LIMIT,
                now=now,
            )
            if state.active_challenge_id:
                db.execute(
                    update(models_db.SmsChallenge)
                    .where(
                        models_db.SmsChallenge.id == state.active_challenge_id,
                        models_db.SmsChallenge.state.in_(("pending", "sent", "unknown")),
                    )
                    .values(state="superseded")
                )
            db.add(
                models_db.SmsChallenge(
                    id=challenge_id,
                    phone_e164=normalized,
                    purpose=purpose,
                    flow_digest=flow_digest,
                    bind_user_id=actor_id if purpose == "bind" else None,
                    code_digest=self._code_digest(challenge_id, purpose, normalized, flow_digest, code),
                    expires_at=now + timedelta(seconds=_TTL),
                    state="pending",
                )
            )
            state.last_send_at = now
            state.active_challenge_id = challenge_id

        # Deliberately outside every DB transaction. Every outcome spends the
        # reservation, including rejection, unknown delivery or process death.
        delivery = "sent"
        try:
            await sender.send(normalized, code)
        except sms.SmsRejected:
            delivery = "rejected"
        except sms.SmsUnknown:
            delivery = "unknown"
        except sms.SmsUnavailable:
            delivery = "rejected"
        with self.session_factory() as db, db.begin():
            db.execute(
                update(models_db.SmsChallenge)
                .where(models_db.SmsChallenge.id == challenge_id, models_db.SmsChallenge.state == "pending")
                .values(state=delivery)
            )
        if delivery == "rejected":
            raise PhoneOtpError("sms_rejected", 503)
        return {"challenge_id": challenge_id, "retry_after": _COOLDOWN, "expires_in": _TTL, "delivery": delivery}

    def _locked_challenge(
        self, db, challenge_id, flow_digest, now, *, purpose="login", actor_id=None, allow_consumed=False
    ):
        if not isinstance(challenge_id, str) or not _CHALLENGE_ID.fullmatch(challenge_id):
            raise PhoneOtpError("challenge_invalid", 400)
        phone = db.execute(
            select(models_db.SmsChallenge.phone_e164).where(models_db.SmsChallenge.id == challenge_id)
        ).scalar_one_or_none()
        if phone is None:
            raise PhoneOtpError("challenge_invalid", 400)
        state = self._lock_phone(db, phone)
        self._check_lock(state, _now())
        challenge = db.execute(
            select(models_db.SmsChallenge).where(models_db.SmsChallenge.id == challenge_id).with_for_update()
        ).scalar_one()
        if challenge.state == "consumed" and not allow_consumed:
            raise PhoneOtpError("challenge_used", 400)
        # Acquiring another worker's lock can outlive the proof TTL.
        if _utc(challenge.expires_at) <= _now():
            raise PhoneOtpError("challenge_expired", 400)
        if (
            state.active_challenge_id != challenge.id
            or challenge.state not in ({"sent", "unknown", "consumed"} if allow_consumed else {"sent", "unknown"})
            or challenge.purpose != purpose
            or challenge.bind_user_id != actor_id
            or not hmac.compare_digest(challenge.flow_digest, flow_digest)
        ):
            raise PhoneOtpError("challenge_invalid", 400)
        return state, challenge

    @staticmethod
    def _public_user(user):
        return {
            name: getattr(user, name)
            for name in (
                "id",
                "uuid",
                "username",
                "public_username",
                "rank",
                "net_wins",
                "elo_points",
                "credits",
                "is_admin",
                "avatar_url",
                "created_at",
                "token_version",
            )
        }

    @staticmethod
    def _constraint(error):
        return getattr(getattr(error.orig, "diag", None), "constraint_name", None)

    @classmethod
    def _is_public_name_conflict(cls, error):
        return cls._constraint(error) == "uq_user_public_username" or (
            cls._constraint(error) is None and str(error.orig) == "UNIQUE constraint failed: users.public_username"
        )

    def _create_user(self, db, *, public_username, password_hash):
        for _ in range(5):
            try:
                with db.begin_nested():
                    user = models_db.User(
                        username="u_" + secrets.token_hex(10),
                        public_username=public_username,
                        hashed_password=password_hash,
                        credits=0,
                        is_admin=False,
                    )
                    db.add(user)
                    db.flush()
                return user
            except IntegrityError as error:
                # A name conflict is handled after the whole finalization rolls
                # back. Only our random internal handle collision is retryable.
                if self._constraint(error) not in {"ix_users_username", "users_username_key"} and not (
                    self._constraint(error) is None and str(error.orig) == "UNIQUE constraint failed: users.username"
                ):
                    raise
        raise PhoneOtpError("sms_unavailable", 503)

    def _proof_error(self, state, challenge, code, flow_digest, now):
        candidate = code if isinstance(code, str) and _CODE.fullmatch(code) else ""
        digest = self._code_digest(challenge.id, challenge.purpose, challenge.phone_e164, flow_digest, candidate)
        if hmac.compare_digest(challenge.code_digest, digest):
            return None
        state.error_count += 1
        if state.error_count >= _ERROR_LIMIT:
            state.blocked_until = now + timedelta(seconds=_LOCK_SECONDS)
            return PhoneOtpError("otp_locked", 429, _LOCK_SECONDS)
        return PhoneOtpError("invalid_code", 400)

    @staticmethod
    def _phone_user(db, phone):
        identity = db.execute(
            select(models_db.PhoneIdentity).where(models_db.PhoneIdentity.phone_e164 == phone)
        ).scalar_one_or_none()
        if identity is None:
            return None
        # Match binding's lock order: phone -> challenge -> user.
        user = db.execute(
            select(models_db.User).where(models_db.User.id == identity.user_id).with_for_update()
        ).scalar_one_or_none()
        if user is None:
            raise PhoneOtpError("sms_unavailable", 503)
        return user

    @staticmethod
    def _needs_completion(db, user, phone):
        if user.public_username is not None or user.is_admin or not is_generated_phone_username(user.username):
            return False
        claim = db.get(models_db.PhoneSignupClaim, phone)
        if claim is None or claim.claim_type != "bound_existing":
            return True
        if claim.user_id == user.id:
            return False
        if claim.grant_ref is None:
            return True
        # A reused zero claim retains its original audit owner. Only its actual
        # committed gift receipt can identify a later old-account binding.
        receipt = db.execute(
            select(models_db.CreditTransaction.id).where(
                models_db.CreditTransaction.ref_id == claim.grant_ref,
                models_db.CreditTransaction.user_id == user.id,
                models_db.CreditTransaction.reason == "signup_grant",
                models_db.CreditTransaction.delta > 0,
                models_db.CreditTransaction.status == "committed",
            )
        ).scalar_one_or_none()
        return receipt is None

    @staticmethod
    def _grant_first_phone(db, user, phone, *, claim_type="signup_grant"):
        """Record one first-verification gift, inside the identity transaction.

        Call only for a fresh binding, with phone -> proof -> account locked.
        Permanent phone receipts survive account/ledger deletion; account gift
        history stays in the immutable ledger, independent of current balance.
        """
        claim = db.get(models_db.PhoneSignupClaim, phone)
        if claim is not None and (claim.claim_type == "signup_grant" or claim.grant_ref is not None):
            return 0
        account_gift = db.execute(
            select(models_db.CreditTransaction.id)
            .where(
                models_db.CreditTransaction.user_id == user.id,
                models_db.CreditTransaction.delta > 0,
                models_db.CreditTransaction.status == "committed",
                # opening_balance records the old unledgered default credits.
                # Purchases/admin adjustments are distinct ledger reasons.
                models_db.CreditTransaction.reason.in_(("signup", "signup_grant", "opening_balance")),
            )
            .limit(1)
        ).scalar_one_or_none()
        account_claim = db.execute(
            select(models_db.PhoneSignupClaim.phone_e164)
            .where(
                models_db.PhoneSignupClaim.user_id == user.id,
                models_db.PhoneSignupClaim.claim_type == "signup_grant",
            )
            .limit(1)
        ).scalar_one_or_none()
        if account_gift is not None or account_claim is not None:
            if claim is None:
                db.add(models_db.PhoneSignupClaim(phone_e164=phone, claim_type="bound_existing", user_id=user.id))
            return 0

        grant_ref = "phone_signup:" + secrets.token_hex(24)
        if claim is None:
            db.add(
                models_db.PhoneSignupClaim(
                    phone_e164=phone, claim_type=claim_type, user_id=user.id, grant_ref=grant_ref
                )
            )
        else:
            # A zero-grant binding is verification history, not a gift receipt.
            # Add its first receipt without rewriting the original attribution.
            claim.grant_ref = grant_ref
        db.flush()
        billing.apply_adjustment(db, user.id, _SIGNUP_CREDITS, "signup_grant", grant_ref)
        return _SIGNUP_CREDITS

    def login(self, *, challenge_id, code, flow_id):
        self._ensure_available()
        flow_digest = self._flow_digest(flow_id)
        now = _now()
        result = None
        with self.session_factory() as db, db.begin():
            state, challenge = self._locked_challenge(db, challenge_id, flow_digest, now)
            error = self._proof_error(state, challenge, code, flow_digest, now)
            if error is None:
                user = self._phone_user(db, challenge.phone_e164)
                now = _now()
                if _utc(challenge.expires_at) <= now:
                    raise PhoneOtpError("challenge_expired", 400)
                if user is None or self._needs_completion(db, user, challenge.phone_e164):
                    error = PhoneOtpError("profile_required", 409, mode="register" if user is None else "complete")
                else:
                    challenge.state = "consumed"
                    challenge.consumed_at = now
                    result = self._public_user(user)
        # Wrong-code counters commit even when the caller receives an error.
        if error:
            raise error
        return result

    def register(self, *, challenge_id, code, flow_id, public_username, password):
        self._ensure_available()
        try:
            validate_public_username(public_username)
        except (ValueError, TypeError, AttributeError):
            folded = public_username.casefold() if isinstance(public_username, str) else ""
            reserved = folded in {"guest", "admin"} or folded.startswith(("admin:", "u_"))
            raise PhoneOtpError("reserved_public_username" if reserved else "invalid_public_username", 400) from None
        try:
            validate_signup_password(password)
        except (ValueError, TypeError, AttributeError):
            raise PhoneOtpError("invalid_password", 400) from None
        flow_digest = self._flow_digest(flow_id)
        # Do not spend a slow password hash for an invalid/used proof. Release
        # these short locks, hash, then recheck proof and account before writing.
        with self.session_factory() as db, db.begin():
            now = _now()
            state, challenge = self._locked_challenge(db, challenge_id, flow_digest, now)
            error = self._proof_error(state, challenge, code, flow_digest, now)
            if error is None:
                user = self._phone_user(db, challenge.phone_e164)
                now = _now()
                if _utc(challenge.expires_at) <= now:
                    raise PhoneOtpError("challenge_expired", 400)
                if user is not None and not self._needs_completion(db, user, challenge.phone_e164):
                    error = PhoneOtpError("profile_already_complete", 409)
        if error:
            raise error
        password_hash = get_password_hash(password)
        result = None
        try:
            with self.session_factory() as db, db.begin():
                now = _now()
                state, challenge = self._locked_challenge(db, challenge_id, flow_digest, now)
                error = self._proof_error(state, challenge, code, flow_digest, now)
                if error is None:
                    user = self._phone_user(db, challenge.phone_e164)
                    now = _now()
                    if _utc(challenge.expires_at) <= now:
                        raise PhoneOtpError("challenge_expired", 400)
                    grant = 0
                    if user is None:
                        user = self._create_user(db, public_username=public_username, password_hash=password_hash)
                        db.add(
                            models_db.PhoneIdentity(phone_e164=challenge.phone_e164, user_id=user.id, verified_at=now)
                        )
                        grant = self._grant_first_phone(db, user, challenge.phone_e164)
                    else:
                        if not self._needs_completion(db, user, challenge.phone_e164):
                            raise PhoneOtpError("profile_already_complete", 409)
                        user.public_username = public_username
                        user.hashed_password = password_hash
                    challenge.state = "consumed"
                    challenge.consumed_at = now
                    db.flush()
                    db.refresh(user)
                    # Public-name uniqueness can wait after the account lock.
                    # Expiry here rolls back the grant and proof consumption too.
                    if _utc(challenge.expires_at) <= _now():
                        raise PhoneOtpError("challenge_expired", 400)
                    result = {**self._public_user(user), "signup_grant_credits": grant}
        except IntegrityError as error:
            if self._is_public_name_conflict(error):
                raise PhoneOtpError("public_username_taken", 409) from None
            raise
        if error:
            raise error
        return result

    def _bind_reauthentication(self, user_id, current_password, now):
        start = now.replace(minute=(now.minute // 15) * 15, second=0, microsecond=0)
        with self.session_factory() as db, db.begin():
            user = self._bind_actor(db, user_id, require_unbound=False)
            self._reserve_bucket(
                db,
                kind="bind_reauth",
                key=str(user_id),
                start=start,
                end=start + timedelta(minutes=15),
                limit=5,
                now=now,
                error_code="bind_reauth_locked",
            )
            password_hash = user.hashed_password
        # Both the failed password and every later OTP/DB failure retain the
        # committed per-user attempt. No password check holds database locks.
        valid_password = False
        if isinstance(current_password, str) and current_password:
            try:
                valid_password = verify_password(current_password, password_hash)
            except (TypeError, ValueError):
                pass
        if not valid_password:
            raise PhoneOtpError("bind_reauth_failed", 401)
        return password_hash

    @staticmethod
    def _login_name_users(db, name):
        # Match the established password-login lookup, including legacy names
        # which predate the validation rules for newly claimed public names.
        return (
            db.execute(
                select(models_db.User)
                .where(or_(models_db.User.username == name, models_db.User.public_username == name))
                .limit(2)
            )
            .scalars()
            .all()
        )

    @staticmethod
    def _validate_new_name(name):
        try:
            validate_public_username(name)
        except (ValueError, TypeError, AttributeError):
            folded = name.casefold() if isinstance(name, str) else ""
            reserved = folded in {"guest", "admin"} or folded.startswith(("admin:", "u_"))
            raise PhoneOtpError("reserved_public_username" if reserved else "invalid_public_username", 400) from None

    def continue_login(self, *, challenge_id, code, flow_id, public_username, current_password=None):
        self._ensure_available()
        flow_digest = self._flow_digest(flow_id)
        target_id = None
        error = None
        with self.session_factory() as db, db.begin():
            now = _now()
            state, challenge = self._locked_challenge(db, challenge_id, flow_digest, now)
            error = self._proof_error(state, challenge, code, flow_digest, now)
            if error is None:
                user = self._phone_user(db, challenge.phone_e164)
                if _utc(challenge.expires_at) <= _now():
                    raise PhoneOtpError("challenge_expired", 400)
                matches = self._login_name_users(db, public_username)
                if user is not None:
                    if not self._needs_completion(db, user, challenge.phone_e164):
                        raise PhoneOtpError("profile_already_complete", 409)
                    self._bind_actor(db, user.id, require_unbound=False)
                    self._validate_new_name(public_username)
                    if matches:
                        raise PhoneOtpError("public_username_taken", 409)
                    branch, target_id = "complete", user.id
                elif matches:
                    if len(matches) != 1:
                        raise PhoneOtpError("public_username_taken", 409)
                    try:
                        self._bind_actor(db, matches[0].id, require_unbound=False)
                    except PhoneOtpError:
                        raise PhoneOtpError("public_username_taken", 409) from None
                    branch, target_id = "bind", matches[0].id
                else:
                    self._validate_new_name(public_username)
                    branch = "register"
        if error:
            raise error

        # Password work holds no phone/account locks. Finalization checks every
        # authority again, including the hash used by committed reauthentication.
        password_hash = None
        if branch == "bind":
            if current_password is None or current_password == "":
                raise PhoneOtpError("account_password_required", 409)
            password_hash = self._bind_reauthentication(target_id, current_password, _now())
        elif branch == "register":
            password_hash = get_password_hash(secrets.token_urlsafe(48))

        result = None
        try:
            with self.session_factory() as db, db.begin():
                now = _now()
                state, challenge = self._locked_challenge(db, challenge_id, flow_digest, now)
                error = self._proof_error(state, challenge, code, flow_digest, now)
                if error is None:
                    grant = 0
                    if branch == "bind":
                        db.execute(
                            select(models_db.User).where(models_db.User.id == target_id).with_for_update()
                        ).scalar_one_or_none()
                        user = self._bind_actor(db, target_id, require_unbound=False)
                        now = _now()
                        if _utc(challenge.expires_at) <= now:
                            raise PhoneOtpError("challenge_expired", 400)
                        matches = self._login_name_users(db, public_username)
                        if len(matches) != 1 or matches[0].id != target_id:
                            raise PhoneOtpError("public_username_taken", 409)
                        if not hmac.compare_digest(user.hashed_password, password_hash):
                            raise PhoneOtpError("bind_reauth_failed", 401)
                        target = db.execute(
                            select(models_db.PhoneIdentity).where(
                                models_db.PhoneIdentity.phone_e164 == challenge.phone_e164
                            )
                        ).scalar_one_or_none()
                        own = db.execute(
                            select(models_db.PhoneIdentity).where(models_db.PhoneIdentity.user_id == target_id)
                        ).scalar_one_or_none()
                        if (target is not None and target.user_id != target_id) or (
                            own is not None and own.phone_e164 != challenge.phone_e164
                        ):
                            raise PhoneOtpError("phone_in_use", 409)
                        if own is None:
                            db.add(
                                models_db.PhoneIdentity(
                                    phone_e164=challenge.phone_e164, user_id=target_id, verified_at=now
                                )
                            )
                            grant = self._grant_first_phone(db, user, challenge.phone_e164, claim_type="bound_existing")
                        elif db.get(models_db.PhoneSignupClaim, challenge.phone_e164) is None:
                            db.add(
                                models_db.PhoneSignupClaim(
                                    phone_e164=challenge.phone_e164, claim_type="bound_existing", user_id=target_id
                                )
                            )
                    else:
                        user = self._phone_user(db, challenge.phone_e164)
                        now = _now()
                        if _utc(challenge.expires_at) <= now:
                            raise PhoneOtpError("challenge_expired", 400)
                        if branch == "complete":
                            if (
                                user is None
                                or user.id != target_id
                                or not self._needs_completion(db, user, challenge.phone_e164)
                            ):
                                raise PhoneOtpError("profile_already_complete", 409)
                            self._bind_actor(db, target_id, require_unbound=False)
                        elif user is not None:
                            raise PhoneOtpError("profile_already_complete", 409)
                        if self._login_name_users(db, public_username):
                            raise PhoneOtpError("public_username_taken", 409)
                        if branch == "complete":
                            user.public_username = public_username
                        else:
                            user = self._create_user(db, public_username=public_username, password_hash=password_hash)
                            db.add(
                                models_db.PhoneIdentity(
                                    phone_e164=challenge.phone_e164, user_id=user.id, verified_at=now
                                )
                            )
                            grant = self._grant_first_phone(db, user, challenge.phone_e164)
                    challenge.state = "consumed"
                    challenge.consumed_at = _now()
                    db.flush()
                    db.refresh(user)
                    if _utc(challenge.expires_at) <= _now():
                        raise PhoneOtpError("challenge_expired", 400)
                    result = {**self._public_user(user), "signup_grant_credits": grant}
        except IntegrityError as integrity_error:
            if self._is_public_name_conflict(integrity_error):
                raise PhoneOtpError("public_username_taken", 409) from None
            if self._constraint(integrity_error) in {"uq_phone_identity_phone", "uq_phone_identity_user"}:
                raise PhoneOtpError("phone_in_use", 409) from None
            raise
        if error:
            raise error
        return result

    @staticmethod
    def _is_eligible_reset_user(user) -> bool:
        if user is None or user.is_admin:
            return False
        username = (user.username or "").strip().lower()
        if username in {"guest", "admin"} or username.startswith("admin:"):
            return False
        if user.hashed_password == "SHADOW_USER_NO_LOCAL_AUTH":
            return False
        return True

    def reset_password(self, *, challenge_id, code, flow_id, new_password):
        self._ensure_available()
        try:
            validate_signup_password(new_password)
        except (ValueError, TypeError, AttributeError):
            raise PhoneOtpError("invalid_password", 400) from None
        flow_digest = self._flow_digest(flow_id)
        # Phase 1: verify proof and eligibility without holding locks across bcrypt.
        # _proof_error runs before checking PhoneIdentity/account eligibility so wrong
        # OTP attempts always commit error_count/blocked_until.
        error = None
        with self.session_factory() as db, db.begin():
            now = _now()
            state, challenge = self._locked_challenge(db, challenge_id, flow_digest, now, purpose="reset", actor_id=None)
            error = self._proof_error(state, challenge, code, flow_digest, now)
            if error is None:
                user = self._phone_user(db, challenge.phone_e164)
                now = _now()
                if _utc(challenge.expires_at) <= now:
                    raise PhoneOtpError("challenge_expired", 400)
                if not self._is_eligible_reset_user(user):
                    error = PhoneOtpError("challenge_invalid", 400)
        if error:
            raise error
        password_hash = get_password_hash(new_password)
        # Phase 2: re-lock phone -> challenge -> user, recheck proof, expiry, and
        # eligibility, then atomically rotate password, bump token_version, and consume.
        error = None
        result = None
        with self.session_factory() as db, db.begin():
            now = _now()
            state, challenge = self._locked_challenge(db, challenge_id, flow_digest, now, purpose="reset", actor_id=None)
            error = self._proof_error(state, challenge, code, flow_digest, now)
            if error is None:
                user = self._phone_user(db, challenge.phone_e164)
                now = _now()
                if _utc(challenge.expires_at) <= now:
                    raise PhoneOtpError("challenge_expired", 400)
                if not self._is_eligible_reset_user(user):
                    error = PhoneOtpError("challenge_invalid", 400)
                else:
                    user.hashed_password = password_hash
                    user.token_version = int(user.token_version or 0) + 1
                    challenge.state = "consumed"
                    challenge.consumed_at = now
                    db.flush()
                    if _utc(challenge.expires_at) <= _now():
                        raise PhoneOtpError("challenge_expired", 400)
                    db.refresh(user)
                    result = self._public_user(user)
        if error:
            raise error
        return result

    def set_password(self, *, user_id, challenge_id, code, flow_id, new_password):
        self._ensure_available()
        try:
            validate_signup_password(new_password)
        except (ValueError, TypeError, AttributeError):
            raise PhoneOtpError("invalid_password", 400) from None
        flow_digest = self._flow_digest(flow_id)
        password_hash = None
        # First validate without spending a slow hash on invalid proof. The
        # second transaction repeats the actor/current-phone check after hashing.
        for final in (False, True):
            error = None
            with self.session_factory() as db, db.begin():
                now = _now()
                state, challenge = self._locked_challenge(db, challenge_id, flow_digest, now)
                error = self._proof_error(state, challenge, code, flow_digest, now)
                if error is None:
                    db.execute(
                        select(models_db.User).where(models_db.User.id == user_id).with_for_update()
                    ).scalar_one_or_none()
                    user = self._bind_actor(db, user_id, require_unbound=False)
                    phone = db.execute(
                        select(models_db.PhoneIdentity.phone_e164).where(models_db.PhoneIdentity.user_id == user_id)
                    ).scalar_one_or_none()
                    if phone != challenge.phone_e164:
                        raise PhoneOtpError("challenge_invalid", 400)
                    if _utc(challenge.expires_at) <= _now():
                        raise PhoneOtpError("challenge_expired", 400)
                    if final:
                        user.hashed_password = password_hash
                        challenge.state = "consumed"
                        challenge.consumed_at = _now()
                        db.flush()
                        if _utc(challenge.expires_at) <= _now():
                            raise PhoneOtpError("challenge_expired", 400)
            if error:
                raise error
            if not final:
                password_hash = get_password_hash(new_password)

    def bind(self, *, user_id, challenge_id, code, flow_id, current_password=None):
        self._ensure_available()
        now = _now()
        password_hash = self._bind_reauthentication(user_id, current_password, now)
        now = _now()
        flow_digest = self._flow_digest(flow_id)
        error = None
        result = None
        try:
            with self.session_factory() as db, db.begin():
                state, challenge = self._locked_challenge(
                    db, challenge_id, flow_digest, now, purpose="bind", actor_id=user_id, allow_consumed=True
                )
                candidate = code if isinstance(code, str) and _CODE.fullmatch(code) else ""
                digest = self._code_digest(
                    challenge.id, challenge.purpose, challenge.phone_e164, flow_digest, candidate
                )
                if not hmac.compare_digest(challenge.code_digest, digest):
                    state.error_count += 1
                    if state.error_count >= _ERROR_LIMIT:
                        state.blocked_until = now + timedelta(seconds=_LOCK_SECONDS)
                        error = PhoneOtpError("otp_locked", 429, _LOCK_SECONDS)
                    else:
                        error = PhoneOtpError("invalid_code", 400)
                else:
                    # A cloud user's row serializes different phones targeting
                    # the same account. Always lock after phone -> challenge.
                    db.execute(
                        select(models_db.User).where(models_db.User.id == user_id).with_for_update()
                    ).scalar_one_or_none()
                    user = self._bind_actor(db, user_id, require_unbound=False)
                    now = _now()
                    if _utc(challenge.expires_at) <= now:
                        raise PhoneOtpError("challenge_expired", 400)
                    if not hmac.compare_digest(user.hashed_password, password_hash):
                        raise PhoneOtpError("bind_reauth_failed", 401)
                    target = db.execute(
                        select(models_db.PhoneIdentity).where(
                            models_db.PhoneIdentity.phone_e164 == challenge.phone_e164
                        )
                    ).scalar_one_or_none()
                    own = db.execute(
                        select(models_db.PhoneIdentity).where(models_db.PhoneIdentity.user_id == user_id)
                    ).scalar_one_or_none()
                    if (target is not None and target.user_id != user_id) or (
                        own is not None and own.phone_e164 != challenge.phone_e164
                    ):
                        raise PhoneOtpError("phone_in_use", 409)
                    grant = 0
                    if own is None:
                        if challenge.state == "consumed":
                            raise PhoneOtpError("challenge_used", 400)
                        db.add(
                            models_db.PhoneIdentity(phone_e164=challenge.phone_e164, user_id=user_id, verified_at=now)
                        )
                        grant = self._grant_first_phone(db, user, challenge.phone_e164, claim_type="bound_existing")
                    elif db.get(models_db.PhoneSignupClaim, challenge.phone_e164) is None:
                        db.add(
                            models_db.PhoneSignupClaim(
                                phone_e164=challenge.phone_e164, claim_type="bound_existing", user_id=user_id
                            )
                        )
                    challenge.state = "consumed"
                    challenge.consumed_at = challenge.consumed_at or now
                    db.flush()
                    if _utc(challenge.expires_at) <= _now():
                        raise PhoneOtpError("challenge_expired", 400)
                    result = {
                        "bound": True,
                        "masked_phone": mask_phone(challenge.phone_e164),
                        "signup_grant_credits": grant,
                    }
        except IntegrityError as integrity_error:
            constraint = getattr(getattr(integrity_error.orig, "diag", None), "constraint_name", None)
            if constraint in {"uq_phone_identity_phone", "uq_phone_identity_user"}:
                raise PhoneOtpError("phone_in_use", 409) from None
            raise
        if error:
            raise error
        return result

    def status(self, *, user_id):
        with self.session_factory() as db:
            phone = db.execute(
                select(models_db.PhoneIdentity.phone_e164).where(models_db.PhoneIdentity.user_id == user_id)
            ).scalar_one_or_none()
            return {"bound": True, "masked_phone": mask_phone(phone)} if phone else {"bound": False}
