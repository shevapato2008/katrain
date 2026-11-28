"""Transaction coordination shared by report admission and cron."""

from sqlalchemy import text

ACTIVE_REPORT = ("authorizing", "pending", "running")


def acquire_admission_lock(db):
    """Take the billing admission lock before acquiring report-related row locks."""
    if db.get_bind().dialect.name == "postgresql":
        db.execute(text("SELECT pg_advisory_xact_lock(19467, 1102)"))
