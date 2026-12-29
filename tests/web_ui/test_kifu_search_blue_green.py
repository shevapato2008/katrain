"""Concurrent blue-green reader/writer integration tests against stateful HTTP ES."""

import asyncio
from copy import deepcopy
from datetime import datetime, timezone
from functools import cmp_to_key
import json
import re
import threading
import time
from urllib.parse import unquote

from fastapi import FastAPI
import httpx
import pytest
from pypinyin import lazy_pinyin
from sqlalchemy import create_engine, event
from sqlalchemy.orm import Session, sessionmaker

from katrain.web.api.v1.endpoints import kifu
from katrain.web.core.models_db import (
    Base,
    KifuAlbum,
    KifuNameResearchEvidence,
    KifuNameSourceRegistry,
    KifuPlayer,
    KifuPlayerName,
)
from katrain.web.kifu import name_batch, search_sync
from katrain.web.kifu.search_documents import SCHEMA_VERSION
from katrain.web.kifu.search_es import AsyncElasticsearchClient, ElasticsearchClient, SearchSettings
from katrain.web.kifu.search_projection import build_projection_context, project_album_batch


def _compile_wildcard_regex(pattern: str) -> re.Pattern:
    regex_parts = ["^"]
    idx = 0
    while idx < len(pattern):
        ch = pattern[idx]
        if ch == "\\" and idx + 1 < len(pattern):
            regex_parts.append(re.escape(pattern[idx + 1]))
            idx += 2
        elif ch == "*":
            regex_parts.append(".*")
            idx += 1
        elif ch == "?":
            regex_parts.append(".")
            idx += 1
        else:
            regex_parts.append(re.escape(ch))
            idx += 1
    regex_parts.append("$")
    return re.compile("".join(regex_parts), re.DOTALL)


def _lookup_field(doc: dict, field: str):
    if field in doc:
        return doc[field]
    if field.startswith("display.") and (field.endswith(".words") or field.endswith(".pinyin")):
        field = field.rsplit(".", 1)[0]
    current = doc
    for part in field.split("."):
        if not isinstance(current, dict) or part not in current:
            return None
        current = current[part]
    return current


def _text_tokens(value: str) -> set[str]:
    text = (value or "").strip().lower()
    if not text:
        return set()
    tokens = set(re.findall(r"[a-z0-9]+", text))
    if any("\u3400" <= ch <= "\u9fff" for ch in text):
        syllables = [s.lower() for s in lazy_pinyin(text) if s]
        tokens.update(syllables)
        joined = "".join(re.findall(r"[a-z0-9]+", "".join(syllables)))
        if joined:
            tokens.add(joined)
        initials = "".join(s[0] for s in syllables if s and s[0].isalnum())
        if len(initials) > 1:
            tokens.add(initials)
    return tokens


def _eval_query(doc: dict, query: dict) -> tuple[bool, float]:
    if not isinstance(doc, dict):
        return False, 0.0
    if not query or "match_all" in query:
        return True, 1.0
    if "match_none" in query:
        return False, 0.0
    if "term" in query:
        for field, spec in query["term"].items():
            want = spec.get("value") if isinstance(spec, dict) else spec
            val = _lookup_field(doc, field)
            matched = val == want or (isinstance(val, list) and want in val)
            return matched, 1.0 if matched else 0.0
    if "terms" in query:
        for field, wants in query["terms"].items():
            want_set = set(wants)
            val = _lookup_field(doc, field)
            if isinstance(val, list):
                matched = any(item in want_set for item in val)
            else:
                matched = val in want_set
            return matched, 1.0 if matched else 0.0
    if "wildcard" in query:
        for field, spec in query["wildcard"].items():
            pattern = spec.get("value", "") if isinstance(spec, dict) else str(spec)
            regex = _compile_wildcard_regex(pattern)
            val = _lookup_field(doc, field)
            if isinstance(val, list):
                matched = any(isinstance(item, str) and bool(regex.match(item)) for item in val)
            elif isinstance(val, str):
                matched = bool(regex.match(val))
            else:
                matched = False
            return matched, 1.0 if matched else 0.0
    if "match" in query:
        for field, spec in query["match"].items():
            q_str = spec.get("query", "") if isinstance(spec, dict) else str(spec)
            val = _lookup_field(doc, field)
            if not isinstance(val, str) or not q_str.strip():
                return False, 0.0
            if field.endswith(".pinyin") or field == "search_text_pinyin":
                q_parts = [p for p in re.findall(r"[a-z0-9]+", q_str.lower()) if p]
                doc_tokens = _text_tokens(val)
                matched = bool(q_parts) and (
                    all(part in doc_tokens for part in q_parts) or "".join(q_parts) in doc_tokens
                )
            else:
                q_parts = [p for p in re.split(r"\s+", q_str.strip().lower()) if p]
                haystack = val.lower()
                matched = bool(q_parts) and all(part in haystack for part in q_parts)
            return matched, 1.0 if matched else 0.0
    if "constant_score" in query:
        spec = query["constant_score"]
        matched, _ = _eval_query(doc, spec.get("filter", {"match_all": {}}))
        return (True, float(spec.get("boost", 1.0))) if matched else (False, 0.0)
    if "bool" in query:
        spec = query["bool"]
        score = 0.0
        for clause in spec.get("filter", []):
            ok, _ = _eval_query(doc, clause)
            if not ok:
                return False, 0.0
        for clause in spec.get("must", []):
            ok, s = _eval_query(doc, clause)
            if not ok:
                return False, 0.0
            score += s
        for clause in spec.get("must_not", []):
            ok, _ = _eval_query(doc, clause)
            if ok:
                return False, 0.0
        should = spec.get("should", [])
        if should:
            default_min = 0 if (spec.get("filter") or spec.get("must")) else 1
            min_match = spec.get("minimum_should_match", default_min)
            matched_should = 0
            for clause in should:
                ok, s = _eval_query(doc, clause)
                if ok:
                    matched_should += 1
                    score += s
            if matched_should < min_match:
                return False, 0.0
        return True, score
    return False, 0.0


def _sort_hits(matched: list[tuple[float, str, dict]], sort_specs: list) -> list[tuple[float, str, dict]]:
    def _cmp(a, b):
        score_a, id_a, doc_a = a
        score_b, id_b, doc_b = b
        for spec in sort_specs:
            if not isinstance(spec, dict) or not spec:
                continue
            field, cfg = next(iter(spec.items()))
            order = cfg.get("order", "asc") if isinstance(cfg, dict) else str(cfg)
            missing = cfg.get("missing", "_last") if isinstance(cfg, dict) else "_last"
            if field == "_score":
                if score_a != score_b:
                    cmp_val = -1 if score_a < score_b else 1
                    return -cmp_val if order == "desc" else cmp_val
                continue
            va = _lookup_field(doc_a, field)
            vb = _lookup_field(doc_b, field)
            if va is None and vb is None:
                continue
            if va is None or vb is None:
                if missing == "_first":
                    return -1 if va is None else 1
                return 1 if va is None else -1
            if va != vb:
                cmp_val = -1 if va < vb else 1
                return -cmp_val if order == "desc" else cmp_val
        if id_a != id_b:
            return -1 if id_a < id_b else 1
        return 0

    return sorted(matched, key=cmp_to_key(_cmp))


class StatefulBlueGreenESBackend:
    """Thread-safe stateful ES HTTP simulator wired to real sync & async ES clients."""

    def __init__(self, alias: str = "kifu-search"):
        self._lock = threading.RLock()
        self.alias = alias
        self._clock_ms = max(1_700_000_000_000, int(time.time() * 1000))
        self.indices: dict[str, dict] = {}
        self.requests: list[tuple[str, str, dict, object]] = []
        self.alias_post_bodies: list[dict] = []
        self.fail_bulk = False
        self.sync_hook = None
        self.async_hook = None

    def _next_creation_date_ms(self) -> int:
        self._clock_ms = max(self._clock_ms + 1, int(time.time() * 1000))
        return self._clock_ms

    def seed_index(self, index: str, docs: dict[str, dict], *, aliases: dict | None = None):
        with self._lock:
            self.indices[index] = {
                "aliases": deepcopy(aliases) if aliases is not None else {},
                "settings": {
                    "index": {
                        "creation_date": str(self._next_creation_date_ms()),
                        "number_of_shards": 1,
                        "number_of_replicas": 0,
                        "refresh_interval": "1s",
                    }
                },
                "docs": deepcopy(docs),
                "recovery": {index: {"shards": [{"stage": "DONE"}]}},
            }

    def resolve_aliases(self, alias: str | None = None) -> list[str]:
        target = self.alias if alias is None else alias
        with self._lock:
            return sorted(name for name, meta in self.indices.items() if target in meta["aliases"])

    def writer_client(self, *, alias: str | None = None) -> ElasticsearchClient:
        settings = SearchSettings(
            url="https://es.test:9200",
            index_alias=alias or self.alias,
            role="writer",
            api_key="writer-key",
        )
        return ElasticsearchClient(settings, client=httpx.Client(transport=httpx.MockTransport(self.sync_handler)))

    def read_client(self, *, alias: str | None = None) -> AsyncElasticsearchClient:
        settings = SearchSettings(
            url="https://es.test:9200",
            index_alias=alias or self.alias,
            role="read",
            api_key="read-key",
        )
        return AsyncElasticsearchClient(
            settings, client=httpx.AsyncClient(transport=httpx.MockTransport(self.async_handler))
        )

    def _parse_json_body(self, request: httpx.Request):
        if not request.content:
            return None
        content_type = request.headers.get("content-type", "")
        if "ndjson" in content_type:
            return None
        return json.loads(request.content.decode("utf-8"))

    def sync_handler(self, request: httpx.Request) -> httpx.Response:
        body = self._parse_json_body(request)
        params = dict(request.url.params)
        if self.sync_hook is not None:
            self.sync_hook(request.method, request.url.path, params, body)
        return self._handle(request.method, request.url.path, params, request.content, body)

    async def async_handler(self, request: httpx.Request) -> httpx.Response:
        body = self._parse_json_body(request)
        params = dict(request.url.params)
        if self.async_hook is not None:
            await self.async_hook(request.method, request.url.path, params, body)
        return self._handle(request.method, request.url.path, params, request.content, body)

    def _resolve_target(self, target: str) -> str | None:
        if target in self.indices:
            return target
        matches = [name for name, meta in self.indices.items() if target in meta["aliases"]]
        return matches[0] if len(matches) == 1 else None

    def _is_write_blocked(self, index: str) -> bool:
        cfg = self.indices[index]["settings"]["index"]
        blocks = cfg.get("blocks", {})
        for name in ("write", "read_only", "read_only_allow_delete"):
            if blocks.get(name) in (True, "true") or cfg.get(f"blocks.{name}") in (True, "true"):
                return True
        return False

    def _handle(self, method: str, path: str, params: dict, raw_content: bytes, body) -> httpx.Response:
        with self._lock:
            self.requests.append((method, path, params, deepcopy(body)))
            parts = [unquote(part) for part in path.lstrip("/").split("/") if part]

            if method == "POST" and parts == ["_aliases"]:
                actions = (body or {}).get("actions", [])
                for action in actions:
                    if "remove" in action:
                        spec = action["remove"]
                        idx, alias = spec["index"], spec["alias"]
                        if idx not in self.indices or (
                            spec.get("must_exist") and alias not in self.indices[idx]["aliases"]
                        ):
                            return httpx.Response(
                                404, json={"error": {"type": "aliases_not_found_exception"}, "status": 404}
                            )
                    elif "add" in action:
                        spec = action["add"]
                        if spec["index"] not in self.indices:
                            return httpx.Response(
                                404, json={"error": {"type": "index_not_found_exception"}, "status": 404}
                            )
                    else:
                        return httpx.Response(400, json={"error": "unsupported alias action", "status": 400})
                for action in actions:
                    if "remove" in action:
                        spec = action["remove"]
                        self.indices[spec["index"]]["aliases"].pop(spec["alias"], None)
                    elif "add" in action:
                        spec = action["add"]
                        self.indices[spec["index"]]["aliases"][spec["alias"]] = {}
                self.alias_post_bodies.append(deepcopy(body))
                return httpx.Response(200, json={"acknowledged": True, "errors": False})

            if method == "GET" and len(parts) == 2 and parts[0] == "_alias":
                alias = parts[1]
                matched = {
                    name: {"aliases": deepcopy(meta["aliases"])}
                    for name, meta in self.indices.items()
                    if alias in meta["aliases"]
                }
                if not matched:
                    return httpx.Response(404, json={"error": "alias missing", "status": 404})
                return httpx.Response(200, json=matched)

            if method == "GET" and parts == ["_tasks"]:
                return httpx.Response(200, json={"nodes": {}})

            if method == "GET" and len(parts) == 1 and parts[0].endswith("*"):
                prefix = parts[0][:-1]
                matched = {
                    name: {"aliases": deepcopy(meta["aliases"]), "settings": deepcopy(meta["settings"])}
                    for name, meta in self.indices.items()
                    if name.startswith(prefix)
                }
                if not matched and params.get("allow_no_indices") != "true":
                    return httpx.Response(404, json={"error": "no matching indices", "status": 404})
                return httpx.Response(200, json=matched)

            if method == "POST" and len(parts) == 3 and parts[1] == "_clone":
                src, dst = parts[0], parts[2]
                if src not in self.indices:
                    return httpx.Response(404, json={"error": "clone source missing", "status": 404})
                if dst in self.indices:
                    return httpx.Response(400, json={"error": f"clone target {dst} already exists", "status": 400})
                src_meta = self.indices[src]
                dst_cfg = deepcopy(src_meta["settings"]["index"])
                dst_cfg["creation_date"] = str(self._next_creation_date_ms())
                dst_cfg.pop("blocks", None)
                dst_cfg.pop("blocks.write", None)
                for key, val in ((body or {}).get("settings") or {}).items():
                    clean = key.removeprefix("index.")
                    if val is None:
                        dst_cfg.pop(clean, None)
                    else:
                        dst_cfg[clean] = val
                self.indices[dst] = {
                    "aliases": {},
                    "settings": {"index": dst_cfg},
                    "docs": deepcopy(src_meta["docs"]),
                    "recovery": {dst: {"shards": [{"stage": "DONE"}]}},
                }
                return httpx.Response(200, json={"acknowledged": True, "shards_acknowledged": True})

            if len(parts) == 2 and parts[1] == "_alias" and method == "GET":
                idx = parts[0]
                if idx not in self.indices:
                    return httpx.Response(404, json={"error": "index not found", "status": 404})
                return httpx.Response(200, json={idx: {"aliases": deepcopy(self.indices[idx]["aliases"])}})

            if len(parts) == 2 and parts[1] == "_settings":
                idx = parts[0]
                if idx not in self.indices:
                    return httpx.Response(404, json={"error": "index not found", "status": 404})
                if method == "GET":
                    return httpx.Response(200, json={idx: {"settings": deepcopy(self.indices[idx]["settings"])}})
                if method == "PUT":
                    cfg = self.indices[idx]["settings"]["index"]
                    blocks = cfg.setdefault("blocks", {})
                    for key, val in ((body or {}).get("index") or {}).items():
                        clean = key.removeprefix("index.")
                        if clean.startswith("blocks."):
                            bkey = clean.removeprefix("blocks.")
                            if val is None:
                                blocks.pop(bkey, None)
                                cfg.pop(clean, None)
                            else:
                                blocks[bkey] = val
                        elif val is None:
                            cfg.pop(clean, None)
                        else:
                            cfg[clean] = val
                    return httpx.Response(200, json={"acknowledged": True})

            if method == "GET" and len(parts) == 2 and parts[1] == "_recovery":
                idx = parts[0]
                if idx not in self.indices:
                    return httpx.Response(404, json={"error": "index not found", "status": 404})
                return httpx.Response(200, json=deepcopy(self.indices[idx]["recovery"]))

            if method == "POST" and len(parts) == 2 and parts[1] == "_refresh":
                resolved = self._resolve_target(parts[0])
                if resolved is None:
                    return httpx.Response(404, json={"error": "index not found", "status": 404})
                return httpx.Response(200, json={"_shards": {"total": 1, "successful": 1, "failed": 0}})

            if method == "POST" and len(parts) == 2 and parts[1] == "_bulk":
                resolved = self._resolve_target(parts[0])
                if resolved is None:
                    return httpx.Response(404, json={"error": "index not found", "status": 404})
                if self.fail_bulk:
                    return httpx.Response(500, json={"error": {"type": "simulated_bulk_failure"}, "status": 500})
                lines = [line for line in raw_content.decode("utf-8").splitlines() if line]
                items = []
                idx_pos = 0
                while idx_pos < len(lines):
                    header = json.loads(lines[idx_pos])
                    op, meta = next(iter(header.items()))
                    target_idx = meta.get("_index") or resolved
                    if target_idx not in self.indices:
                        return httpx.Response(404, json={"error": "index not found", "status": 404})
                    if self._is_write_blocked(target_idx):
                        return httpx.Response(403, json={"error": "index write blocked", "status": 403})
                    doc_id = meta["_id"]
                    docs = self.indices[target_idx]["docs"]
                    if op == "delete":
                        existed = doc_id in docs
                        docs.pop(doc_id, None)
                        items.append({"delete": {"_id": doc_id, "status": 200 if existed else 404}})
                        idx_pos += 1
                    else:
                        source = json.loads(lines[idx_pos + 1])
                        docs[doc_id] = source
                        items.append({"index": {"_id": doc_id, "status": 200}})
                        idx_pos += 2
                return httpx.Response(200, json={"errors": False, "items": items})

            if method == "POST" and len(parts) == 2 and parts[1] == "_count":
                resolved = self._resolve_target(parts[0])
                if resolved is None:
                    return httpx.Response(404, json={"error": "index not found", "status": 404})
                query = (body or {}).get("query", {"match_all": {}})
                count = sum(1 for doc in self.indices[resolved]["docs"].values() if _eval_query(doc, query)[0])
                return httpx.Response(200, json={"count": count, "_shards": {"total": 1, "successful": 1, "failed": 0}})

            if method == "POST" and len(parts) == 2 and parts[1] == "_search":
                resolved = self._resolve_target(parts[0])
                if resolved is None:
                    return httpx.Response(404, json={"error": "index not found", "status": 404})
                search_body = body or {}
                query = search_body.get("query", {"match_all": {}})
                matched = []
                for doc_id, doc in self.indices[resolved]["docs"].items():
                    ok, score = _eval_query(doc, query)
                    if ok:
                        matched.append((score, doc_id, doc))
                ordered = _sort_hits(matched, search_body.get("sort", []))
                offset = int(search_body.get("from", 0))
                size = int(search_body.get("size", 10))
                sliced = ordered[offset : offset + size] if size > 0 else []
                return httpx.Response(
                    200,
                    json={
                        "timed_out": False,
                        "_shards": {"total": 1, "successful": 1, "failed": 0},
                        "hits": {
                            "total": {"value": len(ordered), "relation": "eq"},
                            "hits": [
                                {"_index": resolved, "_id": doc_id, "_score": score, "_source": deepcopy(doc)}
                                for score, doc_id, doc in sliced
                            ],
                        },
                    },
                )

            if method == "POST" and len(parts) == 2 and parts[1] == "_mget":
                resolved = self._resolve_target(parts[0])
                if resolved is None:
                    return httpx.Response(404, json={"error": "index not found", "status": 404})
                docs_map = self.indices[resolved]["docs"]
                result_docs = []
                for doc_id in (body or {}).get("ids", []):
                    if doc_id in docs_map:
                        result_docs.append(
                            {
                                "_index": resolved,
                                "_id": doc_id,
                                "found": True,
                                "_source": deepcopy(docs_map[doc_id]),
                            }
                        )
                    else:
                        result_docs.append({"_index": resolved, "_id": doc_id, "found": False})
                return httpx.Response(200, json={"docs": result_docs})

            if len(parts) >= 3 and parts[1] == "_doc":
                doc_id = "/".join(parts[2:])
                resolved = self._resolve_target(parts[0])
                if resolved is None:
                    return httpx.Response(404, json={"error": "index not found", "status": 404})
                docs_map = self.indices[resolved]["docs"]
                if method == "GET":
                    if doc_id not in docs_map:
                        return httpx.Response(404, json={"_index": resolved, "_id": doc_id, "found": False})
                    return httpx.Response(
                        200,
                        json={"_index": resolved, "_id": doc_id, "found": True, "_source": deepcopy(docs_map[doc_id])},
                    )
                if method == "PUT":
                    if self._is_write_blocked(resolved):
                        return httpx.Response(403, json={"error": "index write blocked", "status": 403})
                    docs_map[doc_id] = deepcopy(body)
                    return httpx.Response(200, json={"_index": resolved, "_id": doc_id, "result": "updated"})
                if method == "DELETE":
                    if self._is_write_blocked(resolved):
                        return httpx.Response(403, json={"error": "index write blocked", "status": 403})
                    docs_map.pop(doc_id, None)
                    return httpx.Response(200, json={"_index": resolved, "_id": doc_id, "result": "deleted"})

            if method == "PUT" and len(parts) == 1:
                idx = parts[0]
                if idx in self.indices:
                    return httpx.Response(400, json={"error": "index already exists", "status": 400})
                self.seed_index(idx, {})
                return httpx.Response(200, json={"acknowledged": True, "shards_acknowledged": True})

            if method == "DELETE" and len(parts) == 1:
                idx = parts[0]
                if idx not in self.indices:
                    return httpx.Response(404, json={"error": "index not found", "status": 404})
                if self.indices[idx]["aliases"]:
                    return httpx.Response(400, json={"error": "refusing to delete aliased index", "status": 400})
                del self.indices[idx]
                return httpx.Response(200, json={"acknowledged": True})

            return httpx.Response(404, json={"error": f"unsupported mock request: {method} {path}", "status": 404})


def _create_wal_engine(tmp_path):
    db_path = tmp_path / "kifu_blue_green.db"
    engine = create_engine(
        f"sqlite:///{db_path}",
        connect_args={"check_same_thread": False, "timeout": 30.0},
    )

    @event.listens_for(engine, "connect")
    def _configure_sqlite(dbapi_connection, _connection_record):
        cursor = dbapi_connection.cursor()
        cursor.execute("PRAGMA busy_timeout=30000")
        cursor.execute("PRAGMA foreign_keys=ON")
        cursor.close()

    with engine.begin() as conn:
        conn.exec_driver_sql("PRAGMA journal_mode=WAL")
    Base.metadata.create_all(engine)
    return engine


def _add_player(db: Session, player_id: int, canonical: str, names: dict[str, str], registry_id: int):
    db.add(KifuPlayer(id=player_id, canonical_name=canonical))
    db.flush()
    for lang, display in names.items():
        ev = KifuNameResearchEvidence(
            player_id=player_id,
            lang=lang,
            revision=1,
            source_registry_id=registry_id,
            candidate_name=display,
            decision_kind="conventional",
            generation_rule_version="test-v1",
            research_payload={},
            producer_id="producer",
            producer_model="gpt-6-luna",
            reviewer_id="reviewer",
            reviewer_model="gpt-6-sol",
            reviewed_at=datetime.now(timezone.utc),
            review_status="approved",
        )
        db.add(ev)
        db.flush()
        db.add(
            KifuPlayerName(
                player_id=player_id,
                lang=lang,
                display_name=display,
                status="verified",
                decision_kind="conventional",
                generation_rule_version="test-v1",
                revision=1,
                evidence_id=ev.id,
            )
        )


def _seed_catalog(engine, backend: StatefulBlueGreenESBackend, *, count: int = 6, index_name: str = "kifu-search-g1"):
    with Session(engine) as db:
        registry = KifuNameSourceRegistry(version="test-v1", sha256="a" * 64, registry={})
        db.add(registry)
        db.flush()
        _add_player(
            db,
            1,
            "王星昊",
            {"cn": "王星昊", "tw": "王星昊", "en": "Wang Xinghao", "jp": "王星昊", "ko": "왕싱하오"},
            registry.id,
        )
        _add_player(
            db,
            2,
            "柯洁",
            {"cn": "柯洁", "tw": "柯潔", "en": "Ke Jie", "jp": "柯潔", "ko": "커제"},
            registry.id,
        )
        for album_id in range(1, count + 1):
            is_top = album_id == count
            db.add(
                KifuAlbum(
                    id=album_id,
                    player_black="Wang Xinghao" if is_top or album_id % 2 == 1 else "Ke Jie",
                    player_white="Ke Jie" if is_top or album_id % 2 == 1 else "Wang Xinghao",
                    black_player_id=1 if is_top or album_id % 2 == 1 else 2,
                    white_player_id=2 if is_top or album_id % 2 == 1 else 1,
                    event="Cup",
                    sgf_content=f"(;SZ[19]KM[6.5];B[{chr(96 + album_id)}a])",
                    source_path=f"game-{album_id}.sgf",
                    move_count=1,
                    date_sort=f"2026-05-{album_id:02d}",
                    round_name="Final",
                    search_text=f"cup game {album_id}",
                )
            )
        db.commit()

        records = db.query(KifuAlbum).order_by(KifuAlbum.id).all()
        context = build_projection_context(db, False)
        docs = {
            "sync-state": {
                "doc_kind": "sync_state",
                "schema_version": SCHEMA_VERSION,
                "strict_mode": False,
                "status": "ready",
                "epoch": 1,
                "target_index": index_name,
                "operation_type": None,
                "operation_ref": None,
                "diagnostics": {"activated_at": time.time() - 30.0},
            }
        }
        for doc in context.classification_documents():
            docs[doc["_id"]] = doc["_source"]
        for doc in project_album_batch(context, records):
            docs[doc["_id"]] = doc["_source"]
        backend.seed_index(index_name, docs, aliases={backend.alias: {}})


def _make_app(session_factory, read_client: AsyncElasticsearchClient) -> FastAPI:
    app = FastAPI()
    app.include_router(kifu.router, prefix="/api/v1/kifu")
    app.state.kifu_search_client = read_client
    app.dependency_overrides[kifu.get_kifu_session_factory] = lambda: session_factory
    return app


@pytest.fixture
def env(tmp_path, monkeypatch):
    engine = _create_wal_engine(tmp_path)
    backend = StatefulBlueGreenESBackend()
    monkeypatch.setenv("KIFU_SEARCH_SYNC_MODE", "enabled")
    monkeypatch.setenv("KIFU_SEARCH_BACKEND", "elasticsearch")
    monkeypatch.setenv("KIFU_STRICT_NAMES", "0")
    monkeypatch.setenv("KIFU_ES_RETAIN_PREVIOUS_INDICES", "1")
    monkeypatch.setenv("KIFU_ES_INDEX_DRAIN_SECONDS", "0.2")
    monkeypatch.setattr(kifu.settings, "KIFU_SEARCH_BACKEND", "elasticsearch")
    monkeypatch.setattr(search_sync, "_writer_client", lambda: backend.writer_client())
    session_factory = sessionmaker(bind=engine)
    read_client = backend.read_client()
    app = _make_app(session_factory, read_client)
    yield engine, session_factory, backend, read_client, app
    asyncio.run(read_client.aclose())
    engine.dispose()


@pytest.mark.asyncio
async def test_concurrent_readers_zero_503_during_slow_projection_and_swap(env, monkeypatch):
    engine, _session_factory, backend, _read_client, app = env
    _seed_catalog(engine, backend, count=5, index_name="kifu-search-g1")

    projection_entered = threading.Event()
    release_projection = threading.Event()
    bulk_entered = threading.Event()
    release_bulk = threading.Event()

    orig_project = search_sync._project_actions

    def slow_project(conn, scope):
        projection_entered.set()
        assert release_projection.wait(timeout=5.0), "projection gate timed out"
        return orig_project(conn, scope)

    monkeypatch.setattr(search_sync, "_project_actions", slow_project)

    def sync_hook(method, path, _params, _body):
        if method == "POST" and path.endswith("/_bulk") and "kifu-search-g1" not in path:
            bulk_entered.set()
            assert release_bulk.wait(timeout=5.0), "bulk gate timed out"

    backend.sync_hook = sync_hook

    def run_writer():
        with name_batch._locked_write(engine, search_operation=("sync_ids", {"album_ids": [5]})) as conn:
            conn.execute(
                KifuPlayerName.__table__.update()
                .where(KifuPlayerName.player_id == 1, KifuPlayerName.lang == "cn")
                .values(display_name="王星昊-新")
            )
            conn.execute(
                KifuNameResearchEvidence.__table__.update()
                .where(KifuNameResearchEvidence.player_id == 1, KifuNameResearchEvidence.lang == "cn")
                .values(candidate_name="王星昊-新")
            )

    observations = []
    writer_done = False

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as http:

        async def blast_wave():
            requests_to_send = [
                ("all", http.get("/api/v1/kifu/albums", params={"page": 1, "page_size": 3, "lang": "cn"})),
                ("empty_q", http.get("/api/v1/kifu/albums", params={"q": "", "page": 1, "page_size": 3, "lang": "cn"})),
                (
                    "name",
                    http.get("/api/v1/kifu/albums", params={"q": "王星昊", "page": 1, "page_size": 3, "lang": "cn"}),
                ),
                (
                    "player",
                    http.get("/api/v1/kifu/albums", params={"player_id": 1, "page": 1, "page_size": 3, "lang": "cn"}),
                ),
                ("ready", http.get("/api/v1/kifu/search-ready")),
            ]
            responses = await asyncio.gather(*(req for _, req in requests_to_send))
            for (kind, _), resp in zip(requests_to_send, responses):
                observations.append((kind, resp.status_code, resp.json()))

        async def reader_loop():
            while not writer_done:
                await blast_wave()
                await asyncio.sleep(0.005)
            # Final post-swap wave
            await blast_wave()
            await blast_wave()

        reader_task = asyncio.create_task(reader_loop())
        try:
            # Wait for pre-swap reads, then launch writer
            await asyncio.sleep(0.03)
            writer_task = asyncio.create_task(asyncio.to_thread(run_writer))

            # Pause writer in slow _project_actions while readers blast PG-committed state
            assert await asyncio.to_thread(projection_entered.wait, 5.0)
            for _ in range(3):
                await blast_wave()
            release_projection.set()

            # Pause writer in slow _bulk while readers keep blasting
            assert await asyncio.to_thread(bulk_entered.wait, 5.0)
            for _ in range(3):
                await blast_wave()
            release_bulk.set()

            await writer_task
            writer_done = True
            await reader_task
        finally:
            release_projection.set()
            release_bulk.set()

    assert observations, "expected reader observations"
    statuses = [status for _, status, _ in observations]
    assert all(status == 200 for status in statuses), f"unexpected non-200 statuses: {statuses}"

    list_obs = [(kind, body) for kind, _, body in observations if kind in {"all", "empty_q", "name", "player"}]
    ready_obs = [body for kind, _, body in observations if kind == "ready"]

    seen_pre_swap = False
    seen_post_swap = False
    for kind, body in list_obs:
        assert body["preview"] is not None
        assert body["preview"]["id"] == 5
        top_name = body["items"][0]["display_player_black"]
        assert body["preview"]["display_player_black"] == top_name
        assert top_name in {"王星昊", "王星昊-新"}, f"unexpected name for {kind}: {top_name}"
        if top_name == "王星昊":
            seen_pre_swap = True
        else:
            seen_post_swap = True

    epochs = [body["sync_state"]["epoch"] for body in ready_obs]
    assert epochs[0] == 1
    assert epochs[-1] == 2
    assert epochs == sorted(epochs)
    assert all(body["kifu_search_ready"] is True and body["ready"] is True for body in ready_obs)
    assert seen_pre_swap and seen_post_swap


@pytest.mark.asyncio
async def test_visibility_hiding_dedup_before_swap_and_on_bulk_failure_still_returns_200(env, monkeypatch):
    engine, _session_factory, backend, _read_client, app = env
    _seed_catalog(engine, backend, count=6, index_name="kifu-search-g1")

    projection_paused = threading.Event()
    release_projection = threading.Event()
    pause_next_projection = True
    orig_project = search_sync._project_actions

    def gated_project(conn, scope):
        nonlocal pause_next_projection
        if pause_next_projection:
            pause_next_projection = False
            projection_paused.set()
            assert release_projection.wait(timeout=5.0), "projection release timed out"
        return orig_project(conn, scope)

    monkeypatch.setattr(search_sync, "_project_actions", gated_project)

    def hide_and_dedup_page1():
        with name_batch._locked_write(engine, search_operation=("sync_ids", {"album_ids": [6, 5]})) as conn:
            conn.execute(KifuAlbum.__table__.update().where(KifuAlbum.id == 6).values(list_hidden_reason="review"))
            conn.execute(KifuAlbum.__table__.update().where(KifuAlbum.id == 5).values(duplicate_of_id=4))

    writer_task = asyncio.create_task(asyncio.to_thread(hide_and_dedup_page1))
    try:
        assert await asyncio.to_thread(projection_paused.wait, 5.0)
        assert backend.resolve_aliases() == ["kifu-search-g1"]

        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as http:
            # Blue projection is paused; PG already hid album 6 & deduped album 5 on Page 1.
            resp_stale_green = await http.get("/api/v1/kifu/albums", params={"page": 1, "page_size": 3, "lang": "cn"})
            assert resp_stale_green.status_code == 200
            data_green = resp_stale_green.json()
            assert [item["id"] for item in data_green["items"]] == [4, 3, 2]
            assert data_green["total"] == 4
            assert data_green["page_size"] == 3
            assert data_green["preview"]["id"] == 4

            release_projection.set()
            await writer_task

            # Now blue (epoch=2) is active; clean read serves 200 with zero retries.
            g2_index = backend.resolve_aliases()[0]
            assert g2_index != "kifu-search-g1"
            req_before = len(backend.requests)
            resp_g2 = await http.get("/api/v1/kifu/albums", params={"page": 1, "page_size": 3, "lang": "cn"})
            assert resp_g2.status_code == 200
            assert resp_g2.json()["total"] == 4
            assert [item["id"] for item in resp_g2.json()["items"]] == [4, 3, 2]
            new_paths = [path for _, path, _, _ in backend.requests[req_before:]]
            assert [p.rsplit("/", 1)[-1] for p in new_paths] == ["_mget", "_search", "sync-state"]

            # Next writer hides album 4 on Page 1 while ES bulk fails -> alias stays on g2 (stale!).
            backend.fail_bulk = True
            with pytest.raises(search_sync.SearchIndexPending):
                with name_batch._locked_write(engine, search_operation=("sync_ids", {"album_ids": [4]})) as conn:
                    conn.execute(
                        KifuAlbum.__table__.update().where(KifuAlbum.id == 4).values(list_hidden_reason="quality")
                    )
            assert backend.resolve_aliases() == [g2_index]

            backend.fail_bulk = False
            resp_after_bulk_fail = await http.get(
                "/api/v1/kifu/albums", params={"page": 1, "page_size": 3, "lang": "cn"}
            )
            assert resp_after_bulk_fail.status_code == 200
            data_after_fail = resp_after_bulk_fail.json()
            assert [item["id"] for item in data_after_fail["items"]] == [3, 2, 1]
            assert data_after_fail["total"] == 3
            assert data_after_fail["preview"]["id"] == 3

            # Recover pending activates g3 cleanly and reader serves 200 with 0 retries.
            recovered = await asyncio.to_thread(search_sync.recover_pending, engine)
            assert recovered == {"status": "ready", "epoch": 3}
            g3_index = backend.resolve_aliases()[0]
            assert g3_index not in {"kifu-search-g1", g2_index}

            req_clean = len(backend.requests)
            resp_clean = await http.get("/api/v1/kifu/albums", params={"page": 1, "page_size": 3, "lang": "cn"})
            assert resp_clean.status_code == 200
            assert [item["id"] for item in resp_clean.json()["items"]] == [3, 2, 1]
            assert resp_clean.json()["total"] == 3
            assert resp_clean.json()["preview"]["id"] == 3
            clean_ops = [path.rsplit("/", 1)[-1] for _, path, _, _ in backend.requests[req_clean:]]
            assert clean_ops == ["_mget", "_search", "sync-state"]
    finally:
        release_projection.set()
        if not writer_task.done():
            await writer_task


@pytest.mark.asyncio
async def test_visibility_reconciliation_alias_switch_deleted_and_fail_closed_bounds(env, monkeypatch):
    from fastapi import HTTPException

    engine, session_factory, backend, read_client, app = env
    _seed_catalog(engine, backend, count=8, index_name="kifu-search-g1")

    # 1. Alias switches between SearchStalePage and retry mget -> clears excluded_ids & queries blue without must_not
    with Session(engine) as db:
        db.get(KifuAlbum, 8).list_hidden_reason = "hidden"
        db.commit()

    mget_calls = 0
    retry_mget_reached = asyncio.Event()
    release_retry_mget = asyncio.Event()

    async def pause_on_second_mget(method, path, _params, _body):
        nonlocal mget_calls
        if method == "POST" and path.endswith("/_mget"):
            mget_calls += 1
            if mget_calls == 2:
                retry_mget_reached.set()
                await asyncio.wait_for(release_retry_mget.wait(), timeout=5.0)

    backend.async_hook = pause_on_second_mget
    reader_task = asyncio.create_task(
        kifu.read_album_page_elasticsearch(read_client, session_factory, page=1, page_size=3, lang="cn")
    )
    try:
        done, _ = await asyncio.wait(
            {asyncio.create_task(retry_mget_reached.wait()), reader_task},
            timeout=5.0,
            return_when=asyncio.FIRST_COMPLETED,
        )
        assert retry_mget_reached.is_set(), "reader did not attempt reconciliation mget"
        await asyncio.to_thread(search_sync.sync_ids, engine, [8])
        g2_index = backend.resolve_aliases()[0]
        assert g2_index != "kifu-search-g1"
        release_retry_mget.set()
        res = await reader_task
    finally:
        release_retry_mget.set()
        backend.async_hook = None
        if not reader_task.done():
            reader_task.cancel()
            await asyncio.gather(reader_task, return_exceptions=True)

    assert [item.id for item in res.items] == [7, 6, 5]
    assert res.total == 7
    g2_searches = [
        body for method, path, _, body in backend.requests if method == "POST" and path == f"/{g2_index}/_search"
    ]
    assert g2_searches and "must_not" not in g2_searches[-1]["query"]["bool"]

    # 2. PG deletion (ident not in records) reconciles cleanly without 503
    with Session(engine) as db:
        db.delete(db.get(KifuAlbum, 7))
        db.commit()

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as http:
        resp_deleted = await http.get("/api/v1/kifu/albums", params={"page": 1, "page_size": 3, "lang": "cn"})
        assert resp_deleted.status_code == 200
        assert [item["id"] for item in resp_deleted.json()["items"]] == [6, 5, 4]
        assert resp_deleted.json()["total"] == 6

    # 3. Fail-closed after 2 retries (3rd attempt still hits SearchStalePage -> HTTP 503)
    search_attempts = 0

    async def hide_before_each_search(method, path, _params, _body):
        nonlocal search_attempts
        if method == "POST" and path.endswith("/_search"):
            search_attempts += 1
            victim = 7 - search_attempts  # hides 6 on try 1, 5 on try 2, 4 on try 3
            with Session(engine) as db:
                row = db.get(KifuAlbum, victim)
                if row is not None:
                    row.list_hidden_reason = "cascading_hide"
                    db.commit()

    backend.async_hook = hide_before_each_search
    with pytest.raises(HTTPException) as exc_info:
        await kifu.read_album_page_elasticsearch(read_client, session_factory, page=1, page_size=1, lang="cn")
    backend.async_hook = None
    assert exc_info.value.status_code == 503
    assert search_attempts == 3

    # 4. Fail-closed on empty stale_ids and on no-progress (same stale_ids returned twice)
    monkeypatch.setattr(
        kifu,
        "_enrich_elasticsearch_page",
        lambda *args, **kwargs: (_ for _ in ()).throw(kifu.SearchStalePage("empty", ())),
    )
    with pytest.raises(HTTPException) as empty_exc:
        await kifu.read_album_page_elasticsearch(read_client, session_factory, page=1, page_size=1, lang="cn")
    assert empty_exc.value.status_code == 503

    calls = 0

    def repeat_stale(*args, **kwargs):
        nonlocal calls
        calls += 1
        raise kifu.SearchStalePage("stuck", (3,))

    monkeypatch.setattr(kifu, "_enrich_elasticsearch_page", repeat_stale)
    with pytest.raises(HTTPException) as stuck_exc:
        await kifu.read_album_page_elasticsearch(read_client, session_factory, page=1, page_size=1, lang="cn")
    assert stuck_exc.value.status_code == 503
    assert calls == 2


@pytest.mark.asyncio
async def test_inflight_reader_spanning_multiple_swaps_completes_200_via_drain_guard(env, monkeypatch):
    engine, _session_factory, backend, _read_client, app = env
    _seed_catalog(engine, backend, count=4, index_name="kifu-search-g1")
    monkeypatch.setenv("KIFU_ES_RETAIN_PREVIOUS_INDICES", "1")
    monkeypatch.setenv("KIFU_ES_INDEX_DRAIN_SECONDS", "5.0")

    search_paused = asyncio.Event()
    release_search = asyncio.Event()
    final_get_paused = asyncio.Event()
    release_final_get = asyncio.Event()

    async def reader_pauses(method, path, _params, _body):
        if method == "POST" and path == "/kifu-search-g1/_search":
            search_paused.set()
            await asyncio.wait_for(release_search.wait(), timeout=5.0)
        elif method == "GET" and path == "/kifu-search-g1/_doc/sync-state":
            final_get_paused.set()
            await asyncio.wait_for(release_final_get.wait(), timeout=5.0)

    backend.async_hook = reader_pauses

    drain_sleep_entered = threading.Event()
    release_drain_sleep = threading.Event()
    observed_sleeps = []
    clock = [time.time()]
    monkeypatch.setattr(search_sync, "time", lambda: clock[0])

    def gated_drain_sleep(seconds):
        observed_sleeps.append(seconds)
        drain_sleep_entered.set()
        assert release_drain_sleep.wait(timeout=5.0), "drain sleep release timed out"
        clock[0] += seconds

    monkeypatch.setattr(search_sync, "sleep", gated_drain_sleep)

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as http:
        inflight_task = asyncio.create_task(
            http.get("/api/v1/kifu/albums", params={"page": 1, "page_size": 3, "lang": "cn"})
        )
        try:
            # Pause 1: after mget on g1, before POST /kifu-search-g1/_search -> run swap g1 -> g2
            await asyncio.wait_for(search_paused.wait(), timeout=5.0)
            await asyncio.to_thread(search_sync.sync_ids, engine, [])
            g2_index = backend.resolve_aliases()[0]
            assert g2_index != "kifu-search-g1"
            assert "kifu-search-g1" in backend.indices

            # Resume into search + PG enrichment, pause right before final GET /kifu-search-g1/_doc/sync-state
            release_search.set()
            await asyncio.wait_for(final_get_paused.wait(), timeout=5.0)

            # Run swap g2 -> g3; drain guard pauses BEFORE deleting g1 while g3 is ALREADY active!
            swap2_task = asyncio.create_task(asyncio.to_thread(search_sync.sync_ids, engine, []))
            assert await asyncio.to_thread(drain_sleep_entered.wait, 5.0)
            g3_index = backend.resolve_aliases()[0]
            assert g3_index not in {"kifu-search-g1", g2_index}
            assert "kifu-search-g1" in backend.indices

            # Release in-flight reader's final sync-state check BEFORE drain finishes
            release_final_get.set()
            response = await inflight_task
            assert response.status_code == 200
            body = response.json()
            assert [item["id"] for item in body["items"]] == [4, 3, 2]
            assert body["preview"]["id"] == 4

            # Complete drain sleep and confirm g1 is now pruned while g2 (retained) and g3 (active) remain
            release_drain_sleep.set()
            await swap2_task
        finally:
            release_search.set()
            release_final_get.set()
            release_drain_sleep.set()
            backend.async_hook = None

    assert observed_sleeps and all(0.0 < secs <= 5.0 for secs in observed_sleeps)
    assert "kifu-search-g1" not in backend.indices
    assert g2_index in backend.indices
    assert g3_index in backend.indices
    req_paths = [(method, path) for method, path, _, _ in backend.requests]
    final_get_pos = req_paths.index(("GET", "/kifu-search-g1/_doc/sync-state"))
    delete_g1_pos = req_paths.index(("DELETE", "/kifu-search-g1"))
    assert final_get_pos < delete_g1_pos


@pytest.mark.asyncio
async def test_repeated_swaps_prune_obsolete_indices_and_never_touch_foreign_indices(env):
    engine, _session_factory, backend, _read_client, app = env
    _seed_catalog(engine, backend, count=4, index_name="kifu-search-g1")
    foreign_index = "smartbox-chess-kifu-search-g9"
    backend.seed_index(foreign_index, {"chess:1": {"doc_kind": "chess", "title": "foreign"}}, aliases={})

    idx_chain = ["kifu-search-g1"]
    for swap_no in range(1, 4):
        with name_batch._locked_write(engine, search_operation=("sync_ids", {"album_ids": [1, 2, 3, 4]})) as conn:
            conn.execute(
                KifuPlayerName.__table__.update()
                .where(KifuPlayerName.player_id == 1, KifuPlayerName.lang == "cn")
                .values(display_name=f"王星昊-v{swap_no}")
            )
            conn.execute(
                KifuNameResearchEvidence.__table__.update()
                .where(KifuNameResearchEvidence.player_id == 1, KifuNameResearchEvidence.lang == "cn")
                .values(candidate_name=f"王星昊-v{swap_no}")
            )
        idx_chain.append(backend.resolve_aliases()[0])

    g1, g2, g3, g4 = idx_chain
    assert len(set(idx_chain)) == 4
    assert len(backend.alias_post_bodies) == 3
    for prev_idx, next_idx, post_body in zip(idx_chain, idx_chain[1:], backend.alias_post_bodies):
        assert post_body == {
            "actions": [
                {"remove": {"index": prev_idx, "alias": "kifu-search", "must_exist": True}},
                {"add": {"index": next_idx, "alias": "kifu-search"}},
            ]
        }

    assert g1 not in backend.indices
    assert g2 not in backend.indices
    assert g3 in backend.indices
    assert g4 in backend.indices
    assert backend.resolve_aliases() == [g4]
    assert foreign_index in backend.indices
    assert backend.indices[foreign_index]["docs"] == {"chess:1": {"doc_kind": "chess", "title": "foreign"}}
    assert not any(foreign_index in path for _, path, _, _ in backend.requests)

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as http:
        ready = await http.get("/api/v1/kifu/search-ready")
        assert ready.status_code == 200
        assert ready.json()["sync_state"]["epoch"] == 4
        assert ready.json()["index"] == g4

        listing = await http.get("/api/v1/kifu/albums", params={"page": 1, "page_size": 3, "lang": "cn"})
        assert listing.status_code == 200
        assert listing.json()["items"][0]["display_player_black"] == "王星昊-v3"


@pytest.mark.asyncio
async def test_pre_offset_duplicate_of_id_shared_view_across_pages(env):
    engine, _session_factory, backend, _read_client, app = env
    _seed_catalog(engine, backend, count=7, index_name="kifu-search-g1")
    # Run one real sync_ids so active green has diagnostics.verification.duplicate_ids_sha256
    await asyncio.to_thread(search_sync.sync_ids, engine, [])
    green_idx = backend.resolve_aliases()[0]
    assert "duplicate_ids_sha256" in backend.indices[green_idx]["docs"]["sync-state"]["diagnostics"]["verification"]

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as http:
        # 1. Off-page duplicate (album 1 on Page 4) in PG while green is stale -> Page 1 total matches PG (total=6)
        with Session(engine) as db:
            db.get(KifuAlbum, 1).duplicate_of_id = 7
            db.commit()

        p1 = await http.get("/api/v1/kifu/albums", params={"page": 1, "page_size": 2, "lang": "cn"})
        p3 = await http.get("/api/v1/kifu/albums", params={"page": 3, "page_size": 2, "lang": "cn"})
        p4 = await http.get("/api/v1/kifu/albums", params={"page": 4, "page_size": 2, "lang": "cn"})
        assert p1.status_code == 200 and p3.status_code == 200 and p4.status_code == 200
        assert p1.json()["total"] == 6
        assert [i["id"] for i in p1.json()["items"]] == [7, 6]
        assert p3.json()["total"] == 6
        assert [i["id"] for i in p3.json()["items"]] == [3, 2]
        assert p4.json()["total"] == 6
        assert p4.json()["items"] == []

        # 2. Top-hit duplicate (album 7 on Page 1) -> Page 1 [6, 5] & Page 2 [4, 3] share total=5, zero overlap
        with Session(engine) as db:
            db.get(KifuAlbum, 7).duplicate_of_id = 6
            db.commit()

        page1 = await http.get("/api/v1/kifu/albums", params={"page": 1, "page_size": 2, "lang": "cn"})
        page2 = await http.get("/api/v1/kifu/albums", params={"page": 2, "page_size": 2, "lang": "cn"})
        page3 = await http.get("/api/v1/kifu/albums", params={"page": 3, "page_size": 2, "lang": "cn"})
        assert page1.status_code == 200 and page2.status_code == 200 and page3.status_code == 200
        ids1 = [i["id"] for i in page1.json()["items"]]
        ids2 = [i["id"] for i in page2.json()["items"]]
        ids3 = [i["id"] for i in page3.json()["items"]]
        assert ids1 == [6, 5] and page1.json()["total"] == 5
        assert ids2 == [4, 3] and page2.json()["total"] == 5
        assert ids3 == [2] and page3.json()["total"] == 5
        assert set(ids1).isdisjoint(ids2)


@pytest.mark.asyncio
async def test_revoked_public_player_id_returns_empty_200_before_swap(env):
    engine, _session_factory, backend, _read_client, app = env
    _seed_catalog(engine, backend, count=4, index_name="kifu-search-g1")
    await asyncio.to_thread(search_sync.sync_ids, engine, [])

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as http:
        before = await http.get("/api/v1/kifu/albums", params={"player_id": 1, "page": 1, "page_size": 5, "lang": "cn"})
        assert before.status_code == 200
        assert before.json()["total"] == 4

        # Revoke player 1 qualification in PG while ES still holds public_player:1
        with Session(engine) as db:
            for row in db.query(KifuPlayerName).filter(KifuPlayerName.player_id == 1).all():
                row.decision_kind = "hidden"
            db.commit()

        after = await http.get("/api/v1/kifu/albums", params={"player_id": 1, "page": 1, "page_size": 5, "lang": "cn"})
        assert after.status_code == 200
        assert after.json() == {"items": [], "total": 0, "page": 1, "page_size": 5, "preview": None}


@pytest.mark.asyncio
async def test_pruned_index_404_restarts_onto_active_alias_and_returns_200(env, monkeypatch):
    engine, _session_factory, backend, _read_client, app = env
    _seed_catalog(engine, backend, count=4, index_name="kifu-search-g1")
    monkeypatch.setenv("KIFU_ES_RETAIN_PREVIOUS_INDICES", "0")
    monkeypatch.setenv("KIFU_ES_INDEX_DRAIN_SECONDS", "0")

    # 1. Index pruned (404) right before final GET /{index}/_doc/sync-state -> restarts onto g2 and returns 200
    final_get_paused = asyncio.Event()
    release_final_get = asyncio.Event()

    async def pause_before_final_get(method, path, _params, _body):
        if method == "GET" and path == "/kifu-search-g1/_doc/sync-state":
            final_get_paused.set()
            await asyncio.wait_for(release_final_get.wait(), timeout=5.0)

    backend.async_hook = pause_before_final_get
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as http:
        req1 = asyncio.create_task(http.get("/api/v1/kifu/albums", params={"page": 1, "page_size": 3, "lang": "cn"}))
        try:
            await asyncio.wait_for(final_get_paused.wait(), timeout=5.0)
            await asyncio.to_thread(search_sync.sync_ids, engine, [])
            g2_index = backend.resolve_aliases()[0]
            assert "kifu-search-g1" not in backend.indices
            assert g2_index != "kifu-search-g1"
            release_final_get.set()
            resp1 = await req1
            assert resp1.status_code == 200
            assert [item["id"] for item in resp1.json()["items"]] == [4, 3, 2]
        finally:
            release_final_get.set()
            backend.async_hook = None
            if not req1.done():
                req1.cancel()
                await asyncio.gather(req1, return_exceptions=True)

    # 2. Index pruned (404) right before POST /{g2}/_search -> restarts onto g3 and returns 200
    search_paused = asyncio.Event()
    release_search = asyncio.Event()

    async def pause_before_search(method, path, _params, _body):
        if method == "POST" and path == f"/{g2_index}/_search":
            search_paused.set()
            await asyncio.wait_for(release_search.wait(), timeout=5.0)

    backend.async_hook = pause_before_search
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as http:
        req2 = asyncio.create_task(http.get("/api/v1/kifu/albums", params={"page": 1, "page_size": 3, "lang": "cn"}))
        try:
            await asyncio.wait_for(search_paused.wait(), timeout=5.0)
            await asyncio.to_thread(search_sync.sync_ids, engine, [])
            g3_index = backend.resolve_aliases()[0]
            assert g2_index not in backend.indices
            assert g3_index != g2_index
            release_search.set()
            resp2 = await req2
            assert resp2.status_code == 200
            assert [item["id"] for item in resp2.json()["items"]] == [4, 3, 2]
        finally:
            release_search.set()
            backend.async_hook = None
            if not req2.done():
                req2.cancel()
                await asyncio.gather(req2, return_exceptions=True)

    # 3. Repeated 404 after already restarting once MUST fail closed with 503
    pause_g3_search = asyncio.Event()
    release_g3_search = asyncio.Event()
    pause_g4_search = asyncio.Event()
    release_g4_search = asyncio.Event()

    async def double_prune_hook(method, path, _params, _body):
        if method == "POST" and path == f"/{g3_index}/_search":
            pause_g3_search.set()
            await asyncio.wait_for(release_g3_search.wait(), timeout=5.0)
        elif method == "POST" and path.endswith("/_search") and path != f"/{g3_index}/_search":
            pause_g4_search.set()
            await asyncio.wait_for(release_g4_search.wait(), timeout=5.0)

    backend.async_hook = double_prune_hook
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as http:
        req3 = asyncio.create_task(http.get("/api/v1/kifu/albums", params={"page": 1, "page_size": 3, "lang": "cn"}))
        try:
            await asyncio.wait_for(pause_g3_search.wait(), timeout=5.0)
            await asyncio.to_thread(search_sync.sync_ids, engine, [])
            g4_index = backend.resolve_aliases()[0]
            release_g3_search.set()

            await asyncio.wait_for(pause_g4_search.wait(), timeout=5.0)
            await asyncio.to_thread(search_sync.sync_ids, engine, [])
            assert g4_index not in backend.indices
            release_g4_search.set()

            resp3 = await req3
            assert resp3.status_code == 503
        finally:
            release_g3_search.set()
            release_g4_search.set()
            backend.async_hook = None
            if not req3.done():
                req3.cancel()
                await asyncio.gather(req3, return_exceptions=True)


@pytest.mark.asyncio
async def test_pre_excluded_duplicates_exceeding_chunk_size_excludes_all_ids_across_pages(env, monkeypatch):
    engine, _session_factory, backend, _read_client, app = env
    _seed_catalog(engine, backend, count=7, index_name="kifu-search-g1")
    await asyncio.to_thread(search_sync.sync_ids, engine, [])
    monkeypatch.setattr(kifu, "_MAX_PRE_EXCLUDED_DUPLICATES", 2)

    with Session(engine) as db:
        for album_id in (1, 2, 3, 4, 5):
            db.get(KifuAlbum, album_id).duplicate_of_id = 7
        db.commit()

    backend.requests.clear()
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as http:
        resp_p1 = await http.get("/api/v1/kifu/albums", params={"page": 1, "page_size": 1, "lang": "cn"})
        assert resp_p1.status_code == 200
        assert resp_p1.json()["total"] == 2
        assert [item["id"] for item in resp_p1.json()["items"]] == [7]

        resp = await http.get("/api/v1/kifu/albums", params={"page": 1, "page_size": 5, "lang": "cn"})
        assert resp.status_code == 200
        data = resp.json()
        assert data["total"] == 2
        assert [item["id"] for item in data["items"]] == [7, 6]

    search_bodies = [
        body for method, path, _params, body in backend.requests if method == "POST" and path.endswith("/_search")
    ]
    assert len(search_bodies) == 2
    for body in search_bodies:
        assert body["query"]["bool"]["must_not"] == [
            {"terms": {"album_id": [1, 2]}},
            {"terms": {"album_id": [3, 4]}},
            {"terms": {"album_id": [5]}},
        ]
