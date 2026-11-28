"""ReportAnalyzerJob: persistent async loop for user game report analysis.

Migrated from katrain.web.report.analyzer.ReportAnalyzerService.
Uses the cron-side KataGo engine (port 8002) instead of the web gameplay engine.
"""

import asyncio
import logging
from datetime import datetime, timedelta, timezone
from typing import Any
from sqlalchemy import text
from sqlalchemy.orm import aliased

from katrain.cron import config
from katrain.cron.clients.katago import KataGoClient
from katrain.cron.db import SessionLocal
from katrain.cron.jobs.base import BaseJob
from katrain.cron.models import BillingOperationDB, ReportTaskDB, ReportTaskMoveDB, UserGameDB
from katrain.cron.sgf import ParsedGame, parse_game
from katrain.cron.report_position import position_snapshot
from katrain.cron.report_queue import acquire_admission_lock

logger = logging.getLogger("katrain_cron.report_analyze")

MAX_RETRIES = 3
REPORT_BILLING_VERSION = "membership_20261102_v1"


def _paid(task):
    return task.billing_version is not None or task.operation_id is not None


def _lock_paid_task(db, task_id, *, generation=None, operation_id=None):
    snapshot = db.query(ReportTaskDB).filter_by(id=task_id).one_or_none()
    if snapshot is None:
        return None, None
    # Same lock order as web settlement/admission. No money code lives in cron.
    if db.get_bind().dialect.name == "postgresql":
        db.execute(text("SELECT id FROM users WHERE id=:uid FOR UPDATE"), {"uid": snapshot.user_id})
    op = (
        db.query(BillingOperationDB)
        .filter_by(id=snapshot.operation_id, user_id=snapshot.user_id)
        .with_for_update()
        .populate_existing()
        .one_or_none()
    )
    task = db.query(ReportTaskDB).filter_by(id=task_id).with_for_update().populate_existing().one_or_none()
    if (
        task is None
        or op is None
        or task.operation_id != op.id
        or op.task_id != task.id
        or op.kind != "report"
        or op.game_id != task.user_game_id
        or op.status not in ("reserved", "running")
        or op.generation != task.generation
        or (generation is not None and (task.generation != generation or task.status != "running"))
        or (operation_id is not None and task.operation_id != operation_id)
    ):
        return None, None
    return task, op


def _lock_legacy_task(db, task_id, *, status, generation=None, skip_locked=False):
    query = db.query(ReportTaskDB).filter_by(id=task_id, status=status, billing_version=None, operation_id=None)
    if generation is not None:
        query = query.filter_by(generation=generation)
    return query.with_for_update(skip_locked=skip_locked).populate_existing().one_or_none()


class ReportAnalyzerJob(BaseJob):
    """Persistent async loop that processes pending report tasks.

    Maintains up to ``max_concurrent_tasks`` workers, each processing one
    report task move-by-move via cron's KataGo engine (port 8002).
    """

    name = "report_analyze"
    interval_seconds = 0  # Persistent loop, not interval-driven

    def __init__(self):
        super().__init__()
        self._running = True
        self._katago = KataGoClient()
        self._workers: dict[asyncio.Task, tuple[int, int]] = {}
        self._analyzer_connection = None
        self.max_concurrent_tasks = max(1, config.REPORT_CONCURRENCY)
        self.poll_interval = config.REPORT_POLL_INTERVAL
        self.last_iteration_at: datetime | None = None

    async def run(self) -> None:
        self._running = True

        with SessionLocal() as db:
            engine = db.get_bind()
        if engine.dialect.name != "postgresql":
            await self._run_analyzer()
            return

        with engine.connect() as connection:
            # Exit physically closes this session and releases the lock, even
            # on failed startup or cancellation. Never return it to the pool.
            connection.detach()
            while self._running:
                self.last_iteration_at = datetime.now(timezone.utc)
                acquired = connection.scalar(text("SELECT pg_try_advisory_lock(19467, 1103)"))
                connection.commit()
                if acquired:
                    self._analyzer_connection = connection
                    try:
                        await self._run_analyzer()
                    finally:
                        self._analyzer_connection = None
                    return
                await asyncio.sleep(self.poll_interval)

    def _db(self):
        connection = self._analyzer_connection
        if connection is None:
            return SessionLocal()
        if connection.invalidated or connection.closed:
            raise RuntimeError("Report analyzer lock connection was lost")
        # Short DB transactions end before workers await KataGo. Binding them
        # to the lock session prevents a result from writing after session loss.
        return SessionLocal(bind=connection)

    async def _run_analyzer(self) -> None:
        # Startup health check: warn early if KataGo is unreachable
        healthy = await self._katago.health_check()
        if not healthy:
            logger.error("KataGo at %s is not reachable — report analysis will fail", config.KATAGO_URL)

        # Crash recovery: reset stale running tasks
        self._reset_stale_tasks()

        try:
            stale_check_counter = 0

            while self._running:
                self.last_iteration_at = datetime.now(timezone.utc)
                if self._analyzer_connection is not None:
                    # A disconnect must exit the loop and drain workers before
                    # the scheduler retries with a new lock session.
                    with self._db() as db:
                        db.execute(text("SELECT 1"))
                        db.commit()
                try:
                    self._prune_finished_workers()
                    stale_check_counter += 1
                    if stale_check_counter >= 60:  # ~every 60 poll cycles
                        self._reset_runtime_stale_tasks()
                        stale_check_counter = 0
                    while self._running and len(self._workers) < self.max_concurrent_tasks:
                        claim = self._claim_pending_task(with_fence=True)
                        if not claim:
                            break
                        task_id, generation, operation_id = claim
                        worker = asyncio.create_task(
                            self._process_task(task_id, generation=generation, operation_id=operation_id)
                        )
                        self._workers[worker] = (task_id, generation)
                    await asyncio.sleep(self.poll_interval)
                except asyncio.CancelledError:
                    raise
                except Exception:
                    logger.exception("Unhandled report analysis loop error")
                    await asyncio.sleep(self.poll_interval)
        finally:
            self._running = False
            for worker in self._workers:
                worker.cancel()
            await asyncio.gather(*self._workers, return_exceptions=True)
            self._workers.clear()

    def stop(self):
        self._running = False

    def heartbeat_stats(self) -> dict:
        return {"in_flight": len(self._workers), "capacity": self.max_concurrent_tasks}

    # ── Task management ──

    def _reset_stale_tasks(self):
        """Reclaim interrupted work at startup of the report analyzer."""
        self._recover_running_tasks()

    def _reset_runtime_stale_tasks(self):
        """Recover claims with no persisted progress for more than 30 minutes."""
        self._recover_running_tasks(cutoff=datetime.now(timezone.utc) - timedelta(minutes=30))

    def _recover_running_tasks(self, *, cutoff=None):
        live = {claim for worker, claim in self._workers.items() if not worker.done()}
        with self._db() as db:
            acquire_admission_lock(db)
            running = db.query(ReportTaskDB).filter_by(status="running")
            if cutoff is not None:
                running = running.filter(ReportTaskDB.updated_at < cutoff)
            recovered = 0
            for task in running.order_by(ReportTaskDB.user_id, ReportTaskDB.operation_id, ReportTaskDB.id):
                if _paid(task):
                    task, op = _lock_paid_task(db, task.id)
                else:
                    task, op = _lock_legacy_task(db, task.id, status="running"), None
                if task is None or task.status != "running" or (task.id, task.generation) in live:
                    continue
                if (
                    cutoff is not None
                    and task.updated_at.replace(tzinfo=task.updated_at.tzinfo or timezone.utc) >= cutoff
                ):
                    continue
                task.generation += 1
                task.completed_at = None
                if op is not None:
                    op.generation, op.lease_expires_at = task.generation, None
                    task.status = "failed"
                    task.error_message = (
                        "Stale paid report; authorization will be refunded"
                        if cutoff is not None
                        else "Interrupted paid report; authorization will be refunded"
                    )
                else:
                    task.status = "pending"
                    task.error_message = "Reset: stale running task" if cutoff is not None else None
                recovered += 1
            db.commit()
            if recovered:
                logger.info("Recovered %d interrupted report tasks", recovered)

    def _prune_finished_workers(self) -> None:
        done = {w for w in self._workers if w.done()}
        for w in done:
            try:
                w.result()
            except asyncio.CancelledError:
                pass
            except Exception:
                logger.exception("Unhandled report worker error")
            del self._workers[w]

    def _claim_pending_task(self, *, with_fence=False):
        with self._db() as db:
            acquire_admission_lock(db)
            running = aliased(ReportTaskDB)
            pending = (
                db.query(ReportTaskDB)
                .filter(
                    ReportTaskDB.status == "pending",
                    ~db.query(running.id)
                    .filter(running.user_game_id == ReportTaskDB.user_game_id, running.status == "running")
                    .exists(),
                )
                .order_by(ReportTaskDB.created_at.asc(), ReportTaskDB.id.asc())
            )
            skipped = []
            while True:
                candidate = pending.filter(ReportTaskDB.id.not_in(skipped)).first()
                if candidate is None:
                    return None
                if _paid(candidate):
                    task, op = _lock_paid_task(db, candidate.id)
                else:
                    task, op = _lock_legacy_task(db, candidate.id, status="pending", skip_locked=True), None
                if (
                    task is not None
                    and task.status == "pending"
                    and not (
                        db.query(ReportTaskDB.id).filter_by(user_game_id=task.user_game_id, status="running").first()
                    )
                ):
                    break
                skipped.append(candidate.id)

            task.generation += 1
            if op is not None:
                op.generation, op.status, op.lease_expires_at = task.generation, "running", None
                # A paid generation is one complete report, never a mixed-attempt prefix.
                db.query(ReportTaskMoveDB).filter_by(task_id=task.id).delete(synchronize_session=False)
                task.analyzed_moves = 0
            task.status = "running"
            task.started_at = task.started_at or datetime.now(timezone.utc)
            task.completed_at = None
            task.error_message = None
            # Copy the fence before commit expires ORM state.
            claim = (task.id, task.generation, task.operation_id)
            report_type, visits = task.report_type, task.requested_visits
            db.commit()
            logger.info("Claimed report task %d (type=%s, visits=%d)", claim[0], report_type, visits)
            return claim if with_fence else claim[0]

    def _get_resume_move_number(self, db, task_id: int) -> int:
        latest = (
            db.query(ReportTaskMoveDB)
            .filter(ReportTaskMoveDB.task_id == task_id)
            .order_by(ReportTaskMoveDB.move_number.desc(), ReportTaskMoveDB.id.desc())
            .first()
        )
        if not latest:
            return 0
        return latest.move_number + 1

    def _mark_task_for_retry_or_failure(self, task: ReportTaskDB, message: str) -> None:
        task.retry_count = (task.retry_count or 0) + 1
        task.error_message = message
        task.completed_at = None
        task.status = "pending" if task.retry_count < MAX_RETRIES else "failed"

    # ── Task processing ──

    async def _process_task(self, task_id: int, *, generation=None, operation_id=None):
        if generation is None:
            return
        if operation_id is not None:
            return await self._process_paid_task(task_id, generation=generation, operation_id=operation_id)
        with self._db() as db:
            task = _lock_legacy_task(db, task_id, status="running", generation=generation)
            if task is None:
                return
            game = db.query(UserGameDB).filter(UserGameDB.id == task.user_game_id).first()
            if not game or not game.sgf_content:
                task.status = "failed"
                task.error_message = "Game or SGF content not found"
                db.commit()
                return

            # 授权时冻结的指纹对不上 ⇒ 棋谱在排队期间被改过。
            # 继续跑会拼出「旧棋谱前缀 + 新棋谱后缀」的报告，且用户付的是旧棋谱的钱。
            if task.sgf_hash:
                import hashlib

                if hashlib.sha256(game.sgf_content.encode("utf-8")).hexdigest() != task.sgf_hash:
                    task.status = "failed"
                    task.error_message = "棋谱在排队期间被修改，请重新发起复盘"
                    db.commit()
                    return

            parsed = parse_game(game.sgf_content)
            if parsed.dropped_midgame_setup or parsed.invalid_moves:
                task.status = "failed"
                task.error_message = "棋谱包含分析引擎无法忠实还原的中途摆子或无效着手"
                db.commit()
                return
            moves = parsed.moves
            requested_visits = task.requested_visits or 500
            resume_from = self._get_resume_move_number(db, task_id)
            expected_sha = config.KATAGO_EXPECTED_MODEL_SHA256
            if expected_sha and (
                task.model_sha256 not in (None, expected_sha) or (resume_from and not task.model_sha256)
            ):
                task.status = "failed"
                task.error_message = "已有棋谱报告使用旧版或未知模型，不能混合续跑；请联系管理员处理"
                db.commit()
                return
            # total_moves 由 web 在建任务时解析并写死（那是计价的操作数）。
            # 这里只在它缺失时兜底 —— 覆盖它会让「已付费的手数」与「实际分析的手数」
            # 脱钩，客户端就能靠少报手数白嫖算力。
            if not task.total_moves:
                task.total_moves = len(moves)
            paid_moves = task.total_moves
            moves = moves[:paid_moves]
            task.analyzed_moves = min(task.analyzed_moves or 0, len(moves))
            task.completed_at = None
            task.error_message = None
            db.commit()

        if resume_from > 0:
            logger.info("Resuming task %d from move %d/%d", task_id, resume_from, len(moves))

        for move_number in range(resume_from, len(moves) + 1):
            if not self._running:
                return

            result = await self._analyze_position(
                task_id=task_id,
                parsed=parsed,
                move_number=move_number,
                requested_visits=requested_visits,
                generation=generation,
            )
            with self._db() as db:
                task = _lock_legacy_task(db, task_id, status="running", generation=generation)
                if not task:
                    return
                if result is None:
                    self._mark_task_for_retry_or_failure(task, f"Analysis failed at move {move_number}")
                    db.commit()
                    return

                if expected_sha:
                    if task.model_sha256 not in (None, expected_sha):
                        task.status = "failed"
                        task.error_message = "报告模型在分析过程中发生变化"
                        db.commit()
                        return
                    task.model_sha256 = expected_sha

                record = (
                    db.query(ReportTaskMoveDB)
                    .filter(
                        ReportTaskMoveDB.task_id == task_id,
                        ReportTaskMoveDB.move_number == move_number,
                    )
                    .first()
                )
                if not record:
                    record = ReportTaskMoveDB(task_id=task_id, move_number=move_number)
                    db.add(record)

                for key, value in result.items():
                    if hasattr(record, key):
                        setattr(record, key, value)

                task.analyzed_moves = max(task.analyzed_moves, move_number)
                db.commit()

        with self._db() as db:
            task = _lock_legacy_task(db, task_id, status="running", generation=generation)
            if task:
                task.status = "completed"
                task.retry_count = 0
                task.analyzed_moves = len(moves)
                task.completed_at = datetime.now(timezone.utc)
                task.error_message = None
                db.commit()
                logger.info("Report task %d completed (%d moves)", task_id, len(moves))

    async def _process_paid_task(self, task_id, *, generation=None, operation_id=None):
        import hashlib

        if generation is None or operation_id is None:
            return
        with self._db() as db:
            task, op = _lock_paid_task(db, task_id, generation=generation, operation_id=operation_id)
            if task is None or task.status != "running":
                return
            generation, operation_id = task.generation, task.operation_id
            game = db.query(UserGameDB).filter_by(id=task.user_game_id, user_id=task.user_id).one_or_none()
            parsed = parse_game(task.analysis_sgf or "")
            expected_sha, requested_visits, total_moves = task.model_sha256, task.requested_visits, task.total_moves
            step = 4 if op.profile == "advanced" else 1
            if (
                not game
                or not game.sgf_content
                or not task.sgf_hash
                or hashlib.sha256(game.sgf_content.encode()).hexdigest() != task.sgf_hash
                or task.billing_version != REPORT_BILLING_VERSION
                or op.catalog_version != REPORT_BILLING_VERSION
                or not task.analysis_sgf
                or not expected_sha
                or op.model_sha256 != expected_sha
                or requested_visits != (2000 if op.profile == "advanced" else 500)
                or op.profile not in ("normal", "advanced")
                or not 1 <= total_moves <= 500
                or len(parsed.moves) != total_moves
                or op.units != (total_moves + 1) * step
                or parsed.invalid_moves
                or parsed.dropped_midgame_setup
            ):
                task.status, task.error_message = "failed", "Paid report input no longer matches its authorization"
                db.commit()
                return
            db.commit()
        for move_number in range(total_moves + 1):
            if not self._running:
                return
            result = await self._analyze_position(
                task_id=task_id,
                parsed=parsed,
                move_number=move_number,
                requested_visits=requested_visits,
                expected_model_sha256=expected_sha,
                generation=generation,
            )
            with self._db() as db:
                task, op = _lock_paid_task(db, task_id, generation=generation, operation_id=operation_id)
                if task is None:
                    return
                if (
                    result is None
                    or result.get("status") != "success"
                    or type(result.get("root_visits")) is not int
                    or result["root_visits"] < requested_visits
                ):
                    self._mark_task_for_retry_or_failure(task, f"Analysis failed at move {move_number}")
                    # Invalidate every in-flight result before another whole attempt may run.
                    task.generation += 1
                    op.generation = task.generation
                    db.commit()
                    return
                record = ReportTaskMoveDB(task_id=task_id, move_number=move_number)
                db.add(record)
                for key, value in result.items():
                    if hasattr(record, key):
                        setattr(record, key, value)
                task.analyzed_moves = move_number
                db.commit()
        with self._db() as db:
            task, op = _lock_paid_task(db, task_id, generation=generation, operation_id=operation_id)
            if task is None:
                return
            rows = db.query(ReportTaskMoveDB).filter_by(task_id=task_id).order_by(ReportTaskMoveDB.move_number).all()
            complete = (
                len(rows) == total_moves + 1
                and [r.move_number for r in rows] == list(range(total_moves + 1))
                and all(
                    r.status == "success" and type(r.root_visits) is int and r.root_visits >= requested_visits
                    for r in rows
                )
            )
            task.status = "completed" if complete else "failed"
            task.error_message = None if complete else "Incomplete paid report"
            task.completed_at = datetime.now(timezone.utc) if complete else None
            task.retry_count = 0 if complete else task.retry_count
            db.commit()

    # ── KataGo analysis ──

    async def _analyze_position(
        self,
        task_id: int,
        parsed: ParsedGame,
        move_number: int,
        requested_visits: int,
        expected_model_sha256: str | None = None,
        generation: int | None = None,
    ) -> dict[str, Any] | None:
        board_size = parsed.board_size
        moves = parsed.moves
        played = [[color, coord] for color, coord in moves[:move_number]]

        # 人类倾向：给每个候选点带上「该档人类会下这一点的概率」。
        # 只要 moveInfos[].humanPrior，**不需要 includePolicy**（那是全盘 humanPolicy 数组的开关，
        # 2026-08-31 本机 KataGo v1.18.0 实跑对照过：不带 includePolicy 时 humanPrior 照常返回）。
        # 引擎没加载人类模型时设了 profile 会让整条 query 失败，所以用配置一键可关。
        extra_override: dict[str, Any] = {}
        if config.HUMAN_SL_PROFILE:
            extra_override["humanSLProfile"] = config.HUMAN_SL_PROFILE
            extra_override["rootNumSymmetriesToSample"] = config.HUMAN_SL_SYMMETRIES

        # Per-move retry (3 attempts, 2s delay)
        last_exc = None
        for attempt in range(3):
            try:
                paid_args = {"expected_model_sha256": expected_model_sha256} if expected_model_sha256 else {}
                response = await self._katago.analyze(
                    request_id=(
                        f"report_{task_id}_{generation}_{move_number}"
                        if generation is not None
                        else f"report_{task_id}_{move_number}"
                    ),
                    moves=played,
                    rules=parsed.rules,
                    komi=parsed.komi,
                    board_size=board_size,
                    max_visits=requested_visits,
                    analyze_turns=[len(played)],
                    include_ownership=True,
                    include_policy=False,
                    initial_stones=parsed.initial_stones,
                    initial_player=parsed.initial_player,
                    priority=config.REPORT_ANALYSIS_PRIORITY,
                    extra_override=extra_override or None,
                    **paid_args,
                )
                break
            except Exception as exc:
                last_exc = exc
                if attempt < 2:
                    logger.info("Report analysis retry %d for task %s move %s", attempt + 1, task_id, move_number)
                    await asyncio.sleep(2)
        else:
            logger.warning("Report analysis failed for task %s move %s: %s", task_id, move_number, last_exc)
            return None

        # :8002 的包装器用 **HTTP 200 + {"error": ...}** 表达拒绝（2026-08-31 实测：
        # 非法 profile 回的是 200，body 里 error/field 两个键），所以 raise_for_status()
        # 放行。不在这里拦一道的话，rootInfo 缺失会被 .get 兜成 {} ⇒ 落库 winrate=0.5、
        # score_lead=0、top_moves=[]，而任务照样被标 completed —— 用户拿到一份「生成成功」
        # 的报告：整局笔直 50%、零条 AI 推荐、全部未评级，日志里一个字都没有。
        # 返 None 会走已有的重试/标失败路径，那是界面上可见、用户能自助重试的失败。
        if isinstance(response, dict) and response.get("error"):
            logger.error(
                "KataGo rejected query for task %s move %s: %s (field=%s)",
                task_id,
                move_number,
                response.get("error"),
                response.get("field"),
            )
            return None

        previous = None
        if move_number > 0:
            with self._db() as db:
                previous = (
                    db.query(ReportTaskMoveDB)
                    .filter(ReportTaskMoveDB.task_id == task_id, ReportTaskMoveDB.move_number == move_number - 1)
                    .first()
                )
                return position_snapshot(response, parsed, move_number, previous, config.HUMAN_SL_PROFILE or None)
        return position_snapshot(response, parsed, move_number, previous, config.HUMAN_SL_PROFILE or None)
