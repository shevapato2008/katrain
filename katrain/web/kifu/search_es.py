"""Small, bounded Elasticsearch REST boundary shared by readers and publishers.

Credentials are role-specific. The web reader never receives mutation methods that
can succeed; writers have scoped blue-green lifecycle permissions limited to the
configured kifu-search index namespace and zero cluster privileges.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
import ipaddress
import json
import logging
import os
import re
import ssl
from time import sleep
from urllib.parse import quote, urlsplit

import httpx

from katrain.web.kifu.search_documents import SCHEMA_VERSION

logger = logging.getLogger(__name__)

STATE_DOCUMENT_ID = "sync-state"
MAX_BULK_ACTIONS = 500
MAX_BULK_BYTES = 2 * 1024 * 1024
MAX_RESULT_WINDOW = 200000
INDEX_SETTINGS = {
    "number_of_shards": 1,
    "number_of_replicas": 0,
    "max_result_window": MAX_RESULT_WINDOW,
    "refresh_interval": "-1",
    "analysis": {
        "filter": {
            "pinyin_filter": {
                "type": "pinyin",
                "keep_first_letter": True,
                "keep_separate_first_letter": False,
                "keep_full_pinyin": True,
                "keep_joined_full_pinyin": True,
                "keep_none_chinese": True,
                "keep_none_chinese_together": True,
                "keep_original": True,
                "limit_first_letter_length": 16,
                "lowercase": True,
                "trim_whitespace": True,
                "remove_duplicated_term": True,
            },
        },
        "tokenizer": {
            "event_ko_mixed": {
                "type": "nori_tokenizer",
                "decompound_mode": "mixed",
                "user_dictionary_rules": ["삼성화재배 삼성 화재 배"],
            },
            "event_ko_discard": {
                "type": "nori_tokenizer",
                "decompound_mode": "discard",
                "user_dictionary_rules": ["삼성화재배 삼성 화재 배"],
            },
        },
        "analyzer": {
            "event_en": {
                "type": "custom",
                "tokenizer": "standard",
                "filter": ["cjk_width", "lowercase"],
            },
            "event_ko_index": {
                "type": "custom",
                "tokenizer": "event_ko_mixed",
                "filter": ["cjk_width", "nori_part_of_speech", "nori_readingform", "lowercase"],
            },
            "event_ko_query": {
                "type": "custom",
                "tokenizer": "event_ko_discard",
                "filter": ["cjk_width", "nori_part_of_speech", "nori_readingform", "lowercase"],
            },
            "player_pinyin_analyzer": {
                "type": "custom",
                "tokenizer": "keyword",
                "filter": ["pinyin_filter", "lowercase"],
            },
            "text_pinyin_analyzer": {
                "type": "custom",
                "tokenizer": "ik_smart",
                "filter": ["pinyin_filter", "lowercase"],
            },
            "pinyin_search_analyzer": {
                "type": "custom",
                "tokenizer": "standard",
                "filter": ["lowercase"],
            },
        },
    },
}
INDEX_MAPPING = {
    "dynamic": "strict",
    "date_detection": False,
    "properties": {
        **{
            key: {"type": "keyword"}
            for key in (
                "doc_kind",
                "date_sort",
                "player_aliases",
                "event_aliases",
                "provisional_player_names",
                "provisional_event_names",
                "provisional_override_names",
                "term",
                "schema_version",
                "status",
                "operation_type",
                "target_index",
                "operation_kind",
                "index_name",
            )
        },
        **{
            key: {"type": "long"}
            for key in (
                "id",
                "album_id",
                "black_player_id",
                "white_player_id",
                "event_id",
                "selected_event_id",
                "player_id",
                "raw_player_name_ids",
                "raw_event_name_ids",
                "selected_event_name_ids",
                "epoch",
                "album_count",
                "visible_count",
                "classification_count",
            )
        },
        **{key: {"type": "boolean"} for key in ("list_visible", "public", "strict_mode")},
        **{
            key: {"type": "wildcard"}
            for key in ("search_text", "player_black_lower", "player_white_lower", "selected_event_raw_lower")
        },
        "search_text_pinyin": {
            "type": "text",
            "analyzer": "text_pinyin_analyzer",
            "search_analyzer": "pinyin_search_analyzer",
        },
        "display": {
            "type": "object",
            "dynamic": "strict",
            "properties": {
                language: {
                    "type": "object",
                    "dynamic": "strict",
                    "properties": {
                        "player_black": {
                            "type": "keyword",
                            "index": False,
                            "doc_values": False,
                            **(
                                {
                                    "fields": {
                                        "pinyin": {
                                            "type": "text",
                                            "analyzer": "player_pinyin_analyzer",
                                            "search_analyzer": "pinyin_search_analyzer",
                                        }
                                    }
                                }
                                if language in ("cn", "tw")
                                else {}
                            ),
                        },
                        "player_white": {
                            "type": "keyword",
                            "index": False,
                            "doc_values": False,
                            **(
                                {
                                    "fields": {
                                        "pinyin": {
                                            "type": "text",
                                            "analyzer": "player_pinyin_analyzer",
                                            "search_analyzer": "pinyin_search_analyzer",
                                        }
                                    }
                                }
                                if language in ("cn", "tw")
                                else {}
                            ),
                        },
                        "event": {
                            "type": "keyword",
                            "fields": {
                                "words": {"type": "text", "analyzer": analyzer, "search_analyzer": search_analyzer},
                                **(
                                    {
                                        "pinyin": {
                                            "type": "text",
                                            "analyzer": "text_pinyin_analyzer",
                                            "search_analyzer": "pinyin_search_analyzer",
                                        }
                                    }
                                    if language in ("cn", "tw")
                                    else {}
                                ),
                            },
                        },
                    },
                }
                for language, analyzer, search_analyzer in (
                    ("cn", "ik_max_word", "ik_smart"),
                    ("tw", "ik_max_word", "ik_smart"),
                    ("en", "event_en", "event_en"),
                    ("jp", "kuromoji", "kuromoji"),
                    ("ko", "event_ko_index", "event_ko_query"),
                )
            },
        },
        **{
            key: {"type": "object", "enabled": False}
            for key in ("metadata", "classification", "diagnostics", "operation_ref")
        },
    },
}
_INDEX = re.compile(r"^[a-z0-9][a-z0-9._-]{0,254}$")
_TRANSIENT = {429, 502, 503, 504}


class SearchUnavailable(RuntimeError):
    """Search cannot provide a complete, verified result (safe for API logs)."""

    def __init__(self, message, *, status_code=None, transient=False):
        super().__init__(message)
        self.status_code = status_code
        self.transient = transient or status_code in _TRANSIENT


def _index(value):
    if not isinstance(value, str) or not _INDEX.fullmatch(value):
        raise ValueError("invalid Elasticsearch index/alias")
    return quote(value, safe="")


def _id(value):
    if not isinstance(value, str) or not value or len(value.encode("utf-8")) > 512:
        raise ValueError("invalid Elasticsearch document ID")
    return quote(value, safe="")


def _is_truthy_setting(value) -> bool:
    return value is True or (isinstance(value, str) and value.strip().lower() == "true")


def _ensure_shards_acknowledged(value, index, action):
    if value.get("acknowledged") is not True or value.get("shards_acknowledged") is not True:
        error = SearchUnavailable(f"Elasticsearch index {action} was not fully acknowledged")
        error.created_index = index if value.get("acknowledged") is True else None
        raise error


def _server_timeout_arg(client_timeout: float) -> str:
    wait_ms = max(1, min(20000, int(client_timeout * 350)))
    return f"{wait_ms}ms"


@dataclass(frozen=True)
class SearchSettings:
    url: str
    index_alias: str = "kifu-search"
    role: str = "read"
    api_key: str | None = field(default=None, repr=False)
    username: str | None = field(default=None, repr=False)
    password: str | None = field(default=None, repr=False)
    ca_cert: str | None = None
    timeout_seconds: float = 3.0
    writer_timeout_seconds: float = 45.0
    max_connections: int = 32

    def __post_init__(self):
        parsed = urlsplit(self.url)
        if parsed.username or parsed.password or parsed.query or parsed.fragment or parsed.path not in ("", "/"):
            raise ValueError("Elasticsearch URL must contain only scheme, host and port")
        loopback = parsed.hostname == "localhost"
        try:
            loopback = loopback or ipaddress.ip_address(parsed.hostname or "").is_loopback
        except ValueError:
            pass
        if parsed.scheme != "https" and not (parsed.scheme == "http" and loopback):
            raise ValueError("Elasticsearch requires HTTPS (HTTP permitted only on loopback)")
        if not parsed.hostname or self.role not in {"read", "writer", "admin"}:
            raise ValueError("invalid Elasticsearch settings")
        _index(self.index_alias)
        if (
            isinstance(self.timeout_seconds, bool)
            or isinstance(self.writer_timeout_seconds, bool)
            or not (0 < self.timeout_seconds <= 60)
            or not (0 < self.writer_timeout_seconds <= 120)
            or not (1 <= self.max_connections <= 128)
        ):
            raise ValueError("Elasticsearch limits must be finite and bounded")
        if not self.api_key and not (self.username and self.password):
            raise ValueError(f"Elasticsearch {self.role} credentials are required")
        if self.api_key and (self.username or self.password):
            raise ValueError("choose API key or username/password credentials")

    @classmethod
    def from_env(cls, *, role="read"):
        prefix = f"KIFU_ES_{role.upper()}_"
        return cls(
            url=os.environ.get("KIFU_ES_URL", ""),
            index_alias=os.environ.get("KIFU_ES_INDEX_ALIAS", "kifu-search"),
            role=role,
            api_key=os.environ.get(prefix + "API_KEY"),
            username=os.environ.get(prefix + "USERNAME"),
            password=os.environ.get(prefix + "PASSWORD"),
            ca_cert=os.environ.get("KIFU_ES_CA_CERT"),
            timeout_seconds=float(os.environ.get("KIFU_ES_TIMEOUT_SECONDS", "3")),
            writer_timeout_seconds=float(os.environ.get("KIFU_ES_WRITER_TIMEOUT_SECONDS", "45.0")),
            max_connections=int(os.environ.get("KIFU_ES_MAX_CONNECTIONS", "32")),
        )

    def client_options(self):
        context = ssl.create_default_context(cafile=self.ca_cert) if self.ca_cert else ssl.create_default_context()
        return {
            "base_url": self.url.rstrip("/"),
            "verify": context,
            "timeout": httpx.Timeout(self.timeout_seconds),
            "limits": httpx.Limits(
                max_connections=self.max_connections,
                max_keepalive_connections=self.max_connections,
                keepalive_expiry=60,
            ),
            "headers": {"Authorization": "ApiKey " + self.api_key} if self.api_key else {},
            "auth": httpx.BasicAuth(self.username, self.password) if self.username else None,
            "follow_redirects": False,
            "trust_env": False,
        }


def _response(response, *, missing=False):
    try:
        value = response.json()
    except (ValueError, UnicodeError) as error:
        raise SearchUnavailable("Elasticsearch returned invalid JSON") from error
    if not isinstance(value, dict):
        raise SearchUnavailable("Elasticsearch returned invalid object")
    if missing and response.status_code == 404 and value.get("found") is False:
        return value
    if response.is_error or not isinstance(value, dict) or "error" in value:
        raise SearchUnavailable(
            f"Elasticsearch request failed (HTTP {response.status_code})", status_code=response.status_code
        )
    return value


def _mget(value, ids):
    docs = value.get("docs")
    if not isinstance(docs, list) or len(docs) != len(ids):
        raise SearchUnavailable("Elasticsearch returned incomplete mget")
    for requested, doc in zip(ids, docs):
        if (
            not isinstance(doc, dict)
            or "error" in doc
            or doc.get("_id") != requested
            or type(doc.get("found")) is not bool
        ):
            raise SearchUnavailable("Elasticsearch mget item failed")
    return value


def _search(value):
    total = value.get("hits", {}).get("total", {})
    if (
        value.get("timed_out") is not False
        or value.get("_shards", {}).get("failed") != 0
        or not isinstance(total, dict)
        or total.get("relation") != "eq"
        or type(total.get("value")) is not int
        or total["value"] < 0
        or not isinstance(value.get("hits", {}).get("hits"), list)
    ):
        raise SearchUnavailable("Elasticsearch returned incomplete search results")
    return value


def encode_bulk(actions):
    lines = []
    for action in actions:
        if not isinstance(action, Mapping):
            raise TypeError("bulk action must be a mapping")
        operation = action.get("_op_type", "index")
        if operation not in {"index", "delete"}:
            raise ValueError("only index/delete bulk operations are supported")
        _id(action["_id"])
        meta = {"_id": action["_id"]}
        if "_index" in action:
            _index(action["_index"])
            meta["_index"] = action["_index"]
        lines.append(json.dumps({operation: meta}, ensure_ascii=False, separators=(",", ":")))
        if operation == "index":
            lines.append(json.dumps(action["_source"], ensure_ascii=False, separators=(",", ":"), allow_nan=False))
    return ("\n".join(lines) + "\n").encode("utf-8") if lines else b""


def iter_bulk_batches(actions):
    batch, size = [], 0
    for action in actions:
        action_size = len(encode_bulk([action]))
        if action_size > MAX_BULK_BYTES:
            raise ValueError("single document exceeds 2 MiB bulk limit")
        if batch and (len(batch) == MAX_BULK_ACTIONS or size + action_size > MAX_BULK_BYTES):
            yield batch
            batch, size = [], 0
        batch.append(action)
        size += action_size
    if batch:
        yield batch


class ElasticsearchClient:
    def __init__(self, settings: SearchSettings, *, client=None):
        self.settings = settings
        self.client = client or httpx.Client(**settings.client_options())

    def _target(self, index):
        return _index(self.settings.index_alias if index is None else index)

    def _validate_managed_index(self, index):
        if (
            not isinstance(index, str)
            or index == self.settings.index_alias
            or not index.startswith(f"{self.settings.index_alias}-")
        ):
            raise ValueError("lifecycle operations require a concrete managed index")
        return _index(index)

    def _validate_managed_target(self, index, *, allow_none=True):
        if index is None:
            if not allow_none:
                raise ValueError("target index cannot be None")
            target = self.settings.index_alias
        else:
            target = index
        if not isinstance(target, str) or (
            target != self.settings.index_alias and not target.startswith(f"{self.settings.index_alias}-")
        ):
            raise ValueError("target index must be inside the managed index namespace")
        return _index(target)

    def _validate_managed_prefix(self, prefix):
        if prefix is None:
            return _index(f"{self.settings.index_alias}-")
        if not isinstance(prefix, str):
            raise ValueError("index prefix must be a string")
        candidate = prefix[:-1] if prefix.endswith("*") else prefix
        if not candidate.startswith(f"{self.settings.index_alias}-"):
            raise ValueError("index prefix must be inside the managed index namespace")
        return _index(candidate)

    def _lifecycle_timeout(self):
        if self.settings.role in {"writer", "admin"}:
            return self.settings.writer_timeout_seconds
        return self.settings.timeout_seconds

    def request(self, method, path, *, json=None, content=None, params=None, missing=False, timeout=None):
        if self.settings.role == "read" and method.upper() not in {"GET", "HEAD"}:
            if not (method.upper() == "POST" and path.endswith(("/_search", "/_mget"))):
                raise SearchUnavailable("read credentials cannot mutate Elasticsearch")
        effective_timeout = self.settings.timeout_seconds if timeout is None else timeout
        try:
            response = self.client.request(
                method,
                self.settings.url.rstrip("/") + path,
                json=json,
                content=content,
                params=params,
                timeout=effective_timeout,
                headers={"Content-Type": "application/x-ndjson"} if content is not None else None,
            )
        except httpx.HTTPError as error:
            raise SearchUnavailable("Elasticsearch transport unavailable", transient=True) from error
        return _response(response, missing=missing)

    def mget(self, ids, *, index=None):
        ids = list(ids)
        return _mget(self.request("POST", f"/{self._target(index)}/_mget", json={"ids": ids}), ids)

    def get_document(self, id, *, index=None):
        return self.request("GET", f"/{self._target(index)}/_doc/{_id(id)}", missing=True)

    def search(self, body, *, index=None):
        return _search(
            self.request(
                "POST",
                f"/{self._target(index)}/_search",
                json={**body, "track_total_hits": True},
                params={"allow_partial_search_results": "false"},
            )
        )

    def put_document(self, id, body, *, index=None, refresh=False):
        self._writer_or_admin()
        return self.request(
            "PUT",
            f"/{self._validate_managed_target(index)}/_doc/{_id(id)}",
            json=body,
            params={"refresh": "true" if refresh else "false"},
            timeout=self._lifecycle_timeout(),
        )

    def delete_document(self, id, *, index=None):
        self._writer_or_admin()
        return self.request(
            "DELETE",
            f"/{self._validate_managed_target(index)}/_doc/{_id(id)}",
            timeout=self._lifecycle_timeout(),
        )

    def bulk(self, actions, *, index=None, retry_transient=False):
        self._writer_or_admin()
        target = self._validate_managed_target(index)
        pending = list(actions)
        for action in pending:
            if isinstance(action, Mapping) and "_index" in action:
                self._validate_managed_target(action["_index"], allow_none=False)
        body = encode_bulk(pending)
        if len(pending) > MAX_BULK_ACTIONS or len(body) > MAX_BULK_BYTES:
            raise ValueError("bulk exceeds 500 operations or 2 MiB")
        if not pending:
            return {"errors": False, "items": []}
        timeout = self._lifecycle_timeout()
        completed = []
        for attempt in range(3 if retry_transient else 1):
            try:
                payload = body if attempt == 0 else encode_bulk(pending)
                value = self.request("POST", f"/{target}/_bulk", content=payload, timeout=timeout)
            except SearchUnavailable as error:
                if retry_transient and error.transient and attempt < 2:
                    sleep(0.1 * (attempt + 1))
                    continue
                raise
            items = value.get("items")
            if not isinstance(items, list) or len(items) != len(pending):
                raise SearchUnavailable("Elasticsearch returned incomplete bulk results")
            retry = []
            for action, item in zip(pending, items):
                operation = action.get("_op_type", "index")
                if not isinstance(item, dict) or not isinstance(item.get(operation), dict):
                    raise SearchUnavailable("Elasticsearch returned malformed bulk item")
                result = item[operation]
                status = result.get("status")
                if (
                    type(status) is int
                    and "error" not in result
                    and (200 <= status < 300 or (operation == "delete" and status == 404))
                ):
                    completed.append(item)
                elif retry_transient and status in _TRANSIENT and attempt < 2:
                    retry.append(action)
                else:
                    raise SearchUnavailable("Elasticsearch bulk item failed")
            if not retry:
                return {"errors": False, "items": completed}
            pending = retry
            sleep(0.1 * (attempt + 1))
        raise SearchUnavailable("Elasticsearch bulk retry exhausted")

    def refresh(self, *, index=None):
        self._writer_or_admin()
        value = self.request(
            "POST",
            f"/{self._validate_managed_target(index)}/_refresh",
            timeout=self._lifecycle_timeout(),
        )
        if value.get("_shards", {}).get("failed") != 0:
            raise SearchUnavailable("Elasticsearch refresh failed")
        return value

    def count_documents(self, query, *, index=None) -> int:
        self._writer_or_admin()
        value = self.request(
            "POST",
            f"/{self._validate_managed_target(index)}/_count",
            json={"query": query},
            timeout=self._lifecycle_timeout(),
        )
        shards = value.get("_shards")
        count = value.get("count")
        if (
            not isinstance(shards, dict)
            or type(shards.get("failed")) is not int
            or shards["failed"] != 0
            or type(shards.get("successful")) is not int
            or shards["successful"] < 1
            or type(count) is not int
            or count < 0
        ):
            raise SearchUnavailable("Elasticsearch returned incomplete count results")
        return count

    def update_settings(self, settings, *, index=None):
        self._writer_or_admin()
        value = self.request(
            "PUT",
            f"/{self._validate_managed_index(index)}/_settings",
            json={"index": settings},
            timeout=self._lifecycle_timeout(),
        )
        if value.get("acknowledged") is not True:
            raise SearchUnavailable("Elasticsearch settings update was not acknowledged")
        return value

    def resolve_aliases(self, alias=None) -> list[str]:
        target = self._validate_managed_target(alias)
        try:
            value = self.request("GET", f"/_alias/{target}", timeout=self._lifecycle_timeout())
        except SearchUnavailable as error:
            if error.status_code == 404:
                return []
            raise
        names = []
        for name in value:
            _index(name)
            names.append(name)
        return sorted(names)

    def alias_exists(self, alias=None):
        return bool(self.resolve_aliases(alias))

    def resolve_index(self, alias=None):
        targets = self.resolve_aliases(alias)
        if len(targets) != 1:
            raise SearchUnavailable("Elasticsearch alias must name exactly one concrete index")
        return targets[0]

    def list_indices(self, *, prefix=None) -> dict[str, dict]:
        self._writer_or_admin()
        managed_prefix = self._validate_managed_prefix(prefix)
        try:
            value = self.request(
                "GET",
                f"/{managed_prefix}*",
                params={"features": "aliases,settings", "allow_no_indices": "true"},
                timeout=self._lifecycle_timeout(),
            )
        except SearchUnavailable as error:
            if error.status_code == 404:
                return {}
            raise
        for name, entry in value.items():
            _index(name)
            if not name.startswith(f"{self.settings.index_alias}-") or not isinstance(entry, dict):
                raise SearchUnavailable("Elasticsearch returned invalid managed index metadata")
        return value

    def index_settings(self, index) -> dict:
        self._writer_or_admin()
        target = self._validate_managed_index(index)
        value = self.request("GET", f"/{target}/_settings", timeout=self._lifecycle_timeout())
        entry = value.get(index)
        if not isinstance(entry, dict) or not isinstance(entry.get("settings"), dict):
            raise SearchUnavailable("Elasticsearch returned incomplete index settings")
        index_cfg = entry["settings"].get("index", {})
        if not isinstance(index_cfg, dict):
            raise SearchUnavailable("Elasticsearch returned invalid index settings")
        return index_cfg

    def ensure_writable(self, index) -> bool:
        self._writer_or_admin()
        self._validate_managed_index(index)
        cfg = self.index_settings(index)
        blocks = cfg.get("blocks") if isinstance(cfg.get("blocks"), dict) else {}

        def _blocked(name):
            return (
                _is_truthy_setting(blocks.get(name))
                or _is_truthy_setting(cfg.get(f"blocks.{name}"))
                or _is_truthy_setting(cfg.get(f"index.blocks.{name}"))
            )

        if _blocked("read_only") or _blocked("read_only_allow_delete"):
            raise SearchUnavailable(f"Elasticsearch index {index} has a read-only block")
        if not _blocked("write"):
            return False
        self.update_settings({"blocks.write": None}, index=index)
        return True

    def clone_index(self, source, target, *, settings=None) -> dict:
        self._writer_or_admin()
        src = self._validate_managed_index(source)
        dst = self._validate_managed_index(target)
        if source == target:
            raise ValueError("clone source and target must be distinct")
        client_timeout = self._lifecycle_timeout()
        try:
            self.request("GET", f"/{dst}/_alias", timeout=client_timeout)
        except SearchUnavailable as error:
            if error.status_code != 404:
                raise
        else:
            raise SearchUnavailable(f"clone target {target} already exists")

        wait_arg = _server_timeout_arg(client_timeout)
        clone_settings = {
            "index.number_of_replicas": 0,
            "index.blocks.write": None,
            "index.refresh_interval": "-1",
            **(settings or {}),
        }
        clone_succeeded = False
        clone_error = None
        try:
            self.update_settings({"blocks.write": True}, index=source)
            value = self.request(
                "POST",
                f"/{src}/_clone/{dst}",
                json={"settings": clone_settings},
                params={"wait_for_active_shards": "1", "timeout": wait_arg, "master_timeout": wait_arg},
                timeout=client_timeout,
            )
            _ensure_shards_acknowledged(value, target, "clone")
            clone_succeeded = True
            return value
        except BaseException as exc:
            clone_error = exc
            raise
        finally:
            try:
                self.update_settings({"blocks.write": None}, index=source)
            except BaseException as restore_exc:
                if clone_error is None:
                    if clone_succeeded:
                        restore_exc.created_index = target
                    raise
                logger.warning("Failed to clear write block on %s after clone error: %s", source, restore_exc)

    def create_index(self, index):
        self._writer_or_admin()
        target = self._validate_managed_index(index)
        value = self.request(
            "PUT",
            f"/{target}",
            json={"settings": INDEX_SETTINGS, "mappings": INDEX_MAPPING},
            timeout=self._lifecycle_timeout(),
        )
        _ensure_shards_acknowledged(value, index, "creation")
        return value

    def activate(self, index, *, previous=None):
        self._writer_or_admin()
        self._validate_managed_index(index)
        current = self.resolve_aliases()
        for target in current:
            self._validate_managed_index(target)
        if previous is not None and current != [previous]:
            raise SearchUnavailable("Elasticsearch alias changed before activation")
        actions = [
            {"remove": {"index": target, "alias": self.settings.index_alias, "must_exist": True}} for target in current
        ]
        actions.append({"add": {"index": index, "alias": self.settings.index_alias}})
        timeout = self._lifecycle_timeout()
        wait_arg = _server_timeout_arg(timeout)
        value = self.request(
            "POST",
            "/_aliases",
            json={"actions": actions},
            params={"timeout": wait_arg, "master_timeout": wait_arg},
            timeout=timeout,
        )
        if value.get("acknowledged") is not True or value.get("errors"):
            raise SearchUnavailable("Elasticsearch alias activation was not acknowledged")
        return value

    def delete_index(self, index):
        self._writer_or_admin()
        target = self._validate_managed_index(index)
        timeout = self._lifecycle_timeout()
        value = self.request("GET", f"/{target}/_alias", timeout=timeout)
        if (
            set(value) != {index}
            or not isinstance(value[index], dict)
            or value[index].get("aliases")
            or index == self.settings.index_alias
        ):
            raise SearchUnavailable("refusing to delete an aliased/non-concrete index")
        recovery = self.request("GET", f"/{target}/_recovery", timeout=timeout)
        if recovery:
            entry = recovery.get(index)
            if not isinstance(entry, dict):
                raise SearchUnavailable("Elasticsearch returned incomplete recovery metadata")
            shards = entry.get("shards", [])
            if not isinstance(shards, list) or any(
                not isinstance(shard, dict) or shard.get("stage") != "DONE" for shard in shards
            ):
                raise SearchUnavailable("candidate has an active recovery")
        if self.settings.role == "admin":
            tasks = self.request("GET", "/_tasks", params={"detailed": "true"}, timeout=timeout)
            if any(
                index in json.dumps(task)
                for node in tasks.get("nodes", {}).values()
                for task in node.get("tasks", {}).values()
            ):
                raise SearchUnavailable("candidate has an active task")
        return self.request("DELETE", f"/{target}", timeout=timeout)

    def _writer_or_admin(self):
        if self.settings.role not in {"writer", "admin"}:
            raise SearchUnavailable("index lifecycle requires writer or admin credentials")

    def _admin(self):
        if self.settings.role != "admin":
            raise SearchUnavailable("index administration requires admin credentials")

    def close(self):
        self.client.close()

    def __enter__(self):
        return self

    def __exit__(self, *args):
        self.close()


class AsyncElasticsearchClient:
    """One shared request-lifecycle client; no hot-path retry or index mutation."""

    def __init__(self, settings: SearchSettings, *, client=None):
        if settings.role != "read":
            raise ValueError("async search client requires read credentials")
        self.settings = settings
        self.client = client or httpx.AsyncClient(**settings.client_options())

    async def request(self, method, path, *, json=None, params=None, missing=False):
        if method.upper() not in {"GET", "HEAD"} and not (
            method.upper() == "POST" and path.endswith(("/_search", "/_mget"))
        ):
            raise SearchUnavailable("read credentials cannot mutate Elasticsearch")
        try:
            response = await self.client.request(
                method,
                self.settings.url.rstrip("/") + path,
                json=json,
                params=params,
                timeout=self.settings.timeout_seconds,
            )
        except httpx.HTTPError as error:
            raise SearchUnavailable("Elasticsearch transport unavailable", transient=True) from error
        return _response(response, missing=missing)

    async def mget(self, ids, *, index=None):
        ids = list(ids)
        return _mget(
            await self.request("POST", f"/{_index(index or self.settings.index_alias)}/_mget", json={"ids": ids}), ids
        )

    async def get_document(self, id, *, index=None):
        return await self.request("GET", f"/{_index(index or self.settings.index_alias)}/_doc/{_id(id)}", missing=True)

    async def search(self, body, *, index=None):
        return _search(
            await self.request(
                "POST",
                f"/{_index(index or self.settings.index_alias)}/_search",
                json={**body, "track_total_hits": True},
                params={"allow_partial_search_results": "false"},
            )
        )

    async def aclose(self):
        await self.client.aclose()

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc_val, exc_tb):
        await self.aclose()
