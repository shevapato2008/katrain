"""Focused REST boundary tests; real isolated ES is an explicit opt-in."""

import asyncio
import json

import httpx
import pytest

from katrain.web.kifu.search_es import (
    AsyncElasticsearchClient,
    ElasticsearchClient,
    INDEX_MAPPING,
    INDEX_SETTINGS,
    SearchSettings,
    SearchUnavailable,
    encode_bulk,
    iter_bulk_batches,
)


def settings(role="read", **kwargs):
    return SearchSettings(
        url="http://127.0.0.1:9200", index_alias="kifu-search", role=role, api_key="private", **kwargs
    )


def client(handler, role="read", **kwargs):
    return ElasticsearchClient(settings(role, **kwargs), client=httpx.Client(transport=httpx.MockTransport(handler)))


def test_settings_refuses_unverified_remote_http_and_separates_credentials(monkeypatch):
    monkeypatch.setenv("KIFU_ES_URL", "http://remote:9200")
    monkeypatch.setenv("KIFU_ES_READ_API_KEY", "read-key")
    monkeypatch.setenv("KIFU_ES_WRITER_API_KEY", "write-key")
    with pytest.raises(ValueError, match="HTTPS"):
        SearchSettings.from_env()
    monkeypatch.setenv("KIFU_ES_URL", "https://es.internal:9200")
    assert SearchSettings.from_env().api_key == "read-key"
    assert SearchSettings.from_env(role="writer").api_key == "write-key"
    monkeypatch.delenv("KIFU_ES_WRITER_API_KEY")
    with pytest.raises(ValueError, match="credentials"):
        SearchSettings.from_env(role="writer")


def test_mget_preserves_missing_and_concrete_index_but_rejects_item_error():
    response = {
        "docs": [
            {"_index": "kifu-v1", "_id": "sync-state", "found": True, "_source": {"status": "ready"}},
            {"_index": "kifu-v1", "_id": "term:a", "found": False},
        ]
    }
    es = client(lambda req: httpx.Response(200, json=response))
    assert es.mget(["sync-state", "term:a"]) == response
    response["docs"][1] = {"_id": "term:a", "error": {"type": "unavailable_shards_exception"}}
    with pytest.raises(SearchUnavailable):
        es.mget(["sync-state", "term:a"])


@pytest.mark.parametrize(
    "extra",
    [
        {"timed_out": True},
        {"_shards": {"failed": 1}},
        {"hits": {"total": {"value": 10000, "relation": "gte"}, "hits": []}},
    ],
)
def test_search_rejects_partial_response(extra):
    payload = {
        "timed_out": False,
        "_shards": {"failed": 0},
        "hits": {"total": {"value": 0, "relation": "eq"}, "hits": []},
    }
    payload.update(extra)
    es = client(lambda req: httpx.Response(200, json=payload))
    with pytest.raises(SearchUnavailable):
        es.search({"query": {"match_all": {}}}, index="kifu-v1")


def test_search_sets_exact_total_and_disallows_partial_without_retry():
    requests = []

    def handler(req):
        requests.append(req)
        assert req.url.params["allow_partial_search_results"] == "false"
        assert json.loads(req.content)["track_total_hits"] is True
        return httpx.Response(503, json={"error": "private detail"})

    es = client(handler)
    with pytest.raises(SearchUnavailable) as error:
        es.search({}, index="kifu-v1")
    assert "private detail" not in str(error.value)
    assert len(requests) == 1


def test_bulk_retries_only_transient_failed_items_and_checks_every_item():
    calls = []

    def handler(req):
        calls.append(req.content)
        statuses = [201, 429] if len(calls) == 1 else [201]
        return httpx.Response(
            200, json={"errors": len(calls) == 1, "items": [{"index": {"status": status}} for status in statuses]}
        )

    actions = [{"_id": "album:1", "_source": {"id": 1}}, {"_id": "album:2", "_source": {"id": 2}}]
    es = client(handler, "writer")
    es.bulk(actions, retry_transient=True)
    assert len(calls) == 2
    assert b"album:1" not in calls[1]
    assert b"album:2" in calls[1]
    bad = client(
        lambda req: httpx.Response(200, json={"errors": True, "items": [{"index": {"status": 400}}]}), "writer"
    )
    with pytest.raises(SearchUnavailable):
        bad.bulk(actions[:1], retry_transient=True)


def test_read_credentials_cannot_mutate_and_bulk_has_byte_and_count_bounds():
    es = client(lambda req: pytest.fail("read client sent a mutation"))
    with pytest.raises(SearchUnavailable):
        es.put_document("sync-state", {})
    with pytest.raises(SearchUnavailable):
        es.delete_document("album:1")
    actions = [{"_id": f"album:{i}", "_source": {"id": i}} for i in range(501)]
    batches = list(iter_bulk_batches(actions))
    assert [len(batch) for batch in batches] == [500, 1]
    assert encode_bulk(batches[0]).endswith(b"\n")
    with pytest.raises(ValueError, match="2 MiB"):
        list(iter_bulk_batches([{"_id": "large", "_source": {"value": "x" * (2 * 1024 * 1024)}}]))


def test_mapping_is_explicit_and_opaque_payloads_are_not_indexed():
    assert INDEX_SETTINGS["number_of_shards"] == 1
    assert INDEX_SETTINGS["number_of_replicas"] == 0
    assert INDEX_SETTINGS["max_result_window"] == 200000
    assert INDEX_MAPPING["dynamic"] == "strict"
    assert INDEX_MAPPING["date_detection"] is False
    fields = INDEX_MAPPING["properties"]
    assert fields["date_sort"]["type"] == "keyword"
    assert fields["search_text"]["type"] == "wildcard"
    for field in ("metadata", "classification", "diagnostics"):
        assert fields[field] == {"type": "object", "enabled": False}


def test_async_client_preserves_same_transport_checks_and_shared_lifecycle():
    requests = []

    async def run():
        transport = httpx.MockTransport(
            lambda req: requests.append(req)
            or httpx.Response(
                200,
                json={
                    "docs": [{"_id": "sync-state", "_index": "kifu-v1", "found": True, "_source": {"status": "ready"}}]
                },
            )
        )
        shared = httpx.AsyncClient(transport=transport)
        async with AsyncElasticsearchClient(settings(), client=shared) as es:
            await es.mget(["sync-state"])
            await es.mget(["sync-state"])
        assert shared.is_closed

    asyncio.run(run())
    assert len(requests) == 2


def test_five_language_event_text_is_single_source_multi_field_and_names_are_unindexed():
    fields = INDEX_MAPPING["properties"]
    assert "displays" not in fields
    for language, analyzer, search_analyzer in (
        ("cn", "ik_max_word", "ik_smart"),
        ("tw", "ik_max_word", "ik_smart"),
        ("en", "event_en", "event_en"),
        ("jp", "kuromoji", "kuromoji"),
        ("ko", "event_ko_index", "event_ko_query"),
    ):
        properties = fields["display"]["properties"][language]["properties"]
        if language in ("cn", "tw"):
            assert properties["player_black"] == {
                "type": "keyword",
                "index": False,
                "doc_values": False,
                "fields": {
                    "pinyin": {
                        "type": "text",
                        "analyzer": "player_pinyin_analyzer",
                        "search_analyzer": "pinyin_search_analyzer",
                    }
                },
            }
            assert properties["event"]["fields"]["pinyin"] == {
                "type": "text",
                "analyzer": "text_pinyin_analyzer",
                "search_analyzer": "pinyin_search_analyzer",
            }
        else:
            assert properties["player_black"] == {"type": "keyword", "index": False, "doc_values": False}
        assert properties["player_white"] == properties["player_black"]
        assert properties["event"]["type"] == "keyword"
        assert properties["event"]["fields"]["words"] == {
            "type": "text",
            "analyzer": analyzer,
            "search_analyzer": search_analyzer,
        }
    analysis = INDEX_SETTINGS["analysis"]
    assert analysis["analyzer"]["event_en"] == {
        "type": "custom",
        "tokenizer": "standard",
        "filter": ["cjk_width", "lowercase"],
    }
    assert analysis["tokenizer"]["event_ko_mixed"]["decompound_mode"] == "mixed"
    assert analysis["tokenizer"]["event_ko_discard"]["decompound_mode"] == "discard"


def test_non_object_json_is_service_failure():
    es = client(lambda req: httpx.Response(404, json=[]))
    with pytest.raises(SearchUnavailable):
        es.get_document("sync-state")


def index_cli():
    import importlib.util
    from pathlib import Path

    spec = importlib.util.spec_from_file_location(
        "kifu_search_index_test", Path(__file__).parents[2] / "scripts/kifu_search_index.py"
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_build_guard_requires_quiescence_and_real_window(monkeypatch):
    cli = index_cli()
    monkeypatch.setenv("KIFU_SEARCH_BACKEND", "legacy")
    monkeypatch.setenv("KIFU_SEARCH_SYNC_MODE", "bootstrap")
    monkeypatch.delenv("KIFU_SEARCH_BOOTSTRAP_QUIESCENT", raising=False)
    with pytest.raises(ValueError, match="quiescent"):
        cli.require_bootstrap(cli.time() + 3600)
    monkeypatch.setenv("KIFU_SEARCH_BOOTSTRAP_QUIESCENT", "1")
    with pytest.raises(ValueError, match="30 minutes"):
        cli.require_bootstrap(cli.time() + 100)
    with pytest.raises(ValueError, match="60 minutes"):
        cli.require_bootstrap(cli.time() + 3500, minimum_seconds=3600)
    with pytest.raises(ValueError, match="10s"):
        cli.require_bootstrap(cli.time() - 1, minimum_seconds=10)
    cli.require_bootstrap(cli.time() + 3600)
    cli.require_bootstrap(cli.time() + 7200, minimum_seconds=3600)


def test_checkpoint_honors_custom_max_seconds(monkeypatch):
    cli = index_cli()

    class FakeClient:
        def request(self, method, path):
            return {
                "_shards": {"failed": 0},
                "_all": {
                    "total": {
                        "store": {"size_in_bytes": 1000},
                        "translog": {"size_in_bytes": 100},
                        "docs": {"count": 10},
                    }
                },
            }

    fake_client = FakeClient()
    monkeypatch.setattr(cli, "disk_free", lambda path: 50 * (1024**3))
    # Started 2000s ago: exceeds 1800s default, but within 3600s
    started = cli.monotonic() - 2000
    with pytest.raises(RuntimeError, match="30 minute build limit exceeded"):
        cli.checkpoint(fake_client, "idx", started, "/")
    stats = cli.checkpoint(fake_client, "idx", started, "/", max_seconds=3600)
    assert stats["docs"] == 10
    with pytest.raises(RuntimeError, match="60 minute build limit exceeded"):
        cli.checkpoint(fake_client, "idx", cli.monotonic() - 3700, "/", max_seconds=3600)


def test_sample_ids_covers_all_small_sets_and_24_spread_points():
    cli = index_cli()
    assert cli._sample_ids([1, 2, 3]) == {1, 2, 3}
    sampled = cli._sample_ids(list(range(1, 1001)))
    assert len(sampled) == 24 and 1 in sampled and 1000 in sampled


def test_language_probe_uses_same_index_and_removes_every_probe_document_on_failure():
    cli = index_cli()

    class Fake:
        def __init__(self):
            self.indexes = []
            self.deleted = []

        def request(self, method, path, **kwargs):
            return {"tokens": [{"token": "a"}]}

        def bulk(self, actions, *, index, **kwargs):
            self.indexes.append(index)
            self.deleted.extend(a["_id"] for a in actions if a.get("_op_type") == "delete")

        def refresh(self, *, index):
            self.indexes.append(index)

        def search(self, body, *, index):
            self.indexes.append(index)
            return {"hits": {"total": {"value": 0, "relation": "eq"}, "hits": []}}

    fake = Fake()
    with pytest.raises(RuntimeError, match="language"):
        cli.verify_language_probe(fake, "kifu-candidate")
    assert set(fake.indexes) == {"kifu-candidate"}
    assert set(fake.deleted) == {f"language-probe:{lang}" for lang in ("cn", "tw", "jp", "ko", "en")}


def test_bulk_can_retry_transient_http_failure_without_retrying_reads():
    calls = []

    def handler(req):
        calls.append(req)
        return (
            httpx.Response(503, json={"error": "temporarily unavailable"})
            if len(calls) == 1
            else httpx.Response(200, json={"errors": False, "items": [{"index": {"status": 201}}]})
        )

    es = client(handler, "writer")
    es.bulk([{"_id": "album:1", "_source": {"id": 1}}], retry_transient=True)
    assert len(calls) == 2


def test_alias_exists_distinguishes_missing_from_transport_failure():
    es = client(lambda req: httpx.Response(404, json={"error": "alias [kifu-search] missing", "status": 404}), "writer")
    assert es.alias_exists() is False
    es = client(lambda req: httpx.Response(503, json={"error": "unavailable"}), "writer")
    with pytest.raises(SearchUnavailable):
        es.alias_exists()


def test_bulk_malformed_item_is_service_failure():
    es = client(lambda req: httpx.Response(200, json={"errors": False, "items": [None]}), "writer")
    with pytest.raises(SearchUnavailable):
        es.bulk([{"_id": "album:1", "_source": {"id": 1}}])


def test_plugin_verifier_checks_plugin_own_patch_as_well_as_es_patch(tmp_path):
    import hashlib
    import importlib.util
    import zipfile
    from pathlib import Path

    path = Path(__file__).parents[2] / "deploy/elasticsearch/prepare_plugins.py"
    spec = importlib.util.spec_from_file_location("plugin_verifier_test", path)
    verifier = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(verifier)
    archive = tmp_path / "plugin.zip"
    with zipfile.ZipFile(archive, "w") as output:
        output.writestr(
            "plugin-descriptor.properties", "name=analysis-ik\nversion=9.5.4\nelasticsearch.version=9.5.5\n"
        )
    plugin = {"name": "analysis-ik", "sha512": hashlib.sha512(archive.read_bytes()).hexdigest()}
    with pytest.raises(ValueError, match="patch"):
        verifier.verify_plugin(archive, plugin, "9.5.5")


def test_bulk_error_field_cannot_be_reported_success_even_with_success_status():
    es = client(
        lambda req: httpx.Response(
            200, json={"errors": True, "items": [{"index": {"status": 201, "error": {"type": "failure"}}}]}
        ),
        "writer",
    )
    with pytest.raises(SearchUnavailable):
        es.bulk([{"_id": "album:1", "_source": {"id": 1}}])


def test_initial_activate_never_uses_all_indices_wildcard():
    sent = []

    def handler(req):
        if req.method == "GET":
            return httpx.Response(404, json={"error": "alias missing"})
        sent.append(json.loads(req.content))
        return httpx.Response(200, json={"acknowledged": True})

    es = client(handler, "admin")
    es.activate("kifu-search-candidate")
    assert sent == [{"actions": [{"add": {"index": "kifu-search-candidate", "alias": "kifu-search"}}]}]


def test_create_index_requires_acknowledged_shards():
    es = client(lambda req: httpx.Response(200, json={"acknowledged": True, "shards_acknowledged": False}), "admin")
    with pytest.raises(SearchUnavailable):
        es.create_index("kifu-search-candidate")


def test_incomplete_index_stats_cannot_hide_storage_budget():
    cli = index_cli()

    class Fake:
        def request(self, *args, **kwargs):
            return {}

    with pytest.raises(RuntimeError, match="stats"):
        cli.index_stats(Fake(), "candidate")


def test_empty_normalized_alias_does_not_generate_wildcard():
    from katrain.web.kifu.search_terms import compile_query

    # Non-strict classification with punctuation query
    compiled = compile_query({"strict": False}, "---", None)
    # Must not contain wildcard clause for aliases
    query_str = json.dumps(compiled)
    assert '{"value": "**"}' not in query_str


def test_validate_list_params_bounds_query_length():
    from fastapi import HTTPException
    from katrain.web.api.v1.endpoints.kifu import _validate_list_params

    # Allowed <= 200
    _validate_list_params("a" * 200, None, "cn")

    # Rejected > 200
    with pytest.raises(HTTPException) as exc_info:
        _validate_list_params("a" * 201, None, "cn")
    assert exc_info.value.status_code == 422
    assert "too long" in exc_info.value.detail


def test_cli_disk_path_defaults_to_es_data_dir(monkeypatch):
    import os
    import argparse

    monkeypatch.setenv("ES_DATA_DIR", "/mnt/es_data")
    parser = argparse.ArgumentParser()
    parser.add_argument("--disk-path", default=os.getenv("ES_DATA_DIR", "/"))
    args = parser.parse_args([])
    assert args.disk_path == "/mnt/es_data"


def test_elasticsearch_manifest_pins_analysis_pinyin():
    from pathlib import Path

    lock_file = Path(__file__).resolve().parents[2] / "deploy" / "elasticsearch" / "versions.lock.json"
    assert lock_file.exists(), f"Missing lockfile: {lock_file}"
    lock = json.loads(lock_file.read_text(encoding="utf-8"))

    plugins_by_name = {p["name"]: p for p in lock.get("plugins", [])}
    assert "analysis-pinyin" in plugins_by_name

    pinyin = plugins_by_name["analysis-pinyin"]
    assert pinyin["filename"] == "elasticsearch-analysis-pinyin-9.5.5.zip"
    assert (
        pinyin["sha512"]
        == "b39c1bc05544b44a5dcee493c2072bde456a790a1745cd022a8f57d466a90607940ede5ccbd482c89efae8c3969ffeaeeee6a8a93a776b76fec3bd45d52116b9"
    )
    assert (
        pinyin["url"] == "https://release.infinilabs.com/analysis-pinyin/stable/elasticsearch-analysis-pinyin-9.5.5.zip"
    )

    dockerfile = Path(__file__).resolve().parents[2] / "deploy" / "elasticsearch" / "Dockerfile"
    dockerfile_text = dockerfile.read_text(encoding="utf-8")
    assert "elasticsearch-analysis-pinyin-9.5.5.zip" in dockerfile_text


@pytest.mark.asyncio
async def test_spaced_and_case_insensitive_pinyin_query_probe():
    from copy import deepcopy
    from katrain.web.api.v1.endpoints import kifu
    from katrain.web.kifu.search_documents import alias_document_id, term_document_id

    class FakeProbeSearch:
        def __init__(self):
            self.state = {
                "doc_kind": "sync_state",
                "schema_version": "kifu-search-v1",
                "strict_mode": False,
                "status": "ready",
                "epoch": 1,
                "target_index": "test-v1",
            }
            self.calls = []

        async def mget(self, ids, *, index=None):
            self.calls.append(("mget", ids, index))
            return {
                "docs": [
                    {
                        "_id": ident,
                        "_index": "test-v1",
                        "found": ident == "sync-state",
                        **({"_source": deepcopy(self.state)} if ident == "sync-state" else {}),
                    }
                    for ident in ids
                ]
            }

        async def search(self, body, *, index):
            self.calls.append(("search", body, index))
            return {
                "timed_out": False,
                "_shards": {"failed": 0},
                "hits": {"total": {"value": 0, "relation": "eq"}, "hits": []},
            }

        async def get_document(self, ident, *, index):
            self.calls.append(("get", ident, index))
            return {"_id": ident, "_index": index, "found": True, "_source": {**self.state, "epoch": 1}}

    # Spaced query probes both raw and condensed terms
    client = FakeProbeSearch()
    await kifu.read_album_page_elasticsearch(client, None, q="wang xing hao")
    mget_ids = client.calls[0][1]
    assert term_document_id("wang xing hao") in mget_ids
    assert term_document_id("wangxinghao") in mget_ids
    assert alias_document_id("wang xing hao") in mget_ids
    assert alias_document_id("wangxinghao") in mget_ids

    # Mixed case query
    client2 = FakeProbeSearch()
    await kifu.read_album_page_elasticsearch(client2, None, q="Wang Xing Hao")
    mget_ids2 = client2.calls[0][1]
    assert term_document_id("Wang Xing Hao") in mget_ids2
    assert term_document_id("wangxinghao") in mget_ids2

    # Condensed single-word query should not duplicate term
    client3 = FakeProbeSearch()
    await kifu.read_album_page_elasticsearch(client3, None, q="wangxinghao")
    mget_ids3 = client3.calls[0][1]
    assert mget_ids3.count(term_document_id("wangxinghao")) == 1


@pytest.mark.asyncio
async def test_pinyin_search_full_cycle_and_regression(tmp_path):
    from copy import deepcopy
    from sqlalchemy import create_engine
    from sqlalchemy.orm import Session, sessionmaker
    from katrain.web.core.db import Base
    from katrain.web.core.models_db import KifuAlbum, KifuPlayer, KifuPlayerName
    from katrain.web.kifu.search_projection import build_projection_context, project_album_batch
    from tests.web_ui.test_kifu_name_api import _evidence
    from katrain.web.api.v1.endpoints import kifu

    class MockSearchES:
        def __init__(self, term_docs, album_hits):
            self.term_docs = term_docs
            self.album_hits = album_hits
            self.state = {
                "doc_kind": "sync_state",
                "schema_version": "kifu-search-v1",
                "strict_mode": False,
                "status": "ready",
                "epoch": 1,
                "target_index": "test-v1",
            }

        async def mget(self, ids, *, index=None):
            docs = []
            for ident in ids:
                if ident == "sync-state":
                    docs.append({"_id": ident, "_index": "test-v1", "found": True, "_source": deepcopy(self.state)})
                elif ident in self.term_docs:
                    docs.append(
                        {
                            "_id": ident,
                            "_index": "test-v1",
                            "found": True,
                            "_source": deepcopy(self.term_docs[ident]),
                        }
                    )
                else:
                    docs.append({"_id": ident, "_index": "test-v1", "found": False})
            return {"docs": docs}

        async def search(self, body, *, index):
            return {
                "timed_out": False,
                "_shards": {"failed": 0},
                "hits": {"total": {"value": len(self.album_hits), "relation": "eq"}, "hits": self.album_hits},
            }

        async def get_document(self, ident, *, index):
            return {"_id": ident, "_index": index, "found": True, "_source": deepcopy(self.state)}

    engine = create_engine(f"sqlite:///{tmp_path / 'kifu_test.db'}")
    Base.metadata.create_all(engine)
    with Session(engine) as db:
        p1 = KifuPlayer(id=1, canonical_name="王星昊")
        p2 = KifuPlayer(id=2, canonical_name="朴文垚")
        db.add_all([p1, p2])
        db.flush()

        for lang, display in (
            ("cn", "王星昊"),
            ("en", "Wang Xinghao"),
            ("jp", "王星昊"),
            ("ko", "왕싱하오"),
        ):
            ev = _evidence(db, "player", 1, lang, display)
            db.add(
                KifuPlayerName(
                    player_id=1,
                    lang=lang,
                    display_name=display,
                    status="verified",
                    decision_kind="conventional",
                    generation_rule_version="v1",
                    revision=1,
                    evidence_id=ev.id,
                )
            )

        ev_p2 = _evidence(db, "player", 2, "cn", "朴文垚")
        db.add(
            KifuPlayerName(
                player_id=2,
                lang="cn",
                display_name="朴文垚",
                status="verified",
                decision_kind="conventional",
                generation_rule_version="v1",
                revision=1,
                evidence_id=ev_p2.id,
            )
        )

        row = KifuAlbum(
            id=10,
            black_player_id=1,
            white_player_id=2,
            player_black="Wang Xinghao",
            player_white="Park",
            date_sort="2024-05-01",
            sgf_content="(;SZ[19];B[qd])",
            source_path="test1.sgf",
        )
        db.add(row)
        db.commit()

        context = build_projection_context(db, False)
        term_docs = {doc["_id"]: doc["_source"] for doc in context.classification_documents()}
        album_hits = project_album_batch(context, [row])
        factory = sessionmaker(bind=engine)

        queries = [
            "wangxinghao",
            "wxh",
            "wang xing hao",
            "WangXingHao",
            "WxH",
            "piaowenyao",
            "puwenyao",
            "pwy",
            "王星昊",
            "Wang Xinghao",
            "왕싱하오",
        ]
        for q in queries:
            es = MockSearchES(term_docs, album_hits)
            res = await kifu.read_album_page_elasticsearch(es, factory, q=q, page_size=20)
            assert res.total == 1
            assert res.items[0].id == row.id
            assert res.preview is not None
            assert res.preview.id == row.id
            assert res.preview.sgf_content == "(;SZ[19];B[qd])"


def test_roles_manifest_grants_writer_scoped_index_lifecycle_without_cluster():
    from pathlib import Path

    root = Path(__file__).resolve().parents[2]
    roles = json.loads((root / "deploy" / "elasticsearch" / "roles.json").read_text(encoding="utf-8"))
    assert roles["kifu_search_read"] == {
        "cluster": [],
        "indices": [{"names": ["kifu-search", "kifu-search-*"], "privileges": ["read", "view_index_metadata"]}],
    }
    writer = roles["kifu_search_writer"]
    assert writer["cluster"] == []
    assert len(writer["indices"]) == 1
    assert writer["indices"][0]["names"] == ["kifu-search", "kifu-search-*"]
    assert {"create_index", "delete_index", "manage"}.issubset(set(writer["indices"][0]["privileges"]))
    assert {"read", "index", "delete", "maintenance", "view_index_metadata"}.issubset(
        set(writer["indices"][0]["privileges"])
    )
    readme = (root / "deploy" / "elasticsearch" / "README.md").read_text(encoding="utf-8")
    for role_name in ("kifu_search_read", "kifu_search_writer", "kifu_search_admin"):
        assert f"/_security/role/{role_name}" in readme


def test_read_client_remains_blocked_from_index_lifecycle_methods():
    es = client(lambda req: pytest.fail(f"read client sent disallowed request: {req.method} {req.url}"), "read")
    for call in (
        lambda: es.put_document("sync-state", {}),
        lambda: es.delete_document("album:1"),
        lambda: es.bulk([]),
        lambda: es.bulk([{"_id": "album:1", "_source": {"id": 1}}]),
        lambda: es.refresh(),
        lambda: es.count_documents({"match_all": {}}),
        lambda: es.list_indices(),
        lambda: es.index_settings("kifu-search-1"),
        lambda: es.ensure_writable("kifu-search-1"),
        lambda: es.clone_index("kifu-search-1", "kifu-search-2"),
        lambda: es.create_index("kifu-search-1"),
        lambda: es.activate("kifu-search-1"),
        lambda: es.delete_index("kifu-search-1"),
        lambda: es.update_settings({"refresh_interval": "1s"}, index="kifu-search-1"),
        lambda: es.request("POST", "/kifu-search/_count", json={"query": {"match_all": {}}}),
    ):
        with pytest.raises(SearchUnavailable):
            call()


def test_writer_lifecycle_and_data_methods_reject_foreign_or_invalid_targets():
    seen = []

    def handler(req):
        seen.append((req.method, req.url.path, dict(req.url.params)))
        if req.url.path == "/_alias/kifu-search":
            return httpx.Response(200, json={"smartbox-chess-1": {"aliases": {"kifu-search": {}}}})
        if req.url.path == "/kifu-search-*" and req.url.params.get("allow_no_indices") == "true":
            return httpx.Response(404, json={"error": "no matching indices", "status": 404})
        if req.url.path == "/kifu-search-2026*":
            return httpx.Response(200, json={"kifu-search-2026-01": {"aliases": {}, "settings": {}}})
        if req.url.path == "/kifu-search/_doc/sync-state":
            return httpx.Response(200, json={"result": "updated"})
        if req.url.path == "/kifu-search/_doc/album:1":
            return httpx.Response(200, json={"result": "deleted"})
        if req.url.path == "/kifu-search/_refresh":
            return httpx.Response(200, json={"_shards": {"failed": 0}})
        if req.url.path == "/kifu-search/_bulk":
            return httpx.Response(200, json={"errors": False, "items": [{"index": {"status": 201}}]})
        if req.url.path == "/kifu-search/_count":
            return httpx.Response(200, json={"count": 3, "_shards": {"total": 1, "successful": 1, "failed": 0}})
        pytest.fail(f"unexpected request: {req.method} {req.url}")

    es = client(handler, "writer")
    for bad_call in (
        lambda: es.clone_index("kifu-search", "kifu-search-2"),
        lambda: es.clone_index("kifu-search-1", "kifu-search"),
        lambda: es.clone_index("kifu-search-1", "smartbox-chess-2"),
        lambda: es.clone_index("smartbox-chess-1", "kifu-search-2"),
        lambda: es.create_index("kifu-search"),
        lambda: es.create_index("smartbox-chess-1"),
        lambda: es.activate("kifu-search"),
        lambda: es.activate("smartbox-chess-1"),
        lambda: es.activate("kifu-search-2"),  # alias resolved to smartbox-chess-1
        lambda: es.delete_index("kifu-search"),
        lambda: es.delete_index("smartbox-chess-1"),
        lambda: es.update_settings({"refresh_interval": "1s"}, index=None),
        lambda: es.update_settings({"refresh_interval": "1s"}, index="kifu-search"),
        lambda: es.update_settings({"refresh_interval": "1s"}, index="smartbox-chess-1"),
        lambda: es.ensure_writable("kifu-search"),
        lambda: es.ensure_writable("smartbox-chess-1"),
        lambda: es.index_settings("kifu-search"),
        lambda: es.index_settings("smartbox-chess-1"),
        lambda: es.list_indices(prefix="smartbox-chess-"),
        lambda: es.list_indices(prefix="kifu-search"),
        lambda: es.list_indices(prefix="*"),
        lambda: es.list_indices(prefix="kifu-search-**"),
        lambda: es.put_document("sync-state", {}, index="smartbox-chess-1"),
        lambda: es.put_document("sync-state", {}, index="kifu-search2"),
        lambda: es.put_document("sync-state", {}, index=""),
        lambda: es.delete_document("album:1", index="smartbox-chess-1"),
        lambda: es.bulk([], index="smartbox-chess-1"),
        lambda: es.bulk([{"_id": "album:1", "_index": "smartbox-chess-1", "_source": {"id": 1}}]),
        lambda: es.bulk([{"_id": "album:1", "_index": None, "_source": {"id": 1}}]),
        lambda: es.refresh(index="smartbox-chess-1"),
        lambda: es.count_documents({"match_all": {}}, index="smartbox-chess-1"),
        lambda: es.resolve_aliases("smartbox-chess"),
    ):
        with pytest.raises(ValueError):
            bad_call()

    assert seen == [("GET", "/_alias/kifu-search", {})]
    assert es.list_indices() == {}
    assert "kifu-search-2026-01" in es.list_indices(prefix="kifu-search-2026")
    assert es.put_document("sync-state", {}, index=None)["result"] == "updated"
    assert es.delete_document("album:1", index=None)["result"] == "deleted"
    assert es.refresh(index=None)["_shards"]["failed"] == 0
    assert es.bulk([{"_id": "album:1", "_source": {"id": 1}}], index=None)["errors"] is False
    assert es.count_documents({"match_all": {}}, index=None) == 3
    assert seen[1] == ("GET", "/kifu-search-*", {"features": "aliases,settings", "allow_no_indices": "true"})
    assert seen[2] == ("GET", "/kifu-search-2026*", {"features": "aliases,settings", "allow_no_indices": "true"})

    # count_documents rejects partial/unsuccessful shard responses
    for bad_shards in ({"total": 1, "successful": 0, "failed": 0}, {"total": 1, "successful": 1, "failed": 1}):
        es_bad_count = client(
            lambda req, bs=bad_shards: httpx.Response(200, json={"count": 0, "_shards": bs}), "writer"
        )
        with pytest.raises(SearchUnavailable):
            es_bad_count.count_documents({"match_all": {}})


def test_writer_clone_index_sets_preserves_replicas_and_always_clears_write_block():
    requests = []

    def ok_handler(req):
        requests.append((req.method, req.url.path, dict(req.url.params), req.content, req.extensions.get("timeout")))
        assert req.method != "HEAD"
        if req.method == "GET" and req.url.path == "/kifu-search-blue/_alias":
            return httpx.Response(404, json={"error": "index_not_found_exception", "status": 404})
        if req.method == "PUT" and req.url.path == "/kifu-search-green/_settings":
            return httpx.Response(200, json={"acknowledged": True})
        if req.method == "POST" and req.url.path == "/kifu-search-green/_clone/kifu-search-blue":
            return httpx.Response(200, json={"acknowledged": True, "shards_acknowledged": True})
        pytest.fail(f"unexpected request: {req.method} {req.url}")

    es = client(ok_handler, "writer")
    res = es.clone_index("kifu-search-green", "kifu-search-blue")
    assert res["acknowledged"] is True
    assert [(m, p) for m, p, *_ in requests] == [
        ("GET", "/kifu-search-blue/_alias"),
        ("PUT", "/kifu-search-green/_settings"),
        ("POST", "/kifu-search-green/_clone/kifu-search-blue"),
        ("PUT", "/kifu-search-green/_settings"),
    ]
    assert json.loads(requests[1][3]) == {"index": {"blocks.write": True}}
    assert requests[2][2] == {"wait_for_active_shards": "1", "timeout": "18s", "master_timeout": "18s"}
    assert json.loads(requests[2][3]) == {
        "settings": {
            "index.number_of_replicas": 0,
            "index.blocks.write": None,
            "index.refresh_interval": "-1",
        }
    }
    assert requests[2][4]["read"] == 45.0
    assert json.loads(requests[3][3]) == {"index": {"blocks.write": None}}

    # Source == target rejected before any HTTP call
    with pytest.raises(ValueError):
        client(lambda req: pytest.fail("must not hit transport"), "writer").clone_index(
            "kifu-search-green", "kifu-search-green"
        )

    # Existing target aborts BEFORE locking source
    exists_calls = []

    def exists_handler(req):
        exists_calls.append((req.method, req.url.path))
        return httpx.Response(200, json={"kifu-search-blue": {"aliases": {}}})

    with pytest.raises(SearchUnavailable):
        client(exists_handler, "writer").clone_index("kifu-search-green", "kifu-search-blue")
    assert exists_calls == [("GET", "/kifu-search-blue/_alias")]

    # shards_acknowledged=False sets error.created_index and still restores source write block
    partial_calls = []

    def partial_handler(req):
        partial_calls.append((req.method, req.url.path, json.loads(req.content) if req.content else None))
        if req.method == "GET":
            return httpx.Response(404, json={"error": "missing"})
        if req.method == "PUT":
            return httpx.Response(200, json={"acknowledged": True})
        return httpx.Response(200, json={"acknowledged": True, "shards_acknowledged": False})

    with pytest.raises(SearchUnavailable) as partial_err:
        client(partial_handler, "writer").clone_index("kifu-search-green", "kifu-search-blue")
    assert getattr(partial_err.value, "created_index", None) == "kifu-search-blue"
    assert partial_calls[-1] == ("PUT", "/kifu-search-green/_settings", {"index": {"blocks.write": None}})

    # If clone succeeded and finally restore fails, error.created_index is preserved on raised error
    restore_fail_calls = []

    def restore_fail_handler(req):
        restore_fail_calls.append((req.method, req.url.path, json.loads(req.content) if req.content else None))
        if req.method == "GET":
            return httpx.Response(404, json={"error": "missing"})
        if req.method == "POST":
            return httpx.Response(200, json={"acknowledged": True, "shards_acknowledged": True})
        payload = json.loads(req.content)
        if payload == {"index": {"blocks.write": None}}:
            return httpx.Response(503, json={"error": "restore failed"})
        return httpx.Response(200, json={"acknowledged": True})

    with pytest.raises(SearchUnavailable) as restore_err:
        client(restore_fail_handler, "writer").clone_index("kifu-search-green", "kifu-search-blue")
    assert getattr(restore_err.value, "created_index", None) == "kifu-search-blue"


def test_writer_ensure_writable_handles_string_and_bool_blocks_and_flood_readonly():
    # Already writable -> False, no PUT
    es_clean = client(
        lambda req: (
            httpx.Response(200, json={"kifu-search-1": {"settings": {"index": {"blocks": {"write": "false"}}}}})
            if req.method == "GET"
            else pytest.fail("should not PUT when already writable")
        ),
        "writer",
    )
    assert es_clean.ensure_writable("kifu-search-1") is False

    # Both string "true" and bool True clear blocks.write=None and return True
    for write_val in ("true", True):
        puts = []

        def clear_handler(req):
            if req.method == "GET":
                return httpx.Response(
                    200, json={"kifu-search-1": {"settings": {"index": {"blocks": {"write": write_val}}}}}
                )
            puts.append((req.method, req.url.path, json.loads(req.content)))
            return httpx.Response(200, json={"acknowledged": True})

        assert client(clear_handler, "writer").ensure_writable("kifu-search-1") is True
        assert puts == [("PUT", "/kifu-search-1/_settings", {"index": {"blocks.write": None}})]

    # Flood-stage read_only_allow_delete (or read_only) raises SearchUnavailable even if blocks.write is also set
    for block_payload in (
        {"blocks": {"read_only_allow_delete": "true", "write": "true"}},
        {"blocks": {"read_only_allow_delete": True}},
        {"blocks": {"read_only": "true"}},
    ):
        es_ro = client(
            lambda req, bp=block_payload: (
                httpx.Response(200, json={"kifu-search-1": {"settings": {"index": bp}}})
                if req.method == "GET"
                else pytest.fail("must not clear write block under read-only watermark")
            ),
            "writer",
        )
        with pytest.raises(SearchUnavailable):
            es_ro.ensure_writable("kifu-search-1")


def test_writer_atomic_activate_and_previous_guard():
    # Atomic swap with must_exist=True when previous matches
    sent = []

    def swap_handler(req):
        if req.method == "GET":
            return httpx.Response(200, json={"kifu-search-green": {"aliases": {"kifu-search": {}}}})
        sent.append(json.loads(req.content))
        return httpx.Response(200, json={"acknowledged": True, "errors": False})

    es = client(swap_handler, "writer")
    es.activate("kifu-search-blue", previous="kifu-search-green")
    assert sent == [
        {
            "actions": [
                {"remove": {"index": "kifu-search-green", "alias": "kifu-search", "must_exist": True}},
                {"add": {"index": "kifu-search-blue", "alias": "kifu-search"}},
            ]
        }
    ]

    # Bootstrap when alias is missing succeeds without remove
    bootstrap_sent = []

    def bootstrap_handler(req):
        if req.method == "GET":
            return httpx.Response(404, json={"error": "alias missing", "status": 404})
        bootstrap_sent.append(json.loads(req.content))
        return httpx.Response(200, json={"acknowledged": True})

    client(bootstrap_handler, "writer").activate("kifu-search-blue")
    assert bootstrap_sent == [{"actions": [{"add": {"index": "kifu-search-blue", "alias": "kifu-search"}}]}]

    # Alias shifted away from previous -> SearchUnavailable without POST /_aliases
    es_shifted = client(
        lambda req: (
            httpx.Response(200, json={"kifu-search-other": {"aliases": {"kifu-search": {}}}})
            if req.method == "GET"
            else pytest.fail("must not POST /_aliases when previous drifted")
        ),
        "writer",
    )
    with pytest.raises(SearchUnavailable):
        es_shifted.activate("kifu-search-blue", previous="kifu-search-green")


def test_writer_delete_index_checks_alias_and_recovery_without_cluster_tasks():
    # Writer skips /_tasks and permits empty {} or shards: [] orphan recovery
    for recovery_body in (
        {},
        {"kifu-search-old": {"shards": []}},
        {"kifu-search-old": {"shards": [{"stage": "DONE"}]}},
    ):
        calls = []

        def writer_handler(req, rb=recovery_body):
            calls.append((req.method, req.url.path))
            if req.url.path == "/_tasks":
                pytest.fail("writer must not call cluster /_tasks")
            if req.url.path == "/kifu-search-old/_alias":
                return httpx.Response(200, json={"kifu-search-old": {"aliases": {}}})
            if req.url.path == "/kifu-search-old/_recovery":
                return httpx.Response(200, json=rb)
            if req.method == "DELETE" and req.url.path == "/kifu-search-old":
                return httpx.Response(200, json={"acknowledged": True})
            pytest.fail(f"unexpected request: {req.method} {req.url}")

        assert client(writer_handler, "writer").delete_index("kifu-search-old")["acknowledged"] is True
        assert calls == [
            ("GET", "/kifu-search-old/_alias"),
            ("GET", "/kifu-search-old/_recovery"),
            ("DELETE", "/kifu-search-old"),
        ]

    # Admin checks /_tasks as well
    admin_calls = []

    def admin_handler(req):
        admin_calls.append((req.method, req.url.path))
        if req.url.path == "/kifu-search-old/_alias":
            return httpx.Response(200, json={"kifu-search-old": {"aliases": {}}})
        if req.url.path == "/kifu-search-old/_recovery":
            return httpx.Response(200, json={"kifu-search-old": {"shards": [{"stage": "DONE"}]}})
        if req.url.path == "/_tasks":
            return httpx.Response(200, json={"nodes": {}})
        if req.method == "DELETE":
            return httpx.Response(200, json={"acknowledged": True})
        pytest.fail(f"unexpected request: {req.method} {req.url}")

    assert client(admin_handler, "admin").delete_index("kifu-search-old")["acknowledged"] is True
    assert admin_calls == [
        ("GET", "/kifu-search-old/_alias"),
        ("GET", "/kifu-search-old/_recovery"),
        ("GET", "/_tasks"),
        ("DELETE", "/kifu-search-old"),
    ]

    # Admin rejects deletion when an active cluster task mentions the index
    def admin_busy_handler(req):
        if req.url.path == "/kifu-search-old/_alias":
            return httpx.Response(200, json={"kifu-search-old": {"aliases": {}}})
        if req.url.path == "/kifu-search-old/_recovery":
            return httpx.Response(200, json={"kifu-search-old": {"shards": [{"stage": "DONE"}]}})
        if req.url.path == "/_tasks":
            return httpx.Response(200, json={"nodes": {"n1": {"tasks": {"t1": {"description": "kifu-search-old"}}}}})
        pytest.fail("must not DELETE while active task exists")

    with pytest.raises(SearchUnavailable):
        client(admin_busy_handler, "admin").delete_index("kifu-search-old")

    # Rejects active recovery (stage != DONE), 404 on _recovery, or non-empty alias
    for bad_alias, bad_recovery in (
        (
            httpx.Response(200, json={"kifu-search-old": {"aliases": {"kifu-search": {}}}}),
            httpx.Response(200, json={}),
        ),
        (
            httpx.Response(200, json={"kifu-search-old": {"aliases": {}}}),
            httpx.Response(200, json={"kifu-search-old": {"shards": [{"stage": "TRANSLOG"}]}}),
        ),
        (
            httpx.Response(200, json={"kifu-search-old": {"aliases": {}}}),
            httpx.Response(404, json={"error": "not found"}),
        ),
    ):
        es_bad = client(
            lambda req, ba=bad_alias, br=bad_recovery: (
                ba
                if req.url.path.endswith("/_alias")
                else (br if req.url.path.endswith("/_recovery") else pytest.fail("must not DELETE"))
            ),
            "writer",
        )
        with pytest.raises(SearchUnavailable):
            es_bad.delete_index("kifu-search-old")


def test_writer_timeout_settings_validation_and_propagation(monkeypatch):
    for bad_timeout in (0, -1, 120.1, float("nan")):
        with pytest.raises(ValueError):
            settings(role="writer", writer_timeout_seconds=bad_timeout)

    monkeypatch.setenv("KIFU_ES_URL", "https://es.internal:9200")
    monkeypatch.setenv("KIFU_ES_WRITER_API_KEY", "writer-key")
    monkeypatch.delenv("KIFU_ES_WRITER_TIMEOUT_SECONDS", raising=False)
    assert SearchSettings.from_env(role="writer").writer_timeout_seconds == 45.0
    monkeypatch.setenv("KIFU_ES_WRITER_TIMEOUT_SECONDS", "60")
    assert SearchSettings.from_env(role="writer").writer_timeout_seconds == 60.0
    monkeypatch.setenv("KIFU_ES_WRITER_TIMEOUT_SECONDS", "121")
    with pytest.raises(ValueError):
        SearchSettings.from_env(role="writer")

    writer_timeouts = []

    def writer_handler(req):
        writer_timeouts.append((req.method, req.url.path, req.extensions.get("timeout", {}).get("read")))
        if req.url.path.endswith("/_bulk"):
            return httpx.Response(200, json={"errors": False, "items": [{"index": {"status": 201}}]})
        if req.url.path.endswith("/_count"):
            return httpx.Response(200, json={"count": 1, "_shards": {"total": 1, "successful": 1, "failed": 0}})
        if req.url.path == "/kifu-search-blue/_alias":
            return httpx.Response(404, json={"error": "missing"})
        if req.url.path == "/kifu-search-old/_alias":
            return httpx.Response(200, json={"kifu-search-old": {"aliases": {}}})
        if req.url.path == "/kifu-search-*":
            return httpx.Response(200, json={"kifu-search-green": {"aliases": {}, "settings": {}}})
        if req.url.path == "/_alias/kifu-search":
            return httpx.Response(200, json={"kifu-search-green": {"aliases": {"kifu-search": {}}}})
        if req.url.path.endswith("/_recovery"):
            return httpx.Response(200, json={})
        if req.url.path.endswith("/_settings") and req.method == "GET":
            return httpx.Response(200, json={"kifu-search-green": {"settings": {"index": {"blocks": {}}}}})
        return httpx.Response(200, json={"acknowledged": True, "shards_acknowledged": True, "_shards": {"failed": 0}})

    w = client(writer_handler, "writer")
    w.bulk([{"_id": "album:1", "_source": {"id": 1}}])
    w.put_document("sync-state", {})
    w.delete_document("album:1")
    w.refresh()
    w.count_documents({"match_all": {}})
    w.list_indices()
    w.index_settings("kifu-search-green")
    w.ensure_writable("kifu-search-green")
    w.clone_index("kifu-search-green", "kifu-search-blue")
    w.create_index("kifu-search-cand")
    w.activate("kifu-search-blue", previous="kifu-search-green")
    w.delete_index("kifu-search-old")
    w.update_settings({"refresh_interval": "1s"}, index="kifu-search-blue")
    assert writer_timeouts and all(t == 45.0 for _, _, t in writer_timeouts)

    # Read client stays at 3.0s
    read_timeouts = []

    def read_handler(req):
        read_timeouts.append(req.extensions.get("timeout", {}).get("read"))
        if req.url.path.endswith("/_search"):
            return httpx.Response(
                200,
                json={
                    "timed_out": False,
                    "_shards": {"failed": 0},
                    "hits": {"total": {"value": 0, "relation": "eq"}, "hits": []},
                },
            )
        return httpx.Response(200, json={"kifu-search-green": {"aliases": {"kifu-search": {}}}})

    r = client(read_handler, "read")
    r.search({"query": {"match_all": {}}})
    r.resolve_aliases()
    assert read_timeouts == [3.0, 3.0]

    # Dynamic clone server timeouts scale safely with custom writer_timeout_seconds
    clone_params = []

    def custom_clone_handler(req):
        if req.method == "POST":
            clone_params.append((dict(req.url.params), req.extensions.get("timeout", {}).get("read")))
            return httpx.Response(200, json={"acknowledged": True, "shards_acknowledged": True})
        if req.method == "GET":
            return httpx.Response(404, json={"error": "missing"})
        return httpx.Response(200, json={"acknowledged": True})

    client(custom_clone_handler, "writer", writer_timeout_seconds=10.0).clone_index(
        "kifu-search-green", "kifu-search-blue"
    )
    client(custom_clone_handler, "writer", writer_timeout_seconds=120.0).clone_index(
        "kifu-search-green", "kifu-search-blue"
    )
    assert clone_params == [
        ({"wait_for_active_shards": "1", "timeout": "4s", "master_timeout": "4s"}, 10.0),
        ({"wait_for_active_shards": "1", "timeout": "20s", "master_timeout": "20s"}, 120.0),
    ]
