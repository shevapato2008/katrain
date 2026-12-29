import asyncio
import logging
import sqlite3
from typing import Any
from unittest.mock import Base as MockBase

from sqlalchemy import Engine, create_engine, event
from sqlalchemy.orm import Session, declarative_base, sessionmaker
from sqlalchemy.pool import SingletonThreadPool

from katrain.web.core.config import settings

logger = logging.getLogger("katrain_web")

_SQLITE_BUSY_TIMEOUT_MS = 5000

# 1. Create SQLAlchemy Engine
# The engine is the starting point for any SQLAlchemy application.
# It's "home base" for the actual database and its DBAPI.
connect_args = {}
if settings.DATABASE_URL.startswith("sqlite"):
    # SQLite specific: allow multi-threaded access for dev convenience
    connect_args["check_same_thread"] = False
    logger.info(f"Database: Using SQLite at {settings.DATABASE_URL}")
else:
    logger.info(
        f"Database: Using PostgreSQL/External DB at {settings.DATABASE_URL.split('@')[-1]}"
    )  # Log safe part of URL

_pool_kwargs = {}
if not settings.DATABASE_URL.startswith("sqlite"):
    _pool_kwargs["pool_size"] = 20
    _pool_kwargs["max_overflow"] = 40

engine = create_engine(
    settings.DATABASE_URL,
    connect_args=connect_args,
    pool_pre_ping=True,  # Auto-reconnect if connection is lost
    echo=False,  # Set to True to see raw SQL queries
    **_pool_kwargs,
)


def _extract_bind(target: Any, _seen: set[int] | None = None, _depth: int = 0):
    if target is None or isinstance(target, MockBase) or _depth > 8:
        return None
    if _seen is None:
        _seen = set()
    obj_id = id(target)
    if obj_id in _seen:
        return None
    _seen.add(obj_id)
    if isinstance(target, Engine):
        return target
    if isinstance(target, Session):
        return _extract_bind(target.get_bind(), _seen, _depth + 1)
    for attr in ("session_factory", "_session_factory", "_db_factory", "db_factory", "engine", "bind"):
        val = getattr(target, attr, None)
        if val is not None and not isinstance(val, MockBase):
            resolved = _extract_bind(val, _seen, _depth + 1)
            if resolved is not None:
                return resolved
    kw = getattr(target, "kw", None)
    if isinstance(kw, dict) and "bind" in kw:
        return _extract_bind(kw["bind"], _seen, _depth + 1)
    return None


def is_thread_isolated_sqlite(target: Any) -> bool:
    """True when target points to a per-thread SQLite :memory: SingletonThreadPool."""
    bind = _extract_bind(target)
    if bind is None:
        return False
    if getattr(getattr(bind, "dialect", None), "name", None) != "sqlite":
        return False
    url = getattr(bind, "url", None)
    db_name = getattr(url, "database", None) if url is not None else None
    pool = getattr(bind, "pool", None)
    return db_name in (None, "", ":memory:") and isinstance(pool, SingletonThreadPool)


async def run_sync_db(fn, *args, target: Any = None, **kwargs):
    """Run synchronous DB work off the asyncio loop unless tied to thread-local :memory: SQLite."""
    resolved_target = getattr(fn, "__self__", None) if target is None else target
    if is_thread_isolated_sqlite(resolved_target):
        return fn(*args, **kwargs)
    return await asyncio.to_thread(fn, *args, **kwargs)


def enable_sqlite_foreign_keys(target_engine) -> None:
    """Configure SQLite pragmas (foreign keys, busy timeout, and WAL on file-backed DBs)."""
    if target_engine.dialect.name != "sqlite":
        return

    @event.listens_for(target_engine, "connect")
    def _enable_foreign_keys(dbapi_connection, _connection_record):
        cursor = dbapi_connection.cursor()
        try:
            cursor.execute("PRAGMA foreign_keys=ON")
            cursor.execute(f"PRAGMA busy_timeout={_SQLITE_BUSY_TIMEOUT_MS}")
            rows = cursor.execute("PRAGMA database_list").fetchall()
            is_file_backed = any(len(row) >= 3 and row[1] == "main" and bool(row[2]) for row in rows)
            if is_file_backed:
                try:
                    cursor.execute("PRAGMA journal_mode=WAL")
                    cursor.execute("PRAGMA synchronous=NORMAL")
                    cursor.execute("PRAGMA temp_store=MEMORY")
                except sqlite3.OperationalError:
                    pass
        finally:
            cursor.close()


enable_sqlite_foreign_keys(engine)

# 2. Create SessionLocal Class
# Each instance of the SessionLocal class will be a database session.
# The class itself is not a database session yet.
# But once we create an instance of the SessionLocal class, this instance will be the actual database session.
SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)

# 3. Create Base Class
# Later we will inherit from this class to create each of the database models or classes (the ORM models)
Base = declarative_base()


# Dependency for FastAPI
def get_db():
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()
