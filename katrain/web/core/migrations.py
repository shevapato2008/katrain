"""Lightweight, auditable schema migrations (no Alembic).

The project relies on Base.metadata.create_all for new tables, but that cannot
add columns/indexes to tables that already exist. This module performs
non-destructive ALTERs and index creation for SQLite and PostgreSQL, and it
protects authoritative tables from the SQLite schema-drift rebuild fallback.
"""

import logging
import re
from time import monotonic

from sqlalchemy import CheckConstraint, UniqueConstraint, bindparam, inspect, text
from sqlalchemy.engine import Connection

from katrain.web.core import models_db

logger = logging.getLogger("katrain_web")

# Tables holding financial/asset data — never drop these to "fix" schema drift.
BILLING_TABLES = {"credit_transactions", "redeem_codes", "recharge_orders", "membership_terms", "billing_operations"}

# These tables hold authoritative player rank state and its immutable
# idempotency ledger. Like billing data, schema drift must never rebuild them.
AI_LADDER_TABLES = {
    "ai_ladder_profiles",
    "ai_ladder_game_ledger",
    "ai_ladder_pending_games",
    "ai_ladder_active_games",
    "ai_ladder_territory_requests",
}
AI_LADDER_LEGACY_TABLE = "ai_ladder_game_ledger_legacy_v1"
# 象棋升降级的四张表已随模块搬去 lobby-platform(ranked_api/xiangqi/),这里不再有对应
# 的 ORM 模型。已部署的库里那四张表**原样留着**:drift 循环只遍历
# `models_db.Base.metadata.sorted_tables`,模型没了就永远进不了 drop 名单,数据不会被动。
# 额度桶记录已消费的额度；drift 重建它 = 给所有人白重置一次额度。
QUOTA_TABLES = {"quota_buckets"}
PHONE_AUTH_TABLES = {"phone_identities", "phone_signup_claims", "sms_phone_state", "sms_challenges", "sms_send_buckets"}
KIFU_CATALOG_TABLES = {
    "kifu_albums",
    "kifu_players",
    "kifu_events",
    "kifu_event_editions",
    "kifu_player_aliases",
    "kifu_event_aliases",
    "kifu_player_names",
    "kifu_event_names",
    "kifu_sources",
    "kifu_album_sources",
    "kifu_dedup_batches",
    "kifu_dedup_changes",
    "kifu_raw_player_values",
    "kifu_raw_event_values",
    "kifu_raw_player_names",
    "kifu_raw_event_names",
    "kifu_name_source_registry",
    "kifu_name_research_evidence",
    "kifu_name_batches",
    "kifu_name_changes",
    "kifu_event_selection_batches",
    "kifu_album_event_selections",
    "kifu_analysis_jobs",
    "kifu_analysis_moves",
}
# Only the explicit 004 migration owns rank DDL, including partial schemas.
KIFU_RANK_TABLES = {"kifu_player_rank_history", "kifu_album_rank_snapshots"}
PROTECTED_TABLES = (
    BILLING_TABLES
    | AI_LADDER_TABLES
    | QUOTA_TABLES
    | PHONE_AUTH_TABLES
    | KIFU_CATALOG_TABLES
    | KIFU_RANK_TABLES
    | {AI_LADDER_LEGACY_TABLE, "tutorial_media_tasks", "tutorial_figures", "users", "report_tasks", "baipu_history"}
)

def _normalize_check_sql(sqltext: str | None) -> str:
    sql = (sqltext or "").lower()
    sql = re.sub(r"::\s*character\s+varying(?:\s*\[\s*\])?", "", sql)
    sql = re.sub(r"::\s*text(?:\s*\[\s*\])?", "", sql)
    sql = re.sub(r"::\s*varchar(?:\s*\[\s*\])?", "", sql)
    return re.sub(r"\s+", " ", sql).strip()


def _strip_outer_parens(expr: str) -> str:
    s = expr.strip()
    while s.startswith("(") and s.endswith(")"):
        depth = 0
        balanced = True
        for i, ch in enumerate(s):
            if ch == "(":
                depth += 1
            elif ch == ")":
                depth -= 1
                if depth == 0 and i < len(s) - 1:
                    balanced = False
                    break
        if not balanced:
            break
        s = s[1:-1].strip()
    return s


def _split_top_level(expr: str, keyword: str) -> list[str]:
    parts: list[str] = []
    depth = 0
    in_quote = False
    start = 0
    pattern = re.compile(rf"\b{keyword}\b")
    i = 0
    while i < len(expr):
        ch = expr[i]
        if ch == "'":
            in_quote = not in_quote
        elif not in_quote:
            if ch == "(":
                depth += 1
            elif ch == ")":
                depth = max(0, depth - 1)
            elif depth == 0:
                match = pattern.match(expr, i)
                if match and (i == 0 or not expr[i - 1].isalnum()):
                    parts.append(expr[start:i].strip())
                    start = match.end()
                    i = start
                    continue
        i += 1
    parts.append(expr[start:].strip())
    return parts


def _parse_purpose_predicate(expr: str) -> set[str] | None:
    sql = _strip_outer_parens(expr)
    if re.search(r"(!=|<>|\bnot\b)", sql):
        return None
    sql = re.sub(r"\(\s*purpose\s*\)", "purpose", sql)
    match_eq = re.fullmatch(r"purpose\s*=\s*'([a-z]+)'", sql)
    if match_eq:
        return {match_eq.group(1)}
    match_in = re.fullmatch(r"purpose\s+in\s*\(\s*('[a-z]+'(?:\s*,\s*'[a-z]+')*)\s*\)", sql)
    if match_in:
        return set(re.findall(r"'([a-z]+)'", match_in.group(1)))
    match_any = re.fullmatch(r"purpose\s*=\s*any\s*\(\s*(.+)\s*\)", sql)
    if match_any:
        inner = _strip_outer_parens(match_any.group(1))
        match_arr = re.fullmatch(r"array\s*\[\s*('[a-z]+'(?:\s*,\s*'[a-z]+')*)\s*\]", inner)
        if match_arr:
            return set(re.findall(r"'([a-z]+)'", match_arr.group(1)))
    return None


def _sms_challenge_purpose_allows_reset(sqltext: str | None) -> bool:
    purposes = _parse_purpose_predicate(_normalize_check_sql(sqltext))
    return purposes == {"login", "bind", "reset"}


def _sms_challenge_purpose_is_legacy(sqltext: str | None) -> bool:
    purposes = _parse_purpose_predicate(_normalize_check_sql(sqltext))
    return purposes == {"login", "bind"}


def _parse_sms_challenge_actor_pairs(sqltext: str | None) -> tuple[set[str], set[str]] | None:
    sql = _strip_outer_parens(_normalize_check_sql(sqltext))
    if not sql or re.search(r"(!=|<>|\bnot\b(?!\s+null\b))", sql):
        return None
    branches = _split_top_level(sql, "or")
    if len(branches) != 2:
        return None
    null_purposes: set[str] | None = None
    non_null_purposes: set[str] | None = None
    for branch in branches:
        branch_sql = _strip_outer_parens(branch)
        conjuncts = _split_top_level(branch_sql, "and")
        if len(conjuncts) != 2:
            return None
        purposes: set[str] | None = None
        actor_kind: str | None = None
        for item in conjuncts:
            part = re.sub(r"\(\s*bind_user_id\s*\)", "bind_user_id", _strip_outer_parens(item))
            if part == "bind_user_id is null":
                actor_kind = "null"
            elif part == "bind_user_id is not null":
                actor_kind = "not_null"
            else:
                purposes = _parse_purpose_predicate(part)
        if purposes is None or actor_kind is None:
            return None
        if actor_kind == "null":
            if null_purposes is not None:
                return None
            null_purposes = purposes
        else:
            if non_null_purposes is not None:
                return None
            non_null_purposes = purposes
    if null_purposes is None or non_null_purposes is None:
        return None
    return null_purposes, non_null_purposes


def _sms_challenge_actor_allows_reset(sqltext: str | None) -> bool:
    return _parse_sms_challenge_actor_pairs(sqltext) == ({"login", "reset"}, {"bind"})


def _sms_challenge_actor_is_legacy(sqltext: str | None) -> bool:
    return _parse_sms_challenge_actor_pairs(sqltext) == ({"login"}, {"bind"})


def verify_phone_auth_schema(engine):
    """Refuse partial/incorrect authentication DDL instead of silently repairing it."""
    inspector = inspect(engine)
    for name in sorted(PHONE_AUTH_TABLES):
        expected = models_db.Base.metadata.tables[name]
        if not inspector.has_table(name):
            raise RuntimeError("Invalid phone authentication schema: missing table")
        actual_columns = {column["name"]: column for column in inspector.get_columns(name)}
        for column in expected.columns:
            actual = actual_columns.get(column.name)
            if (
                actual is None
                or (not column.nullable and actual["nullable"])
                or actual["type"]._type_affinity is not column.type._type_affinity
            ):
                raise RuntimeError("Invalid phone authentication schema: column drift")
        expected_pk = tuple(column.name for column in expected.primary_key.columns)
        if tuple(inspector.get_pk_constraint(name)["constrained_columns"]) != expected_pk:
            raise RuntimeError("Invalid phone authentication schema: primary key drift")
        uniques = {tuple(item["column_names"]) for item in inspector.get_unique_constraints(name)}
        indexes = inspector.get_indexes(name)
        uniques.update(
            tuple(item["column_names"])
            for item in indexes
            if item["unique"] and not item.get("dialect_options", {}).get("postgresql_where")
        )
        for constraint in expected.constraints:
            if (
                isinstance(constraint, UniqueConstraint)
                and tuple(column.name for column in constraint.columns) not in uniques
            ):
                raise RuntimeError("Invalid phone authentication schema: unique constraint drift")
        actual_checks = {item["name"]: item["sqltext"] for item in inspector.get_check_constraints(name)}
        if any(isinstance(item, CheckConstraint) and item.name not in actual_checks for item in expected.constraints):
            raise RuntimeError("Invalid phone authentication schema: check constraint drift")
        for constraint in expected.constraints:
            if isinstance(constraint, CheckConstraint) and constraint.name in {
                "ck_sms_phone_error_count", "ck_sms_send_bucket_count"
            }:
                # PG wraps simple comparisons in parentheses; SQLite does not.
                # Compare only these two arithmetic guards against their model
                # definitions, without interpreting arbitrary CHECK SQL.
                actual_sql = re.sub(r"[\s()]+", "", actual_checks[constraint.name] or "").lower()
                expected_sql = re.sub(r"[\s()]+", "", str(constraint.sqltext)).lower()
                if actual_sql != expected_sql:
                    raise RuntimeError("Invalid phone authentication schema: check constraint drift")
            elif isinstance(constraint, CheckConstraint) and constraint.name == "ck_sms_challenge_purpose":
                if not _sms_challenge_purpose_allows_reset(actual_checks[constraint.name]):
                    raise RuntimeError("Invalid phone authentication schema: check constraint drift")
            elif isinstance(constraint, CheckConstraint) and constraint.name == "ck_sms_challenge_actor":
                if not _sms_challenge_actor_allows_reset(actual_checks[constraint.name]):
                    raise RuntimeError("Invalid phone authentication schema: check constraint drift")
        for index in expected.indexes:
            if not any(
                item["name"] == index.name and tuple(item["column_names"]) == tuple(c.name for c in index.columns)
                for item in indexes
            ):
                raise RuntimeError("Invalid phone authentication schema: index drift")
        expected_fks = {
            (
                tuple(element.parent.name for element in item.elements),
                tuple(element.column.table.name for element in item.elements),
                tuple(element.column.name for element in item.elements),
                (item.ondelete or "").upper(),
            )
            for item in expected.foreign_key_constraints
        }
        actual_fks = {
            (
                tuple(item["constrained_columns"]),
                tuple(item["referred_table"] for _ in item["referred_columns"]),
                tuple(item["referred_columns"]),
                item.get("options", {}).get("ondelete", "").upper(),
            )
            for item in inspector.get_foreign_keys(name)
        }
        if actual_fks != expected_fks:
            raise RuntimeError("Invalid phone authentication schema: foreign key drift")
    if engine.dialect.name == "postgresql":
        # Catalog checks also reject invalid/unready/partial uniqueness, which
        # Inspector's column lists alone cannot establish.
        with engine.connect() as conn:
            invalid_index = conn.execute(
                text(
                    "SELECT 1 FROM pg_index i JOIN pg_class t ON t.oid=i.indrelid "
                    "JOIN pg_namespace n ON n.oid=t.relnamespace "
                    "WHERE n.nspname=current_schema() AND t.relname IN :names "
                    "AND (NOT i.indisvalid OR NOT i.indisready OR i.indpred IS NOT NULL OR i.indexprs IS NOT NULL) LIMIT 1"
                ).bindparams(bindparam("names", expanding=True)),
                {"names": tuple(PHONE_AUTH_TABLES)},
            ).first()
            invalid_check = conn.execute(
                text(
                    "SELECT 1 FROM pg_constraint c JOIN pg_class t ON t.oid=c.conrelid "
                    "JOIN pg_namespace n ON n.oid=t.relnamespace "
                    "WHERE n.nspname=current_schema() AND t.relname IN :names AND NOT c.convalidated LIMIT 1"
                ).bindparams(bindparam("names", expanding=True)),
                {"names": tuple(PHONE_AUTH_TABLES)},
            ).first()
            if invalid_index or invalid_check:
                raise RuntimeError("Invalid phone authentication schema: unvalidated constraint/index")


SMS_CHALLENGE_PURPOSE_SQL = "purpose IN ('login', 'bind', 'reset')"
SMS_CHALLENGE_ACTOR_SQL = (
    "(purpose IN ('login', 'reset') AND bind_user_id IS NULL) OR "
    "(purpose = 'bind' AND bind_user_id IS NOT NULL)"
)
SMS_CHALLENGE_STATE_SQL = (
    "state IN ('pending', 'sent', 'unknown', 'rejected', 'superseded', 'consumed')"
)


def _upgrade_sqlite_sms_challenges(engine) -> None:
    expected_table = models_db.Base.metadata.tables["sms_challenges"]
    expected_cols = [col.name for col in expected_table.columns]
    col_list = ", ".join(f'"{name}"' for name in expected_cols)
    with engine.begin() as conn:
        conn.exec_driver_sql("BEGIN IMMEDIATE")
        inspector = inspect(conn)
        if not inspector.has_table("sms_challenges"):
            return
        actual_checks = {item["name"]: item["sqltext"] for item in inspector.get_check_constraints("sms_challenges")}
        purpose_sql = actual_checks.get("ck_sms_challenge_purpose")
        actor_sql = actual_checks.get("ck_sms_challenge_actor")
        purpose_ok = _sms_challenge_purpose_allows_reset(purpose_sql)
        actor_ok = _sms_challenge_actor_allows_reset(actor_sql)
        if purpose_ok and actor_ok:
            return
        actual_cols = {col["name"] for col in inspector.get_columns("sms_challenges")}
        if actual_cols != set(expected_cols):
            return
        if not (purpose_ok or _sms_challenge_purpose_is_legacy(purpose_sql)):
            return
        if not (actor_ok or _sms_challenge_actor_is_legacy(actor_sql)):
            return

        old_count = conn.execute(text('SELECT COUNT(*) FROM "sms_challenges"')).scalar_one()
        conn.execute(text('DROP INDEX IF EXISTS "ix_sms_challenge_phone"'))
        conn.execute(text('DROP TABLE IF EXISTS "sms_challenges_new"'))
        conn.execute(
            text(
                f"""
                CREATE TABLE "sms_challenges_new" (
                    id VARCHAR(64) NOT NULL PRIMARY KEY,
                    phone_e164 VARCHAR(16) NOT NULL,
                    purpose VARCHAR(16) NOT NULL,
                    flow_digest VARCHAR(64) NOT NULL,
                    bind_user_id INTEGER,
                    code_digest VARCHAR(64) NOT NULL,
                    expires_at DATETIME NOT NULL,
                    state VARCHAR(16) NOT NULL,
                    consumed_at DATETIME,
                    created_at DATETIME DEFAULT CURRENT_TIMESTAMP NOT NULL,
                    CONSTRAINT ck_sms_challenge_purpose CHECK ({SMS_CHALLENGE_PURPOSE_SQL}),
                    CONSTRAINT ck_sms_challenge_state CHECK ({SMS_CHALLENGE_STATE_SQL}),
                    CONSTRAINT ck_sms_challenge_actor CHECK ({SMS_CHALLENGE_ACTOR_SQL})
                )
                """
            )
        )
        conn.execute(
            text(f'INSERT INTO "sms_challenges_new" ({col_list}) SELECT {col_list} FROM "sms_challenges"')
        )
        new_count = conn.execute(text('SELECT COUNT(*) FROM "sms_challenges_new"')).scalar_one()
        if new_count != old_count:
            raise RuntimeError("sms_challenges rebuild row count mismatch")
        conn.execute(text('DROP TABLE "sms_challenges"'))
        conn.execute(text('ALTER TABLE "sms_challenges_new" RENAME TO "sms_challenges"'))
        conn.execute(text('CREATE INDEX "ix_sms_challenge_phone" ON "sms_challenges" ("phone_e164")'))


def _upgrade_postgres_sms_challenges(engine) -> None:
    with engine.begin() as conn:
        # Distinct advisory lock ID (NOT 706364764, used by migrate_public_username_schema).
        conn.execute(text("SELECT pg_advisory_xact_lock(706364765)"))
        inspector = inspect(conn)
        if not inspector.has_table("sms_challenges"):
            return
        actual_checks = {item["name"]: item["sqltext"] for item in inspector.get_check_constraints("sms_challenges")}
        purpose_sql = actual_checks.get("ck_sms_challenge_purpose")
        actor_sql = actual_checks.get("ck_sms_challenge_actor")
        purpose_ok = _sms_challenge_purpose_allows_reset(purpose_sql)
        actor_ok = _sms_challenge_actor_allows_reset(actor_sql)
        if purpose_ok and actor_ok:
            return
        if not (purpose_ok or _sms_challenge_purpose_is_legacy(purpose_sql)):
            return
        if not (actor_ok or _sms_challenge_actor_is_legacy(actor_sql)):
            return
        if not purpose_ok:
            conn.execute(text('ALTER TABLE "sms_challenges" DROP CONSTRAINT "ck_sms_challenge_purpose"'))
            conn.execute(
                text(
                    'ALTER TABLE "sms_challenges" ADD CONSTRAINT "ck_sms_challenge_purpose" '
                    f"CHECK ({SMS_CHALLENGE_PURPOSE_SQL})"
                )
            )
        if not actor_ok:
            conn.execute(text('ALTER TABLE "sms_challenges" DROP CONSTRAINT "ck_sms_challenge_actor"'))
            conn.execute(
                text(
                    'ALTER TABLE "sms_challenges" ADD CONSTRAINT "ck_sms_challenge_actor" '
                    f"CHECK ({SMS_CHALLENGE_ACTOR_SQL})"
                )
            )


def migrate_phone_auth_schema(engine):
    """Create the five owned tables and upgrade legacy sms_challenges CHECKs for 'reset'."""
    models_db.Base.metadata.create_all(
        bind=engine, tables=[models_db.Base.metadata.tables[name] for name in sorted(PHONE_AUTH_TABLES)]
    )
    if engine.dialect.name == "sqlite":
        _upgrade_sqlite_sms_challenges(engine)
    elif engine.dialect.name == "postgresql":
        _upgrade_postgres_sms_challenges(engine)
    verify_phone_auth_schema(engine)


PUBLIC_USERNAME_INDEX = "uq_user_public_username"


def _verify_postgres_public_username_index(conn):
    index = (
        conn.execute(
            text(
                "SELECT tbl.relname AS table_name, i.indisunique, i.indisvalid, i.indisready, "
                "i.indisexclusion, i.indnkeyatts, i.indnatts, "
                "i.indpred IS NULL AS full_index, i.indexprs IS NULL AS plain_columns, am.amname, "
                "ARRAY(SELECT pg_get_indexdef(i.indexrelid, key, true) "
                "      FROM generate_series(1, i.indnkeyatts) AS key ORDER BY key) AS keys "
                "FROM pg_class idx JOIN pg_namespace n ON n.oid=idx.relnamespace "
                "JOIN pg_index i ON i.indexrelid=idx.oid JOIN pg_class tbl ON tbl.oid=i.indrelid "
                "JOIN pg_am am ON am.oid=idx.relam "
                "WHERE n.nspname=current_schema() AND idx.relname=:name"
            ),
            {"name": PUBLIC_USERNAME_INDEX},
        )
        .mappings()
        .first()
    )
    if index is None:
        return False
    if (
        index["table_name"] != "users"
        or not index["indisunique"]
        or not index["indisvalid"]
        or not index["indisready"]
        or index["indisexclusion"]
        or index["indnkeyatts"] != 1
        or index["indnatts"] != 1
        or not index["full_index"]
        or not index["plain_columns"]
        or index["amname"] != "btree"
        or index["keys"] != ["public_username"]
    ):
        raise RuntimeError("Invalid public username unique index; inspect and repair it explicitly")
    return True


def _verify_sqlite_public_username_index(conn):
    definition = conn.execute(
        text("SELECT tbl_name FROM sqlite_master WHERE type='index' AND name=:name"),
        {"name": PUBLIC_USERNAME_INDEX},
    ).first()
    if definition is None:
        return False
    indexes = conn.exec_driver_sql('PRAGMA index_list("users")').mappings().all()
    index = next((item for item in indexes if item["name"] == PUBLIC_USERNAME_INDEX), None)
    keys = [
        item
        for item in conn.exec_driver_sql(f'PRAGMA index_xinfo("{PUBLIC_USERNAME_INDEX}")').mappings()
        if item["key"]
    ]
    if (
        definition[0] != "users"
        or index is None
        or not index["unique"]
        or index["partial"]
        or len(keys) != 1
        or keys[0]["name"] != "public_username"
        or keys[0]["cid"] < 0
        or keys[0]["coll"] != "BINARY"
    ):
        raise RuntimeError("Invalid public username unique index; inspect and repair it explicitly")
    return True


def _backfill_public_usernames(conn):
    from katrain.web.core.public_identity import is_generated_phone_username

    tables = set(inspect(conn).get_table_names())
    columns = {column["name"] for column in inspect(conn).get_columns("users")}
    is_admin = "u.is_admin" if "is_admin" in columns else "FALSE"
    identities = (
        "EXISTS (SELECT 1 FROM phone_identities p WHERE p.user_id=u.id)" if "phone_identities" in tables else "FALSE"
    )
    bound_claim = (
        "EXISTS (SELECT 1 FROM phone_signup_claims c WHERE c.user_id=u.id AND c.claim_type='bound_existing')"
        if "phone_signup_claims" in tables
        else "FALSE"
    )
    rows = conn.execute(
        text(
            f"SELECT u.id,u.username,{is_admin} AS is_admin,{identities} AS has_phone,{bound_claim} AS bound_existing "
            "FROM users u WHERE u.public_username IS NULL"
        )
    ).mappings()
    for user in rows:
        generated = (
            is_generated_phone_username(user["username"])
            and user["has_phone"]
            and not user["is_admin"]
            and not user["bound_existing"]
        )
        if not generated:
            conn.execute(
                text("UPDATE users SET public_username=:name WHERE id=:id AND public_username IS NULL"),
                {"name": user["username"], "id": user["id"]},
            )


def migrate_public_username_schema(engine, *, mode: str) -> None:
    """Add display storage without attaching server uniqueness to shared metadata."""
    if mode not in {"server", "board"}:
        raise ValueError("Invalid public username database role")
    if engine.dialect.name not in {"sqlite", "postgresql"}:
        raise RuntimeError("Public username migration requires PostgreSQL or SQLite")
    with engine.begin() as conn:
        if engine.dialect.name == "postgresql":
            conn.execute(text("SELECT pg_advisory_xact_lock(706364764)"))
            verify_index = _verify_postgres_public_username_index
        else:
            # sqlite3 legacy transaction handling otherwise commits DDL outside
            # the backfill transaction. Serialize local server startups as well.
            conn.exec_driver_sql("BEGIN IMMEDIATE")
            verify_index = _verify_sqlite_public_username_index
        columns = {column["name"] for column in inspect(conn).get_columns("users")}
        if "public_username" not in columns:
            conn.execute(text('ALTER TABLE "users" ADD COLUMN "public_username" VARCHAR'))
        if mode == "board":
            return
        if not verify_index(conn):
            conn.execute(text(f'CREATE UNIQUE INDEX "{PUBLIC_USERNAME_INDEX}" ON "users" ("public_username")'))
            verify_index(conn)
        _backfill_public_usernames(conn)


KIFU_ALBUM_FKS = {
    "black_player_id": "kifu_players",
    "white_player_id": "kifu_players",
    "event_id": "kifu_events",
    "duplicate_of_id": "kifu_albums",
}
KIFU_ALBUM_IDENTITY_INDEXES = {column: f"ix_kifu_albums_{column}" for column in KIFU_ALBUM_FKS}

# Deliberately absent from startup/create_missing_indexes: these large indexes
# are built only by the explicit scripts/kifu_search_indexes.py operation.
KIFU_SEARCH_INDEX_SPECS = {
    "ix_kifu_name_changes_target_row": ("kifu_name_changes", ("target_table", "target_row_id")),
    "ix_kifu_raw_event_names_display": ("kifu_raw_event_names", ("display_name",)),
    "ix_kifu_raw_event_names_lower_display": ("kifu_raw_event_names", ("lower(display_name)",)),
}


def _search_index_key(key):
    key = "".join(key.replace('"', "").split())
    return {
        "lower((display_name)::text)": "lower(display_name)",
        "lower(display_name::text)": "lower(display_name)",
    }.get(key, key)


def postgres_kifu_search_index_statements(*, existing_indexes) -> list[str]:
    """Check the actual definition and both readiness flags before planning DDL."""
    statements = []
    for name, (table, keys) in KIFU_SEARCH_INDEX_SPECS.items():
        if name in existing_indexes:
            actual_table, actual_keys, valid, ready, full_btree = existing_indexes[name]
            if (
                actual_table != table
                or tuple(map(_search_index_key, actual_keys)) != keys
                or not valid
                or not ready
                or not full_btree
            ):
                raise RuntimeError(f"Invalid PostgreSQL index {name}; inspect and repair it explicitly")
            continue
        columns = ", ".join('lower("display_name")' if key == "lower(display_name)" else f'"{key}"' for key in keys)
        statements.append(f'CREATE INDEX CONCURRENTLY "{name}" ON "{table}" ({columns})')
    return statements


def _postgres_kifu_search_index_status(engine):
    sql = text(
        """
        SELECT idx.relname, tbl.relname, i.indisvalid, i.indisready,
               ARRAY(SELECT pg_get_indexdef(i.indexrelid, key, true)
                     FROM generate_series(1, i.indnkeyatts) AS key ORDER BY key),
               (i.indpred IS NULL AND NOT i.indisunique AND NOT i.indisexclusion
                AND i.indnkeyatts = i.indnatts AND am.amname = 'btree')
        FROM pg_index i
        JOIN pg_class idx ON idx.oid = i.indexrelid
        JOIN pg_class tbl ON tbl.oid = i.indrelid
        JOIN pg_am am ON am.oid = idx.relam
        WHERE idx.relnamespace = current_schema()::regnamespace
          AND idx.relname IN :names
    """
    ).bindparams(bindparam("names", expanding=True))
    with engine.connect() as conn:
        return {
            name: (table, tuple(keys), bool(valid), bool(ready), bool(full_btree))
            for name, table, valid, ready, keys, full_btree in conn.execute(
                sql, {"names": tuple(KIFU_SEARCH_INDEX_SPECS)}
            )
        }


def check_kifu_search_indexes(engine):
    """Read-only status plus missing-index plan; never executes DDL."""
    if engine.dialect.name != "postgresql":
        raise RuntimeError("Kifu search index operation requires PostgreSQL")
    status = _postgres_kifu_search_index_status(engine)
    return status, postgres_kifu_search_index_statements(existing_indexes=status)


def apply_kifu_search_indexes(engine, *, timeout_ms=900_000, lock_timeout_ms=10_000):
    """Explicit bounded operation; each concurrent index has its own autocommit connection."""
    if timeout_ms < 1 or lock_timeout_ms < 1:
        raise ValueError("Index time budgets must be positive")
    deadline = monotonic() + timeout_ms / 1000
    _, statements = check_kifu_search_indexes(engine)
    for statement in statements:
        remaining_ms = int((deadline - monotonic()) * 1000)
        if remaining_ms < 1:
            raise TimeoutError("Kifu search index operation exceeded its time budget")
        with engine.connect().execution_options(isolation_level="AUTOCOMMIT") as conn:
            conn.execute(
                text("SELECT set_config('statement_timeout', :timeout, false)"), {"timeout": f"{remaining_ms}ms"}
            )
            conn.execute(
                text("SELECT set_config('lock_timeout', :timeout, false)"),
                {"timeout": f"{min(lock_timeout_ms, remaining_ms)}ms"},
            )
            conn.execute(text(statement))
    status, missing = check_kifu_search_indexes(engine)
    if missing:
        raise RuntimeError("Kifu search indexes remain missing after apply")
    return status


def postgres_kifu_album_fk_statements(*, existing_columns: set[str], existing_fks: dict[str, object]) -> list[str]:
    """Add FKs without scanning 173k existing rows during Web startup."""

    statements = []
    for column, target in KIFU_ALBUM_FKS.items():
        if column not in existing_columns:
            statements.append(f'ALTER TABLE "kifu_albums" ADD COLUMN IF NOT EXISTS "{column}" INTEGER')
        if column not in existing_fks:
            statements.append(
                f'ALTER TABLE "kifu_albums" ADD CONSTRAINT "fk_kifu_albums_{column}" '
                f'FOREIGN KEY ("{column}") REFERENCES "{target}" (id) NOT VALID'
            )
    return statements


def postgres_kifu_album_index_statements(
    *, existing_indexes: dict[str, tuple[str, tuple[str, ...], bool, bool]]
) -> list[str]:
    """Plan nonblocking indexes, refusing an invalid or wrongly defined index."""

    statements = []
    for column, index_name in KIFU_ALBUM_IDENTITY_INDEXES.items():
        if index_name in existing_indexes:
            table, columns, valid, full_btree = existing_indexes[index_name]
            if table != "kifu_albums" or columns != (column,) or not valid or not full_btree:
                raise RuntimeError(f"Invalid PostgreSQL index {index_name}; repair it before startup")
            continue
        statements.append(
            f'CREATE INDEX CONCURRENTLY IF NOT EXISTS "{index_name}" ON "kifu_albums" ("{column}")'
        )
    return statements


POSTGRES_KIFU_ALBUM_INDEX_STATUS_SQL = (
    "SELECT index_table.relname, album_table.relname, "
    "(pg_index.indisvalid AND pg_index.indisready), "
    "ARRAY(SELECT attribute.attname "
    "FROM unnest(pg_index.indkey::smallint[]) WITH ORDINALITY AS index_key(attnum, ordinal) "
    "LEFT JOIN pg_attribute attribute "
    "ON attribute.attrelid = pg_index.indrelid AND attribute.attnum = index_key.attnum "
    "ORDER BY index_key.ordinal), "
    "(pg_index.indpred IS NULL AND pg_index.indexprs IS NULL AND access_method.amname = 'btree') "
    "FROM pg_index "
    "JOIN pg_class index_table ON index_table.oid = pg_index.indexrelid "
    "JOIN pg_class album_table ON album_table.oid = pg_index.indrelid "
    "JOIN pg_am access_method ON access_method.oid = index_table.relam "
    "WHERE pg_index.indrelid = to_regclass('kifu_albums') "
    "AND index_table.relname IN ("
    "'ix_kifu_albums_black_player_id', 'ix_kifu_albums_white_player_id', "
    "'ix_kifu_albums_event_id', 'ix_kifu_albums_duplicate_of_id')"
)


def _postgres_kifu_album_index_status(engine) -> dict[str, tuple[str, tuple[str, ...], bool, bool]]:
    with engine.connect() as conn:
        rows = conn.execute(text(POSTGRES_KIFU_ALBUM_INDEX_STATUS_SQL))
        return {
            name: (table, tuple(columns), bool(valid), bool(full_btree))
            for name, table, valid, columns, full_btree in rows
        }


def verify_kifu_album_identity_indexes(engine) -> None:
    """Fast startup check; production index construction is a separate step."""

    if engine.dialect.name != "postgresql" or "kifu_albums" not in inspect(engine).get_table_names():
        return
    missing = postgres_kifu_album_index_statements(existing_indexes=_postgres_kifu_album_index_status(engine))
    if missing:
        raise RuntimeError("Missing PostgreSQL kifu album identity indexes; run explicit concurrent index migration")


def create_kifu_album_identity_indexes(engine) -> None:
    """Explicit deployment step: build legacy PostgreSQL FK indexes outside a transaction."""

    if engine.dialect.name != "postgresql" or "kifu_albums" not in inspect(engine).get_table_names():
        return
    statements = postgres_kifu_album_index_statements(existing_indexes=_postgres_kifu_album_index_status(engine))
    for statement in statements:
        with engine.connect().execution_options(isolation_level="AUTOCOMMIT") as conn:
            conn.execute(text(statement))
    verify_kifu_album_identity_indexes(engine)


def _postgres_kifu_album_constraint_validation(engine) -> dict[str, bool]:
    with engine.connect() as conn:
        rows = conn.execute(
            text(
                "SELECT conname, convalidated FROM pg_constraint "
                "WHERE conrelid = to_regclass('kifu_albums') AND contype = 'f'"
            )
        )
        return {name: bool(validated) for name, validated in rows}


def postgres_kifu_album_validation_statements(fk_statuses: dict[str, tuple[str, bool]]) -> list[str]:
    """Generate an explicit, separately run validation for pending album FKs."""

    statements = []
    for column in KIFU_ALBUM_FKS:
        if column not in fk_statuses:
            raise RuntimeError(f"Missing kifu_albums.{column} foreign key")
        name, validated = fk_statuses[column]
        if not validated:
            quoted_name = name.replace('"', '""')
            statements.append(f'ALTER TABLE "kifu_albums" VALIDATE CONSTRAINT "{quoted_name}"')
    return statements


def validate_kifu_album_foreign_keys(engine) -> None:
    """Explicit post-deploy FK scan; inspect ``convalidated`` before and after."""

    if engine.dialect.name != "postgresql":
        return
    inspector = inspect(engine)
    if "kifu_albums" not in inspector.get_table_names():
        return
    fks = _kifu_album_foreign_keys(inspector)
    _assert_kifu_album_fk_targets(fks)
    validation = _postgres_kifu_album_constraint_validation(engine)
    statuses = {
        column: (fk["name"], validation.get(fk["name"], False))
        for column, fk in fks.items() if column in KIFU_ALBUM_FKS
    }
    for statement in postgres_kifu_album_validation_statements(statuses):
        with engine.begin() as conn:
            conn.execute(text(statement))
    validation = _postgres_kifu_album_constraint_validation(engine)
    if any(not validation.get(name, False) for name, _ in statuses.values()):
        raise RuntimeError("Kifu album foreign key validation did not complete")


def _kifu_album_foreign_keys(inspector) -> dict[str, dict]:
    fks = {}
    for fk in inspector.get_foreign_keys("kifu_albums"):
        constrained = fk.get("constrained_columns") or []
        if len(constrained) == 1:
            fks[constrained[0]] = fk
    return fks


def _assert_kifu_album_fk_targets(fks: dict[str, dict]) -> None:
    for column, target in KIFU_ALBUM_FKS.items():
        fk = fks.get(column)
        if fk and (fk["referred_table"] != target or fk.get("referred_columns") != ["id"]):
            raise RuntimeError(f"kifu_albums.{column} must reference {target}.id")


def postgres_kifu_album_edition_constraint_statements(
    *, existing_fks: set[str], existing_checks: set[str]
) -> list[str]:
    """Add pair consistency without validating legacy album rows at startup."""

    statements = []
    if "ck_kifu_album_edition_requires_event" not in existing_checks:
        statements.append(
            'ALTER TABLE "kifu_albums" ADD CONSTRAINT "ck_kifu_album_edition_requires_event" '
            'CHECK ("event_edition_id" IS NULL OR "event_id" IS NOT NULL) NOT VALID'
        )
    if "fk_kifu_albums_event_edition_type" not in existing_fks:
        statements.append(
            'ALTER TABLE "kifu_albums" ADD CONSTRAINT "fk_kifu_albums_event_edition_type" '
            'FOREIGN KEY ("event_edition_id", "event_id") '
            'REFERENCES "kifu_event_editions" (id, event_id) NOT VALID'
        )
    return statements


def migrate_kifu_event_editions_schema(engine) -> None:
    """Create competition editions and add a nullable album FK without assigning old rows."""

    inspector = inspect(engine)
    if "kifu_events" not in inspector.get_table_names():
        return
    models_db.KifuEventEdition.__table__.create(bind=engine, checkfirst=True)
    for index in models_db.KifuEventEdition.__table__.indexes:
        index.create(bind=engine, checkfirst=True)
    if "kifu_albums" not in inspector.get_table_names():
        return

    column = "event_edition_id"
    columns = {item["name"] for item in inspector.get_columns("kifu_albums")}
    fk = _kifu_album_foreign_keys(inspector).get(column)
    if fk and (fk["referred_table"] != "kifu_event_editions" or fk.get("referred_columns") != ["id"]):
        raise RuntimeError("kifu_albums.event_edition_id must reference kifu_event_editions.id")
    if column in columns:
        with engine.connect() as conn:
            mismatch = conn.scalar(text(
                'SELECT 1 FROM "kifu_albums" AS album '
                'LEFT JOIN "kifu_event_editions" AS edition ON edition.id = album.event_edition_id '
                'WHERE album.event_edition_id IS NOT NULL '
                'AND (album.event_id IS NULL OR edition.id IS NULL OR edition.event_id <> album.event_id) LIMIT 1'
            ))
        if mismatch is not None:
            raise RuntimeError("Existing kifu_albums.event_edition_id conflicts with competition type")
    if engine.dialect.name == "sqlite":
        if column in columns and fk is None:
            raise RuntimeError("kifu_albums.event_edition_id has no foreign key; SQLite cannot repair it in place")
        with engine.begin() as conn:
            if column not in columns:
                conn.execute(text('ALTER TABLE "kifu_albums" ADD COLUMN "event_edition_id" '
                                  'INTEGER REFERENCES "kifu_event_editions"(id)'))
            for action, trigger in (("INSERT", "trg_kifu_album_edition_insert"),
                                    ("UPDATE OF event_id, event_edition_id", "trg_kifu_album_edition_update")):
                conn.execute(text(f'DROP TRIGGER IF EXISTS "{trigger}"'))
                conn.execute(text(
                    f'CREATE TRIGGER "{trigger}" BEFORE {action} ON "kifu_albums" '
                    'FOR EACH ROW WHEN NEW.event_edition_id IS NOT NULL AND '
                    '(NEW.event_id IS NULL OR NOT EXISTS '
                    '(SELECT 1 FROM "kifu_event_editions" WHERE id = NEW.event_edition_id '
                    'AND event_id = NEW.event_id)) '
                    "BEGIN SELECT RAISE(ABORT, 'album event edition mismatch'); END"
                ))
            trigger = "trg_kifu_event_edition_type_update"
            conn.execute(text(f'DROP TRIGGER IF EXISTS "{trigger}"'))
            conn.execute(text(
                f'CREATE TRIGGER "{trigger}" BEFORE UPDATE OF event_id ON "kifu_event_editions" '
                'FOR EACH ROW WHEN EXISTS (SELECT 1 FROM "kifu_albums" '
                'WHERE event_edition_id = OLD.id AND event_id <> NEW.event_id) '
                "BEGIN SELECT RAISE(ABORT, 'album event edition mismatch'); END"
            ))
    elif engine.dialect.name == "postgresql":
        album_fks = inspector.get_foreign_keys("kifu_albums")
        for item in album_fks:
            if (item.get("name") == "fk_kifu_albums_event_edition_type" or
                    item.get("constrained_columns") == ["event_edition_id", "event_id"]):
                if (item.get("constrained_columns") != ["event_edition_id", "event_id"] or
                        item.get("referred_table") != "kifu_event_editions" or
                        item.get("referred_columns") != ["id", "event_id"]):
                    raise RuntimeError("kifu_albums edition/type foreign key has the wrong target")
        composite_fks = {item["name"] for item in album_fks if item.get("name")}
        checks = {item["name"] for item in inspector.get_check_constraints("kifu_albums") if item.get("name")}
        with engine.begin() as conn:
            if column not in columns:
                conn.execute(text('ALTER TABLE "kifu_albums" ADD COLUMN IF NOT EXISTS "event_edition_id" INTEGER'))
            if fk is None:
                conn.execute(text('ALTER TABLE "kifu_albums" ADD CONSTRAINT "fk_kifu_albums_event_edition_id" '
                                  'FOREIGN KEY ("event_edition_id") REFERENCES "kifu_event_editions" (id) NOT VALID'))
            for statement in postgres_kifu_album_edition_constraint_statements(
                existing_fks=composite_fks, existing_checks=checks
            ):
                conn.execute(text(statement))
    else:
        raise RuntimeError(f"Kifu event edition migration unsupported for {engine.dialect.name}")


def migrate_kifu_catalog_schema(engine) -> None:
    """Add nullable catalog FKs to existing albums without rewriting SGFs or rows.

    SQLite supports a nullable ``ADD COLUMN ... REFERENCES`` but cannot attach a
    FK to an already existing bare column. Such a partial migration is refused
    instead of rebuilding an authoritative album table.
    """

    inspector = inspect(engine)
    if "kifu_albums" not in inspector.get_table_names():
        migrate_kifu_event_editions_schema(engine)
        return
    columns = {column["name"] for column in inspector.get_columns("kifu_albums")}
    fks = _kifu_album_foreign_keys(inspector)
    _assert_kifu_album_fk_targets(fks)
    if engine.dialect.name == "sqlite":
        unconstrained = [column for column in KIFU_ALBUM_FKS if column in columns and column not in fks]
        if unconstrained:
            raise RuntimeError(
                "kifu_albums has catalog column(s) without foreign keys: "
                + ", ".join(unconstrained)
                + "; SQLite cannot repair these in place"
            )
        with engine.begin() as conn:
            for column, target in KIFU_ALBUM_FKS.items():
                if column not in columns:
                    conn.execute(
                        text(f'ALTER TABLE "kifu_albums" ADD COLUMN "{column}" INTEGER REFERENCES "{target}"(id)')
                    )
    elif engine.dialect.name == "postgresql":
        with engine.begin() as conn:
            for statement in postgres_kifu_album_fk_statements(existing_columns=columns, existing_fks=fks):
                conn.execute(text(statement))
    else:
        raise RuntimeError(f"Kifu catalog migration unsupported for {engine.dialect.name}")
    migrate_kifu_event_editions_schema(engine)


KIFU_NAME_TABLES = {
    "kifu_player_names",
    "kifu_event_names",
    "kifu_raw_player_values",
    "kifu_raw_event_values",
    "kifu_raw_player_names",
    "kifu_raw_event_names",
    "kifu_name_source_registry",
    "kifu_name_research_evidence",
    "kifu_name_batches",
    "kifu_name_changes",
}
KIFU_EVENT_SELECTION_TABLES = {"kifu_event_selection_batches", "kifu_album_event_selections"}
KIFU_LEGACY_NAME_COLUMNS = {
    "decision_kind": "VARCHAR(32)",
    "generation_rule_version": "VARCHAR(64)",
    "revision": "INTEGER",
    "evidence_id": "INTEGER",
}


def _kifu_name_required_indexes() -> dict[str, tuple[str, tuple[str, ...]]]:
    return {
        index.name: (table_name, tuple(column.name for column in index.columns))
        for table_name in sorted(KIFU_NAME_TABLES)
        for index in sorted(models_db.Base.metadata.tables[table_name].indexes, key=lambda index: index.name)
    }


def _kifu_name_missing_indexes(
    existing_indexes: dict[str, tuple[str, tuple[str, ...], bool, bool, bool]],
) -> dict[str, tuple[str, tuple[str, ...]]]:
    missing = {}
    for name, (table, columns) in _kifu_name_required_indexes().items():
        status = existing_indexes.get(name)
        if status is None:
            missing[name] = (table, columns)
        elif status != (table, columns, True, True, False):
            raise RuntimeError(f"Invalid kifu name index {name}; repair it before migrate_catalog")
    return missing


def postgres_kifu_name_index_statements(
    *, existing_indexes: dict[str, tuple[str, tuple[str, ...], bool, bool, bool]]
) -> list[str]:
    """Build missing name indexes concurrently, including populated legacy tables."""

    statements = []
    for name, (table, columns) in _kifu_name_missing_indexes(existing_indexes).items():
        quoted_columns = ", ".join('"' + column + '"' for column in columns)
        statements.append(f'CREATE INDEX CONCURRENTLY IF NOT EXISTS "{name}" ON "{table}" ({quoted_columns})')
    return statements


def _kifu_name_index_status(engine) -> dict[str, tuple[str, tuple[str, ...], bool, bool, bool]]:
    required = _kifu_name_required_indexes()
    if engine.dialect.name == "sqlite":
        inspector = inspect(engine)
        return {
            index["name"]: (table, tuple(index["column_names"]), True, True, bool(index["unique"]))
            for table in KIFU_NAME_TABLES
            if table in inspector.get_table_names()
            for index in inspector.get_indexes(table)
            if index["name"] in required
        }
    if engine.dialect.name == "postgresql":
        names = ", ".join("'" + name.replace("'", "''") + "'" for name in required)
        with engine.connect() as conn:
            rows = conn.execute(
                text(
                    "SELECT index_table.relname, indexed_table.relname, "
                    "ARRAY(SELECT attribute.attname FROM unnest(pg_index.indkey::smallint[]) "
                    "WITH ORDINALITY AS index_key(attnum, ordinal) "
                    "LEFT JOIN pg_attribute attribute ON attribute.attrelid = pg_index.indrelid "
                    "AND attribute.attnum = index_key.attnum ORDER BY index_key.ordinal), "
                    "(pg_index.indisvalid AND pg_index.indisready), "
                    "(pg_index.indpred IS NULL AND pg_index.indexprs IS NULL AND access_method.amname = 'btree'), "
                    "pg_index.indisunique FROM pg_index "
                    "JOIN pg_class index_table ON index_table.oid = pg_index.indexrelid "
                    "JOIN pg_class indexed_table ON indexed_table.oid = pg_index.indrelid "
                    "JOIN pg_am access_method ON access_method.oid = index_table.relam "
                    "JOIN pg_namespace namespace ON namespace.oid = index_table.relnamespace "
                    f"WHERE namespace.nspname = current_schema() AND index_table.relname IN ({names})"
                )
            )
            return {
                name: (table, tuple(columns), bool(valid), bool(full_btree), bool(unique))
                for name, table, columns, valid, full_btree, unique in rows
            }
    raise RuntimeError(f"Kifu name index verification unsupported for {engine.dialect.name}")


def verify_kifu_name_indexes(engine) -> None:
    """Startup metadata check; never build indexes on authoritative name tables."""

    missing = _kifu_name_missing_indexes(_kifu_name_index_status(engine))
    if missing:
        raise RuntimeError(f"Missing kifu name index {next(iter(missing))}; run migrate_catalog")


def create_kifu_name_indexes(engine) -> None:
    """Explicit catalog migration step; PostgreSQL builds outside transactions."""

    status = _kifu_name_index_status(engine)
    missing = _kifu_name_missing_indexes(status)
    if engine.dialect.name == "postgresql":
        for statement in postgres_kifu_name_index_statements(existing_indexes=status):
            with engine.connect().execution_options(isolation_level="AUTOCOMMIT") as conn:
                conn.execute(text(statement))
    elif engine.dialect.name == "sqlite":
        with engine.begin() as conn:
            for name, (table, _) in missing.items():
                next(index for index in models_db.Base.metadata.tables[table].indexes if index.name == name).create(
                    bind=conn, checkfirst=True
                )
    else:
        raise RuntimeError(f"Kifu name index migration unsupported for {engine.dialect.name}")
    verify_kifu_name_indexes(engine)


def _kifu_name_foreign_keys(inspector, table: str) -> dict[str, dict]:
    return {
        fk["constrained_columns"][0]: fk
        for fk in inspector.get_foreign_keys(table)
        if len(fk.get("constrained_columns") or []) == 1
    }


def _assert_name_evidence_fk(table: str, fks: dict[str, dict]) -> None:
    fk = fks.get("evidence_id")
    if fk and (fk["referred_table"] != "kifu_name_research_evidence" or fk.get("referred_columns") != ["id"]):
        raise RuntimeError(f"{table}.evidence_id must reference kifu_name_research_evidence.id")


def _legacy_name_constraint_status(inspector, table: str) -> tuple[bool, bool]:
    owner = "player_id" if table == "kifu_player_names" else "event_id"
    has_unique = (owner, "lang") in {
        tuple(item["column_names"]) for item in inspector.get_unique_constraints(table)
    }
    check_name = "ck_kifu_player_name_status" if owner == "player_id" else "ck_kifu_event_name_status"
    has_check = check_name in {item["name"] for item in inspector.get_check_constraints(table)}
    return has_unique, has_check


def _repair_legacy_name_constraints(engine, table: str) -> None:
    """Repair missing small legacy-table constraints only during explicit migration."""

    has_unique, has_check = _legacy_name_constraint_status(inspect(engine), table)
    if has_unique and has_check:
        return
    if engine.dialect.name != "postgresql":
        raise RuntimeError(f"Missing {table} name integrity constraint; SQLite requires manual repair")
    owner = "player_id" if table == "kifu_player_names" else "event_id"
    kind = "player" if owner == "player_id" else "event"
    with engine.begin() as conn:
        if not has_unique:
            conn.execute(
                text(f'ALTER TABLE "{table}" ADD CONSTRAINT "uq_kifu_{kind}_name_lang" '
                     f'UNIQUE ("{owner}", "lang")')
            )
        if not has_check:
            conn.execute(
                text(f'ALTER TABLE "{table}" ADD CONSTRAINT "ck_kifu_{kind}_name_status" '
                     "CHECK (status IN ('verified', 'review', 'missing'))")
            )


def postgres_kifu_name_statements(
    *, table: str, existing_columns: set[str], existing_fks: dict[str, dict]
) -> list[str]:
    """Plan short PostgreSQL ALTERs; defer existing-row FK validation."""

    if table not in {"kifu_player_names", "kifu_event_names"}:
        raise ValueError(table)
    _assert_name_evidence_fk(table, existing_fks)
    statements = [
        f'ALTER TABLE "{table}" ADD COLUMN IF NOT EXISTS "{column}" {column_type}'
        for column, column_type in KIFU_LEGACY_NAME_COLUMNS.items()
        if column not in existing_columns
    ]
    if "evidence_id" not in existing_fks:
        statements.append(
            f'ALTER TABLE "{table}" ADD CONSTRAINT "fk_{table}_evidence_id" '
            'FOREIGN KEY ("evidence_id") REFERENCES "kifu_name_research_evidence" (id) NOT VALID'
        )
    return statements


def migrate_kifu_name_schema(engine) -> None:
    """Explicit in-place upgrade of legacy name rows, preserving their review state."""

    inspector = inspect(engine)
    tables = set(inspector.get_table_names())
    if "kifu_name_research_evidence" not in tables:
        raise RuntimeError("Create kifu name evidence tables before migrating legacy names")
    for table in ("kifu_player_names", "kifu_event_names"):
        if table not in tables:
            continue
        columns = {column["name"] for column in inspector.get_columns(table)}
        fks = _kifu_name_foreign_keys(inspector, table)
        _assert_name_evidence_fk(table, fks)
        if engine.dialect.name == "sqlite":
            _repair_legacy_name_constraints(engine, table)
        if engine.dialect.name == "sqlite":
            if "evidence_id" in columns and "evidence_id" not in fks:
                raise RuntimeError(f"{table}.evidence_id exists without foreign key; SQLite cannot repair in place")
            with engine.begin() as conn:
                for column, column_type in KIFU_LEGACY_NAME_COLUMNS.items():
                    if column not in columns:
                        clause = (
                            f'{column_type} REFERENCES "kifu_name_research_evidence"(id)'
                            if column == "evidence_id"
                            else column_type
                        )
                        conn.execute(text(f'ALTER TABLE "{table}" ADD COLUMN "{column}" {clause}'))
        elif engine.dialect.name == "postgresql":
            with engine.begin() as conn:
                for statement in postgres_kifu_name_statements(table=table, existing_columns=columns, existing_fks=fks):
                    conn.execute(text(statement))
        else:
            raise RuntimeError(f"Kifu name migration unsupported for {engine.dialect.name}")
        if engine.dialect.name == "postgresql":
            _repair_legacy_name_constraints(engine, table)


def verify_kifu_name_schema(engine) -> None:
    """Metadata-only startup guard; no row scan or implicit legacy migration."""

    inspector = inspect(engine)
    tables = set(inspector.get_table_names())
    missing_tables = KIFU_NAME_TABLES - tables
    if missing_tables:
        raise RuntimeError(f"Missing kifu name tables {sorted(missing_tables)}; run migrate_catalog")
    for table in sorted(KIFU_NAME_TABLES):
        model_table = models_db.Base.metadata.tables[table]
        columns = {column["name"] for column in inspector.get_columns(table)}
        expected = {column.name for column in model_table.columns}
        fks = _kifu_name_foreign_keys(inspector, table)
        if not expected.issubset(columns):
            raise RuntimeError(f"Incomplete {table} name schema; run migrate_catalog")
        for column in model_table.columns:
            for expected_fk in column.foreign_keys:
                actual = fks.get(column.name)
                target = expected_fk.column
                if (
                    not actual
                    or actual["referred_table"] != target.table.name
                    or actual.get("referred_columns") != [target.name]
                ):
                    raise RuntimeError(f"{table}.{column.name} foreign key missing or incorrect; run migrate_catalog")
        expected_unique = {
            tuple(column.name for column in constraint.columns)
            for constraint in model_table.constraints
            if isinstance(constraint, UniqueConstraint)
        }
        actual_unique = {
            tuple(constraint["column_names"]) for constraint in inspector.get_unique_constraints(table)
        }
        if not expected_unique.issubset(actual_unique):
            raise RuntimeError(f"{table} unique constraint missing; run migrate_catalog")
        expected_checks = {
            constraint.name for constraint in model_table.constraints if isinstance(constraint, CheckConstraint)
        }
        actual_checks = {constraint["name"] for constraint in inspector.get_check_constraints(table)}
        if not expected_checks.issubset(actual_checks):
            raise RuntimeError(f"{table} check constraint missing; run migrate_catalog")


def verify_kifu_event_selection_schema(engine) -> None:
    """Reject absent or weakened selection tables before normal Web startup."""

    inspector = inspect(engine)
    tables = set(inspector.get_table_names())
    missing = KIFU_EVENT_SELECTION_TABLES - tables
    if missing:
        raise RuntimeError(f"Missing {', '.join(sorted(missing))}; run migrate_catalog")
    for table in sorted(KIFU_EVENT_SELECTION_TABLES):
        model_table = models_db.Base.metadata.tables[table]
        actual_columns = {column["name"]: column for column in inspector.get_columns(table)}
        if not set(model_table.columns.keys()).issubset(actual_columns):
            raise RuntimeError(f"Incomplete {table} selection schema; run migrate_catalog")
        if set(inspector.get_pk_constraint(table)["constrained_columns"]) != {
            column.name for column in model_table.primary_key.columns
        }:
            raise RuntimeError(f"{table} primary key missing; run migrate_catalog")
        fks = _kifu_name_foreign_keys(inspector, table)
        for column in model_table.columns:
            if not column.nullable and actual_columns[column.name]["nullable"]:
                raise RuntimeError(f"{table}.{column.name} NOT NULL missing; run migrate_catalog")
            for expected_fk in column.foreign_keys:
                actual = fks.get(column.name)
                target = expected_fk.column
                if (
                    not actual
                    or actual["referred_table"] != target.table.name
                    or actual.get("referred_columns") != [target.name]
                ):
                    raise RuntimeError(f"{table}.{column.name} foreign key missing; run migrate_catalog")
        expected_unique = {
            tuple(column.name for column in constraint.columns)
            for constraint in model_table.constraints
            if isinstance(constraint, UniqueConstraint)
        }
        actual_unique = {
            tuple(constraint["column_names"]) for constraint in inspector.get_unique_constraints(table)
        }
        if not expected_unique.issubset(actual_unique):
            raise RuntimeError(f"{table} unique constraint missing; run migrate_catalog")
        expected_checks = {
            constraint.name for constraint in model_table.constraints if isinstance(constraint, CheckConstraint)
        }
        actual_checks = {constraint["name"] for constraint in inspector.get_check_constraints(table)}
        if not expected_checks.issubset(actual_checks):
            raise RuntimeError(f"{table} check constraint missing; run migrate_catalog")


def postgres_kifu_name_validation_statements(statuses: dict[str, tuple[str, bool]]) -> list[str]:
    statements = []
    for table in ("kifu_player_names", "kifu_event_names"):
        if table not in statuses:
            raise RuntimeError(f"Missing {table}.evidence_id foreign key")
        name, validated = statuses[table]
        if not validated:
            quoted_name = name.replace('"', '""')
            statements.append(f'ALTER TABLE "{table}" VALIDATE CONSTRAINT "{quoted_name}"')
    return statements


def validate_kifu_name_foreign_keys(engine) -> None:
    """Run the PostgreSQL legacy-row FK scan only from the explicit CLI."""

    if engine.dialect.name != "postgresql":
        return
    inspector = inspect(engine)
    with engine.connect() as conn:
        rows = conn.execute(
            text(
                "SELECT table_class.relname, constraint_info.conname, constraint_info.convalidated "
                "FROM pg_constraint constraint_info "
                "JOIN pg_class table_class ON table_class.oid = constraint_info.conrelid "
                "WHERE constraint_info.conrelid IN "
                "(to_regclass('kifu_player_names'), to_regclass('kifu_event_names')) "
                "AND constraint_info.contype = 'f'"
            )
        )
        validation = {(table, name): bool(validated) for table, name, validated in rows}
    statuses = {}
    for table in ("kifu_player_names", "kifu_event_names"):
        fk = _kifu_name_foreign_keys(inspector, table).get("evidence_id")
        if not fk:
            raise RuntimeError(f"Missing {table}.evidence_id foreign key")
        _assert_name_evidence_fk(table, {"evidence_id": fk})
        statuses[table] = (fk["name"], validation.get((table, fk["name"]), False))
    for statement in postgres_kifu_name_validation_statements(statuses):
        with engine.begin() as conn:
            conn.execute(text(statement))


def _kifu_name_change_immutability_statements(dialect_name: str) -> list[str]:
    table = "kifu_name_changes"
    if dialect_name == "sqlite":
        statements = [
            f'DROP TRIGGER IF EXISTS "trg_{table}_no_{action.lower()}"' for action in ("UPDATE", "DELETE")
        ] + [
            f'CREATE TRIGGER "trg_{table}_no_{action.lower()}" BEFORE {action} ON "{table}" '
            "BEGIN SELECT RAISE(ABORT, 'kifu name change history is immutable'); END"
            for action in ("UPDATE", "DELETE")
        ]
    elif dialect_name == "postgresql":
        statements = [
            "CREATE OR REPLACE FUNCTION reject_kifu_name_change_mutation() RETURNS trigger AS $$ "
            "BEGIN RAISE EXCEPTION 'kifu name change history is immutable'; END; $$ LANGUAGE plpgsql"
        ]
        for action in ("UPDATE", "DELETE"):
            trigger = f"trg_{table}_no_{action.lower()}"
            statements.extend(
                [
                    f'DROP TRIGGER IF EXISTS "{trigger}" ON "{table}"',
                    f'CREATE TRIGGER "{trigger}" BEFORE {action} ON "{table}" '
                    "FOR EACH ROW EXECUTE FUNCTION reject_kifu_name_change_mutation()",
                ]
            )
    else:
        raise RuntimeError(f"Kifu name change immutability unsupported for {dialect_name}")
    return statements


def install_kifu_name_change_immutability(bind) -> None:
    """Install immutable history in the explicit CLI or a fresh bootstrap transaction."""

    if "kifu_name_changes" not in inspect(bind).get_table_names():
        return
    statements = _kifu_name_change_immutability_statements(bind.dialect.name)
    if isinstance(bind, Connection):
        for statement in statements:
            bind.execute(text(statement))
    else:
        with bind.begin() as conn:
            for statement in statements:
                conn.execute(text(statement))


def postgres_name_change_trigger_valid(status: tuple, action: str) -> bool:
    expected_type = {"UPDATE": 19, "DELETE": 11}[action]  # ROW | BEFORE | action
    enabled, trigger_type, unconditional, function_name, function_body = status
    expected_body = "BEGIN RAISE EXCEPTION 'kifu name change history is immutable'; END;"
    return (
        enabled == "O"
        and trigger_type == expected_type
        and unconditional
        and function_name == "reject_kifu_name_change_mutation"
        and " ".join(function_body.split()) == expected_body
    )


def verify_kifu_name_change_immutability(engine) -> None:
    """Read only metadata check; startup never repairs or replaces name triggers."""

    table = "kifu_name_changes"
    if engine.dialect.name == "sqlite":
        with engine.connect() as conn:
            rows = conn.execute(
                text("SELECT name, sql FROM sqlite_master WHERE type='trigger' AND tbl_name='kifu_name_changes'")
            )
            actual = {name: ddl for name, ddl in rows}
        expected = _kifu_name_change_immutability_statements("sqlite")[2:]
        for action, statement in zip(("update", "delete"), expected):
            name = f"trg_{table}_no_{action}"
            if " ".join((actual.get(name) or "").split()).lower() != " ".join(statement.split()).lower():
                raise RuntimeError(f"{table} trigger {name} missing or changed; run migrate_catalog")
    elif engine.dialect.name == "postgresql":
        with engine.connect() as conn:
            rows = conn.execute(
                text(
                    "SELECT trigger_info.tgname, trigger_info.tgenabled, trigger_info.tgtype, "
                    "(trigger_info.tgqual IS NULL), procedure_info.proname, procedure_info.prosrc "
                    "FROM pg_trigger trigger_info "
                    "JOIN pg_proc procedure_info ON procedure_info.oid = trigger_info.tgfoid "
                    "WHERE trigger_info.tgrelid = to_regclass('kifu_name_changes') AND NOT trigger_info.tgisinternal"
                )
            )
            actual = {
                name: (enabled, trigger_type, unconditional, function_name, function_body)
                for name, enabled, trigger_type, unconditional, function_name, function_body in rows
            }
        for action in ("UPDATE", "DELETE"):
            name = f"trg_{table}_no_{action.lower()}"
            if name not in actual or not postgres_name_change_trigger_valid(actual[name], action):
                raise RuntimeError(f"{table} trigger {name} missing or changed; run migrate_catalog")
    else:
        raise RuntimeError(f"Kifu name change trigger verification unsupported for {engine.dialect.name}")


AI_LADDER_TERMINAL_AUDIT_CONDITION = (
    "(terminal_source IS NULL AND origin_device_id IS NULL "
    "AND deciding_device_id IS NULL AND decided_at IS NULL) OR "
    "(terminal_source IS NOT NULL "
    "AND terminal_source IN ('played_result', 'remote_resign', 'recovery') "
    "AND origin_device_id IS NOT NULL AND deciding_device_id IS NOT NULL AND decided_at IS NOT NULL)"
)


def migrate_ai_ladder_decision_schema(engine) -> None:
    """Upgrade the short-lived valid-only ledger without deleting history.

    SQLite cannot relax NOT NULL or CHECK constraints in place, so the old
    table is retained under a protected backup name while a final decision
    ledger is created and populated. PostgreSQL can make the same changes with
    non-destructive ALTER statements.
    """

    table_name = "ai_ladder_game_ledger"
    inspector = inspect(engine)
    tables = set(inspector.get_table_names())
    if table_name not in tables:
        if engine.dialect.name == "sqlite" and AI_LADDER_LEGACY_TABLE in tables:
            raise RuntimeError("AI ladder legacy backup exists without final decision ledger")
        return

    columns = {column["name"]: column for column in inspector.get_columns(table_name)}
    already_final = "counted" in columns and columns.get("opponent_rung", {}).get("nullable", False)
    if already_final:
        if engine.dialect.name == "sqlite" and AI_LADDER_LEGACY_TABLE in tables:
            _validate_sqlite_ai_ladder_backup(engine)
        return

    if engine.dialect.name == "sqlite":
        _migrate_sqlite_ai_ladder_decision_schema(engine, inspector)
    elif engine.dialect.name == "postgresql":
        checks = {constraint.get("name") for constraint in inspector.get_check_constraints(table_name)}
        # 🔴 这里原本是 `postgres_ai_ladder_decision_statements(set(columns), checks)` ——
        # 位置参数调一个**只收关键字参数**的函数(定义见下,签名是 `*, existing_columns,
        # existing_checks`),必然 TypeError。也就是说 **PG 上的旧库升级分支从来没跑通过**。
        # SQLite 走的是上面那一支,所以本机测试永远碰不到它 —— 又一例
        # 「保证在本机不存在而不会红」。
        statements = postgres_ai_ladder_decision_statements(existing_columns=set(columns), existing_checks=checks)
        with engine.begin() as conn:
            for statement in statements:
                conn.execute(text(statement))


def _validate_sqlite_ai_ladder_backup(engine) -> None:
    """Fail closed unless every preserved v1 decision is identical and counted."""

    table_name = "ai_ladder_game_ledger"
    with engine.connect() as conn:
        missing = conn.execute(
            text(
                f'SELECT COUNT(*) FROM "{AI_LADDER_LEGACY_TABLE}" legacy '
                f'LEFT JOIN "{table_name}" current ON current.game_id = legacy.game_id '
                "WHERE current.game_id IS NULL"
            )
        ).scalar_one()
        if missing:
            raise RuntimeError(
                f"AI ladder migration incomplete: {missing} legacy decision(s) missing from final ledger"
            )

        compared_columns = (
            "id",
            "user_id",
            "user_color",
            "result",
            "game_type",
            "opponent_rung",
            "opponent_rank_name",
            "opponent_config_snapshot",
            "opponent_certification_status",
            "opponent_availability",
            "opponent_route",
            "settled_at",
        )
        differences = " OR ".join(f"current.{column} IS NOT legacy.{column}" for column in compared_columns)
        inconsistent = conn.execute(
            text(
                f'SELECT COUNT(*) FROM "{AI_LADDER_LEGACY_TABLE}" legacy '
                f'JOIN "{table_name}" current ON current.game_id = legacy.game_id '
                f"WHERE current.counted IS NOT TRUE OR current.reason IS NOT NULL OR {differences}"
            )
        ).scalar_one()
        if inconsistent:
            raise RuntimeError(
                f"AI ladder migration incomplete: {inconsistent} legacy decision(s) inconsistent with final ledger"
            )


def _migrate_sqlite_ai_ladder_decision_schema(engine, inspector) -> None:
    table_name = "ai_ladder_game_ledger"
    existing_tables = set(inspector.get_table_names())
    if AI_LADDER_LEGACY_TABLE in existing_tables:
        # The caller already established that the current table is not final.
        # A backup beside another legacy-shaped table indicates a partial or
        # manually altered migration and must not be silently accepted.
        raise RuntimeError("AI ladder legacy backup exists without a final decision ledger")

    index_names = [index["name"] for index in inspector.get_indexes(table_name) if index.get("name")]
    with engine.begin() as conn:
        for index_name in index_names:
            conn.execute(text(f'DROP INDEX IF EXISTS "{index_name}"'))
        conn.execute(text(f'ALTER TABLE "{table_name}" RENAME TO "{AI_LADDER_LEGACY_TABLE}"'))
        models_db.AiLadderGameLedger.__table__.create(bind=conn)
        conn.execute(
            text(
                f'INSERT INTO "{table_name}" '
                "(id, game_id, user_id, user_color, result, game_type, opponent_rung, opponent_rank_name, "
                "opponent_config_snapshot, opponent_certification_status, opponent_availability, opponent_route, "
                "counted, reason, settled_at) "
                f"SELECT id, game_id, user_id, user_color, result, game_type, opponent_rung, opponent_rank_name, "
                "opponent_config_snapshot, opponent_certification_status, opponent_availability, opponent_route, "
                f'TRUE, NULL, settled_at FROM "{AI_LADDER_LEGACY_TABLE}"'
            )
        )
        logger.info("migrate: retained %s and created unified AI ladder decision ledger", AI_LADDER_LEGACY_TABLE)


def postgres_ai_ladder_decision_statements(*, existing_columns: set[str], existing_checks: set[str]) -> list[str]:
    """Return auditable PostgreSQL DDL for the valid-only to decision ledger upgrade."""

    table = "ai_ladder_game_ledger"
    statements = []
    if "counted" not in existing_columns:
        statements.append(f"ALTER TABLE {table} ADD COLUMN IF NOT EXISTS counted BOOLEAN")
    if "reason" not in existing_columns:
        statements.append(f"ALTER TABLE {table} ADD COLUMN IF NOT EXISTS reason VARCHAR(32)")
    statements.extend(
        [
            f"UPDATE {table} SET counted = TRUE WHERE "
            "(counted IS NULL OR (counted = FALSE AND reason IS NULL)) AND result IN ('win', 'loss') "
            "AND game_type = 'ai_ladder_ranked'",
            f"ALTER TABLE {table} ALTER COLUMN counted SET DEFAULT FALSE",
            f"ALTER TABLE {table} ALTER COLUMN counted SET NOT NULL",
        ]
    )
    for column in (
        "opponent_rung",
        "opponent_rank_name",
        "opponent_config_snapshot",
        "opponent_certification_status",
        "opponent_availability",
        "opponent_route",
    ):
        statements.append(f"ALTER TABLE {table} ALTER COLUMN {column} DROP NOT NULL")
    for constraint in (
        "ck_ai_ladder_ledger_result",
        "ck_ai_ladder_ledger_game_type",
        "ck_ai_ladder_ledger_certification",
        "ck_ai_ladder_ledger_availability",
    ):
        if constraint in existing_checks:
            statements.append(f"ALTER TABLE {table} DROP CONSTRAINT IF EXISTS {constraint}")
    if "ck_ai_ladder_ledger_decision" not in existing_checks:
        statements.append(
            f"ALTER TABLE {table} ADD CONSTRAINT ck_ai_ladder_ledger_decision CHECK ("
            "(counted = FALSE AND reason IS NOT NULL) OR "
            "(counted = TRUE AND reason IS NULL AND opponent_rung IS NOT NULL "
            "AND opponent_rank_name IS NOT NULL AND opponent_config_snapshot IS NOT NULL "
            "AND opponent_certification_status = 'certified' AND opponent_availability = 'available' "
            "AND opponent_route IS NOT NULL AND result IN ('win', 'loss') "
            "AND game_type = 'ai_ladder_ranked'))"
        )
    return statements


def postgres_ai_ladder_terminal_audit_statements(*, existing_checks: set[str]) -> list[str]:
    """Return the non-destructive PostgreSQL constraint upgrade for provenance fields."""

    constraint = "ck_ai_ladder_ledger_terminal_audit"
    if constraint in existing_checks:
        return []
    return [
        f"ALTER TABLE ai_ladder_game_ledger ADD CONSTRAINT {constraint} "
        f"CHECK ({AI_LADDER_TERMINAL_AUDIT_CONDITION})"
    ]


def enforce_ai_ladder_terminal_audit_schema(engine) -> None:
    """Constrain terminal provenance without rebuilding the protected ledger."""

    table = "ai_ladder_game_ledger"
    inspector = inspect(engine)
    if table not in inspector.get_table_names():
        return
    required = {"terminal_source", "origin_device_id", "deciding_device_id", "decided_at"}
    if not required.issubset({column["name"] for column in inspector.get_columns(table)}):
        return

    checks = {constraint.get("name") for constraint in inspector.get_check_constraints(table)}
    if "ck_ai_ladder_ledger_terminal_audit" in checks:
        return

    with engine.begin() as conn:
        invalid = conn.execute(
            text(f"SELECT COUNT(*) FROM {table} WHERE NOT ({AI_LADDER_TERMINAL_AUDIT_CONDITION})")
        ).scalar_one()
        if invalid:
            raise RuntimeError(f"AI ladder terminal audit migration found {invalid} invalid row(s)")

        if engine.dialect.name == "sqlite":
            new_condition = AI_LADDER_TERMINAL_AUDIT_CONDITION
            for column in required:
                new_condition = new_condition.replace(column, f"NEW.{column}")
            for action in ("INSERT", "UPDATE"):
                trigger = f"trg_ai_ladder_ledger_terminal_audit_{action.lower()}"
                conn.execute(
                    text(
                        f'CREATE TRIGGER IF NOT EXISTS "{trigger}" BEFORE {action} ON "{table}" '
                        f"FOR EACH ROW WHEN NOT ({new_condition}) "
                        "BEGIN SELECT RAISE(ABORT, 'invalid AI ladder terminal audit provenance'); END"
                    )
                )
        elif engine.dialect.name == "postgresql":
            for statement in postgres_ai_ladder_terminal_audit_statements(existing_checks=checks):
                conn.execute(text(statement))


AI_LADDER_ACCOUNT_SUBJECT_CONDITION = "account_subject IS NULL OR length(account_subject) BETWEEN 1 AND 32"

ACCOUNT_SUBJECT_CONSTRAINT = "ck_ai_ladder_ledger_account_subject_len"


def postgres_ai_ladder_account_subject_statements(*, existing_checks: set[str]) -> list[str]:
    """把账本主体长度约束补到已存在的 PostgreSQL 表上。"""

    if ACCOUNT_SUBJECT_CONSTRAINT in existing_checks:
        return []
    return [
        f"ALTER TABLE ai_ladder_game_ledger ADD CONSTRAINT {ACCOUNT_SUBJECT_CONSTRAINT} "
        f"CHECK ({AI_LADDER_ACCOUNT_SUBJECT_CONDITION})"
    ]


def enforce_ai_ladder_account_subject_schema(engine) -> None:
    """账本主体长度约束,不重建这张受保护的表就装上去。

    与三家共享账本的 `ck_ranked_ledgers_account_subject_len` 同源。SQLite 不能给
    已存在的表 `ADD CONSTRAINT`,所以那一支用触发器 —— 与本文件既有的
    `enforce_ai_ladder_terminal_audit_schema` 同形。

    落库前先点一遍存量:有不合规的行就抛,**不静默放过也不静默改数据**。
    """

    table = "ai_ladder_game_ledger"
    inspector = inspect(engine)
    if table not in inspector.get_table_names():
        return
    if "account_subject" not in {column["name"] for column in inspector.get_columns(table)}:
        return

    checks = {constraint.get("name") for constraint in inspector.get_check_constraints(table)}
    if ACCOUNT_SUBJECT_CONSTRAINT in checks:
        return

    with engine.begin() as conn:
        invalid = conn.execute(
            text(f"SELECT COUNT(*) FROM {table} WHERE NOT ({AI_LADDER_ACCOUNT_SUBJECT_CONDITION})")
        ).scalar_one()
        if invalid:
            raise RuntimeError(f"AI ladder account_subject migration found {invalid} invalid row(s)")

        if engine.dialect.name == "sqlite":
            # ⚠️ **不是** `CREATE TRIGGER IF NOT EXISTS` —— 那是按名字跳过、不看内容的,
            # 名字没变而内容变了就一行都不执行,长命的库留旧规则、新建的库拿新规则,
            # 两边分叉且全绿。先删后建。(本文件 :242 那个终局审计触发器仍是旧写法,
            # 是同一个坑的另一处实例,不在本次范围内 —— 别照抄它。)
            condition = AI_LADDER_ACCOUNT_SUBJECT_CONDITION.replace("account_subject", "NEW.account_subject")
            for action in ("INSERT", "UPDATE"):
                trigger = f"trg_ai_ladder_ledger_account_subject_{action.lower()}"
                conn.execute(text(f'DROP TRIGGER IF EXISTS "{trigger}"'))
                conn.execute(
                    text(
                        f'CREATE TRIGGER "{trigger}" BEFORE {action} ON "{table}" '
                        f"FOR EACH ROW WHEN NOT ({condition}) "
                        "BEGIN SELECT RAISE(ABORT, 'invalid AI ladder account subject'); END"
                    )
                )
        elif engine.dialect.name == "postgresql":
            for statement in postgres_ai_ladder_account_subject_statements(existing_checks=checks):
                conn.execute(text(statement))


def add_missing_columns(engine) -> None:
    """ADD COLUMN for any model column missing from an existing table.

    Non-destructive and idempotent. Runs before the SQLite drift-rebuild check so
    that a simple new column (e.g. users.is_admin) doesn't trigger a full rebuild.
    """
    inspector = inspect(engine)
    existing_tables = set(inspector.get_table_names())
    with engine.begin() as conn:
        for table in models_db.Base.metadata.sorted_tables:
            if table.name not in existing_tables:
                continue
            if table.name in KIFU_NAME_TABLES | KIFU_EVENT_SELECTION_TABLES | KIFU_RANK_TABLES:
                # Explicit migrations own authoritative name, selection and rank tables.
                continue
            existing_cols = {c["name"] for c in inspector.get_columns(table.name)}
            for col in table.columns:
                if col.name in existing_cols:
                    continue
                if table.name == "tutorial_figures" and col.name in {"board_review", "video_2d_review", "video_3d_review"}:
                    # Server-owned review schema is installed only by migrate_tutorial_reviews.py.
                    continue
                if table.name == "kifu_albums" and (col.name in KIFU_ALBUM_FKS or col.name == "event_edition_id"):
                    raise RuntimeError("Run migrate_kifu_catalog_schema before adding kifu album columns")
                col_type = col.type.compile(engine.dialect)
                ddl = f'ALTER TABLE "{table.name}" ADD COLUMN "{col.name}" {col_type}'
                default = _default_clause(col)
                if default is not None:
                    ddl += f" DEFAULT {default}"
                conn.execute(text(ddl))
                logger.info(f"migrate: added column {table.name}.{col.name}")
    enforce_ai_ladder_terminal_audit_schema(engine)
    enforce_ai_ladder_account_subject_schema(engine)


def _default_clause(col):
    """Render a literal DEFAULT for ADD COLUMN, when the model defines one."""
    default = getattr(col, "default", None)
    if default is None or not getattr(default, "is_scalar", False):
        if not col.nullable:
            # Non-null column with no scalar default — supply a safe zero/empty.
            type_name = col.type.__class__.__name__.lower()
            # Check bool before int: PostgreSQL rejects `BOOLEAN DEFAULT 0` (needs
            # TRUE/FALSE). SQLite 3.23+ also accepts TRUE/FALSE, so this works on both.
            if "bool" in type_name:
                return "FALSE"
            if "int" in type_name or "numeric" in type_name or "float" in type_name:
                return "0"
            return "''"
        return None
    value = default.arg
    if isinstance(value, bool):
        return "TRUE" if value else "FALSE"
    if isinstance(value, (int, float)):
        return str(value)
    return f"'{value}'"


def create_missing_indexes(engine) -> None:
    """CREATE INDEX IF NOT EXISTS for model-declared indexes missing in the DB."""
    inspector = inspect(engine)
    existing_tables = set(inspector.get_table_names())
    with engine.begin() as conn:
        for table in models_db.Base.metadata.sorted_tables:
            if table.name not in existing_tables:
                continue
            if table.name in KIFU_NAME_TABLES | KIFU_EVENT_SELECTION_TABLES | KIFU_RANK_TABLES:
                continue  # Explicit migrations own these indexes, including PostgreSQL CONCURRENTLY.
            existing_idx = {ix["name"] for ix in inspector.get_indexes(table.name)}
            for index in table.indexes:
                if index.name in existing_idx:
                    continue
                if (
                    engine.dialect.name == "postgresql"
                    and table.name == "kifu_albums"
                    and index.name in KIFU_ALBUM_IDENTITY_INDEXES.values()
                ):
                    # Existing production albums need CREATE INDEX CONCURRENTLY.
                    # The dedicated migration builds and verifies these first.
                    continue
                # Let SQLAlchemy compile dialect clauses such as partial unique
                # predicates. Reconstructing an index from column names would
                # silently turn it into a global unique constraint.
                index.create(bind=conn, checkfirst=True)
                logger.info(f"migrate: created index {index.name} on {table.name}")


KIFU_SORT_INDEX = "ix_kifu_albums_date_sort_desc_id_desc"


def create_kifu_album_sort_index(engine) -> None:
    """给棋谱库列表的 ORDER BY 配一条真能用上的索引（**仅 PostgreSQL**）。

    `/api/v1/kifu/albums` 按 ``date_sort DESC NULLS LAST, id DESC`` 排。现有的
    ``btree(date_sort)`` 是默认的 ASC NULLS LAST，**反向扫出来是 DESC NULLS
    FIRST**——不是同一个顺序，所以规划器只能全表扫 247MB 的堆再排 151,197 行，
    每翻一页做两遍（COUNT 一遍、取页一遍）。

    2026-08-24 在与生产同一份数据（151,197 行 / 247MB）的测试库上实测：

    ==========  ========  =========
    查询        建索引前  建索引后
    ==========  ========  =========
    取当页      364ms     0.13ms（读 9 个 buffer，不是 31,707）
    COUNT       557ms     25ms（index-only scan，排序一并消失）
    端到端接口  1.30s     0.18s
    ==========  ========  =========

    **为什么不写进 ``__table_args__``**：SQLAlchemy 对所有方言都照样渲染
    ``NULLS LAST``，而 SQLite 在 CREATE INDEX 里直接拒绝它
    （``unsupported use of NULLS LAST``，sqlite 3.51 实测），
    那会让每一次 SQLite 启动都挂在 ``create_missing_indexes`` 上。
    跑 SQLite 的部署（kiosk / 盒端）不会有这个量级的棋谱库。

    不用 CONCURRENTLY：它不能在事务块里跑，而这里是启动期的一次性建索引，
    151k 行实测约 600ms。
    """

    if engine.dialect.name != "postgresql":
        return
    inspector = inspect(engine)
    if "kifu_albums" not in inspector.get_table_names():
        return
    if KIFU_SORT_INDEX in {ix["name"] for ix in inspector.get_indexes("kifu_albums")}:
        return
    with engine.begin() as conn:
        conn.execute(
            text(
                f"CREATE INDEX IF NOT EXISTS {KIFU_SORT_INDEX} "
                "ON kifu_albums (date_sort DESC NULLS LAST, id DESC)"
            )
        )
    logger.info(f"migrate: created index {KIFU_SORT_INDEX} on kifu_albums")


def backfill_ai_ladder_decisions(engine) -> None:
    """Mark rows from the pre-decision ledger schema as counted valid games.

    The old table admitted only certified, available ``ai_ladder_ranked``
    win/loss rows. ``add_missing_columns`` adds ``counted`` as FALSE and
    ``reason`` as NULL; this idempotent update restores their original meaning
    without rebuilding or dropping the protected ledger.
    """

    inspector = inspect(engine)
    table_name = "ai_ladder_game_ledger"
    if table_name not in inspector.get_table_names():
        return
    columns = {column["name"] for column in inspector.get_columns(table_name)}
    required = {
        "counted",
        "reason",
        "result",
        "game_type",
        "opponent_rung",
        "opponent_rank_name",
        "opponent_config_snapshot",
        "opponent_certification_status",
        "opponent_availability",
        "opponent_route",
    }
    if not required.issubset(columns):
        return

    with engine.begin() as conn:
        result = conn.execute(
            text(
                "UPDATE ai_ladder_game_ledger SET counted = TRUE "
                "WHERE counted = FALSE AND reason IS NULL "
                "AND result IN ('win', 'loss') AND game_type = 'ai_ladder_ranked' "
                "AND opponent_rung BETWEEN 1 AND 41 AND opponent_rank_name IS NOT NULL "
                "AND opponent_config_snapshot IS NOT NULL "
                "AND opponent_certification_status = 'certified' "
                "AND opponent_availability = 'available' "
                "AND opponent_route IN ('local', 'server')"
            )
        )
        if result.rowcount:
            logger.info("migrate: marked %s legacy AI ladder decisions counted", result.rowcount)


# Explicit, additive migration for the membership billing version. Nullable
# snapshots leave all historical order/task semantics intact.
MEMBERSHIP_COLUMNS = {
    "users": {
        "membership_revision": "INTEGER NOT NULL DEFAULT 0",
        "membership_migrated_at": "TIMESTAMP",
    },
    "quota_buckets": {
        "reserved": "INTEGER NOT NULL DEFAULT 0",
        "starts_at": "TIMESTAMP",
        "ends_at": "TIMESTAMP",
    },
    "report_tasks": {
        "analysis_sgf": "TEXT",
        "billing_version": "VARCHAR(64)",
        "operation_id": "INTEGER",
        "generation": "INTEGER NOT NULL DEFAULT 0",
        "model_sha256": "VARCHAR(64)",
    },
    "recharge_orders": {
        "catalog_version": "VARCHAR(64)",
        "sku_snapshot": "JSON",
        "environment": "VARCHAR(24)",
        "provider_tx_id": "VARCHAR(128)",
        "idempotency_key": "VARCHAR(128)",
        "expires_at": "TIMESTAMP",
        "fulfilled_at": "TIMESTAMP",
        "refunded_at": "TIMESTAMP",
        "refund_ref": "VARCHAR(160)",
        "payment_details": "JSON",
        "payment_next_check_at": "TIMESTAMP",
    },
}
MEMBERSHIP_CHECKS = {
    "users": {"ck_user_membership_revision": "membership_revision IS NOT NULL AND membership_revision >= 0"},
    "quota_buckets": {
        "ck_quota_bucket_nonnegative": "reserved IS NOT NULL AND allowance >= 0 AND used >= 0 AND reserved >= 0",
        "ck_quota_bucket_window": "starts_at IS NULL OR ends_at IS NULL OR ends_at > starts_at",
    },
    "report_tasks": {"ck_report_task_generation": "generation IS NOT NULL AND generation >= 0"},
}


def migrate_token_version_schema(engine) -> None:
    """Idempotently add users.token_version >= 0 with default 0."""
    if engine.dialect.name not in {"postgresql", "sqlite"}:
        raise RuntimeError("Token version migration requires PostgreSQL or SQLite")
    tables = set(inspect(engine).get_table_names())
    if "users" not in tables:
        return
    with engine.begin() as conn:
        inspector = inspect(conn)
        columns = {column["name"]: column for column in inspector.get_columns("users")}
        if "token_version" not in columns:
            conn.execute(text('ALTER TABLE "users" ADD COLUMN "token_version" INTEGER NOT NULL DEFAULT 0'))
        conn.execute(text('UPDATE "users" SET "token_version" = 0 WHERE "token_version" IS NULL'))
        if engine.dialect.name == "postgresql":
            current = next(c for c in inspect(conn).get_columns("users") if c["name"] == "token_version")
            if current.get("default") not in {"0", "'0'::integer"}:
                conn.execute(text('ALTER TABLE "users" ALTER COLUMN "token_version" SET DEFAULT 0'))
            if current["nullable"]:
                conn.execute(text('ALTER TABLE "users" ALTER COLUMN "token_version" SET NOT NULL'))
            existing_checks = {check["name"] for check in inspect(conn).get_check_constraints("users")}
            if "ck_user_token_version" not in existing_checks:
                conn.execute(
                    text('ALTER TABLE "users" ADD CONSTRAINT "ck_user_token_version" CHECK (token_version >= 0)')
                )
        else:
            invalid = conn.execute(text('SELECT 1 FROM "users" WHERE "token_version" < 0 LIMIT 1')).first()
            if invalid:
                raise RuntimeError("Invalid legacy users.token_version value")
            for event in ("INSERT", "UPDATE"):
                trigger = f"ck_user_token_version_{event.lower()}"
                conn.execute(text(f'DROP TRIGGER IF EXISTS "{trigger}"'))
                conn.execute(
                    text(
                        f'CREATE TRIGGER "{trigger}" BEFORE {event} ON "users" '
                        'WHEN NEW."token_version" IS NULL OR NEW."token_version" < 0 '
                        "BEGIN SELECT RAISE(ABORT, 'ck_user_token_version'); END"
                    )
                )


def migrate_membership_schema(engine) -> None:
    """Idempotently add membership fields/constraints; never rebuild assets.

    Application base tables must already exist (as in init_db). PostgreSQL uses
    real constraints; SQLite adds equivalent write guards on preexisting tables
    because ALTER TABLE cannot attach a table CHECK without rewriting data.
    """
    if engine.dialect.name not in {"postgresql", "sqlite"}:
        raise RuntimeError("Membership migration requires PostgreSQL or SQLite")
    inspector = inspect(engine)
    tables = set(inspector.get_table_names())
    with engine.begin() as conn:
        inspector = inspect(conn)
        for table, additions in MEMBERSHIP_COLUMNS.items():
            if table not in tables:
                continue
            columns = {column["name"] for column in inspector.get_columns(table)}
            for name, definition in additions.items():
                if name not in columns:
                    # Store all instants as UTC; PostgreSQL keeps timezone-aware types.
                    if engine.dialect.name == "postgresql":
                        definition = definition.replace("TIMESTAMP", "TIMESTAMP WITH TIME ZONE")
                    conn.execute(text(f'ALTER TABLE "{table}" ADD COLUMN "{name}" {definition}'))
        if engine.dialect.name == "postgresql":
            # Generic add_missing_columns predates NOT NULL preservation. Tighten
            # these new counters in place after its safe zero-default backfill.
            for table, column in (("users", "membership_revision"), ("quota_buckets", "reserved"), ("report_tasks", "generation")):
                if table in tables:
                    current = next(c for c in inspect(conn).get_columns(table) if c["name"] == column)
                    if current.get("default") != "0":
                        conn.execute(text(f'ALTER TABLE "{table}" ALTER COLUMN "{column}" SET DEFAULT 0'))
                    if current["nullable"]:
                        conn.execute(text(f'ALTER TABLE "{table}" ALTER COLUMN "{column}" SET NOT NULL'))
        for table in (models_db.MembershipTerm.__table__, models_db.BillingOperation.__table__):
            table.create(bind=conn, checkfirst=True)
        for table, checks in MEMBERSHIP_CHECKS.items():
            if table not in tables:
                continue
            existing_checks = {check["name"] for check in inspector.get_check_constraints(table)}
            for name, expression in checks.items():
                if name in existing_checks:
                    continue
                if engine.dialect.name == "postgresql":
                    conn.execute(text(f'ALTER TABLE "{table}" ADD CONSTRAINT "{name}" CHECK ({expression})'))
                else:
                    # Refuse invalid legacy rows rather than silently repairing money.
                    invalid = conn.execute(text(f'SELECT 1 FROM "{table}" WHERE NOT ({expression}) LIMIT 1')).first()
                    if invalid:
                        raise RuntimeError(f"Invalid legacy membership asset: {table}.{name}")
                    new_expression = expression
                    for column in sorted(models_db.Base.metadata.tables[table].columns, key=lambda col: -len(col.name)):
                        new_expression = re.sub(rf'\b{re.escape(column.name)}\b', f'NEW."{column.name}"', new_expression)
                    for event in ("INSERT", "UPDATE"):
                        trigger = f"{name}_{event.lower()}"
                        conn.execute(text(
                            f'CREATE TRIGGER IF NOT EXISTS "{trigger}" BEFORE {event} ON "{table}" '
                            f'WHEN NOT ({new_expression}) BEGIN SELECT RAISE(ABORT, \'{name}\'); END'
                        ))
        for table_name in {"recharge_orders", "report_tasks"} & tables:
            for index in models_db.Base.metadata.tables[table_name].indexes:
                if index.name.startswith("uq_recharge_order_") or index.name in {"ix_report_tasks_operation_id", "ix_recharge_orders_payment_next_check_at"}:
                    index.create(bind=conn, checkfirst=True)
