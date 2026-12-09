"""Offline sync queue worker for board mode.

See design.md Sections 4.5.2–4.5.6 for the full state machine and retry logic.
"""

import asyncio
import logging
from datetime import datetime, timedelta
from types import SimpleNamespace
from typing import Optional

from sqlalchemy.orm import Session

from katrain.web.core.db import run_sync_db
from katrain.web.core.models_db import SyncQueueEntry
from katrain.web.core.remote_client import RemoteAPIClient, user_game_write_refusal_code

logger = logging.getLogger("katrain_web")

# Lease timeout: if locked_at exceeds this, treat as crashed worker
LEASE_TIMEOUT_SECONDS = 300  # 5 minutes
MAX_BACKOFF_SECONDS = 300  # 5 minutes cap

#: Operations whose meaning depends on the order they are applied in, per user.
#: A rank is a state machine driven by its games: replaying game 3 before game 2
#: lands on a different rung, and skipping a stuck game 2 silently loses a result.
#: Everything else in the queue is order-independent (a kifu) or latest-wins (tsumego
#: progress), so one stuck item there must not stall the rest of the queue.
ORDERED_OPERATIONS = frozenset({"settle_ai_ladder_ranked"})

#: Cloud attributes these requests to the bearer. Unlike ordered operations,
#: one held game must not block another user's queue items.
OWNER_BOUND_OPERATIONS = frozenset({"create_user_game"})

#: 4xx codes that mean "not now" rather than "not ever", so a revive should try them
#: again. 404 and 405 earn their place the hard way: a board can be running ahead of the
#: server it syncs to, and a route that does not exist yet is not a request the server
#: understood and rejected. Measured, not guessed -- a server whose SPA catch-all answers
#: unknown paths replies 405 to a POST, not 404 (observed against the production cloud on
#: 2026-08-05, before it had /api/v1/ai-ladder/settlements).
TRANSIENT_CLIENT_STATUSES = frozenset({404, 405, 408, 425, 429})


def _is_permanent_refusal(http_status) -> bool:
    if http_status is None:
        return False  # never got an answer -- that is the network, not a refusal
    return 400 <= http_status < 500 and http_status not in TRANSIENT_CLIENT_STATUSES


class RetryableError(Exception):
    """Server 5xx or network timeout — safe to retry."""


class PermanentError(Exception):
    """Client 4xx (except 409) — not retryable."""


class SyncWorker:
    """Processes sync_queue items sequentially with exponential backoff.

    Uses an asyncio.Lock to ensure only one sync run at a time.
    """

    def __init__(
        self,
        session_factory,
        remote_client: RemoteAPIClient,
        ai_ladder_repo=None,
        baipu_sync=None,
    ):
        self._session_factory = session_factory
        self._remote_client = remote_client
        # Present on a board: lets a synced settlement bring the cloud's answer back,
        # so an account that also played elsewhere stops showing two different ranks.
        self._ai_ladder_repo = ai_ladder_repo
        self._baipu_sync = baipu_sync
        self._sync_lock = asyncio.Lock()
        #: 云端对已送达结算的裁决,按 idempotency_key。见 `_absorb_response`。
        self._receipts: dict[str, dict] = {}

    async def run_sync(self) -> int:
        """Process all pending sync items. Returns count of successfully synced items.

        Skips if another sync is already running (lock held).
        """
        if self._sync_lock.locked():
            logger.debug("Sync already running, skipping")
            return 0

        async with self._sync_lock:
            synced = await self._process_queue()
            if self._baipu_sync is not None:
                synced += await self._baipu_sync()
            return synced

    async def _process_queue(self) -> int:
        def _load_due_items() -> list[SimpleNamespace]:
            db: Session = self._session_factory()
            try:
                now = datetime.utcnow()
                rows = (
                    db.query(SyncQueueEntry)
                    .filter(
                        SyncQueueEntry.status == "pending",
                        (SyncQueueEntry.next_retry_at.is_(None)) | (SyncQueueEntry.next_retry_at <= now),
                    )
                    .order_by(SyncQueueEntry.created_at)
                    .all()
                )
                return [
                    SimpleNamespace(
                        id=row.id,
                        operation=row.operation,
                        endpoint=row.endpoint,
                        method=row.method,
                        payload=row.payload,
                        user_id=row.user_id,
                        idempotency_key=row.idempotency_key,
                        last_http_status=row.last_http_status,
                        retry_count=row.retry_count,
                        max_retries=row.max_retries,
                    )
                    for row in rows
                ]
            finally:
                db.close()

        def _claim_item(item_id: int) -> bool:
            db: Session = self._session_factory()
            try:
                row = db.query(SyncQueueEntry).filter(SyncQueueEntry.id == item_id).one_or_none()
                if row is None or row.status != "pending":
                    return False
                row.status = "in_progress"
                row.locked_at = datetime.utcnow()
                db.commit()
                return True
            finally:
                db.close()

        def _finalize_item(item_id: int, status_code, status_outcome: str, error_msg: str | None = None) -> None:
            db: Session = self._session_factory()
            try:
                row = db.query(SyncQueueEntry).filter(SyncQueueEntry.id == item_id).one_or_none()
                if row is None:
                    return
                row.last_http_status = status_code
                if status_outcome == "owner_changed":
                    row.status = "pending"
                    row.locked_at = None
                elif status_outcome == "completed":
                    row.status = "completed"
                    row.synced_at = datetime.utcnow()
                elif status_outcome == "retry":
                    self._schedule_retry(row, error_msg or "")
                elif status_outcome == "failed":
                    row.status = "failed"
                    row.last_error = error_msg
                db.commit()
            finally:
                db.close()

        synced = 0
        items = await run_sync_db(_load_due_items, target=self._session_factory)
        blocked_users: set = set()
        for item in items:
            if self._remote_client.auth_required:
                logger.warning("Auth required — pausing sync queue")
                break

            if item.operation in ORDERED_OPERATIONS:
                if item.user_id in blocked_users:
                    # An earlier item for this user has not landed. Sending this one
                    # now would apply their games out of order.
                    continue
                if not self._may_send_for(item):
                    blocked_users.add(item.user_id)
                    continue
            elif item.operation in OWNER_BOUND_OPERATIONS:
                bound = getattr(self._remote_client, "bound_user_id", None)
                if bound is not None and item.user_id is not None and str(bound) != str(item.user_id):
                    logger.info(
                        "Holding %s [%s]: queued for user %s, cloud session is user %s",
                        item.operation,
                        item.idempotency_key[:8],
                        item.user_id,
                        bound,
                    )
                    continue

            claimed = await run_sync_db(_claim_item, item.id, target=self._session_factory)
            if not claimed:
                continue

            try:
                outcome = await self._execute_item(item)
                if outcome == "owner_changed":
                    await run_sync_db(
                        _finalize_item, item.id, item.last_http_status, "owner_changed", target=self._session_factory
                    )
                    continue
                await run_sync_db(
                    _finalize_item, item.id, item.last_http_status, "completed", target=self._session_factory
                )
                synced += 1
                logger.info(f"Synced: {item.operation} [{item.idempotency_key[:8]}]")
            except RetryableError as e:
                await run_sync_db(
                    _finalize_item, item.id, item.last_http_status, "retry", str(e), target=self._session_factory
                )
                if item.operation in ORDERED_OPERATIONS:
                    blocked_users.add(item.user_id)
            except PermanentError as e:
                await run_sync_db(
                    _finalize_item, item.id, item.last_http_status, "failed", str(e), target=self._session_factory
                )
                logger.warning(f"Permanent failure: {item.operation} [{item.idempotency_key[:8]}]: {e}")
                if item.operation in ORDERED_OPERATIONS:
                    blocked_users.add(item.user_id)

        if synced:
            logger.info(f"Sync complete: {synced} items synced")
        return synced

    async def _execute_item(self, item: SyncQueueEntry):
        """Execute a single sync queue item against the remote API."""
        try:
            resp = await self._remote_client._request(
                item.method,
                item.endpoint,
                json=item.payload,
            )
            item.last_http_status = resp.status_code

            if resp.status_code == 401 and item.operation in OWNER_BOUND_OPERATIONS and item.user_id is not None:
                bound = self._remote_client.bound_user_id
                if bound is None or str(bound) != str(item.user_id):
                    return "owner_changed"

            if 200 <= resp.status_code < 300:
                await self._absorb_response_async(item, resp)
                return  # Success
            elif resp.status_code == 409:
                if item.operation == "create_user_game":
                    refusal_code = user_game_write_refusal_code(resp)
                    if refusal_code:
                        raise PermanentError(f"HTTP 409 {refusal_code}: {resp.text[:200]}")
                if item.operation == "settle_ai_ladder_ranked":
                    try:
                        body = resp.json()
                        lifecycle = body.get("lifecycle", body) if isinstance(body, dict) else None
                        if (
                            isinstance(lifecycle, dict)
                            and lifecycle.get("state") == "settled"
                            and isinstance(lifecycle.get("receipt"), dict)
                        ):
                            await self._absorb_response_async(item, resp)
                            return
                    except Exception:
                        pass
                    raise PermanentError(f"HTTP 409 without settled receipt: {resp.text[:200]}")
                # Idempotent duplicate — treat as success
                logger.info(f"409 Conflict (idempotent duplicate): {item.operation}")
                return
            elif 400 <= resp.status_code < 500:
                raise PermanentError(f"HTTP {resp.status_code}: {resp.text[:200]}")
            else:
                raise RetryableError(f"HTTP {resp.status_code}: {resp.text[:200]}")
        except (RetryableError, PermanentError):
            raise
        except Exception as e:
            raise RetryableError(f"Network error: {e}")

    def _parse_absorb_payload(self, item: SyncQueueEntry, resp):
        if item.operation != "settle_ai_ladder_ranked" or self._ai_ladder_repo is None:
            return None
        body = resp.json()
        if isinstance(body, dict) and isinstance(body.get("counted"), bool):
            self._receipts[item.idempotency_key] = {"counted": body["counted"], "reason": body.get("reason")}
            if len(self._receipts) > 16:
                self._receipts.pop(next(iter(self._receipts)))
        profile = body.get("profile") if isinstance(body, dict) else None
        if not profile or item.user_id is None:
            return None
        return profile

    async def _absorb_response_async(self, item: SyncQueueEntry, resp) -> None:
        try:
            profile = self._parse_absorb_payload(item, resp)
            if profile is None:
                return
            if await run_sync_db(
                self._ai_ladder_repo.adopt_remote_profile,
                int(item.user_id),
                profile,
                target=self._ai_ladder_repo,
            ):
                logger.info(f"Adopted cloud AI ladder profile for user {item.user_id}")
        except Exception as e:
            logger.warning(f"Could not apply sync response for {item.operation}: {e}")

    def _absorb_response(self, item: SyncQueueEntry, resp) -> None:
        """Take back what the server decided, where the server is the one who decides.

        For a rank, that is the whole point of syncing: the cloud re-ran the settlement
        against every device's games, so its profile supersedes the local one. A reply
        we cannot parse is not a reason to fail an item that the server accepted.
        """
        try:
            profile = self._parse_absorb_payload(item, resp)
            if profile is None:
                return
            if self._ai_ladder_repo.adopt_remote_profile(int(item.user_id), profile):
                logger.info(f"Adopted cloud AI ladder profile for user {item.user_id}")
        except Exception as e:
            logger.warning(f"Could not apply sync response for {item.operation}: {e}")

    def _may_send_for(self, item: SyncQueueEntry) -> bool:
        """Whether the remote session currently belongs to the item's owner.

        A board is a shared device: the remote client holds ONE cloud session, whoever
        logged in last. Posting a queued rank event under someone else's token would
        move the wrong person's rank, so an ownerless or mismatched session means wait,
        not send. Fail closed — an unbound session is not proof of anything.
        """
        bound = getattr(self._remote_client, "bound_user_id", None)
        if bound is None or item.user_id is None:
            logger.info(
                "Holding %s [%s]: no bound cloud session to attribute it to",
                item.operation,
                item.idempotency_key[:8],
            )
            return False
        if str(bound) != str(item.user_id):
            logger.info(
                "Holding %s [%s]: queued for user %s, cloud session is user %s",
                item.operation,
                item.idempotency_key[:8],
                item.user_id,
                bound,
            )
            return False
        return True

    def revive_retryable_failures(self) -> int:
        """Put network-failed items back in the queue. Called on reconnection.

        Retry budget exhaustion means "the network was bad for a while", not "this can
        never work" — but `failed` is terminal, so without this a settlement dropped
        during an outage stays dropped forever with nothing surfacing it. A 4xx is a
        different animal: the server understood and refused, so retrying it is noise.
        """
        db: Session = self._session_factory()
        try:
            revived = 0
            rows = db.query(SyncQueueEntry).filter(SyncQueueEntry.status == "failed").all()
            for item in rows:
                if _is_permanent_refusal(item.last_http_status):
                    continue  # the server refused it on the merits; retrying changes nothing
                item.status = "pending"
                item.retry_count = 0
                item.next_retry_at = None
                item.locked_at = None
                revived += 1
            if revived:
                db.commit()
                logger.info(f"Revived {revived} sync items after reconnection")
            return revived
        finally:
            db.close()

    def _item_for(self, db: Session, idempotency_key: str, user_id) -> Optional[SyncQueueEntry]:
        """A board is a shared device, so an item is only this user's if it says so."""
        query = db.query(SyncQueueEntry).filter(SyncQueueEntry.idempotency_key == idempotency_key)
        if user_id is not None:
            query = query.filter(SyncQueueEntry.user_id == str(user_id))
        return query.one_or_none()

    def describe(self, idempotency_key: str, *, user_id=None) -> Optional[dict]:
        """What the queue can honestly say about one item, in the user's vocabulary.

        The queue's own words are about the worker (`pending` covers both "next in line"
        and "serving a backoff"); the user is asking a different question — is it trying,
        is it waiting, or has it stopped. So `sending`/`waiting`/`exhausted`/`refused`,
        and the two that stop are kept apart because only one of them is worth a retry.

        Time is reported as a **duration, not an instant**. An always-on box with no
        reliable NTP is exactly the machine whose clock is furthest off, and a countdown
        computed from a server timestamp is wrong by precisely that offset.
        """
        db: Session = self._session_factory()
        try:
            item = self._item_for(db, idempotency_key, user_id)
            if item is None:
                return None
            if item.status == "completed":
                state = "synced"
            elif item.status == "failed":
                state = "refused" if _is_permanent_refusal(item.last_http_status) else "exhausted"
            elif item.status == "pending" and item.next_retry_at is not None:
                state = "waiting"
            else:
                state = "sending"
            next_in_seconds = None
            if state == "waiting":
                next_in_seconds = max(0, int((item.next_retry_at - datetime.utcnow()).total_seconds()))
            return {
                "state": state,
                # 已经失败了几次,以及一共试几次 —— 「重试 3/5」里的那两个数。
                "attempt": item.retry_count,
                "max_attempts": item.max_retries,
                "next_attempt_in_seconds": next_in_seconds,
                "last_http_status": item.last_http_status,
                "last_error": item.last_error,
                # 送达之后,云端对这一局的裁决。没有它,成功就只是面板悄悄消失 ——
                # 用户不知道这一局到底计没计、段位为什么动了。
                "receipt": self._receipts.get(idempotency_key) if state == "synced" else None,
            }
        finally:
            db.close()

    def retry_now(self, idempotency_key: str, *, user_id=None) -> bool:
        """Skip the wait. Returns whether anything actually became sendable.

        Retry is offered for a bad network, not for a server that understood the request
        and said no: a permanent refusal answers the same way however many times it is
        asked, so pressing again would only look like progress.
        """
        db: Session = self._session_factory()
        try:
            item = self._item_for(db, idempotency_key, user_id)
            if item is None or item.status in {"completed", "in_progress"}:
                return False
            if item.status == "failed" and _is_permanent_refusal(item.last_http_status):
                return False
            if item.retry_count >= item.max_retries:
                # 手动重试和重连自动复活是同一件事,用同一条规则:预算重新开始。
                item.retry_count = 0
            item.status = "pending"
            item.next_retry_at = None
            item.locked_at = None
            db.commit()
            return True
        finally:
            db.close()

    def _schedule_retry(self, item: SyncQueueEntry, error: str):
        """Apply exponential backoff and reschedule item."""
        item.retry_count += 1
        item.last_error = error

        if item.retry_count >= item.max_retries:
            item.status = "failed"
            logger.warning(f"Max retries reached: {item.operation} [{item.idempotency_key[:8]}]")
        else:
            backoff = min(2**item.retry_count * 10, MAX_BACKOFF_SECONDS)
            item.status = "pending"
            item.next_retry_at = datetime.utcnow() + timedelta(seconds=backoff)
            item.locked_at = None
            logger.info(
                f"Retry scheduled: {item.operation} [{item.idempotency_key[:8]}] "
                f"attempt {item.retry_count}/{item.max_retries} in {backoff}s"
            )

    def recover_stale_leases(self):
        """Reset in_progress items whose lease has expired (worker crash recovery).

        Called at startup per design Section 4.5.6 step 5.
        """
        db: Session = self._session_factory()
        try:
            cutoff = datetime.utcnow() - timedelta(seconds=LEASE_TIMEOUT_SECONDS)
            stale = (
                db.query(SyncQueueEntry)
                .filter(
                    SyncQueueEntry.status == "in_progress",
                    SyncQueueEntry.locked_at < cutoff,
                )
                .all()
            )
            for item in stale:
                item.status = "pending"
                item.locked_at = None
                logger.info(f"Recovered stale lease: {item.operation} [{item.idempotency_key[:8]}]")
            if stale:
                db.commit()
                logger.info(f"Recovered {len(stale)} stale sync items")
        finally:
            db.close()

    def get_queue_stats(self) -> dict:
        """Return sync queue statistics for heartbeat reporting."""
        db: Session = self._session_factory()
        try:
            from sqlalchemy import func as sa_func

            pending = (
                db.query(sa_func.count(SyncQueueEntry.id))
                .filter(SyncQueueEntry.status.in_(["pending", "in_progress"]))
                .scalar()
                or 0
            )
            failed = db.query(sa_func.count(SyncQueueEntry.id)).filter(SyncQueueEntry.status == "failed").scalar() or 0

            oldest = (
                db.query(SyncQueueEntry.created_at)
                .filter(SyncQueueEntry.status.in_(["pending", "in_progress"]))
                .order_by(SyncQueueEntry.created_at)
                .first()
            )
            oldest_age_sec = 0
            if oldest and oldest[0]:
                oldest_age_sec = int((datetime.utcnow() - oldest[0]).total_seconds())

            return {
                "pending": pending,
                "failed": failed,
                "queue_depth": pending + failed,
                "oldest_unsynced_age_sec": oldest_age_sec,
            }
        finally:
            db.close()
