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
        lambda: es.bulk(
            [
                __import__("types").MappingProxyType(
                    {"_id": "album:1", "_index": "smartbox-chess-1", "_source": {"id": 1}}
                )
            ]
        ),
        lambda: es.refresh(index="smartbox-chess-1"),
        lambda: es.count_documents({"match_all": {}}, index="smartbox-chess-1"),
        lambda: es.resolve_aliases("smartbox-chess"),
    ):
        with pytest.raises(ValueError):
            bad_call()

    with pytest.raises(TypeError, match="mapping"):
        encode_bulk(["not-a-mapping"])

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
    assert requests[2][2] == {"wait_for_active_shards": "1", "timeout": "15750ms", "master_timeout": "15750ms"}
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

    # Transport timeout on blocks.write=True still triggers finally blocks.write=None cleanup
    timeout_lock_calls = []

    def timeout_on_lock_handler(req):
        timeout_lock_calls.append((req.method, req.url.path, json.loads(req.content) if req.content else None))
        if req.method == "GET":
            return httpx.Response(404, json={"error": "missing"})
        payload = json.loads(req.content)
        if payload == {"index": {"blocks.write": True}}:
            raise httpx.ReadTimeout("ambiguous write block timeout")
        if payload == {"index": {"blocks.write": None}}:
            return httpx.Response(200, json={"acknowledged": True})
        pytest.fail("must not POST _clone after write-block failure")

    with pytest.raises(SearchUnavailable):
        client(timeout_on_lock_handler, "writer").clone_index("kifu-search-green", "kifu-search-blue")
    assert timeout_lock_calls[-1] == ("PUT", "/kifu-search-green/_settings", {"index": {"blocks.write": None}})

    # update_settings requires acknowledged=True
    with pytest.raises(SearchUnavailable, match="not acknowledged"):
        client(lambda req: httpx.Response(200, json={"acknowledged": False}), "writer").update_settings(
            {"refresh_interval": "1s"}, index="kifu-search-green"
        )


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
        sent.append((dict(req.url.params), json.loads(req.content)))
        return httpx.Response(200, json={"acknowledged": True, "errors": False})

    es = client(swap_handler, "writer")
    es.activate("kifu-search-blue", previous="kifu-search-green")
    assert sent == [
        (
            {"timeout": "15750ms", "master_timeout": "15750ms"},
            {
                "actions": [
                    {"remove": {"index": "kifu-search-green", "alias": "kifu-search", "must_exist": True}},
                    {"add": {"index": "kifu-search-blue", "alias": "kifu-search"}},
                ]
            },
        )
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
    for bad_timeout in (0, -1, 120.1, float("nan"), True):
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

    # Dynamic clone & activate server timeouts scale safely with custom writer_timeout_seconds
    clone_params = []
    activate_params = []

    def custom_clone_handler(req):
        if req.method == "POST" and "/_clone/" in req.url.path:
            clone_params.append((dict(req.url.params), req.extensions.get("timeout", {}).get("read")))
            return httpx.Response(200, json={"acknowledged": True, "shards_acknowledged": True})
        if req.method == "POST" and req.url.path == "/_aliases":
            activate_params.append((dict(req.url.params), req.extensions.get("timeout", {}).get("read")))
            return httpx.Response(200, json={"acknowledged": True, "errors": False})
        if req.method == "GET":
            return httpx.Response(404, json={"error": "missing"})
        return httpx.Response(200, json={"acknowledged": True})

    client(custom_clone_handler, "writer", writer_timeout_seconds=10.0).clone_index(
        "kifu-search-green", "kifu-search-blue"
    )
    client(custom_clone_handler, "writer", writer_timeout_seconds=120.0).clone_index(
        "kifu-search-green", "kifu-search-blue"
    )
    client(custom_clone_handler, "writer", writer_timeout_seconds=1.0).clone_index(
        "kifu-search-green", "kifu-search-blue"
    )
    client(custom_clone_handler, "writer", writer_timeout_seconds=0.1).clone_index(
        "kifu-search-green", "kifu-search-blue"
    )
    client(custom_clone_handler, "writer", writer_timeout_seconds=10.0).activate("kifu-search-blue")
    client(custom_clone_handler, "writer", writer_timeout_seconds=120.0).activate("kifu-search-blue")
    client(custom_clone_handler, "writer", writer_timeout_seconds=0.1).activate("kifu-search-blue")
    assert clone_params == [
        ({"wait_for_active_shards": "1", "timeout": "3500ms", "master_timeout": "3500ms"}, 10.0),
        ({"wait_for_active_shards": "1", "timeout": "20000ms", "master_timeout": "20000ms"}, 120.0),
        ({"wait_for_active_shards": "1", "timeout": "350ms", "master_timeout": "350ms"}, 1.0),
        ({"wait_for_active_shards": "1", "timeout": "35ms", "master_timeout": "35ms"}, 0.1),
    ]
    assert activate_params == [
        ({"timeout": "3500ms", "master_timeout": "3500ms"}, 10.0),
        ({"timeout": "20000ms", "master_timeout": "20000ms"}, 120.0),
        ({"timeout": "35ms", "master_timeout": "35ms"}, 0.1),
    ]


def _cli_es_class():
    from copy import deepcopy
    from tests.web_ui.test_kifu_search_publication import ES, _matches_query

    class _CLIES(ES):
        def __init__(self):
            super().__init__()
            self.rec_404_indices = set()

        def request(self, method, path, *, json=None, content=None, params=None, missing=False, timeout=None):
            if method == "GET" and path.endswith("/_stats/store,translog,docs"):
                return {
                    "_shards": {"failed": 0},
                    "_all": {
                        "total": {
                            "store": {"size_in_bytes": 100},
                            "translog": {"size_in_bytes": 10},
                            "docs": {"count": 1},
                        }
                    },
                }
            if method == "GET" and path.endswith("/_mapping"):
                idx = path.strip("/").split("/")[0]
                return {idx: {"mappings": INDEX_MAPPING}}
            if method == "GET" and path.endswith("/_recovery"):
                idx = path.strip("/").split("/")[0]
                if idx in self.rec_404_indices:
                    raise SearchUnavailable("recovery not found", status_code=404)
            return super().request(
                method, path, json=json, content=content, params=params, missing=missing, timeout=timeout
            )

        def delete_index(self, index):
            self.request("GET", f"/{index}/_recovery")
            return super().delete_index(index)

        def search(self, body, *, index=None):
            target = self.active_index if index is None else index
            if target not in self.indices:
                raise SearchUnavailable("index not found", status_code=404)
            query = body.get("query", {"match_all": {}})
            matched = [
                (doc_id, doc) for doc_id, doc in self.indices[target]["docs"].items() if _matches_query(doc, query)
            ]
            if body.get("sort"):
                matched.sort(key=lambda pair: pair[1].get("id", 0))
            after = body.get("search_after")
            if after is not None:
                matched = [pair for pair in matched if [pair[1].get("id")] > after]
            size = body.get("size", 10)
            sliced = matched[:size]
            return {
                "timed_out": False,
                "_shards": {"total": 1, "successful": 1, "failed": 0},
                "hits": {
                    "total": {"value": len(matched), "relation": "eq"},
                    "hits": [
                        {
                            "_id": doc_id,
                            "_index": target,
                            "_source": deepcopy(doc),
                            "sort": [doc.get("id")],
                        }
                        for doc_id, doc in sliced
                    ],
                },
            }

    return _CLIES


def _seed_cli_catalog(tmp_path):
    from datetime import datetime, timezone
    from sqlalchemy import create_engine
    from katrain.web.core.models_db import (
        Base,
        KifuAlbum,
        KifuEventSelectionBatch,
        KifuNameBatch,
        KifuNameSourceRegistry,
    )

    engine = create_engine(f"sqlite:///{tmp_path / 'cli_search.db'}")
    Base.metadata.create_all(engine)
    with engine.begin() as conn:
        reg_id = conn.execute(
            KifuNameSourceRegistry.__table__.insert().values(version="v1", sha256="1" * 64, registry={})
        ).inserted_primary_key[0]
        conn.execute(
            KifuAlbum.__table__.insert().values(
                id=10,
                player_black="Black",
                player_white="White",
                date_sort="2026-01-01",
                sgf_content="(;SZ[19];B[qd])",
                source_path="a.sgf",
            )
        )
        conn.execute(
            KifuAlbum.__table__.insert().values(
                id=11,
                player_black="Black",
                player_white="White",
                date_sort="2026-01-01",
                duplicate_of_id=10,
                sgf_content="(;SZ[19];B[qd])",
                source_path="b.sgf",
            )
        )
        conn.execute(
            KifuNameBatch.__table__.insert().values(
                id=7,
                bundle_sha256="a" * 64,
                inventory_sha256="b" * 64,
                source_registry_id=reg_id,
                reviewed_artifact={"bundle": {}},
                status="applied",
            )
        )
        conn.execute(
            KifuEventSelectionBatch.__table__.insert().values(
                id=3,
                bundle_sha256="c" * 64,
                member_set_sha256="d" * 64,
                reviewed_artifact={"bundle": {}},
                producer_id="prod",
                reviewer_id="rev",
                reviewed_at=datetime.now(timezone.utc),
                status="applied",
            )
        )
    return engine


def test_cli_cleanup_aborted_candidates_deletes_orphans_and_preserves_sync_candidates():
    cli = index_cli()
    es = _cli_es_class()()

    es.create_index("kifu-search-missing")
    es.create_index("kifu-search-bad-kind")
    es.put_document(
        "sync-state",
        {"doc_kind": "other", "status": "ready", "target_index": "kifu-search-bad-kind"},
        index="kifu-search-bad-kind",
    )
    es.clone_index("kifu-search-test-1", "kifu-search-aborted-clone")
    es.create_index("kifu-search-building")
    es.put_document(
        "sync-state",
        {
            "doc_kind": "sync_state",
            "schema_version": "kifu-search-v1",
            "strict_mode": False,
            "status": "building",
            "epoch": 0,
            "target_index": "kifu-search-building",
        },
        index="kifu-search-building",
    )
    es.create_index("kifu-search-sync-pending")
    es.put_document(
        "sync-state",
        {
            "doc_kind": "sync_state",
            "schema_version": "kifu-search-v1",
            "strict_mode": False,
            "status": "pending",
            "epoch": 5,
            "target_index": "kifu-search-sync-pending",
        },
        index="kifu-search-sync-pending",
    )
    es.create_index("kifu-search-sync-ready")
    es.put_document(
        "sync-state",
        {
            "doc_kind": "sync_state",
            "schema_version": "kifu-search-v1",
            "strict_mode": False,
            "status": "ready",
            "epoch": 5,
            "target_index": "kifu-search-sync-ready",
        },
        index="kifu-search-sync-ready",
    )
    es.create_index("smartbox-chess-1")

    deleted = cli._cleanup_aborted_candidates(es)
    assert set(deleted) == {
        "kifu-search-missing",
        "kifu-search-bad-kind",
        "kifu-search-aborted-clone",
        "kifu-search-building",
    }
    assert set(es.indices) == {
        "kifu-search-test-1",
        "kifu-search-sync-pending",
        "kifu-search-sync-ready",
        "smartbox-chess-1",
    }

    # Any 503 reading sync-state ({}, shards:[], recovery 404, or active recovery) MUST fail closed and never delete
    for idx_name, rec, rec_404 in (
        ("kifu-search-503-empty", {}, False),
        ("kifu-search-503-unassigned", {"kifu-search-503-unassigned": {"shards": []}}, False),
        ("kifu-search-503-rec404", {}, True),
        ("kifu-search-active-rec", {"kifu-search-active-rec": {"shards": [{"stage": "TRANSLOG"}]}}, False),
    ):
        es.create_index(idx_name, recovery=rec)
        es.indices[idx_name]["fail_get_status"] = 503
        if rec_404:
            es.rec_404_indices.add(idx_name)
            with pytest.raises(SearchUnavailable):
                es.delete_index(idx_name)
        with pytest.raises(RuntimeError):
            cli._cleanup_aborted_candidates(es)
        assert idx_name in es.indices
        es.rec_404_indices.discard(idx_name)
        es.indices[idx_name]["recovery"] = {idx_name: {"shards": [{"stage": "DONE"}]}}
        es.delete_index(idx_name)


def test_cli_do_build_cleans_aborted_before_disk_check_under_lock_and_sets_replace_epoch_and_watermark(
    tmp_path, monkeypatch
):
    from contextlib import contextmanager
    from types import SimpleNamespace
    from sqlalchemy.orm import Session
    from katrain.web.kifu import name_batch

    cli = index_cli()
    sql_engine = _seed_cli_catalog(tmp_path)
    es = _cli_es_class()()
    monkeypatch.setenv("KIFU_SEARCH_BACKEND", "legacy")
    monkeypatch.setenv("KIFU_SEARCH_SYNC_MODE", "bootstrap")
    monkeypatch.setenv("KIFU_SEARCH_BOOTSTRAP_QUIESCENT", "1")
    monkeypatch.delenv("KIFU_STRICT_NAMES", raising=False)
    monkeypatch.setattr(cli, "verify_language_probe", lambda c, idx: {"cn": {"must_hit": True}})

    events = []
    orig_locked_write = name_batch._locked_write

    @contextmanager
    def tracked_locked_write(engine, **kwargs):
        events.append(("lock_enter", kwargs.get("lock_timeout_ms"), kwargs.get("_search_maintenance")))
        with orig_locked_write(sql_engine, **kwargs) as conn:
            yield conn
        events.append(("lock_exit",))

    @contextmanager
    def sqlite_snapshot(engine, *, deadline=None, max_seconds=cli.MAX_BUILD_SECONDS):
        with tracked_locked_write(engine, lock_timeout_ms=10000, _search_maintenance=True):
            events.append(("snapshot_enter",))
            with Session(sql_engine, autoflush=False) as db:
                yield db

    monkeypatch.setattr(name_batch, "_locked_write", tracked_locked_write)
    monkeypatch.setattr(cli, "locked_snapshot", sqlite_snapshot)

    def fake_disk_free(path):
        events.append(("disk_free", "kifu-search-aborted" not in es.indices))
        return 20 * cli.GIB if "kifu-search-aborted" in es.indices else 30 * cli.GIB

    monkeypatch.setattr(cli, "disk_free", fake_disk_free)

    es.create_index("kifu-search-aborted")
    es.put_document(
        "sync-state",
        {"doc_kind": "sync_state", "status": "building", "target_index": "kifu-search-aborted"},
        index="kifu-search-aborted",
    )
    es.create_index("kifu-search-sync-pending")
    es.put_document(
        "sync-state",
        {
            "doc_kind": "sync_state",
            "schema_version": "kifu-search-v1",
            "strict_mode": False,
            "status": "pending",
            "epoch": 5,
            "target_index": "kifu-search-sync-pending",
        },
        index="kifu-search-sync-pending",
    )

    pg_proxy = SimpleNamespace(dialect=SimpleNamespace(name="postgresql"))
    args_no_replace = SimpleNamespace(
        index="kifu-search-built-0",
        disk_path="/",
        max_seconds=60,
        lock_deadline_epoch=cli.time() + 3600,
        replace=False,
    )
    with pytest.raises(RuntimeError, match="absent search alias"):
        cli.do_build(pg_proxy, es, args_no_replace)

    args_replace = SimpleNamespace(
        index="kifu-search-built-1",
        disk_path="/",
        max_seconds=60,
        lock_deadline_epoch=cli.time() + 3600,
        replace=True,
    )
    audit = cli.do_build(pg_proxy, es, args_replace)
    assert audit["status"] == "verified_candidate"
    assert events[:5] == [
        ("lock_enter", 10000, True),
        ("lock_exit",),
        ("disk_free", True),
        ("lock_enter", 10000, True),
        ("snapshot_enter",),
    ]
    assert "kifu-search-aborted" not in es.indices
    assert "kifu-search-sync-pending" in es.indices

    built_state = es.get_document("sync-state", index="kifu-search-built-1")["_source"]
    assert built_state["status"] == "ready"
    assert built_state["epoch"] == 5  # max ready epoch (4 on kifu-search-test-1) + 1
    assert built_state["diagnostics"]["build_kind"] == "cli_build"
    with Session(sql_engine) as db:
        expected_watermark = cli._catalog_watermark(db)
    assert built_state["diagnostics"]["build_catalog_watermark"] == expected_watermark
    assert built_state["diagnostics"]["verification"]["duplicate_ids_sha256"]
    assert built_state["diagnostics"]["language_probe"] == {"cn": {"must_hit": True}}

    # Clean initial build without alias or existing ready indices keeps epoch=0 even when replace=True
    es_clean = _cli_es_class()()
    es_clean.indices.clear()
    args_clean = SimpleNamespace(
        index="kifu-search-initial-1",
        disk_path="/",
        max_seconds=60,
        lock_deadline_epoch=cli.time() + 3600,
        replace=True,
    )
    cli.do_build(pg_proxy, es_clean, args_clean)
    assert es_clean.get_document("sync-state", index="kifu-search-initial-1")["_source"]["epoch"] == 0
    sql_engine.dispose()


def test_cli_do_activate_refuses_replace_false_and_stale_watermark_even_count_neutral(tmp_path, monkeypatch):
    from datetime import datetime, timezone
    from types import SimpleNamespace
    from sqlalchemy import update
    from sqlalchemy.orm import Session
    from katrain.web.core.models_db import KifuAlbum, KifuEventSelectionBatch, KifuNameBatch

    cli = index_cli()
    engine = _seed_cli_catalog(tmp_path)
    es = _cli_es_class()()
    monkeypatch.setenv("KIFU_SEARCH_BACKEND", "legacy")
    monkeypatch.setenv("KIFU_SEARCH_SYNC_MODE", "bootstrap")
    monkeypatch.setenv("KIFU_SEARCH_BOOTSTRAP_QUIESCENT", "1")
    monkeypatch.delenv("KIFU_STRICT_NAMES", raising=False)

    with Session(engine) as db:
        watermark = cli._catalog_watermark(db)

    def _seed_candidate(idx, wm):
        es.create_index(idx)
        es.put_document(
            "sync-state",
            {
                "doc_kind": "sync_state",
                "schema_version": "kifu-search-v1",
                "strict_mode": False,
                "status": "ready",
                "epoch": 5,
                "operation_type": None,
                "operation_ref": None,
                "target_index": idx,
                "diagnostics": {
                    "verification": {"schema_version": "kifu-search-v1", "album_count": 2, "visible_count": 1},
                    "language_probe": {"cn": {"must_hit": True}},
                    "build_kind": "cli_build",
                    "build_catalog_watermark": wm,
                },
            },
            index=idx,
        )

    _seed_candidate("kifu-search-cand-1", watermark)
    with pytest.raises(RuntimeError, match="replace"):
        cli.do_activate(
            es,
            SimpleNamespace(index="kifu-search-cand-1", lock_deadline_epoch=cli.time() + 60, replace=False),
            engine=engine,
        )
    assert es.resolve_index() == "kifu-search-test-1"

    # Count-neutral rename batch changes max_name_batch_id -> refused
    with engine.begin() as conn:
        conn.execute(
            KifuNameBatch.__table__.insert().values(
                id=8,
                bundle_sha256="e" * 64,
                inventory_sha256="b" * 64,
                source_registry_id=1,
                reviewed_artifact={"bundle": {}},
                status="applied",
            )
        )
    with pytest.raises(RuntimeError, match="watermark"):
        cli.do_activate(
            es,
            SimpleNamespace(index="kifu-search-cand-1", lock_deadline_epoch=cli.time() + 60, replace=True),
            engine=engine,
        )
    assert es.resolve_index() == "kifu-search-test-1"

    # Update watermark, then insert event selection batch -> refused
    with Session(engine) as db:
        _seed_candidate("kifu-search-cand-2", cli._catalog_watermark(db))
    with engine.begin() as conn:
        conn.execute(
            KifuEventSelectionBatch.__table__.insert().values(
                id=4,
                bundle_sha256="f" * 64,
                member_set_sha256="d" * 64,
                reviewed_artifact={"bundle": {}},
                producer_id="prod",
                reviewer_id="rev",
                reviewed_at=datetime.now(timezone.utc),
                status="applied",
            )
        )
    with pytest.raises(RuntimeError, match="watermark"):
        cli.do_activate(
            es,
            SimpleNamespace(index="kifu-search-cand-2", lock_deadline_epoch=cli.time() + 60, replace=True),
            engine=engine,
        )

    # Update watermark, then flip album visibility (total album_count unchanged!) -> refused
    with Session(engine) as db:
        _seed_candidate("kifu-search-cand-3", cli._catalog_watermark(db))
    with engine.begin() as conn:
        conn.execute(update(KifuAlbum).where(KifuAlbum.id == 10).values(list_hidden_reason="hidden"))
    with pytest.raises(RuntimeError, match="watermark"):
        cli.do_activate(
            es,
            SimpleNamespace(index="kifu-search-cand-3", lock_deadline_epoch=cli.time() + 60, replace=True),
            engine=engine,
        )
    assert es.resolve_index() == "kifu-search-test-1"

    # (a) Count-neutral swap of WHICH album has duplicate_of_id -> refused
    with Session(engine) as db:
        _seed_candidate("kifu-search-cand-4", cli._catalog_watermark(db))
    with engine.begin() as conn:
        conn.execute(update(KifuAlbum).where(KifuAlbum.id == 11).values(duplicate_of_id=None))
        conn.execute(update(KifuAlbum).where(KifuAlbum.id == 10).values(duplicate_of_id=11))
    with pytest.raises(RuntimeError, match="watermark"):
        cli.do_activate(
            es,
            SimpleNamespace(index="kifu-search-cand-4", lock_deadline_epoch=cli.time() + 60, replace=True),
            engine=engine,
        )
    assert es.resolve_index() == "kifu-search-test-1"

    # (b) Batch status flip applied -> undone for BOTH KifuNameBatch and KifuEventSelectionBatch -> refused
    with Session(engine) as db:
        _seed_candidate("kifu-search-cand-5", cli._catalog_watermark(db))
    with engine.begin() as conn:
        conn.execute(update(KifuNameBatch).where(KifuNameBatch.id == 7).values(status="undone"))
    with pytest.raises(RuntimeError, match="watermark"):
        cli.do_activate(
            es,
            SimpleNamespace(index="kifu-search-cand-5", lock_deadline_epoch=cli.time() + 60, replace=True),
            engine=engine,
        )

    with Session(engine) as db:
        _seed_candidate("kifu-search-cand-6", cli._catalog_watermark(db))
    with engine.begin() as conn:
        conn.execute(update(KifuEventSelectionBatch).where(KifuEventSelectionBatch.id == 3).values(status="undone"))
    with pytest.raises(RuntimeError, match="watermark"):
        cli.do_activate(
            es,
            SimpleNamespace(index="kifu-search-cand-6", lock_deadline_epoch=cli.time() + 60, replace=True),
            engine=engine,
        )

    # (c) cli_build missing build_catalog_watermark -> refused
    _seed_candidate("kifu-search-cand-nowm", watermark)
    es.indices["kifu-search-cand-nowm"]["docs"]["sync-state"]["diagnostics"].pop("build_catalog_watermark")
    with pytest.raises(RuntimeError, match="watermark"):
        cli.do_activate(
            es,
            SimpleNamespace(index="kifu-search-cand-nowm", lock_deadline_epoch=cli.time() + 60, replace=True),
            engine=engine,
        )
    assert es.resolve_index() == "kifu-search-test-1"
    engine.dispose()


def test_cli_do_activate_replace_supersedes_committed_and_preswap_candidates_and_refuses_unknown_pending(
    tmp_path, monkeypatch
):
    from contextlib import contextmanager
    from types import SimpleNamespace
    from sqlalchemy.orm import Session
    from katrain.web.kifu import name_batch, search_sync
    from tests.web_ui.test_kifu_search_publication import _seed_pending_candidate

    cli = index_cli()
    engine = _seed_cli_catalog(tmp_path)
    es = _cli_es_class()()
    monkeypatch.setenv("KIFU_SEARCH_BACKEND", "legacy")
    monkeypatch.setenv("KIFU_SEARCH_SYNC_MODE", "bootstrap")
    monkeypatch.setenv("KIFU_SEARCH_BOOTSTRAP_QUIESCENT", "1")
    monkeypatch.setenv("KIFU_ES_INDEX_DRAIN_SECONDS", "0")
    monkeypatch.setenv("KIFU_ES_RETAIN_PREVIOUS_INDICES", "1")
    monkeypatch.delenv("KIFU_STRICT_NAMES", raising=False)
    monkeypatch.setattr(cli, "verify_language_probe", lambda c, idx: {"cn": {"must_hit": True}})

    @contextmanager
    def sqlite_snapshot(eng, *, deadline=None, max_seconds=cli.MAX_BUILD_SECONDS):
        with name_batch._locked_write(engine, lock_timeout_ms=10000, _search_maintenance=True):
            with Session(engine, autoflush=False) as db:
                yield db

    orig_locked_write = name_batch._locked_write
    monkeypatch.setattr(name_batch, "_locked_write", lambda _eng, **kwargs: orig_locked_write(engine, **kwargs))
    monkeypatch.setattr(cli, "locked_snapshot", sqlite_snapshot)
    monkeypatch.setattr(cli, "disk_free", lambda path: 30 * cli.GIB)

    # Active A = kifu-search-test-1 (epoch=4)
    # Committed pending B (source_index=A, epoch=5) + unactivated pre-swap ready B2 (source_index=A, epoch=5)
    _seed_pending_candidate(
        es,
        "kifu-search-b-committed",
        epoch=5,
        operation_type="sync_ids",
        operation_ref={"album_ids": [10]},
        source_index="kifu-search-test-1",
        source_epoch=4,
    )
    _seed_pending_candidate(
        es,
        "kifu-search-b-preswap-ready",
        epoch=5,
        status="ready",
        source_index="kifu-search-test-1",
        source_epoch=4,
        extra_diagnostics={"verification": {"album_count": 0, "visible_count": 0, "verified_action_ids": 0}},
    )

    pg_proxy = SimpleNamespace(dialect=SimpleNamespace(name="postgresql"))
    cli.do_build(
        pg_proxy,
        es,
        SimpleNamespace(
            index="kifu-search-c-built",
            disk_path="/",
            max_seconds=60,
            lock_deadline_epoch=cli.time() + 3600,
            replace=True,
        ),
    )

    # Refuses when an unknown pending or 503 unreadable candidate exists
    _seed_pending_candidate(
        es,
        "kifu-search-unknown-pending",
        epoch=6,
        operation_type="unknown_op",
        operation_ref={"opaque": 1},
        source_index="kifu-search-test-1",
        source_epoch=4,
    )
    with pytest.raises(RuntimeError, match="unresolved pending"):
        cli.do_activate(
            es,
            SimpleNamespace(index="kifu-search-c-built", lock_deadline_epoch=cli.time() + 60, replace=True),
            engine=engine,
        )
    assert es.resolve_index() == "kifu-search-test-1"
    es.delete_index("kifu-search-unknown-pending")

    es.create_index("kifu-search-unreadable-503", recovery={})
    es.indices["kifu-search-unreadable-503"]["fail_get_status"] = 503
    with pytest.raises(RuntimeError, match="unresolved pending"):
        cli.do_activate(
            es,
            SimpleNamespace(index="kifu-search-c-built", lock_deadline_epoch=cli.time() + 60, replace=True),
            engine=engine,
        )
    assert es.resolve_index() == "kifu-search-test-1"
    es.delete_index("kifu-search-unreadable-503")

    # Activate C with replace=True -> succeeds, supersedes & deletes B and B_preswap cleanly
    result = cli.do_activate(
        es,
        SimpleNamespace(index="kifu-search-c-built", lock_deadline_epoch=cli.time() + 60, replace=True),
        engine=engine,
    )
    assert result["status"] == "activated"
    assert set(result["superseded_indices"]) == {"kifu-search-b-committed", "kifu-search-b-preswap-ready"}
    assert "kifu-search-b-committed" not in es.indices
    assert "kifu-search-b-preswap-ready" not in es.indices
    assert es.resolve_index() == "kifu-search-c-built"

    # Subsequent normal sync works seamlessly (never stranded by old source_index==A candidates!)
    monkeypatch.setenv("KIFU_SEARCH_SYNC_MODE", "enabled")
    monkeypatch.setenv("KIFU_SEARCH_BACKEND", "elasticsearch")
    monkeypatch.setattr(search_sync, "_writer_client", lambda: es)
    sync_res = search_sync.sync_ids(engine, [10])
    assert sync_res == {"status": "synced", "album_ids": [10]}
    assert es.resolve_index() not in {"kifu-search-test-1", "kifu-search-c-built"}
    engine.dispose()


def test_cli_do_activate_replace_bumps_rollback_epoch_uses_lock_and_prunes_with_admin_client(tmp_path, monkeypatch):
    from contextlib import contextmanager
    from types import SimpleNamespace
    from sqlalchemy.orm import Session
    from katrain.web.kifu import name_batch, search_sync

    cli = index_cli()
    engine = _seed_cli_catalog(tmp_path)
    es = _cli_es_class()()
    monkeypatch.setenv("KIFU_SEARCH_BACKEND", "legacy")
    monkeypatch.setenv("KIFU_SEARCH_SYNC_MODE", "bootstrap")
    monkeypatch.setenv("KIFU_SEARCH_BOOTSTRAP_QUIESCENT", "1")
    monkeypatch.setenv("KIFU_ES_INDEX_DRAIN_SECONDS", "0")
    monkeypatch.setenv("KIFU_ES_RETAIN_PREVIOUS_INDICES", "1")
    monkeypatch.delenv("KIFU_STRICT_NAMES", raising=False)
    monkeypatch.delenv("KIFU_ES_WRITER_API_KEY", raising=False)
    monkeypatch.setattr(
        search_sync, "_writer_client", lambda: pytest.fail("do_activate must pass admin client to prune_after_sync")
    )

    with Session(engine) as db:
        watermark = cli._catalog_watermark(db)

    # Active index is g2 (epoch=5); g0 (epoch=1) is older retired; target g1 is an older epoch=0 rollback/candidate
    es.indices.clear()
    es.create_index("kifu-search-g0")
    es.put_document(
        "sync-state",
        {
            "doc_kind": "sync_state",
            "schema_version": "kifu-search-v1",
            "strict_mode": False,
            "status": "ready",
            "epoch": 1,
            "operation_type": None,
            "operation_ref": None,
            "target_index": "kifu-search-g0",
            "diagnostics": {"activated_at": 500.0},
        },
        index="kifu-search-g0",
    )
    es.create_index("kifu-search-g2")
    es.indices["kifu-search-g2"]["aliases"][es.alias] = {}
    es.put_document(
        "sync-state",
        {
            "doc_kind": "sync_state",
            "schema_version": "kifu-search-v1",
            "strict_mode": False,
            "status": "ready",
            "epoch": 5,
            "operation_type": None,
            "operation_ref": None,
            "target_index": "kifu-search-g2",
            "diagnostics": {"activated_at": 1000.0},
        },
        index="kifu-search-g2",
    )
    es.create_index("kifu-search-g1")
    es.put_document(
        "sync-state",
        {
            "doc_kind": "sync_state",
            "schema_version": "kifu-search-v1",
            "strict_mode": False,
            "status": "ready",
            "epoch": 0,
            "operation_type": None,
            "operation_ref": None,
            "target_index": "kifu-search-g1",
            "diagnostics": {
                "verification": {"schema_version": "kifu-search-v1", "album_count": 2, "visible_count": 1},
                "language_probe": {"cn": {"must_hit": True}},
                "build_kind": "cli_build",
                "build_catalog_watermark": watermark,
            },
        },
        index="kifu-search-g1",
    )

    events = []
    orig_locked_write = name_batch._locked_write

    @contextmanager
    def tracked_lock(eng, **kwargs):
        events.append(("lock_enter", kwargs.get("lock_timeout_ms"), kwargs.get("_search_maintenance")))
        with orig_locked_write(eng, **kwargs) as conn:
            yield conn
        events.append(("lock_exit", kwargs.get("lock_timeout_ms")))

    monkeypatch.setattr(name_batch, "_locked_write", tracked_lock)

    orig_activate = es.activate
    orig_delete = es.delete_index

    def tracked_activate(idx, *, previous=None):
        events.append(("activate", idx, previous, es.get_document("sync-state", index=idx)["_source"]["epoch"]))
        return orig_activate(idx, previous=previous)

    def tracked_delete(idx):
        events.append(("delete_index", idx))
        return orig_delete(idx)

    es.activate = tracked_activate
    es.delete_index = tracked_delete
    es.fail_activate = "after_swap"

    result = cli.do_activate(
        es,
        SimpleNamespace(index="kifu-search-g1", lock_deadline_epoch=cli.time() + 60, replace=True),
        engine=engine,
    )
    assert result["status"] == "activated"
    assert result["index"] == "kifu-search-g1"
    assert result["epoch"] == 6
    assert result["pruned_indices"] == ["kifu-search-g0"]
    assert es.resolve_index() == "kifu-search-g1"
    assert es.state["epoch"] == 6
    assert es.state["diagnostics"]["retired_from"] == "kifu-search-g2"
    assert isinstance(es.state["diagnostics"]["activated_at"], float)
    assert "kifu-search-g2" in es.indices
    assert "kifu-search-g0" not in es.indices
    assert events == [
        ("lock_enter", 10000, True),
        ("activate", "kifu-search-g1", "kifu-search-g2", 6),
        ("lock_exit", 10000),
        ("lock_enter", 2000, True),
        ("delete_index", "kifu-search-g0"),
        ("lock_exit", 2000),
    ]

    # Also verify cli.main(["activate", ...]) passes engine to do_activate
    seen_engine_kwarg = []
    orig_do_activate = cli.do_activate

    def spy_do_activate(c, a, *, engine=None):
        seen_engine_kwarg.append(engine is not None)
        return orig_do_activate(c, a, engine=engine)

    class _ContextES:
        def __init__(self, settings):
            self.settings = settings

        def __enter__(self):
            return es

        def __exit__(self, *exc):
            return False

    monkeypatch.setenv("KIFU_ES_URL", "https://es.internal:9200")
    monkeypatch.setenv("KIFU_ES_ADMIN_API_KEY", "admin-key")
    monkeypatch.setattr(cli, "do_activate", spy_do_activate)
    monkeypatch.setattr(cli, "ElasticsearchClient", _ContextES)
    rc = cli.main(
        [
            "activate",
            "--database-url",
            str(engine.url),
            "--index",
            "kifu-search-g1",
            "--lock-deadline-epoch",
            str(cli.time() + 60),
            "--replace",
        ]
    )
    assert rc == 0
    assert seen_engine_kwarg == [True]
    engine.dispose()


def test_cli_main_recover_pending_uses_writer_branch_without_admin_creds(tmp_path, monkeypatch, capsys):
    from katrain.web.kifu import search_sync
    from tests.web_ui.test_kifu_search_publication import _seed_pending_candidate

    cli = index_cli()
    engine = _seed_cli_catalog(tmp_path)
    es = _cli_es_class()()
    monkeypatch.setenv("KIFU_SEARCH_SYNC_MODE", "enabled")
    monkeypatch.setenv("KIFU_SEARCH_BACKEND", "elasticsearch")
    monkeypatch.setenv("KIFU_ES_INDEX_DRAIN_SECONDS", "0")
    monkeypatch.delenv("KIFU_STRICT_NAMES", raising=False)
    monkeypatch.delenv("KIFU_ES_ADMIN_API_KEY", raising=False)
    monkeypatch.delenv("KIFU_ES_ADMIN_USERNAME", raising=False)
    monkeypatch.delenv("KIFU_ES_ADMIN_PASSWORD", raising=False)
    monkeypatch.setattr(search_sync, "_writer_client", lambda: es)
    monkeypatch.setattr(search_sync, "_project_actions", lambda conn, scope: [])

    _seed_pending_candidate(
        es,
        "kifu-search-recover-1",
        epoch=5,
        operation_type="sync_ids",
        operation_ref={"album_ids": []},
        extra_diagnostics={"pg_synced_before": False},
    )
    rc = cli.main(["recover-pending", "--database-url", str(engine.url)])
    out = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    assert rc == 0, out
    assert out == {"status": "ready", "epoch": 5}
    assert es.resolve_index() == "kifu-search-recover-1"
    assert es.state["epoch"] == 5

    _seed_pending_candidate(
        es,
        "kifu-search-recover-2",
        epoch=6,
        operation_type="unknown_op",
        operation_ref={"opaque": "x"},
        source_index="kifu-search-recover-1",
        source_epoch=5,
    )
    rc_fail = cli.main(["recover-pending", "--database-url", str(engine.url)])
    err = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    assert rc_fail == 1
    assert err["status"] == "failed"
    assert err["error_type"] == "SearchIndexPending"
    engine.dispose()


def test_cli_do_activate_replace_interrupted_superseded_delete_reconciles_on_next_sync(tmp_path, monkeypatch):
    from contextlib import contextmanager
    from types import SimpleNamespace
    from sqlalchemy.orm import Session
    from katrain.web.kifu import name_batch, search_sync
    from tests.web_ui.test_kifu_search_publication import _seed_pending_candidate

    cli = index_cli()
    engine = _seed_cli_catalog(tmp_path)
    es = _cli_es_class()()
    monkeypatch.setenv("KIFU_SEARCH_BACKEND", "legacy")
    monkeypatch.setenv("KIFU_SEARCH_SYNC_MODE", "bootstrap")
    monkeypatch.setenv("KIFU_SEARCH_BOOTSTRAP_QUIESCENT", "1")
    monkeypatch.setenv("KIFU_ES_INDEX_DRAIN_SECONDS", "0")
    monkeypatch.setenv("KIFU_ES_RETAIN_PREVIOUS_INDICES", "1")
    monkeypatch.delenv("KIFU_STRICT_NAMES", raising=False)
    monkeypatch.setattr(cli, "verify_language_probe", lambda c, idx: {"cn": {"must_hit": True}})

    @contextmanager
    def sqlite_snapshot(eng, *, deadline=None, max_seconds=cli.MAX_BUILD_SECONDS):
        with name_batch._locked_write(engine, lock_timeout_ms=10000, _search_maintenance=True):
            with Session(engine, autoflush=False) as db:
                yield db

    orig_locked_write = name_batch._locked_write
    monkeypatch.setattr(name_batch, "_locked_write", lambda _eng, **kwargs: orig_locked_write(engine, **kwargs))
    monkeypatch.setattr(cli, "locked_snapshot", sqlite_snapshot)
    monkeypatch.setattr(cli, "disk_free", lambda path: 30 * cli.GIB)

    _seed_pending_candidate(
        es,
        "kifu-search-b-committed",
        epoch=5,
        operation_type="sync_ids",
        operation_ref={"album_ids": [10]},
        source_index="kifu-search-test-1",
        source_epoch=4,
    )
    _seed_pending_candidate(
        es,
        "kifu-search-b-preswap",
        epoch=5,
        status="ready",
        source_index="kifu-search-test-1",
        source_epoch=4,
        extra_diagnostics={"verification": {"album_count": 0, "visible_count": 0, "verified_action_ids": 0}},
    )

    pg_proxy = SimpleNamespace(dialect=SimpleNamespace(name="postgresql"))
    cli.do_build(
        pg_proxy,
        es,
        SimpleNamespace(
            index="kifu-search-c-built",
            disk_path="/",
            max_seconds=60,
            lock_deadline_epoch=cli.time() + 3600,
            replace=True,
        ),
    )

    orig_delete = es.delete_index

    def fail_on_superseded_delete(idx):
        if idx == "kifu-search-b-committed":
            raise SearchUnavailable("delete failed post-swap", status_code=503)
        return orig_delete(idx)

    es.delete_index = fail_on_superseded_delete
    with pytest.raises(SearchUnavailable):
        cli.do_activate(
            es,
            SimpleNamespace(index="kifu-search-c-built", lock_deadline_epoch=cli.time() + 60, replace=True),
            engine=engine,
        )
    assert es.resolve_index() == "kifu-search-c-built"
    assert "kifu-search-b-committed" in es.indices
    assert "kifu-search-b-preswap" in es.indices

    es.delete_index = orig_delete
    monkeypatch.setenv("KIFU_SEARCH_SYNC_MODE", "enabled")
    monkeypatch.setenv("KIFU_SEARCH_BACKEND", "elasticsearch")
    monkeypatch.setattr(search_sync, "_writer_client", lambda: es)
    monkeypatch.setattr(search_sync, "_project_actions", lambda conn, scope: [])

    rec = search_sync.recover_pending(engine)
    assert rec["status"] == "ready"
    assert "kifu-search-b-committed" not in es.indices
    assert "kifu-search-b-preswap" not in es.indices

    assert search_sync.sync_ids(engine, [10]) == {"status": "synced", "album_ids": [10]}
    engine.dispose()


def test_cli_do_activate_replace_preserves_retired_index_missing_activated_at_under_drain_and_retain(
    tmp_path, monkeypatch
):
    from types import SimpleNamespace
    from sqlalchemy.orm import Session
    from katrain.web.kifu import search_sync

    cli = index_cli()
    engine = _seed_cli_catalog(tmp_path)
    es = _cli_es_class()()
    monkeypatch.setenv("KIFU_SEARCH_BACKEND", "legacy")
    monkeypatch.setenv("KIFU_SEARCH_SYNC_MODE", "bootstrap")
    monkeypatch.setenv("KIFU_SEARCH_BOOTSTRAP_QUIESCENT", "1")
    monkeypatch.setenv("KIFU_ES_INDEX_DRAIN_SECONDS", "10.0")
    monkeypatch.setenv("KIFU_ES_RETAIN_PREVIOUS_INDICES", "2")
    monkeypatch.delenv("KIFU_STRICT_NAMES", raising=False)
    monkeypatch.setattr(search_sync, "sleep", lambda secs: None)

    with Session(engine) as db:
        watermark = cli._catalog_watermark(db)

    es.indices.clear()
    # g0 was previously active (retired_from of g1), its _stamp_activated_at failed (no activated_at),
    # epoch <= g1.epoch, and its source_index even points to g1 (e.g. after earlier rollback).
    es.create_index("kifu-search-g0")
    es.put_document(
        "sync-state",
        {
            "doc_kind": "sync_state",
            "schema_version": "kifu-search-v1",
            "strict_mode": False,
            "status": "ready",
            "epoch": 3,
            "operation_type": None,
            "operation_ref": None,
            "target_index": "kifu-search-g0",
            "diagnostics": {"source_index": "kifu-search-g1"},
        },
        index="kifu-search-g0",
    )
    es.create_index("kifu-search-g1")
    es.indices["kifu-search-g1"]["aliases"][es.alias] = {}
    es.put_document(
        "sync-state",
        {
            "doc_kind": "sync_state",
            "schema_version": "kifu-search-v1",
            "strict_mode": False,
            "status": "ready",
            "epoch": 4,
            "operation_type": None,
            "operation_ref": None,
            "target_index": "kifu-search-g1",
            "diagnostics": {"activated_at": 1000.0, "retired_from": "kifu-search-g0"},
        },
        index="kifu-search-g1",
    )
    es.create_index("kifu-search-g2")
    es.put_document(
        "sync-state",
        {
            "doc_kind": "sync_state",
            "schema_version": "kifu-search-v1",
            "strict_mode": False,
            "status": "ready",
            "epoch": 5,
            "operation_type": None,
            "operation_ref": None,
            "target_index": "kifu-search-g2",
            "diagnostics": {
                "verification": {"schema_version": "kifu-search-v1", "album_count": 2, "visible_count": 1},
                "language_probe": {"cn": {"must_hit": True}},
                "build_kind": "cli_build",
                "build_catalog_watermark": watermark,
            },
        },
        index="kifu-search-g2",
    )

    result = cli.do_activate(
        es,
        SimpleNamespace(index="kifu-search-g2", lock_deadline_epoch=cli.time() + 60, replace=True),
        engine=engine,
    )
    assert result["superseded_indices"] == []
    assert result["pruned_indices"] == []
    assert "kifu-search-g0" in es.indices
    assert "kifu-search-g1" in es.indices
    assert es.resolve_index() == "kifu-search-g2"
    engine.dispose()


def test_cli_do_activate_rollback_strips_stale_activated_at_and_drains_on_reretirement(tmp_path, monkeypatch):
    from types import SimpleNamespace
    from sqlalchemy.orm import Session
    from katrain.web.kifu import search_sync

    cli = index_cli()
    engine = _seed_cli_catalog(tmp_path)
    es = _cli_es_class()()
    monkeypatch.setenv("KIFU_SEARCH_BACKEND", "legacy")
    monkeypatch.setenv("KIFU_SEARCH_SYNC_MODE", "bootstrap")
    monkeypatch.setenv("KIFU_SEARCH_BOOTSTRAP_QUIESCENT", "1")
    monkeypatch.setenv("KIFU_ES_INDEX_DRAIN_SECONDS", "10.0")
    monkeypatch.setenv("KIFU_ES_RETAIN_PREVIOUS_INDICES", "1")
    monkeypatch.delenv("KIFU_STRICT_NAMES", raising=False)

    now = 1_750_000_000.0
    clock = [now]
    sleeps = []
    monkeypatch.setattr(cli, "time", lambda: clock[0])
    monkeypatch.setattr(search_sync, "time", lambda: clock[0])

    def tracked_sleep(secs):
        sleeps.append(secs)
        clock[0] += secs

    monkeypatch.setattr(search_sync, "sleep", tracked_sleep)

    with Session(engine) as db:
        watermark = cli._catalog_watermark(db)

    es.indices.clear()
    es.create_index("kifu-search-g1", creation_date_ms=1_749_999_000_000)
    es.put_document(
        "sync-state",
        {
            "doc_kind": "sync_state",
            "schema_version": "kifu-search-v1",
            "strict_mode": False,
            "status": "ready",
            "epoch": 2,
            "operation_type": None,
            "operation_ref": None,
            "target_index": "kifu-search-g1",
            "diagnostics": {
                "activated_at": 500.0,
                "verification": {"schema_version": "kifu-search-v1", "album_count": 2, "visible_count": 1},
                "language_probe": {"cn": {"must_hit": True}},
                "build_kind": "cli_build",
                "build_catalog_watermark": watermark,
            },
        },
        index="kifu-search-g1",
    )
    es.create_index("kifu-search-g2", creation_date_ms=1_749_999_500_000)
    es.indices["kifu-search-g2"]["aliases"][es.alias] = {}
    es.put_document(
        "sync-state",
        {
            "doc_kind": "sync_state",
            "schema_version": "kifu-search-v1",
            "strict_mode": False,
            "status": "ready",
            "epoch": 5,
            "operation_type": None,
            "operation_ref": None,
            "target_index": "kifu-search-g2",
            "diagnostics": {"activated_at": now - 30.0},
        },
        index="kifu-search-g2",
    )
    es.create_index("kifu-search-g3", creation_date_ms=1_749_999_900_000)
    es.put_document(
        "sync-state",
        {
            "doc_kind": "sync_state",
            "schema_version": "kifu-search-v1",
            "strict_mode": False,
            "status": "ready",
            "epoch": 7,
            "operation_type": None,
            "operation_ref": None,
            "target_index": "kifu-search-g3",
            "diagnostics": {
                "verification": {"schema_version": "kifu-search-v1", "album_count": 2, "visible_count": 1},
                "language_probe": {"cn": {"must_hit": True}},
                "build_kind": "cli_build",
                "build_catalog_watermark": watermark,
            },
        },
        index="kifu-search-g3",
    )

    # Simulate _stamp_activated_at failing when rolling back to g1
    orig_put = es.put_document
    stamp_attempts = [0]

    def fail_stamp_once(doc_id, body, *, index=None, refresh=False):
        if (
            index == "kifu-search-g1"
            and doc_id == "sync-state"
            and isinstance(body, dict)
            and "activated_at" in (body.get("diagnostics") or {})
        ):
            stamp_attempts[0] += 1
            raise SearchUnavailable("stamp failed", status_code=503)
        return orig_put(doc_id, body, index=index, refresh=refresh)

    es.put_document = fail_stamp_once
    cli.do_activate(
        es,
        SimpleNamespace(index="kifu-search-g1", lock_deadline_epoch=clock[0] + 60, replace=True),
        engine=engine,
    )
    assert stamp_attempts[0] == 1
    assert es.resolve_index() == "kifu-search-g1"
    # Stale activated_at=500.0 MUST have been stripped before swap!
    assert "activated_at" not in es.state["diagnostics"]

    # Subsequent prune_after_sync without just_retired_at (e.g. recover_pending) drains full 10s for g2
    # rather than computing age from stale activated_at=500.0
    monkeypatch.setenv("KIFU_ES_RETAIN_PREVIOUS_INDICES", "0")
    sleeps.clear()
    res_prune_g2 = search_sync.prune_after_sync({"active_index": "kifu-search-g1"}, client=es, engine=engine)
    assert res_prune_g2 == ["kifu-search-g2"]
    assert sleeps == [10.0]

    # Re-retire g1 by activating g3 (also simulating _stamp_activated_at failing on g3) -> g1 MUST drain 10s!
    es.put_document = lambda doc_id, body, *, index=None, refresh=False: (
        (_ for _ in ()).throw(SearchUnavailable("stamp failed", status_code=503))
        if index == "kifu-search-g3"
        and doc_id == "sync-state"
        and isinstance(body, dict)
        and "activated_at" in (body.get("diagnostics") or {})
        else orig_put(doc_id, body, index=index, refresh=refresh)
    )
    sleeps.clear()
    res3 = cli.do_activate(
        es,
        SimpleNamespace(index="kifu-search-g3", lock_deadline_epoch=clock[0] + 60, replace=True),
        engine=engine,
    )
    assert res3["pruned_indices"] == ["kifu-search-g1"]
    assert sleeps == [10.0]
    engine.dispose()


def test_cli_watermark_collision_free_no_int4_overflow_and_mandatory_without_replace(tmp_path, monkeypatch):
    from datetime import datetime, timezone
    from types import SimpleNamespace
    from sqlalchemy import create_engine, update
    from sqlalchemy.orm import Session
    from katrain.web.core.models_db import Base, KifuAlbum, KifuAlbumRankSnapshot

    cli = index_cli()
    engine = create_engine(f"sqlite:///{tmp_path / 'wm_exact.db'}")
    Base.metadata.create_all(engine)
    monkeypatch.setenv("KIFU_SEARCH_BACKEND", "legacy")
    monkeypatch.setenv("KIFU_SEARCH_SYNC_MODE", "bootstrap")
    monkeypatch.setenv("KIFU_SEARCH_BOOTSTRAP_QUIESCENT", "1")
    monkeypatch.delenv("KIFU_STRICT_NAMES", raising=False)

    # Seed albums including IDs {1, 2, 3, 5, 6, 7} and high ID 250000 (> 219405 int4 threshold)
    with engine.begin() as conn:
        for aid in (1, 2, 3, 5, 6, 7, 250000, 250001):
            conn.execute(
                KifuAlbum.__table__.insert().values(
                    id=aid,
                    player_black="B",
                    player_white="W",
                    date_sort="2026-01-01",
                    sgf_content="(;SZ[19];B[qd])",
                    source_path=f"{aid}.sgf",
                    duplicate_of_id=250000 if aid in (1, 5, 6) else None,
                    list_hidden_reason="hide" if aid in (1, 5, 6) else None,
                )
            )
        conn.execute(
            KifuAlbumRankSnapshot.__table__.insert().values(
                id=2_500_000_000,
                album_id=250000,
                side="black",
                snapshot={"rank": "9d"},
                snapshot_sha256="a" * 64,
                publication_key="pub-1",
                native_batch_id=1,
            )
        )

    with Session(engine) as db:
        wm_156 = cli._catalog_watermark(db)

    # Swap duplicate_of_id from {1, 5, 6} to {2, 3, 7} (count-neutral AND old polynomial-collision!)
    with engine.begin() as conn:
        conn.execute(update(KifuAlbum).where(KifuAlbum.id.in_([1, 5, 6])).values(duplicate_of_id=None))
        conn.execute(update(KifuAlbum).where(KifuAlbum.id.in_([2, 3, 7])).values(duplicate_of_id=250000))
    with Session(engine) as db:
        wm_dup_237 = cli._catalog_watermark(db)
    assert wm_dup_237 != wm_156

    # Swap list_hidden_reason from {1, 5, 6} to {2, 3, 7}
    with engine.begin() as conn:
        conn.execute(update(KifuAlbum).where(KifuAlbum.id.in_([1, 5, 6])).values(list_hidden_reason=None))
        conn.execute(update(KifuAlbum).where(KifuAlbum.id.in_([2, 3, 7])).values(list_hidden_reason="hide"))
    with Session(engine) as db:
        wm_hidden_237 = cli._catalog_watermark(db)
    assert wm_hidden_237 != wm_dup_237

    # Also verify stale cli_build FAILS do_activate even when replace=False and no active alias exists!
    es = _cli_es_class()()
    es.indices.clear()
    es.create_index("kifu-search-init-1")
    es.put_document(
        "sync-state",
        {
            "doc_kind": "sync_state",
            "schema_version": "kifu-search-v1",
            "strict_mode": False,
            "status": "ready",
            "epoch": 0,
            "operation_type": None,
            "operation_ref": None,
            "target_index": "kifu-search-init-1",
            "diagnostics": {
                "verification": {"schema_version": "kifu-search-v1", "album_count": 8, "visible_count": 5},
                "language_probe": {"cn": {"must_hit": True}},
                "build_kind": "cli_build",
                "build_catalog_watermark": wm_156,
            },
        },
        index="kifu-search-init-1",
    )
    with pytest.raises(RuntimeError, match="watermark"):
        cli.do_activate(
            es,
            SimpleNamespace(index="kifu-search-init-1", lock_deadline_epoch=cli.time() + 60, replace=False),
            engine=engine,
        )
    assert not es.alias_exists()
    engine.dispose()


def test_cli_do_activate_rollback_to_older_cli_build_never_strands_on_failed_candidate_delete(tmp_path, monkeypatch):
    from types import SimpleNamespace
    from sqlalchemy.orm import Session
    from katrain.web.kifu import search_sync
    from tests.web_ui.test_kifu_search_publication import _seed_pending_candidate

    cli = index_cli()
    engine = _seed_cli_catalog(tmp_path)
    es = _cli_es_class()()
    monkeypatch.setenv("KIFU_SEARCH_BACKEND", "legacy")
    monkeypatch.setenv("KIFU_SEARCH_SYNC_MODE", "bootstrap")
    monkeypatch.setenv("KIFU_SEARCH_BOOTSTRAP_QUIESCENT", "1")
    monkeypatch.setenv("KIFU_ES_INDEX_DRAIN_SECONDS", "0")
    monkeypatch.setenv("KIFU_ES_RETAIN_PREVIOUS_INDICES", "2")
    monkeypatch.delenv("KIFU_STRICT_NAMES", raising=False)
    monkeypatch.setattr(search_sync, "sleep", lambda secs: None)

    t0 = 1_750_000_000.0
    clock = [t0 + 100.0]
    monkeypatch.setattr(cli, "time", lambda: clock[0])
    monkeypatch.setattr(search_sync, "time", lambda: clock[0])

    with Session(engine) as db:
        watermark = cli._catalog_watermark(db)

    # 1. A (older cli_build, T=100, epoch=4) is active
    es.indices.clear()
    idx_a = "kifu-search-cli-a"
    es.create_index(idx_a, creation_date_ms=int((t0 + 100.0) * 1000))
    es.indices[idx_a]["aliases"][es.alias] = {}
    es.put_document(
        "sync-state",
        {
            "doc_kind": "sync_state",
            "schema_version": "kifu-search-v1",
            "strict_mode": False,
            "status": "ready",
            "epoch": 4,
            "operation_type": None,
            "operation_ref": None,
            "target_index": idx_a,
            "diagnostics": {
                "verification": {"schema_version": "kifu-search-v1", "album_count": 2, "visible_count": 1},
                "language_probe": {"cn": {"must_hit": True}},
                "build_kind": "cli_build",
                "build_catalog_watermark": watermark,
                "activated_at": t0 + 100.0,
            },
        },
        index=idx_a,
    )

    # 2. B (committed pending AND pre-swap ready variants) created at T=200 off A
    _seed_pending_candidate(
        es,
        "kifu-search-b-pend",
        epoch=5,
        operation_type="sync_ids",
        operation_ref={"album_ids": [10]},
        source_index=idx_a,
        source_epoch=4,
    )
    # Simulate +205s ES-vs-host clock skew on B* (creation_date ahead of CLI lock_entered_at at T=400)
    # to prove explicit superseded_indices clears B* regardless of clock skew!
    es.indices["kifu-search-b-pend"]["settings"]["index"]["creation_date"] = str(int((t0 + 405.0) * 1000))

    _seed_pending_candidate(
        es,
        "kifu-search-b-ready",
        epoch=5,
        status="ready",
        source_index=idx_a,
        source_epoch=4,
        extra_diagnostics={"verification": {"album_count": 2, "visible_count": 1, "verified_action_ids": 0}},
    )
    es.indices["kifu-search-b-ready"]["settings"]["index"]["creation_date"] = str(int((t0 + 405.0) * 1000))

    # Also seed an unactivated pre-swap ready candidate off A with epoch=7 (> C's epoch=6) to verify
    # rollback do_activate --replace adds non-retired predecessor orphans to superseded_candidates too.
    _seed_pending_candidate(
        es,
        "kifu-search-b-ready-hi",
        epoch=7,
        status="ready",
        source_index=idx_a,
        source_epoch=4,
        extra_diagnostics={"verification": {"album_count": 2, "visible_count": 1, "verified_action_ids": 0}},
    )
    es.indices["kifu-search-b-ready-hi"]["settings"]["index"]["creation_date"] = str(int((t0 + 250.0) * 1000))

    # 3. C (cli_build, T=300, epoch=6) activates with delete_index(B*) failing
    idx_c = "kifu-search-cli-c"
    es.create_index(idx_c, creation_date_ms=int((t0 + 300.0) * 1000))
    es.put_document(
        "sync-state",
        {
            "doc_kind": "sync_state",
            "schema_version": "kifu-search-v1",
            "strict_mode": False,
            "status": "ready",
            "epoch": 6,
            "operation_type": None,
            "operation_ref": None,
            "target_index": idx_c,
            "diagnostics": {
                "verification": {"schema_version": "kifu-search-v1", "album_count": 2, "visible_count": 1},
                "language_probe": {"cn": {"must_hit": True}},
                "build_kind": "cli_build",
                "build_catalog_watermark": watermark,
            },
        },
        index=idx_c,
    )

    orig_delete = es.delete_index

    def fail_delete_b(idx):
        if idx.startswith("kifu-search-b-"):
            raise SearchUnavailable("delete failed", status_code=503)
        return orig_delete(idx)

    clock[0] = t0 + 300.0
    es.delete_index = fail_delete_b
    with pytest.raises(SearchUnavailable):
        cli.do_activate(
            es,
            SimpleNamespace(index=idx_c, lock_deadline_epoch=clock[0] + 60, replace=True),
            engine=engine,
        )
    assert es.resolve_index() == idx_c
    assert "kifu-search-b-pend" in es.indices
    assert "kifu-search-b-ready" in es.indices
    assert "kifu-search-b-ready-hi" in es.indices

    # 4. Rollback to older cli_build A at T=400 with delete_index(B*) failing on A activation too
    clock[0] = t0 + 400.0
    with pytest.raises(SearchUnavailable):
        cli.do_activate(
            es,
            SimpleNamespace(index=idx_a, lock_deadline_epoch=clock[0] + 60, replace=True),
            engine=engine,
        )
    assert es.resolve_index() == idx_a
    assert "kifu-search-b-pend" in es.indices
    assert "kifu-search-b-ready" in es.indices
    assert "kifu-search-b-ready-hi" in es.indices
    assert es.state["diagnostics"].get("superseded_before_ts") == t0 + 400.0
    assert {"kifu-search-b-pend", "kifu-search-b-ready", "kifu-search-b-ready-hi"} <= set(
        es.state["diagnostics"].get("superseded_indices") or []
    )

    # 5. Next recover_pending / begin_sync deletes all B* cleanly and NEVER raises SearchIndexPending
    es.delete_index = orig_delete
    monkeypatch.setenv("KIFU_SEARCH_SYNC_MODE", "enabled")
    monkeypatch.setenv("KIFU_SEARCH_BACKEND", "elasticsearch")
    monkeypatch.setattr(search_sync, "_writer_client", lambda: es)
    monkeypatch.setattr(search_sync, "_project_actions", lambda conn, scope: [])

    rec = search_sync.recover_pending(engine)
    assert rec["status"] == "ready"
    assert "kifu-search-b-pend" not in es.indices
    assert "kifu-search-b-ready" not in es.indices
    assert "kifu-search-b-ready-hi" not in es.indices
    assert idx_c in es.indices
    assert search_sync.sync_ids(engine, [10]) == {"status": "synced", "album_ids": [10]}
    engine.dispose()


def test_cli_do_activate_cycle_preserves_retired_history_when_ancestor_lacks_activated_at(tmp_path, monkeypatch):
    from types import SimpleNamespace
    from sqlalchemy.orm import Session
    from katrain.web.kifu import search_sync

    cli = index_cli()
    engine = _seed_cli_catalog(tmp_path)
    es = _cli_es_class()()
    monkeypatch.setenv("KIFU_SEARCH_BACKEND", "legacy")
    monkeypatch.setenv("KIFU_SEARCH_SYNC_MODE", "bootstrap")
    monkeypatch.setenv("KIFU_SEARCH_BOOTSTRAP_QUIESCENT", "1")
    monkeypatch.setenv("KIFU_ES_INDEX_DRAIN_SECONDS", "10.0")
    monkeypatch.setenv("KIFU_ES_RETAIN_PREVIOUS_INDICES", "2")
    monkeypatch.delenv("KIFU_STRICT_NAMES", raising=False)
    t0 = 1_750_000_000.0
    clock = [t0 + 200.0]
    sleeps = []
    monkeypatch.setattr(cli, "time", lambda: clock[0])
    monkeypatch.setattr(search_sync, "time", lambda: clock[0])

    def tracked_sleep(secs):
        sleeps.append(secs)
        clock[0] += secs

    monkeypatch.setattr(search_sync, "sleep", tracked_sleep)

    with Session(engine) as db:
        watermark = cli._catalog_watermark(db)

    def _cli_diag():
        return {
            "verification": {"schema_version": "kifu-search-v1", "album_count": 2, "visible_count": 1},
            "language_probe": {"cn": {"must_hit": True}},
            "build_kind": "cli_build",
            "build_catalog_watermark": watermark,
        }

    # A (writer-created, NO activated_at because _stamp_activated_at failed) active at T=100
    es.indices.clear()
    idx_a, idx_b, idx_c = "kifu-search-a", "kifu-search-b", "kifu-search-c"
    es.create_index(idx_a, creation_date_ms=int((t0 + 100.0) * 1000))
    es.indices[idx_a]["aliases"][es.alias] = {}
    es.put_document(
        "sync-state",
        {
            "doc_kind": "sync_state",
            "schema_version": "kifu-search-v1",
            "strict_mode": False,
            "status": "ready",
            "epoch": 1,
            "operation_type": None,
            "operation_ref": None,
            "target_index": idx_a,
            "diagnostics": {},
        },
        index=idx_a,
    )

    # B activates replacing A (A -> B)
    es.create_index(idx_b, creation_date_ms=int((t0 + 200.0) * 1000))
    es.put_document(
        "sync-state",
        {
            "doc_kind": "sync_state",
            "schema_version": "kifu-search-v1",
            "strict_mode": False,
            "status": "ready",
            "epoch": 2,
            "operation_type": None,
            "operation_ref": None,
            "target_index": idx_b,
            "diagnostics": _cli_diag(),
        },
        index=idx_b,
    )
    cli.do_activate(es, SimpleNamespace(index=idx_b, lock_deadline_epoch=clock[0] + 60, replace=True), engine=engine)
    assert es.state["diagnostics"]["retired_from"] == idx_a
    assert es.state["diagnostics"]["retired_history"] == [idx_a]

    # C activates replacing B (A -> B -> C)
    clock[0] = t0 + 300.0
    es.create_index(idx_c, creation_date_ms=int((t0 + 300.0) * 1000))
    es.put_document(
        "sync-state",
        {
            "doc_kind": "sync_state",
            "schema_version": "kifu-search-v1",
            "strict_mode": False,
            "status": "ready",
            "epoch": 3,
            "operation_type": None,
            "operation_ref": None,
            "target_index": idx_c,
            "diagnostics": _cli_diag(),
        },
        index=idx_c,
    )
    cli.do_activate(es, SimpleNamespace(index=idx_c, lock_deadline_epoch=clock[0] + 60, replace=True), engine=engine)
    assert es.state["diagnostics"]["retired_from"] == idx_b
    assert es.state["diagnostics"]["retired_history"] == [idx_b, idx_a]

    # Rollback to B replacing C (A -> B -> C -> B): B.retired_from=C, C.retired_from=B, A must stay in B.retired_history!
    clock[0] = t0 + 400.0
    cli.do_activate(es, SimpleNamespace(index=idx_b, lock_deadline_epoch=clock[0] + 60, replace=True), engine=engine)
    assert es.state["diagnostics"]["retired_from"] == idx_c
    assert es.state["diagnostics"]["retired_history"] == [idx_c, idx_a]
    assert idx_a in es.indices
    assert idx_c in es.indices

    # Next recover_pending MUST keep A in retired_chain (NOT delete A inside _reconcile_unaliased_candidates)
    monkeypatch.setenv("KIFU_SEARCH_SYNC_MODE", "enabled")
    monkeypatch.setenv("KIFU_SEARCH_BACKEND", "elasticsearch")
    monkeypatch.setattr(search_sync, "_writer_client", lambda: es)
    monkeypatch.setattr(search_sync, "_project_actions", lambda conn, scope: [])

    rec = search_sync.recover_pending(engine)
    assert rec["status"] == "ready"
    assert idx_a in es.indices
    assert idx_c in es.indices

    # With retain_previous=1, C (depth 1) is kept and A (depth 2) is drained & pruned cleanly
    sleeps.clear()
    monkeypatch.setenv("KIFU_ES_RETAIN_PREVIOUS_INDICES", "1")
    pruned = search_sync.prune_after_sync({"active_index": idx_b}, client=es, engine=engine)
    assert pruned == [idx_a]
    assert sleeps == [10.0]
    assert idx_c in es.indices
    assert idx_a not in es.indices
    engine.dispose()


def test_cli_do_activate_uncapped_superseded_indices_and_same_index_retry_protects_retired_history(
    tmp_path, monkeypatch
):
    from types import SimpleNamespace
    from sqlalchemy.orm import Session
    from katrain.web.kifu import search_sync
    from tests.web_ui.test_kifu_search_publication import _seed_pending_candidate

    cli = index_cli()
    engine = _seed_cli_catalog(tmp_path)
    es = _cli_es_class()()
    monkeypatch.setenv("KIFU_SEARCH_BACKEND", "legacy")
    monkeypatch.setenv("KIFU_SEARCH_SYNC_MODE", "bootstrap")
    monkeypatch.setenv("KIFU_SEARCH_BOOTSTRAP_QUIESCENT", "1")
    monkeypatch.setenv("KIFU_ES_INDEX_DRAIN_SECONDS", "10.0")
    monkeypatch.setenv("KIFU_ES_RETAIN_PREVIOUS_INDICES", "1")
    monkeypatch.delenv("KIFU_STRICT_NAMES", raising=False)
    now = 1_750_000_000.0
    monkeypatch.setattr(cli, "time", lambda: now)
    monkeypatch.setattr(search_sync, "time", lambda: now)
    monkeypatch.setattr(search_sync, "sleep", lambda secs: None)

    with Session(engine) as db:
        watermark = cli._catalog_watermark(db)

    target = "kifu-search-cli"
    previous = es.active_index
    # Previous lacks activated_at; seed 65 orphaned pending candidates with +205s ES clock skew
    es.create_index(target, creation_date_ms=int((now - 100.0) * 1000))
    es.put_document(
        "sync-state",
        {
            "doc_kind": "sync_state",
            "status": "ready",
            "schema_version": "kifu-search-v1",
            "strict_mode": False,
            "epoch": 4,
            "target_index": target,
            "operation_type": None,
            "operation_ref": None,
            "diagnostics": {
                "verification": {"schema_version": "kifu-search-v1", "album_count": 2, "visible_count": 1},
                "language_probe": {"cn": {"must_hit": True}},
                "build_kind": "cli_build",
                "build_catalog_watermark": watermark,
            },
        },
        index=target,
    )
    for i in range(65):
        idx = f"kifu-search-orphan-{i:02d}"
        _seed_pending_candidate(es, idx, epoch=5, operation_type="sync_ids", operation_ref={"album_ids": [10]})
        es.indices[idx]["settings"]["index"]["creation_date"] = str(int((now + 205.0) * 1000))

    orig_delete = es.delete_index

    def fail_orphan_delete(idx):
        if idx.startswith("kifu-search-orphan-"):
            raise SearchUnavailable("injected cleanup failure", status_code=503)
        return orig_delete(idx)

    es.delete_index = fail_orphan_delete
    with pytest.raises(SearchUnavailable):
        cli.do_activate(es, SimpleNamespace(index=target, replace=True, lock_deadline_epoch=now + 60), engine=engine)
    assert len(es.state["diagnostics"]["superseded_indices"]) == 65
    assert previous in es.indices
    assert previous in es.state["diagnostics"]["retired_history"]

    # Verify recover_pending deletes the 65th +205s clock-skewed orphan via uncapped superseded_indices!
    es.delete_index = orig_delete
    monkeypatch.setenv("KIFU_SEARCH_SYNC_MODE", "enabled")
    monkeypatch.setenv("KIFU_SEARCH_BACKEND", "elasticsearch")
    monkeypatch.setattr(search_sync, "_writer_client", lambda: es)
    assert search_sync.recover_pending(engine) == {"status": "ready", "epoch": 5}
    assert "kifu-search-orphan-64" not in es.indices
    assert previous in es.indices

    # Re-seed one orphan and retry do_activate on already-active target in bootstrap mode:
    # previous (lacking activated_at, protected by retired_history) MUST stay intact, and retry deletes orphans!
    _seed_pending_candidate(
        es, "kifu-search-orphan-retry", epoch=5, operation_type="sync_ids", operation_ref={"album_ids": [10]}
    )
    monkeypatch.setenv("KIFU_SEARCH_BACKEND", "legacy")
    monkeypatch.setenv("KIFU_SEARCH_SYNC_MODE", "bootstrap")
    res = cli.do_activate(es, SimpleNamespace(index=target, replace=True, lock_deadline_epoch=now + 60), engine=engine)
    assert previous not in res["superseded_indices"]
    assert previous in es.indices
    assert res["superseded_indices"] == ["kifu-search-orphan-retry"]
    assert "kifu-search-orphan-retry" not in es.indices

    # A third do_activate retry on already-clean active target keeps previous safe and clears superseded_indices!
    res2 = cli.do_activate(es, SimpleNamespace(index=target, replace=True, lock_deadline_epoch=now + 60), engine=engine)
    assert res2["superseded_indices"] == []
    assert es.state["diagnostics"]["superseded_indices"] == []
    assert previous in es.indices
    engine.dispose()
