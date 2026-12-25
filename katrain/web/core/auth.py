import sqlite3
import logging
from datetime import datetime, timedelta
from typing import Optional, List, Dict, Any
from abc import ABC, abstractmethod
from jose import JWTError, jwt
from passlib.context import CryptContext
from katrain.web.core.config import settings

logger = logging.getLogger("katrain_web")

pwd_context = CryptContext(schemes=["bcrypt"], deprecated="auto")


def verify_password(plain_password, hashed_password):
    return pwd_context.verify(plain_password, hashed_password)


def get_password_hash(password):
    return pwd_context.hash(password)


def _normalize_token_version(token_version: int | None) -> int | None:
    if token_version is None:
        return None
    if type(token_version) is not int or token_version < 0:
        raise ValueError("Invalid token_version")
    return token_version


def create_access_token(
    data: dict,
    expires_delta: Optional[timedelta] = None,
    *,
    box_generation: int | None = None,
    token_version: int | None = None,
):
    to_encode = data.copy()
    if expires_delta:
        expire = datetime.utcnow() + expires_delta
    else:
        expire = datetime.utcnow() + timedelta(minutes=settings.ACCESS_TOKEN_EXPIRE_MINUTES)
    to_encode.update({"exp": expire, "type": "access"})
    if box_generation is not None:
        to_encode["box_generation"] = box_generation
    tv = _normalize_token_version(token_version)
    if tv is None:
        to_encode.setdefault("tv", 0)
    else:
        to_encode["tv"] = tv
    encoded_jwt = jwt.encode(to_encode, settings.SECRET_KEY, algorithm=settings.ALGORITHM)
    return encoded_jwt


def create_refresh_token(
    data: dict,
    expires_delta: Optional[timedelta] = None,
    *,
    token_version: int | None = None,
):
    to_encode = data.copy()
    if expires_delta:
        expire = datetime.utcnow() + expires_delta
    else:
        expire = datetime.utcnow() + timedelta(days=settings.REFRESH_TOKEN_EXPIRE_DAYS)
    to_encode.update({"exp": expire, "type": "refresh"})
    tv = _normalize_token_version(token_version)
    if tv is None:
        to_encode.setdefault("tv", 0)
    else:
        to_encode["tv"] = tv
    encoded_jwt = jwt.encode(to_encode, settings.SECRET_KEY, algorithm=settings.ALGORITHM)
    return encoded_jwt


from sqlalchemy.orm import Session
from katrain.web.core import models_db

_UNSET_PUBLIC_USERNAME = object()


class UserRepository(ABC):
    @abstractmethod
    def create_user(
        self, username: str, hashed_password: str, *, public_username=_UNSET_PUBLIC_USERNAME
    ) -> Dict[str, Any]:
        pass

    @abstractmethod
    def get_user_by_username(self, username: str) -> Optional[Dict[str, Any]]:
        pass

    @abstractmethod
    def get_user_by_login_name(self, login_name: str) -> Optional[Dict[str, Any]]:
        pass

    @abstractmethod
    def get_user_by_id(self, user_id: int) -> Optional[Dict[str, Any]]:
        pass

    @abstractmethod
    def list_users(self) -> List[Dict[str, Any]]:
        pass

    @abstractmethod
    def follow_user(self, follower_id: int, following_id: int) -> bool:
        pass

    @abstractmethod
    def unfollow_user(self, follower_id: int, following_id: int) -> bool:
        pass

    @abstractmethod
    def get_followers(self, user_id: int) -> List[Dict[str, Any]]:
        pass

    @abstractmethod
    def get_following(self, user_id: int) -> List[Dict[str, Any]]:
        pass

    @abstractmethod
    def count_completed_rated_games(self, user_id: int) -> int:
        pass


class SQLAlchemyUserRepository(UserRepository):
    def __init__(self, session_factory):
        self.session_factory = session_factory

    def _bind(self):
        """建表/迁移要用的 engine —— 取自本对象自己的 `session_factory`。

        原来这里是 `from katrain.web.core.db import engine`，抓的是模块级全局 engine，
        于是**调用方注入了自己的 session_factory 也没用**：建表、迁移、账本触发器
        统统落到全局那个库上。2026-08-23 实测，测试就是这样把 34 张表建进开发机
        真实 dev 库的（`tests/conftest.py` 里记了完整链路）。

        生产没有变化：`_lifespan_server` 不注入时传进来的就是全局 `SessionLocal`，
        它的 bind 正是原来那个全局 engine。
        """
        bind = getattr(self.session_factory, "kw", {}).get("bind")
        if bind is not None:
            return bind
        session = self.session_factory()
        try:
            return session.get_bind()
        finally:
            session.close()

    def init_db(self):
        # With SQLAlchemy, we typically use Alembic for migrations.
        # But for simplicity/dev, we can use Base.metadata.create_all
        from sqlalchemy import inspect, text
        from katrain.web.core import billing_environment, ledger_immutability, migrations

        engine = self._bind()
        billing_environment.validate_runtime_environment(engine, settings)
        # An existing application database must run the explicit catalog CLI
        # before these authoritative name tables appear. A truly empty database
        # is bootstrapped with its history triggers in one transaction.
        fresh_database = not inspect(engine).get_table_names()
        rank_tables = migrations.KIFU_RANK_TABLES
        startup_tables = [
            table
            for table in models_db.Base.metadata.sorted_tables
            if table.name
            not in (
                migrations.KIFU_NAME_TABLES
                | migrations.KIFU_EVENT_SELECTION_TABLES
                | rank_tables
                | migrations.PHONE_AUTH_TABLES
            )
        ]
        if fresh_database:
            with engine.begin() as conn:
                if engine.dialect.name == "sqlite":
                    # sqlite3 legacy transaction mode does not begin for DDL.
                    conn.exec_driver_sql("BEGIN")
                # Rank tables are explicit-only even for a new application database.
                models_db.Base.metadata.create_all(
                    bind=conn,
                    tables=[
                        table
                        for table in models_db.Base.metadata.sorted_tables
                        if table.name not in rank_tables | migrations.PHONE_AUTH_TABLES
                    ],
                )
                migrations.install_kifu_name_change_immutability(conn)
        else:
            # Refuse an unmigrated existing database before any startup DDL.
            migrations.verify_kifu_name_schema(engine)
            migrations.verify_kifu_event_selection_schema(engine)
            migrations.verify_kifu_name_change_immutability(engine)
            migrations.verify_kifu_name_indexes(engine)
            models_db.Base.metadata.create_all(bind=engine, tables=startup_tables)
        if fresh_database:
            migrations.verify_kifu_name_schema(engine)
            migrations.verify_kifu_event_selection_schema(engine)
            migrations.verify_kifu_name_change_immutability(engine)
            migrations.verify_kifu_name_indexes(engine)

        # Verify the five private authentication tables before generic additive
        # migrations can hide partial schema drift. Users already exists here.
        migrations.migrate_phone_auth_schema(engine)
        migrations.migrate_public_username_schema(engine, mode=settings.KATRAIN_MODE)

        # Dev migration: drop old 'games' table and recreate 'rating_history'
        # to update game_id FK from games.id (Integer) to user_games.id (String)
        inspector = inspect(engine)
        if "games" in inspector.get_table_names():
            with engine.begin() as conn:
                conn.execute(text("DROP TABLE IF EXISTS rating_history"))
                conn.execute(text("DROP TABLE IF EXISTS games"))
            # Recreate rating_history with the new schema
            models_db.Base.metadata.create_all(bind=engine, tables=startup_tables)

        # Lightweight, non-destructive migration (all dialects): ADD COLUMN / CREATE
        # INDEX for anything missing (e.g. users.is_admin, billing indexes). Runs
        # BEFORE the SQLite drift-rebuild so a simple new column never drops data.
        migrations.migrate_ai_ladder_decision_schema(engine)
        # PostgreSQL adds these album FKs as NOT VALID; validation is a separate
        # post-deploy operation via validate_kifu_album_foreign_keys().
        migrations.migrate_kifu_catalog_schema(engine)
        migrations.add_missing_columns(engine)
        migrations.migrate_token_version_schema(engine)
        migrations.migrate_membership_schema(engine)
        migrations.backfill_ai_ladder_decisions(engine)
        migrations.verify_kifu_album_identity_indexes(engine)
        migrations.create_missing_indexes(engine)
        # PostgreSQL-only: the kifu list's DESC NULLS LAST ordering cannot be
        # declared in __table_args__ without breaking SQLite. See the docstring.
        migrations.create_kifu_album_sort_index(engine)

        # Schema drift guard (SQLite only): if ORM model columns STILL don't match
        # (e.g. a column type change that ADD COLUMN can't fix), drop and recreate
        # local tables — but NEVER the billing/ledger tables, which hold real assets.
        if engine.dialect.name == "sqlite":
            inspector = inspect(engine)
            drift_tables = []
            for table in models_db.Base.metadata.sorted_tables:
                if table.name not in inspector.get_table_names():
                    continue
                existing_cols = {c["name"] for c in inspector.get_columns(table.name)}
                expected_cols = {c.name for c in table.columns}
                if not expected_cols.issubset(existing_cols):
                    drift_tables.append(table.name)
            # Only rebuild non-authoritative tables; refuse to drop asset/rank ledgers.
            rebuildable = [t for t in drift_tables if t not in migrations.PROTECTED_TABLES]
            if any(t in migrations.PROTECTED_TABLES for t in drift_tables):
                import logging

                logging.getLogger("katrain_web").error(
                    f"Schema drift in protected table(s) {set(drift_tables) & migrations.PROTECTED_TABLES}; "
                    "refusing to drop. Resolve manually."
                )
            if rebuildable:
                import logging

                logging.getLogger("katrain_web").warning(
                    f"Schema drift in {rebuildable}; rebuilding those local tables."
                )
                tables = [models_db.Base.metadata.tables[t] for t in rebuildable]
                models_db.Base.metadata.drop_all(bind=engine, tables=tables)
                models_db.Base.metadata.create_all(bind=engine, tables=tables)

        # 账本只追加 —— 由触发器执行,不靠调用方自觉。三家(象棋/国象/五子棋)
        # 2026-08-13 已在共享 `ranked.ledgers` 上装了同源的一对,围棋是最后一个。
        #
        # **必须是 init_db 的最后一步**,两个理由:
        #   1. `backfill_ai_ladder_decisions`(:122)要对存量行发 UPDATE,得先跑完;
        #   2. 上面的漂移重建走 drop+create,会把触发器一并带走 —— 虽然账本在
        #      PROTECTED_TABLES 里不会被重建,但顺序放在后面就不必依赖那个事实。
        if settings.MEMBERSHIP_MODE in {"enabled", "paused"}:
            with self.session_factory() as session:
                billing_environment.activate_membership_mode(session, settings)
                session.commit()
        ledger_immutability.install(engine)

    def create_user(
        self, username: str, hashed_password: str, *, public_username=_UNSET_PUBLIC_USERNAME
    ) -> Dict[str, Any]:
        session = self.session_factory()
        try:
            if public_username is _UNSET_PUBLIC_USERNAME:
                # Legacy server writers reserve their exact human name. Shadow
                # callers explicitly supply the trusted cloud value, including None.
                public_username = username if settings.KATRAIN_MODE == "server" else None
            # Defaults are handled by SQLAlchemy model
            db_user = models_db.User(
                username=username, public_username=public_username, hashed_password=hashed_password
            )
            session.add(db_user)
            session.commit()
            session.refresh(db_user)
            return self._to_dict(db_user)
        except Exception as e:
            session.rollback()
            from sqlalchemy.exc import IntegrityError

            if isinstance(e, IntegrityError):
                raise ValueError("User already exists")
            raise e
        finally:
            session.close()

    def get_user_by_username(self, username: str) -> Optional[Dict[str, Any]]:
        session = self.session_factory()
        try:
            user = session.query(models_db.User).filter(models_db.User.username == username).first()
            if user:
                return self._to_dict(user)
            return None
        finally:
            session.close()

    def get_user_by_login_name(self, login_name: str) -> Optional[Dict[str, Any]]:
        """Password-only authority lookup. Tokens always use canonical lookup."""
        if settings.KATRAIN_MODE != "server":
            return None
        from sqlalchemy import or_

        with self.session_factory() as session:
            users = (
                session.query(models_db.User)
                .filter(or_(models_db.User.username == login_name, models_db.User.public_username == login_name))
                .limit(2)
                .all()
            )
            return self._to_dict(users[0]) if len(users) == 1 else None

    def set_public_username(self, user_id: int, public_username: Optional[str]) -> Dict[str, Any]:
        """Synchronize a trusted cloud display value without changing identity."""
        with self.session_factory() as session:
            user = session.get(models_db.User, user_id)
            if user is None:
                raise ValueError("User not found")
            user.public_username = public_username
            session.commit()
            return self._to_dict(user)

    def get_user_by_id(self, user_id: int) -> Optional[Dict[str, Any]]:
        session = self.session_factory()
        try:
            user = session.query(models_db.User).filter(models_db.User.id == user_id).first()
            if user:
                return self._to_dict(user)
            return None
        finally:
            session.close()

    def list_users(self) -> List[Dict[str, Any]]:
        session = self.session_factory()
        try:
            users = session.query(models_db.User).all()
            return [self._to_dict(user) for user in users]
        finally:
            session.close()

    def follow_user(self, follower_id: int, following_id: int) -> bool:
        if follower_id == following_id:
            return False
        session = self.session_factory()
        try:
            # Check if already following
            existing = (
                session.query(models_db.Relationship)
                .filter_by(follower_id=follower_id, following_id=following_id)
                .first()
            )
            if existing:
                return True

            rel = models_db.Relationship(follower_id=follower_id, following_id=following_id)
            session.add(rel)
            session.commit()
            return True
        except Exception:
            session.rollback()
            return False
        finally:
            session.close()

    def unfollow_user(self, follower_id: int, following_id: int) -> bool:
        session = self.session_factory()
        try:
            rel = (
                session.query(models_db.Relationship)
                .filter_by(follower_id=follower_id, following_id=following_id)
                .first()
            )
            if rel:
                session.delete(rel)
                session.commit()
            return True
        except Exception:
            session.rollback()
            return False
        finally:
            session.close()

    def get_followers(self, user_id: int) -> List[Dict[str, Any]]:
        session = self.session_factory()
        try:
            # Users who follow this user
            followers = (
                session.query(models_db.User)
                .join(models_db.Relationship, models_db.User.id == models_db.Relationship.follower_id)
                .filter(models_db.Relationship.following_id == user_id)
                .all()
            )
            return [self._to_dict(user) for user in followers]
        finally:
            session.close()

    def get_following(self, user_id: int) -> List[Dict[str, Any]]:
        session = self.session_factory()
        try:
            # Users whom this user follows
            following = (
                session.query(models_db.User)
                .join(models_db.Relationship, models_db.User.id == models_db.Relationship.following_id)
                .filter(models_db.Relationship.follower_id == user_id)
                .all()
            )
            return [self._to_dict(user) for user in following]
        finally:
            session.close()

    def count_completed_rated_games(self, user_id: int) -> int:
        session = self.session_factory()
        try:
            count = (
                session.query(models_db.UserGame)
                .filter(
                    models_db.UserGame.user_id == user_id,
                    models_db.UserGame.game_type == "rated",
                    models_db.UserGame.result.isnot(None),
                )
                .count()
            )
            return count
        finally:
            session.close()

    def _to_dict(self, user_obj: models_db.User) -> Dict[str, Any]:
        return {
            "id": user_obj.id,
            "uuid": user_obj.uuid,
            "username": user_obj.username,
            "public_username": user_obj.public_username,
            "hashed_password": user_obj.hashed_password,
            "rank": user_obj.rank,
            "credits": user_obj.credits,
            "is_admin": bool(user_obj.is_admin),
            "avatar_url": user_obj.avatar_url,
            "created_at": user_obj.created_at,
            "token_version": int(user_obj.token_version or 0),
        }
