"""终态复盘任务的对账结算。

**为什么是对账不是让 worker 结算**：跑复盘的是 `katrain/cron/jobs/report_analyze.py`，
而 `Dockerfile.cron` 只 `COPY katrain/cron/`、该子树只 import `katrain.cron.*`。
从那里 import `katrain.web.core.billing` 本机能跑、**容器里必炸**。

**时延语义（诚实性）**：从任务终态到余额准确之间有一个对账周期的窗口。
所以 `/billing/quota` 必须在返回余额前先跑一次本用户的结算（见 Task 11），
用户看到的数才是准的；后台周期跑只是兜底。
"""

import logging
from datetime import datetime, timedelta, timezone

from sqlalchemy import or_
from sqlalchemy.orm import Session

from katrain.cron.report_queue import acquire_admission_lock

from katrain.web.core import analysis_cost, billing, models_db

logger = logging.getLogger("katrain_web")

# 只有 completed 是「可以立刻结算」的终态。
# 以下状态/宽限规则仅用于旧版；会员版失败立即全退，重试必须重新完整授权。
# failed 不在这里 —— 它可能被 /retry 复活，立刻终结授权会让用户免费续跑
# （见 reports.py:/retry 与 REPORT_RETRY_GRACE_SEC）。failed 走下面 grace_cutoff 分支。
TERMINAL_STATUSES = ("completed",)


def is_membership_report(task) -> bool:
    # Persisted admission decides the settlement rules, even while sales are paused.
    return task.billing_version is not None or task.operation_id is not None


def lock_membership_report(db, *, task_id, user_id):
    """All report mutators use user -> operation -> task, including cron."""
    from .billing_operations import MembershipError

    db.query(models_db.User).filter_by(id=user_id).with_for_update().populate_existing().one()
    task = db.query(models_db.ReportTask).filter_by(id=task_id, user_id=user_id).populate_existing().one_or_none()
    if task is None or not is_membership_report(task):
        return task, None
    op = (
        db.query(models_db.BillingOperation)
        .filter_by(id=task.operation_id, user_id=user_id)
        .with_for_update()
        .populate_existing()
        .one_or_none()
    )
    task = (
        db.query(models_db.ReportTask)
        .filter_by(id=task_id, user_id=user_id)
        .with_for_update()
        .populate_existing()
        .one()
    )
    if (
        op is None
        or op.kind != "report"
        or op.task_id != task.id
        or task.operation_id != op.id
        or op.game_id != task.user_game_id
    ):
        raise MembershipError("invalid_report_binding", 409)
    return task, op


def complete_membership_report(db, task, op) -> bool:
    """A paid result is the exact 0..N set at the promised depth and frozen model."""
    from .billing_catalog import CATALOG_VERSION, get_profile, report_units
    from .billing_quotes import canonical_analysis_input

    profile = "advanced" if task.report_type == "deep" else task.report_type
    try:
        spec = get_profile(profile)
        canonical = canonical_analysis_input(task.analysis_sgf, "report", profile)
    except (ValueError, TypeError):
        return False
    if (
        task.billing_version != CATALOG_VERSION
        or op.catalog_version != CATALOG_VERSION
        or op.profile != profile
        or task.generation != op.generation
        or task.model_sha256 != op.model_sha256
        or task.model_sha256 != spec["model_sha256"]
        or task.requested_visits != spec["visits"]
        or canonical["move_count"] != task.total_moves
        or canonical["fingerprint"] != op.fingerprint
        or op.units != report_units(task.total_moves, profile)
    ):
        return False
    rows = (
        db.query(models_db.ReportTaskMove)
        .filter_by(task_id=task.id)
        .order_by(models_db.ReportTaskMove.move_number)
        .all()
    )
    return (
        len(rows) == task.total_moves + 1
        and [r.move_number for r in rows] == list(range(task.total_moves + 1))
        and all(r.status == "success" and type(r.root_visits) is int and r.root_visits >= spec["visits"] for r in rows)
    )


def _publish_analysis(db, task):
    """Materialize the compatibility view only inside the successful payment transaction."""
    db.query(models_db.UserGameAnalysis).filter_by(game_id=task.user_game_id).delete(synchronize_session=False)
    for move in db.query(models_db.ReportTaskMove).filter_by(task_id=task.id).all():
        db.add(
            models_db.UserGameAnalysis(
                game_id=task.user_game_id,
                move_number=move.move_number,
                status=move.status,
                winrate=move.winrate,
                score_lead=move.score_lead,
                visits=move.root_visits,
                top_moves=move.top_moves,
                ownership=move.ownership,
                move=move.actual_move,
                actual_player=move.actual_player,
                delta_score=move.delta_score,
                delta_winrate=move.delta_winrate,
                is_brilliant=move.grade == "brilliant",
                is_mistake=move.grade == "mistake",
                is_questionable=move.grade == "questionable",
            )
        )


def reconcile_membership_report_in_transaction(db, *, task_id, user_id, now=None):
    """Flush only; caller commits the receipt and visible result together."""
    from .billing_operations import commit_operation_in_transaction, refund_operation_in_transaction

    now = now or datetime.now(timezone.utc)
    task, op = lock_membership_report(db, task_id=task_id, user_id=user_id)
    if task is None or op is None or op.status in ("committed", "refunded"):
        return task, op
    if task.status == "completed":
        if complete_membership_report(db, task, op):
            commit_operation_in_transaction(
                db, user_id=user_id, operation_id=op.id, now=now, generation=task.generation
            )
            _publish_analysis(db, task)
            task.settled_moves = task.total_moves
        else:
            task.status, task.error_message = "failed", "Incomplete report or insufficient analysis depth"
    if task.status == "failed":
        # Prefixes are diagnostic work only. A failed report refunds its entire authorization.
        refund_operation_in_transaction(db, user_id=user_id, operation_id=op.id, now=now, generation=task.generation)
    db.flush()
    return task, op


def membership_report_readable(db, task, op=None) -> bool:
    if task is None:
        return False
    if not is_membership_report(task):
        return True
    op = op or db.query(models_db.BillingOperation).filter_by(id=task.operation_id, user_id=task.user_id).one_or_none()
    return bool(
        op
        and op.id == task.operation_id
        and op.user_id == task.user_id
        and op.kind == "report"
        and op.status == "committed"
        and task.status == "completed"
        and op.task_id == task.id
        and op.game_id == task.user_game_id
        and complete_membership_report(db, task, op)
    )


def _incremental_cost(task) -> int:
    """本次要结算的成本 = **总额之差**，不是「差额的总额」。

    不能用累计 `analyzed_moves` 直接算：`/retry` 的重新授权只预扣
    `total_moves - analyzed_moves`（增量），而 `analyzed_moves` 是累计值
    （cron 用 `max(analyzed_moves, move_number)`，完成时直接置 `len(moves)`）。
    拿累计值去对增量预扣，会把上一轮已经结清的前缀**再收一遍**。

    但也**不能**写成 `report_cost(analyzed - settled)`：`report_cost` 里有
    `ceil` 和 `max(1, ...)` 两道取整，那样每一次增量结算都至少收 1 credit。
    实测：从 0 开始每次 +1 手结算到第 10 手，「差额的总额」收 10，
    而按累计只该收 5 —— **翻倍**。

    要守的不变式是：**累计扣款 == report_cost(累计手数)**。
    只有「总额之差」满足它。
    """
    visits = task.requested_visits or 0
    analyzed = task.analyzed_moves or 0
    settled = task.settled_moves or 0
    if analyzed <= settled:
        return 0
    return analysis_cost.report_cost(analyzed, visits) - analysis_cost.report_cost(settled, visits)


def settle_legacy_charge_in_transaction(db, task, *, now=None):
    """Settle the old charge and clear its task reference while holding user and task locks."""
    ref = task.charge_ref
    tx = (
        db.query(models_db.CreditTransaction)
        .filter_by(ref_id=ref, user_id=task.user_id)
        .with_for_update()
        .populate_existing()
        .one_or_none()
    )
    task.charge_ref = None
    if task.billing_exempt_reason is not None:
        if tx is not None and tx.status == "reserved":
            billing.refund_in_transaction(db, user_id=task.user_id, ref_id=ref, now=now)
            logger.info("运维重排的复盘 %s 全额退还预扣（%s）", task.id, task.billing_exempt_reason)
        task.settled_moves = 0
        return True
    if tx is None or tx.status not in ("reserved", "committed"):
        logger.warning("复盘 %s 的预扣状态是 %s，跳过结算", task.id, tx.status if tx else None)
        return False

    actual = _incremental_cost(task)
    reserved = -tx.delta
    if tx.status == "reserved" and actual <= 0:
        billing.refund_in_transaction(db, user_id=task.user_id, ref_id=ref, now=now)
    else:
        if tx.status == "reserved":
            billing.commit_in_transaction(db, user_id=task.user_id, ref_id=ref, now=now)
        # Also recover old attempts that committed before writing the estimate refund.
        if reserved > actual and not billing.has_transaction(db, f"{ref}:refund"):
            billing.apply_adjustment(
                db, task.user_id, reserved - actual, reason="report_overestimate_refund", ref_id=f"{ref}:refund"
            )
        elif reserved < actual:
            logger.error("复盘 %s 增量成本 %s 超过预扣 %s", task.id, actual, reserved)
    task.settled_moves = task.analyzed_moves or 0
    return True


def settle_finished_reports(db: Session, limit: int = 200, user_id: int | None = None) -> int:
    """结算终态但仍持预扣的复盘任务。返回结算条数。幂等。"""
    from katrain.web.core.config import settings

    now = datetime.now(timezone.utc)
    paid = (
        db.query(models_db.ReportTask.id, models_db.ReportTask.user_id)
        .join(models_db.BillingOperation, models_db.BillingOperation.id == models_db.ReportTask.operation_id)
        .filter(
            models_db.ReportTask.status.in_(("completed", "failed")),
            models_db.BillingOperation.kind == "report",
            models_db.BillingOperation.status.in_(("reserved", "running")),
        )
    )
    if user_id is not None:
        paid = paid.filter(models_db.ReportTask.user_id == user_id)
    settled = 0
    for ident, owner in paid.order_by(models_db.ReportTask.user_id, models_db.ReportTask.id).limit(limit).all():
        try:
            task, op = lock_membership_report(db, task_id=ident, user_id=owner)
            if op.status in ("reserved", "running"):
                reconcile_membership_report_in_transaction(db, task_id=ident, user_id=owner, now=now)
                settled += 1
            db.commit()
        except Exception:
            db.rollback()
            logger.exception("Membership report %s settlement failed", ident)

    grace_cutoff = now - timedelta(seconds=settings.REPORT_RETRY_GRACE_SEC)
    legacy = db.query(models_db.ReportTask).filter(
        models_db.ReportTask.billing_version.is_(None),
        models_db.ReportTask.operation_id.is_(None),
        models_db.ReportTask.charge_ref.isnot(None),
        or_(
            models_db.ReportTask.status.in_(TERMINAL_STATUSES),
            (models_db.ReportTask.status == "failed") & (models_db.ReportTask.updated_at < grace_cutoff),
            # The maintenance script can requeue an old reservation for a full refund.
            models_db.ReportTask.billing_exempt_reason.isnot(None),
        ),
    )
    if user_id is not None:
        legacy = legacy.filter(models_db.ReportTask.user_id == user_id)

    candidates = legacy.with_entities(models_db.ReportTask.id, models_db.ReportTask.user_id).limit(limit).all()
    for ident, owner in candidates:
        try:
            acquire_admission_lock(db)
            db.query(models_db.User.id).filter_by(id=owner).with_for_update().scalar()
            # A retry or requeue may have changed eligibility since the scan.
            task = legacy.filter_by(id=ident).with_for_update().populate_existing().one_or_none()
            changed = task is not None and settle_legacy_charge_in_transaction(db, task, now=now)
            db.commit()
            settled += changed
        except billing.BillingError:
            logger.exception("结算复盘任务 %s 失败，留待下一轮", ident)
            db.rollback()
    return settled
