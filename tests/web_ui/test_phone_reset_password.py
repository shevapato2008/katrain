"""Cloud password policy, token_version revocation, migrations, and POST /phone/reset-password."""

import asyncio
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import httpx
import pytest
from fastapi import FastAPI
from jose import jwt
from sqlalchemy import create_engine, event, inspect, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import sessionmaker

from katrain.web.api.v1.api import api_router
from katrain.web.core import migrations, models_db, phone_otp, sms
from katrain.web.core.auth import (
    SQLAlchemyUserRepository,
    create_access_token,
    create_refresh_token,
    get_password_hash,
    verify_password,
)
from katrain.web.core.config import settings
from katrain.web.core.public_identity import validate_signup_password
from katrain.web.core.remote_client import RemoteAPIClient

FLOW = "b209a74fad5b4091a1376bbfe5e37963"
PHONE = "+8613800138000"
UNBOUND_PHONE = "+8613900139000"
ADMIN_PHONE = "+8613700137000"
GUEST_PHONE = "+8613600136000"
SHADOW_PHONE = "+8613500135000"
OLD_PASSWORD = "OldPassword1"
NEW_PASSWORD = "NewPassword2"


class FakeSender:
    def __init__(self):
        self.calls = []

    async def send(self, phone_e164, code):
        self.calls.append((phone_e164, code))


@pytest.fixture
def env(tmp_path, monkeypatch):
    engine = create_engine(f"sqlite:///{tmp_path / 'reset.db'}", connect_args={"check_same_thread": False})
    models_db.Base.metadata.create_all(engine)
    sessions = sessionmaker(bind=engine, expire_on_commit=False)
    sender = FakeSender()
    clock = {"now": datetime(2026, 12, 25, 0, 0, 0, tzinfo=timezone.utc)}

    monkeypatch.setattr(sms, "sender_from_settings", lambda config: sender)
    monkeypatch.setattr(phone_otp, "_now", lambda: clock["now"])
    monkeypatch.setattr(settings, "KATRAIN_SMS_ENABLED", True)
    monkeypatch.setattr(settings, "KATRAIN_SMS_DAILY_LIMIT", 10)
    monkeypatch.setattr(settings, "KATRAIN_ENVIRONMENT", "test")
    monkeypatch.setattr(settings, "SECRET_KEY", "test-only-reset-secret-" * 3)
    monkeypatch.setattr(settings, "KATRAIN_MODE", "server")
    monkeypatch.setattr(settings, "KATRAIN_BOX_SSO", False)

    app = FastAPI()
    app.include_router(api_router, prefix="/api/v1")
    app.state.user_repo = SQLAlchemyUserRepository(sessions)
    yield SimpleNamespace(app=app, engine=engine, sessions=sessions, sender=sender, clock=clock)
    engine.dispose()


def _create_user_with_phone(
    sessions,
    username,
    password=OLD_PASSWORD,
    phone=None,
    *,
    is_admin=False,
    hashed_password=None,
    public_username=None,
):
    with sessions() as db, db.begin():
        user = models_db.User(
            username=username,
            public_username=public_username,
            hashed_password=hashed_password if hashed_password is not None else get_password_hash(password),
            is_admin=is_admin,
        )
        db.add(user)
        db.flush()
        if phone is not None:
            db.add(models_db.PhoneIdentity(phone_e164=phone, user_id=user.id))
        return user.id, user.uuid


async def _issue_challenge(client, sender, phone=PHONE, purpose="reset", flow=FLOW):
    resp = await client.post(
        "/api/v1/auth/phone/challenges",
        json={"phone": phone, "purpose": purpose, "flow_id": flow},
    )
    assert resp.status_code == 200, resp.text
    return resp.json()["challenge_id"], sender.calls[-1][1]


@pytest.mark.parametrize("password", ["abcde1", "1abcde", "A1" + "x" * 70, "密码a1b2", "a b 1 2"])
def test_validate_signup_password_matches_box_contract(password):
    assert validate_signup_password(password) is None


@pytest.mark.parametrize(
    "password",
    [
        "",
        "abc12",  # too short (5 chars)
        "abcdef",  # letters only
        "123456",  # digits only
        "密码很长但没有字母数字",  # no ASCII letter or digit
        "密码很长12345",  # digits only + CJK (no ASCII letter)
        "密码很长abcdef",  # letters only + CJK (no ASCII digit)
        "１２３４５ａ",  # full-width digits/letters (non-ASCII)
        "abc123\0",  # NUL byte
        "a1" + "x" * 71,  # 73 UTF-8 bytes
        "密" * 24 + "a1",  # 74 UTF-8 bytes
        "a1\ud800xx",  # lone surrogate -> UnicodeEncodeError
    ],
)
def test_validate_signup_password_rejects_invalid(password):
    with pytest.raises(ValueError, match="password_invalid"):
        validate_signup_password(password)


@pytest.mark.asyncio
async def test_reset_password_happy_path_and_revokes_old_tokens(env):
    user_id, _ = _create_user_with_phone(env.sessions, "alice", OLD_PASSWORD, PHONE, public_username="Alice")
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=env.app), base_url="http://test") as client:
        login = await client.post("/api/v1/auth/login", json={"username": "alice", "password": OLD_PASSWORD})
        assert login.status_code == 200
        old_access = login.json()["access_token"]
        old_refresh = login.json()["refresh_token"]
        assert jwt.decode(old_access, settings.SECRET_KEY, algorithms=[settings.ALGORITHM])["tv"] == 0
        assert jwt.decode(old_refresh, settings.SECRET_KEY, algorithms=[settings.ALGORITHM])["tv"] == 0

        challenge_id, code = await _issue_challenge(client, env.sender, phone=PHONE, purpose="reset")
        reset = await client.post(
            "/api/v1/auth/phone/reset-password",
            json={"challenge_id": challenge_id, "code": code, "flow_id": FLOW, "new_password": NEW_PASSWORD},
        )
        assert reset.status_code == 200, reset.text
        assert reset.headers["cache-control"] == "no-store"
        new_access = reset.json()["access_token"]
        new_refresh = reset.json()["refresh_token"]
        assert jwt.decode(new_access, settings.SECRET_KEY, algorithms=[settings.ALGORITHM])["tv"] == 1
        assert jwt.decode(new_refresh, settings.SECRET_KEY, algorithms=[settings.ALGORITHM])["tv"] == 1

        # Old tokens are revoked; new tokens work; token_version never leaks in /auth/me.
        assert (
            await client.get("/api/v1/auth/me", headers={"Authorization": f"Bearer {old_access}"})
        ).status_code == 401
        assert (await client.post("/api/v1/auth/refresh", json={"refresh_token": old_refresh})).status_code == 401

        me = await client.get("/api/v1/auth/me", headers={"Authorization": f"Bearer {new_access}"})
        assert me.status_code == 200
        assert "token_version" not in me.json()
        assert me.json()["username"] == "alice"

        refreshed = await client.post("/api/v1/auth/refresh", json={"refresh_token": new_refresh})
        assert refreshed.status_code == 200
        assert jwt.decode(refreshed.json()["access_token"], settings.SECRET_KEY, algorithms=[settings.ALGORITHM])["tv"] == 1

        # Old password no longer works; new password works.
        assert (
            await client.post("/api/v1/auth/login", json={"username": "alice", "password": OLD_PASSWORD})
        ).status_code == 401
        assert (
            await client.post("/api/v1/auth/login", json={"username": "alice", "password": NEW_PASSWORD})
        ).status_code == 200

        # Replay fails with challenge_used.
        replay = await client.post(
            "/api/v1/auth/phone/reset-password",
            json={"challenge_id": challenge_id, "code": code, "flow_id": FLOW, "new_password": "OtherPassword3"},
        )
        assert replay.status_code == 400 and replay.json() == {"detail": {"code": "challenge_used"}}

    with env.sessions() as db:
        user = db.get(models_db.User, user_id)
        assert user.token_version == 1
        assert verify_password(NEW_PASSWORD, user.hashed_password)
        ch = db.get(models_db.SmsChallenge, challenge_id)
        assert ch.state == "consumed" and ch.consumed_at is not None


@pytest.mark.asyncio
async def test_reset_rejects_login_challenge_and_login_rejects_reset_challenge(env):
    user_id, _ = _create_user_with_phone(env.sessions, "bob", OLD_PASSWORD, PHONE)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=env.app), base_url="http://test") as client:
        login_cid, login_code = await _issue_challenge(client, env.sender, phone=PHONE, purpose="login")
        bad_reset = await client.post(
            "/api/v1/auth/phone/reset-password",
            json={"challenge_id": login_cid, "code": login_code, "flow_id": FLOW, "new_password": NEW_PASSWORD},
        )
        assert bad_reset.status_code == 400 and bad_reset.json() == {"detail": {"code": "challenge_invalid"}}

        env.clock["now"] += timedelta(seconds=61)
        reset_cid, reset_code = await _issue_challenge(client, env.sender, phone=PHONE, purpose="reset")
        for endpoint, extra in (
            ("login", {}),
            ("register", {"public_username": "BobNew", "password": NEW_PASSWORD}),
            ("continue", {"public_username": "BobNew"}),
        ):
            resp = await client.post(
                f"/api/v1/auth/phone/{endpoint}",
                json={"challenge_id": reset_cid, "code": reset_code, "flow_id": FLOW, **extra},
            )
            assert resp.status_code == 400 and resp.json() == {"detail": {"code": "challenge_invalid"}}

        token = create_access_token({"sub": "bob"})
        bad_pw = await client.post(
            "/api/v1/auth/phone/password",
            json={"challenge_id": reset_cid, "code": reset_code, "flow_id": FLOW, "new_password": NEW_PASSWORD},
            headers={"Authorization": f"Bearer {token}"},
        )
        assert bad_pw.status_code == 400 and bad_pw.json() == {"detail": {"code": "challenge_invalid"}}

    with env.sessions() as db:
        user = db.get(models_db.User, user_id)
        assert user.token_version == 0
        assert verify_password(OLD_PASSWORD, user.hashed_password)


@pytest.mark.asyncio
async def test_reset_unbound_and_admin_return_challenge_invalid(env):
    admin_id, _ = _create_user_with_phone(env.sessions, "site-admin", OLD_PASSWORD, ADMIN_PHONE, is_admin=True)
    guest_id, _ = _create_user_with_phone(
        env.sessions, "guest", phone=GUEST_PHONE, hashed_password="SHADOW_USER_NO_LOCAL_AUTH"
    )
    shadow_id, _ = _create_user_with_phone(
        env.sessions, "shadow-user", phone=SHADOW_PHONE, hashed_password="SHADOW_USER_NO_LOCAL_AUTH"
    )
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=env.app), base_url="http://test") as client:
        # Unbound phone: wrong OTP runs _proof_error first (increments error_count),
        # valid OTP returns 400 challenge_invalid (NEVER 404).
        unbound_cid, unbound_code = await _issue_challenge(client, env.sender, phone=UNBOUND_PHONE, purpose="reset")
        wrong = await client.post(
            "/api/v1/auth/phone/reset-password",
            json={"challenge_id": unbound_cid, "code": "000000" if unbound_code != "000000" else "999999", "flow_id": FLOW, "new_password": NEW_PASSWORD},
        )
        assert wrong.status_code == 400 and wrong.json() == {"detail": {"code": "invalid_code"}}
        with env.sessions() as db:
            assert db.get(models_db.SmsPhoneState, UNBOUND_PHONE).error_count == 1

        unbound_resp = await client.post(
            "/api/v1/auth/phone/reset-password",
            json={"challenge_id": unbound_cid, "code": unbound_code, "flow_id": FLOW, "new_password": NEW_PASSWORD},
        )
        assert unbound_resp.status_code == 400 and unbound_resp.json() == {"detail": {"code": "challenge_invalid"}}
        # Cross-purpose login using the reset challenge must still fail.
        cross_login = await client.post(
            "/api/v1/auth/phone/login",
            json={"challenge_id": unbound_cid, "code": unbound_code, "flow_id": FLOW},
        )
        assert cross_login.status_code == 400 and cross_login.json() == {"detail": {"code": "challenge_invalid"}}

        # Admin, guest, shadow accounts all return 400 challenge_invalid without mutating password or tv.
        for phone in (ADMIN_PHONE, GUEST_PHONE, SHADOW_PHONE):
            cid, code = await _issue_challenge(client, env.sender, phone=phone, purpose="reset")
            resp = await client.post(
                "/api/v1/auth/phone/reset-password",
                json={"challenge_id": cid, "code": code, "flow_id": FLOW, "new_password": NEW_PASSWORD},
            )
            assert resp.status_code == 400 and resp.json() == {"detail": {"code": "challenge_invalid"}}

    with env.sessions() as db:
        assert db.query(models_db.PhoneIdentity).filter_by(phone_e164=UNBOUND_PHONE).first() is None
        admin = db.get(models_db.User, admin_id)
        assert admin.token_version == 0 and verify_password(OLD_PASSWORD, admin.hashed_password)
        guest = db.get(models_db.User, guest_id)
        assert guest.token_version == 0 and guest.hashed_password == "SHADOW_USER_NO_LOCAL_AUTH"
        shadow = db.get(models_db.User, shadow_id)
        assert shadow.token_version == 0 and shadow.hashed_password == "SHADOW_USER_NO_LOCAL_AUTH"


@pytest.mark.asyncio
async def test_reset_wrong_otp_locks_phone(env):
    _create_user_with_phone(env.sessions, "carol", OLD_PASSWORD, PHONE)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=env.app), base_url="http://test") as client:
        cid, code = await _issue_challenge(client, env.sender, phone=PHONE, purpose="reset")
        wrong_code = "000000" if code != "000000" else "999999"
        for _ in range(4):
            resp = await client.post(
                "/api/v1/auth/phone/reset-password",
                json={"challenge_id": cid, "code": wrong_code, "flow_id": FLOW, "new_password": NEW_PASSWORD},
            )
            assert resp.status_code == 400 and resp.json() == {"detail": {"code": "invalid_code"}}
        locked = await client.post(
            "/api/v1/auth/phone/reset-password",
            json={"challenge_id": cid, "code": wrong_code, "flow_id": FLOW, "new_password": NEW_PASSWORD},
        )
        assert locked.status_code == 429 and locked.json()["detail"]["code"] == "otp_locked"
        assert locked.json()["detail"]["retry_after"] > 0

        # Valid code is still rejected while locked.
        during_lock = await client.post(
            "/api/v1/auth/phone/reset-password",
            json={"challenge_id": cid, "code": code, "flow_id": FLOW, "new_password": NEW_PASSWORD},
        )
        assert during_lock.status_code == 429 and during_lock.json()["detail"]["code"] == "otp_locked"


@pytest.mark.asyncio
async def test_token_version_revokes_old_access_and_refresh_and_rejects_bool_tv(env):
    user_id, _ = _create_user_with_phone(env.sessions, "dave", OLD_PASSWORD, PHONE)
    exp = datetime.utcnow() + timedelta(minutes=30)

    def mint(claims):
        return jwt.encode({**claims, "sub": "dave", "exp": exp}, settings.SECRET_KEY, algorithm=settings.ALGORITHM)

    legacy_access = mint({"type": "access"})  # no "tv" claim -> defaults to 0
    legacy_refresh = mint({"type": "refresh"})

    with pytest.raises(ValueError):
        create_access_token({"sub": "dave"}, token_version=False)
    with pytest.raises(ValueError):
        create_refresh_token({"sub": "dave"}, token_version=-1)
    with pytest.raises(ValueError):
        create_access_token({"sub": "dave"}, token_version=0.0)

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=env.app), base_url="http://test") as client:
        # Missing "tv" works at token_version == 0, and token_version is absent from /auth/me.
        me = await client.get("/api/v1/auth/me", headers={"Authorization": f"Bearer {legacy_access}"})
        assert me.status_code == 200 and "token_version" not in me.json()
        assert (await client.post("/api/v1/auth/refresh", json={"refresh_token": legacy_refresh})).status_code == 200

        # Invalid "tv" types/values fail with 401 on both access and refresh.
        for bad_tv in (False, True, None, 0.0, -1, "0"):
            bad_access = mint({"type": "access", "tv": bad_tv})
            bad_refresh = mint({"type": "refresh", "tv": bad_tv})
            assert (
                await client.get("/api/v1/auth/me", headers={"Authorization": f"Bearer {bad_access}"})
            ).status_code == 401
            assert (await client.post("/api/v1/auth/refresh", json={"refresh_token": bad_refresh})).status_code == 401

        # After bumping token_version to 1, both legacy (no tv) and tv=0 fail on /auth/me and /auth/refresh.
        with env.sessions() as db, db.begin():
            db.get(models_db.User, user_id).token_version = 1

        tv0_access = create_access_token({"sub": "dave"}, token_version=0)
        tv0_refresh = create_refresh_token({"sub": "dave"}, token_version=0)
        for tok in (legacy_access, tv0_access):
            assert (await client.get("/api/v1/auth/me", headers={"Authorization": f"Bearer {tok}"})).status_code == 401
        for tok in (legacy_refresh, tv0_refresh):
            assert (await client.post("/api/v1/auth/refresh", json={"refresh_token": tok})).status_code == 401

        tv1_access = create_access_token({"sub": "dave"}, token_version=1)
        tv1_refresh = create_refresh_token({"sub": "dave"}, token_version=1)
        assert (
            await client.get("/api/v1/auth/me", headers={"Authorization": f"Bearer {tv1_access}"})
        ).status_code == 200
        refreshed = await client.post("/api/v1/auth/refresh", json={"refresh_token": tv1_refresh})
        assert refreshed.status_code == 200
        assert jwt.decode(refreshed.json()["access_token"], settings.SECRET_KEY, algorithms=[settings.ALGORITHM])["tv"] == 1


@pytest.mark.asyncio
async def test_phone_password_keeps_204_without_bumping_token_version(env):
    user_id, _ = _create_user_with_phone(env.sessions, "eve", OLD_PASSWORD, PHONE)
    access = create_access_token({"sub": "eve"}, token_version=0)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=env.app), base_url="http://test") as client:
        cid, code = await _issue_challenge(client, env.sender, phone=PHONE, purpose="login")
        resp = await client.post(
            "/api/v1/auth/phone/password",
            json={"challenge_id": cid, "code": code, "flow_id": FLOW, "new_password": NEW_PASSWORD},
            headers={"Authorization": f"Bearer {access}"},
        )
        assert resp.status_code == 204 and resp.content == b""
        # Existing JWT remains valid because /phone/password does NOT bump token_version.
        me = await client.get("/api/v1/auth/me", headers={"Authorization": f"Bearer {access}"})
        assert me.status_code == 200
    with env.sessions() as db:
        user = db.get(models_db.User, user_id)
        assert user.token_version == 0
        assert verify_password(NEW_PASSWORD, user.hashed_password)


def test_migrate_legacy_sms_challenges_allows_reset_preserving_rows(tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path / 'legacy.db'}", connect_args={"check_same_thread": False})
    try:
        # Create all phone auth tables EXCEPT sms_challenges, then create legacy sms_challenges.
        tables = [
            models_db.Base.metadata.tables[name]
            for name in sorted(migrations.PHONE_AUTH_TABLES - {"sms_challenges"})
        ]
        models_db.Base.metadata.create_all(bind=engine, tables=tables)
        with engine.begin() as conn:
            conn.execute(
                text(
                    """
                    CREATE TABLE sms_challenges (
                        id VARCHAR(64) NOT NULL PRIMARY KEY,
                        phone_e164 VARCHAR(16) NOT NULL,
                        purpose VARCHAR(16) NOT NULL,
                        flow_digest VARCHAR(64) NOT NULL,
                        bind_user_id INTEGER,
                        code_digest VARCHAR(64) NOT NULL,
                        expires_at DATETIME NOT NULL,
                        state VARCHAR(16) NOT NULL,
                        consumed_at DATETIME,
                        created_at DATETIME DEFAULT (CURRENT_TIMESTAMP) NOT NULL,
                        CONSTRAINT ck_sms_challenge_purpose CHECK (purpose IN ('login', 'bind')),
                        CONSTRAINT ck_sms_challenge_state CHECK (
                            state IN ('pending', 'sent', 'unknown', 'rejected', 'superseded', 'consumed')
                        ),
                        CONSTRAINT ck_sms_challenge_actor CHECK (
                            (purpose = 'login' AND bind_user_id IS NULL) OR
                            (purpose = 'bind' AND bind_user_id IS NOT NULL)
                        )
                    )
                    """
                )
            )
            conn.execute(text('CREATE INDEX ix_sms_challenge_phone ON sms_challenges (phone_e164)'))
            conn.execute(
                text(
                    """
                    INSERT INTO sms_challenges
                        (id, phone_e164, purpose, flow_digest, bind_user_id, code_digest, expires_at, state, consumed_at)
                    VALUES
                        ('legacy-id-1', '+8613800138000', 'login', 'f', NULL, 'c', '2026-12-26 00:00:00', 'sent', NULL)
                    """
                )
            )

        # Un-migrated table MUST fail verify_phone_auth_schema.
        with pytest.raises(RuntimeError, match="check constraint drift"):
            migrations.verify_phone_auth_schema(engine)

        # Migration upgrades idempotently, preserves existing row and index.
        migrations.migrate_phone_auth_schema(engine)
        migrations.migrate_phone_auth_schema(engine)
        migrations.verify_phone_auth_schema(engine)

        insp = inspect(engine)
        assert any(idx["name"] == "ix_sms_challenge_phone" for idx in insp.get_indexes("sms_challenges"))

        with engine.begin() as conn:
            row = conn.execute(text("SELECT id, purpose, bind_user_id, state FROM sms_challenges")).one()
            assert tuple(row) == ("legacy-id-1", "login", None, "sent")
            conn.execute(
                text(
                    """
                    INSERT INTO sms_challenges
                        (id, phone_e164, purpose, flow_digest, bind_user_id, code_digest, expires_at, state)
                    VALUES
                        ('reset-ok-1', '+8613800138000', 'reset', 'f', NULL, 'c', '2026-12-26 00:00:00', 'sent')
                    """
                )
            )

        with pytest.raises(IntegrityError):
            with engine.begin() as conn:
                conn.execute(
                    text(
                        """
                        INSERT INTO sms_challenges
                            (id, phone_e164, purpose, flow_digest, bind_user_id, code_digest, expires_at, state)
                        VALUES
                            ('reset-bad-1', '+8613800138000', 'reset', 'f', 1, 'c', '2026-12-26 00:00:00', 'sent')
                        """
                    )
                )

        # Dialect-aware helper checks: accept PG ANY(ARRAY[...]) form, reject legacy and negated SQL.
        assert migrations._sms_challenge_purpose_allows_reset(
            "((purpose)::text = ANY ((ARRAY['login'::character varying, 'bind'::character varying, 'reset'::character varying])::text[]))"
        )
        assert not migrations._sms_challenge_purpose_allows_reset("purpose IN ('login', 'bind')")
        assert not migrations._sms_challenge_purpose_allows_reset("purpose != 'reset'")
        assert not migrations._sms_challenge_purpose_allows_reset("purpose NOT IN ('reset')")
        assert migrations._sms_challenge_actor_allows_reset(
            "((((purpose)::text = ANY ((ARRAY['login'::character varying, 'reset'::character varying])::text[])) AND (bind_user_id IS NULL)) "
            "OR (((purpose)::text = 'bind'::text) AND (bind_user_id IS NOT NULL)))"
        )
        assert not migrations._sms_challenge_actor_allows_reset(
            "((purpose = 'login' AND bind_user_id IS NULL) OR (purpose = 'bind' AND bind_user_id IS NOT NULL))"
        )
        assert not migrations._sms_challenge_actor_allows_reset(
            "((purpose != 'reset' AND bind_user_id IS NULL) OR (purpose = 'bind' AND bind_user_id IS NOT NULL))"
        )
    finally:
        engine.dispose()


def test_migrate_token_version_schema_backfills_and_enforces_non_negative(tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path / 'legacy_users.db'}", connect_args={"check_same_thread": False})
    try:
        with engine.begin() as conn:
            conn.execute(
                text(
                    """
                    CREATE TABLE users (
                        id INTEGER PRIMARY KEY,
                        username VARCHAR NOT NULL UNIQUE,
                        hashed_password VARCHAR NOT NULL
                    )
                    """
                )
            )
            conn.execute(
                text("INSERT INTO users (id, username, hashed_password) VALUES (1, 'legacy-u', 'hash')")
            )

        migrations.add_missing_columns(engine)
        migrations.migrate_token_version_schema(engine)
        migrations.migrate_token_version_schema(engine)  # idempotent

        with engine.begin() as conn:
            assert conn.execute(text("SELECT token_version FROM users WHERE id = 1")).scalar_one() == 0

        with pytest.raises(IntegrityError):
            with engine.begin() as conn:
                conn.execute(text("UPDATE users SET token_version = -1 WHERE id = 1"))

        with pytest.raises(IntegrityError):
            with engine.begin() as conn:
                conn.execute(text("UPDATE users SET token_version = NULL WHERE id = 1"))
    finally:
        engine.dispose()


@pytest.mark.asyncio
async def test_strict_box_sso_blocks_reset_challenge_and_reset_password(env, monkeypatch):
    monkeypatch.setattr(settings, "KATRAIN_MODE", "board")
    monkeypatch.setattr(settings, "KATRAIN_BOX_SSO", True)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=env.app), base_url="http://test") as client:
        ch = await client.post(
            "/api/v1/auth/phone/challenges",
            json={"phone": PHONE, "purpose": "reset", "flow_id": FLOW},
        )
        assert ch.status_code == 403 and ch.json() == {"detail": {"code": "bind_not_allowed"}}

        rst = await client.post(
            "/api/v1/auth/phone/reset-password",
            json={"challenge_id": "a" * 48, "code": "123456", "flow_id": FLOW, "new_password": NEW_PASSWORD},
        )
        assert rst.status_code == 403 and rst.json() == {"detail": {"code": "bind_not_allowed"}}


def test_reset_password_releases_lock_before_bcrypt_and_rechecks_expiry_after_flush(env, monkeypatch):
    user_id, _ = _create_user_with_phone(env.sessions, "frank", OLD_PASSWORD, PHONE)
    service = phone_otp.PhoneOtpService(env.sessions, settings, sender_factory=lambda cfg: env.sender)
    challenge = asyncio.run(
        service.request_challenge(phone=PHONE, purpose="reset", flow_id=FLOW, client_ip="127.0.0.1")
    )
    code = env.sender.calls[-1][1]

    in_tx = []
    real_hash = phone_otp.get_password_hash

    def tracked_hash(pw):
        # Must not be called inside an open SQLite write transaction.
        with env.sessions() as probe, probe.begin():
            probe.execute(text("UPDATE sms_phone_state SET error_count = error_count WHERE phone_e164 = :p"), {"p": PHONE})
        in_tx.append(True)
        return real_hash(pw)

    monkeypatch.setattr(phone_otp, "get_password_hash", tracked_hash)

    # Inject expiry right after the UPDATE users statement runs inside Phase 2.
    def expire_on_update(conn, cursor, statement, parameters, context, executemany):
        if "UPDATE users SET" in statement and "token_version" in statement:
            env.clock["now"] += timedelta(seconds=600)

    event.listen(env.engine, "after_cursor_execute", expire_on_update)
    try:
        with pytest.raises(phone_otp.PhoneOtpError) as caught:
            service.reset_password(
                challenge_id=challenge["challenge_id"],
                code=code,
                flow_id=FLOW,
                new_password=NEW_PASSWORD,
            )
        assert caught.value.code == "challenge_expired"
    finally:
        event.remove(env.engine, "after_cursor_execute", expire_on_update)

    assert in_tx == [True]
    with env.sessions() as db:
        user = db.get(models_db.User, user_id)
        assert user.token_version == 0
        assert verify_password(OLD_PASSWORD, user.hashed_password)
        ch = db.get(models_db.SmsChallenge, challenge["challenge_id"])
        assert ch.state == "sent" and ch.consumed_at is None


@pytest.mark.asyncio
async def test_board_mode_forwards_reset_password_via_remote_client(env):
    async def handle(request):
        if request.url.path == "/api/v1/auth/phone/reset-password":
            return httpx.Response(200, json={"access_token": "cloud-a", "refresh_token": "cloud-r", "token_type": "bearer"})
        assert request.url.path == "/api/v1/auth/me"
        return httpx.Response(200, json={"username": "cloud-alice", "public_username": "Cloud Alice"})

    remote = RemoteAPIClient("http://cloud.test", "reset-box")
    await remote._client.aclose()
    remote._client = httpx.AsyncClient(base_url="http://cloud.test", transport=httpx.MockTransport(handle))
    env.app.state.remote_client = remote
    try:
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=env.app), base_url="http://test") as client:
            resp = await client.post(
                "/api/v1/auth/phone/reset-password",
                json={"challenge_id": "a" * 48, "code": "123456", "flow_id": FLOW, "new_password": NEW_PASSWORD},
            )
        assert resp.status_code == 200
        claims = jwt.decode(resp.json()["access_token"], settings.SECRET_KEY, algorithms=[settings.ALGORITHM])
        assert claims["sub"] == "cloud-alice" and claims["tv"] == 0
        local = env.app.state.user_repo.get_user_by_username("cloud-alice")
        assert local is not None and remote.cloud_session_is(local["id"])
    finally:
        await remote.close()
