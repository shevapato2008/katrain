"""Bounded original ranks under the explicit source-date policy."""

from copy import deepcopy
from hashlib import sha256
import importlib

import pytest
from sqlalchemy import func, select, update

from katrain.kifu_ingest.preparation import derive_metadata
from katrain.web.core import models_db as m
from katrain.web.kifu.name_candidates import canonical_sha256
from tests.web_ui.test_kifu_incremental_catalog import make_engine
from tests.web_ui.test_kifu_historical_rank_native import seed_prior

WHEN = "2026-11-04T00:00:00+00:00"


def adapter():
    assert importlib.util.find_spec("katrain.kifu_ingest.source_dated_ranks"), "source-date adapter is missing"
    return importlib.import_module("katrain.kifu_ingest.source_dated_ranks")


def game(item="99001", day="2026-11-03", dt="", raw="", comment=""):
    source = {
        "id": int(item),
        "playTime": {
            "date": dict(zip(("year", "month", "day"), map(int, day.split("-")))),
            "time": {"hour": 12, "minute": 0, "second": 0},
        },
    }
    sgf = f"(;SZ[19]PB[Black Alias]PW[White Alias]BR[{raw}]EV[Summer Cup]DT[{dt}]C[{comment}];B[aa])"
    return {
        "source_key": "19x19",
        "source_item_id": item,
        "origin_path": f"data/kifu-album/19x19/{item}.sgf",
        "sgf_content": sgf,
        "sgf_sha256": sha256(sgf.encode()).hexdigest(),
        "raw_sha256": "a" * 64,
        "source_metadata": source,
        "source_metadata_sha256": canonical_sha256(source),
        "metadata": derive_metadata(sgf, None if dt else source),
        "identities": {"black": {"canonical_name": "Black"}, "white": {"canonical_name": "White"}},
    }


def freeze(conn, value):
    return adapter().freeze_source_dated_game_ranks(conn, [value], matched_at=WHEN)[0]


def test_missing_dt_uses_complete_pinned_source_date_and_original_neutral_grade(tmp_path):
    engine = make_engine(tmp_path / "source-day.db")
    seed_prior(engine, raw="九段", day="2026-10-08")
    value = game()
    with engine.connect() as conn:
        decision = freeze(conn, value)
    black = decision["rank_snapshots"]["black"]
    assert (black["origin"], black["display_rank"], black["rank_system"]) == (
        "historical_prior",
        "9段",
        "dan_unspecified",
    )
    assert black["source_as_of"] == "2026-10-08"
    proof = black["source_proof"]
    assert proof["target"]["kind"] == "19x19_play_time"
    assert proof["target"]["day"] == "2026-11-03"
    assert proof["basis"]["date_authority"]["raw_sha256"] is None
    assert proof["basis"]["date_authority"]["native_manifest_sha256"] is None
    assert proof["basis"]["fact_sha256"] in decision["rank_facts"]
    assert decision["rank_snapshots"]["white"]["source_proof"]["refusal_reason"] == "no_prior_original"
    adapter().validate_snapshot(black)


@pytest.mark.parametrize(
    "damage,reason",
    [
        ("partial_dt", "untrusted_target_date"),
        ("invalid_dt", "untrusted_target_date"),
        ("partial_time", "untrusted_target_date"),
        ("wrong_id", "untrusted_target_date"),
        ("metadata_digest", "untrusted_target_date"),
        ("derived", "untrusted_target_date"),
        ("legacy_comment", "untrusted_source_date_context"),
        ("excluded", "untrusted_target_date"),
    ],
)
def test_untrusted_dates_refuse_inference(tmp_path, damage, reason):
    engine = make_engine(tmp_path / (damage + ".db"))
    seed_prior(engine, raw="九段", day="2026-10-08")
    value = game()
    if damage == "partial_dt":
        value = game(dt="2026-11")
    elif damage == "invalid_dt":
        value = game(dt="2026-02-30")
    elif damage == "legacy_comment":
        value = game(comment="书中注释：2002年出版的棋谱")
    elif damage == "excluded":
        value = game(day="2002-11-30")
    elif damage == "partial_time":
        del value["source_metadata"]["playTime"]["time"]["second"]
        value["source_metadata_sha256"] = canonical_sha256(value["source_metadata"])
    elif damage == "wrong_id":
        value["source_metadata"]["id"] = 3
        value["source_metadata_sha256"] = canonical_sha256(value["source_metadata"])
    elif damage == "metadata_digest":
        value["source_metadata_sha256"] = "b" * 64
    else:
        value["metadata"]["date_sort"] = "2026-11-02"
    with engine.connect() as conn:
        decision = freeze(conn, value)["rank_snapshots"]["black"]
    assert decision["origin"] == "unknown"
    assert decision["rank_fact_sha256"] is None
    assert decision["source_proof"]["basis"] is None
    assert decision["source_proof"]["refusal_reason"] == reason


def test_future_original_is_excluded_and_no_dt_prior_requires_native_receipt(tmp_path):
    engine = make_engine(tmp_path / "future.db")
    seed_prior(engine, raw="8p", day="2026-10-08")
    seed_prior(engine, raw="9p", day="2026-11-04", ident=13)
    with engine.connect() as conn:
        assert freeze(conn, game())["rank_snapshots"]["black"]["display_rank"] == "8p"
    with engine.begin() as conn:
        conn.execute(
            update(m.KifuAlbum)
            .where(m.KifuAlbum.id == 12)
            .values(sgf_content="(;PB[Black Alias]PW[White Alias]BR[8p];B[aa])")
        )
    with engine.connect() as conn:
        result = freeze(conn, game())["rank_snapshots"]["black"]
        assert result["origin"] == "unknown"
        assert result["source_proof"]["refusal_reason"] == "no_prior_original"


@pytest.mark.parametrize(
    "raw,day,reason",
    [("八段", "2026-10-08", "same_day_conflict"), ("八段", "2026-10-10", "professional_grade_decrease")],
)
def test_conflicting_originals_are_not_skipped(tmp_path, raw, day, reason):
    engine = make_engine(tmp_path / "conflict.db")
    seed_prior(engine, raw="9p", day="2026-10-08")
    seed_prior(engine, raw=raw, day=day, ident=13)
    with engine.connect() as conn:
        result = freeze(conn, game())["rank_snapshots"]["black"]
    assert result["origin"] == "unknown"
    assert result["source_proof"]["refusal_reason"] == reason


def test_proof_rejects_tampering_even_when_outer_snapshot_resigned(tmp_path):
    engine = make_engine(tmp_path / "tamper.db")
    seed_prior(engine, raw="八段", day="2026-10-08")
    with engine.connect() as conn:
        snapshot = freeze(conn, game())["rank_snapshots"]["black"]
    snapshot["source_proof"]["target"]["day"] = "2026-11-04"
    from katrain.kifu_ingest.ranks import snapshot_sha256

    snapshot["content_sha256"] = snapshot_sha256(snapshot)
    with pytest.raises(ValueError, match="proof"):
        adapter().validate_snapshot(snapshot)


def test_new_policy_manifest_display_and_native_publication_are_explicit(tmp_path):
    from katrain.kifu_ingest import ranks
    from tests.web_ui.test_kifu_incremental_catalog import publish
    from tests.web_ui.test_kifu_rank_snapshots_api import detail
    from sqlalchemy.orm import Session

    engine = make_engine(tmp_path / "publish.db")
    seed_prior(engine, raw="九段", day="2026-10-08")
    value = game()
    with engine.connect() as conn:
        decision = freeze(conn, value)
    manifest = {
        "format": ranks.FORMAT_V2,
        "publication_key": "source-date-test",
        "decisions": [],
        "games": [{**value, **{k: decision[k] for k in ("rank_snapshots", "rank_observations")}}],
        "rank_facts": decision["rank_facts"],
    }
    ranks.validate_manifest_ranks(manifest)
    snapshot = decision["rank_snapshots"]["black"]
    shown = ranks.display_rank_for_game_slot(snapshot)
    assert shown["rank"] == "9段"
    assert shown["rank_source"]["target_date"] == "2026-11-03"
    assert "qualification" not in str(shown)
    receipt = publish(engine, manifest)
    assert publish(engine, manifest) == receipt
    with Session(engine) as db:
        card = detail(db, receipt["games"][0]["album_id"])
        assert (card.display_black_rank, card.black_rank_origin) == ("9段", "historical_prior")
        assert card.sgf_content == value["sgf_content"]
        artifact = db.get(m.KifuNameBatch, receipt["batch_id"]).reviewed_artifact
        assert len(artifact["source_dated_rank_bindings"]) == 2
        row = db.query(m.KifuAlbumRankSnapshot).filter_by(album_id=card.id, side="black").one()
        native_id = row.id
    with engine.begin() as conn:
        conn.execute(
            m.KifuNameChange.__table__.delete().where(
                m.KifuNameChange.target_row_id == native_id,
                m.KifuNameChange.target_table == m.KifuAlbumRankSnapshot.__tablename__,
            )
        )
    with Session(engine) as db:
        assert detail(db, receipt["games"][0]["album_id"]).display_black_rank == ""


def publish_originals(engine, values):
    from katrain.kifu_ingest import ranks
    from tests.web_ui.test_kifu_incremental_catalog import publish

    decisions = [ranks.freeze_game_ranks(g, matched_at=WHEN) for g in values]
    manifest = {
        "format": ranks.FORMAT_V2,
        "publication_key": "native-prior-" + values[0]["source_item_id"],
        "decisions": [],
        "games": [
            {**g, **{k: d[k] for k in ("rank_snapshots", "rank_observations")}} for g, d in zip(values, decisions)
        ],
        "rank_facts": ranks.merge_rank_facts(*(d["rank_facts"] for d in decisions)),
    }
    return publish(engine, manifest), manifest


def test_multi_source_native_manifest_qualifies_no_dt_prior(tmp_path):
    engine = make_engine(tmp_path / "native-prior.db")
    receipt, original = publish_originals(
        engine, [game("98001", day="2026-11-02", raw="八段"), game("98002", day="2026-10-01", raw="七段")]
    )
    with engine.connect() as conn:
        snapshot = freeze(conn, game())["rank_snapshots"]["black"]
    assert snapshot["display_rank"] == "8段"
    assert snapshot["source_proof"]["basis"]["date_authority"]["native_manifest_sha256"] == canonical_sha256(original)


def test_earlier_incoming_original_vetoes_professional_decrease(tmp_path):
    engine = make_engine(tmp_path / "incoming.db")
    seed_prior(engine, raw="8p", day="2026-10-08")
    with engine.connect() as conn:
        values = adapter().freeze_source_dated_game_ranks(
            conn, [game(), game("99002", day="2026-10-01", raw="9p")], matched_at=WHEN
        )
    assert values[0]["rank_snapshots"]["black"]["origin"] == "unknown"
    assert values[0]["rank_snapshots"]["black"]["source_proof"]["refusal_reason"] == "incoming_original_conflict"


def test_incoming_root_name_grade_conflict_vetoes_inference(tmp_path):
    engine = make_engine(tmp_path / "incoming-root.db")
    seed_prior(engine, raw="8p", day="2026-10-08")
    conflict = game("99002", day="2026-11-02", raw="9p")
    conflict["sgf_content"] = conflict["sgf_content"].replace("PB[Black Alias]", "PB[Black Alias七段]")
    conflict["sgf_sha256"] = sha256(conflict["sgf_content"].encode()).hexdigest()
    # The normal staging boundary quarantines this original before freezing.
    with pytest.raises(ValueError, match="invalid black player or rank"):
        derive_metadata(conflict["sgf_content"], conflict["source_metadata"])


def test_new_preparation_uses_distinct_cache_and_old_unknown_wins(tmp_path):
    from katrain.kifu_ingest import ranks
    from katrain.kifu_ingest.staging import Stage

    engine = make_engine(tmp_path / "prepare.db")
    seed_prior(engine, raw="九段", day="2026-10-08")
    value = game()
    stage = Stage(tmp_path / "new-stage")
    with engine.connect() as conn:
        prepared = getattr(ranks, "freeze_prepared_game_ranks", None)
        assert prepared is not None, "new preparation adapter is missing"
        decision = prepared(conn, [value], matched_at=WHEN)[0]
        old = ranks.freeze_historical_game_ranks(conn, [value], matched_at=WHEN)[0]
    assert decision["rank_snapshots"]["black"]["policy_version"] == adapter().POLICY_VERSION
    stage.save_rank_decision(value, decision)
    assert stage.load_rank_decision(value) == decision
    old_stage = Stage(tmp_path / "old-stage")
    old_stage.save_rank_decision(value, old)
    assert old_stage.load_rank_decision(value) == old
    with pytest.raises(ValueError, match="already frozen"):
        old_stage.save_rank_decision(value, decision)


def correction_fixture(engine):
    from katrain.kifu_ingest import ranks
    from tests.web_ui.test_kifu_incremental_catalog import publish

    value = game()
    with engine.connect() as conn:
        old = ranks.freeze_historical_game_ranks(conn, [value], matched_at=WHEN)[0]
        new = freeze(conn, value)
    parent = {
        "format": ranks.FORMAT_V2,
        "publication_key": "original-v3",
        "decisions": [],
        "rank_facts": old["rank_facts"],
        "games": [{**value, **{k: old[k] for k in ("rank_snapshots", "rank_observations")}}],
    }
    receipt = publish(engine, parent)
    child = {
        "format": ranks.FORMAT_V2,
        "mode": "rank_only",
        "publication_key": "correct-v3-new-policy",
        "decisions": [],
        "rank_facts": new["rank_facts"],
        "games": [
            {
                **value,
                **{k: new[k] for k in ("rank_snapshots", "rank_observations")},
                "rank_correction": {
                    "original_manifest_sha256": canonical_sha256(parent),
                    "expected_snapshots": {s: v["content_sha256"] for s, v in old["rank_snapshots"].items()},
                },
            }
        ],
    }
    return parent, receipt, child


def test_v3_single_hop_native_correction_keeps_parent_receipt_verifiable(tmp_path):
    from katrain.kifu_ingest import catalog, sync
    from tests.web_ui.test_kifu_incremental_catalog import publish

    engine = make_engine(tmp_path / "single-hop.db")
    seed_prior(engine, raw="九段", day="2026-10-08")
    parent, receipt, child = correction_fixture(engine)
    before = canonical_sha256(receipt)
    corrected = publish(engine, child)
    assert publish(engine, child) == corrected
    assert publish(engine, parent) == receipt
    context = catalog.resolve_rank_publication_context(engine, canonical_sha256(parent), before)
    sync._validate_context_schema(context, canonical_sha256(parent), before)
    assert context["slots"][0]["expected"]["rank"] == "9段"
    assert context["slots"][0]["successor_policy_version"] == adapter().POLICY_VERSION
    with engine.connect() as conn:
        original = conn.execute(
            select(m.KifuNameBatch.reviewed_artifact).where(m.KifuNameBatch.id == receipt["batch_id"])
        ).scalar_one()
        assert canonical_sha256(original["receipt"]) == before
    second = deepcopy(child)
    second["publication_key"] = "forbidden-second-hop"
    second["games"][0]["rank_correction"]["expected_snapshots"] = {
        s: v["content_sha256"] for s, v in child["games"][0]["rank_snapshots"].items()
    }
    with pytest.raises(ValueError, match="single-hop|original|previous"):
        publish(engine, second)


def test_original_no_dt_rank_has_non_circular_current_source_authority(tmp_path):
    from katrain.kifu_ingest import ranks

    engine = make_engine(tmp_path / "own-source.db")
    value = game(raw="八段")
    with engine.connect() as conn:
        decision = freeze(conn, value)
    snapshot = decision["rank_snapshots"]["black"]
    assert snapshot["origin"] == "source" and snapshot["rank_value"] == 8
    assert snapshot["source_proof"]["basis"]["date_authority"]["native_manifest_sha256"] is None
    ranks.validate_manifest_ranks(
        {
            "format": ranks.FORMAT_V2,
            "games": [{**value, **{k: decision[k] for k in ("rank_snapshots", "rank_observations")}}],
            "rank_facts": decision["rank_facts"],
        }
    )
    changed = deepcopy(snapshot)
    changed["origin"] = "historical_prior"
    changed["raw_rank"] = ""
    changed["display_rank"] = "8段"
    changed["content_sha256"] = ranks.snapshot_sha256(changed)
    with pytest.raises(ValueError, match="native basis"):
        adapter().validate_snapshot(changed)
    changed = deepcopy(snapshot)
    changed["source_proof"]["basis"]["source_ref"]["source_item_id"] = "1"
    changed["source_proof"]["content_sha256"] = canonical_sha256(
        {k: v for k, v in changed["source_proof"].items() if k != "content_sha256"}
    )
    changed["content_sha256"] = ranks.snapshot_sha256(changed)
    with pytest.raises(ValueError, match="current source"):
        adapter().validate_snapshot(changed)


@pytest.mark.parametrize("old_dt", [True, False])
def test_official_identity_types_original_eight_without_using_current_nine(tmp_path, old_dt):
    from tests.test_kifu_rank_sources import seed_owner
    from tests.test_kifu_player_rank_official_subjects import japanese_capture
    from katrain.web.kifu import historical_ranks as h

    engine = make_engine(tmp_path / "identity.db")
    name = "福岡航太朗"
    capture = {
        "canonical_name": name,
        "approved_name": name,
        "original_name": name,
        "capture": japanese_capture(name, "ki000488.html", "九"),
        "capture_path": "research.source_checks[0].identity_corroboration",
    }
    with engine.begin() as conn:
        seed_owner(conn, capture, player_id=99)
    seed_prior(engine, raw="八段", day="2026-10-08")
    with engine.begin() as conn:
        prior = conn.scalar(select(m.KifuAlbum.sgf_content).where(m.KifuAlbum.id == 12))
        conn.execute(
            update(m.KifuAlbum)
            .where(m.KifuAlbum.id == 12)
            .values(black_player_id=99, player_black=name, sgf_content=prior.replace("Black Alias", name))
        )
    seed_prior(engine, raw="九段", day="2023-05-21", ident=13)
    with engine.begin() as conn:
        old = conn.scalar(select(m.KifuAlbum.sgf_content).where(m.KifuAlbum.id == 13))
        conn.execute(
            update(m.KifuAlbum)
            .where(m.KifuAlbum.id == 13)
            .values(
                black_player_id=99,
                player_black=name,
                sgf_content=old.replace("Black Alias", name).replace(
                    "DT[2023-05-21]", "DT[2023-05-21]" if old_dt else ""
                ),
            )
        )
    value = game()
    value["sgf_content"] = value["sgf_content"].replace("Black Alias", name)
    value["sgf_sha256"] = sha256(value["sgf_content"].encode()).hexdigest()
    value["metadata"] = derive_metadata(value["sgf_content"], value["source_metadata"])
    value["identities"]["black"] = {"canonical_name": name}
    with engine.connect() as conn:
        decision = freeze(conn, value)
    snapshot = decision["rank_snapshots"]["black"]
    assert (snapshot["rank_value"], snapshot["rank_system"], snapshot["display_rank"]) == (8, "professional_dan", "8p")
    assert snapshot["source_proof"]["basis"]["identity_capture_sha256"]


def test_portable_proof_does_not_include_local_player_or_album_ids(tmp_path):
    engine = make_engine(tmp_path / "portable.db")
    seed_prior(engine, raw="九段", day="2026-10-08")
    with engine.connect() as conn:
        first = freeze(conn, game())["rank_snapshots"]["black"]
    with engine.begin() as conn:
        before = dict(conn.execute(select(m.KifuAlbum.__table__).where(m.KifuAlbum.id == 12)).mappings().one())
        before["id"] = 1234
        conn.execute(update(m.KifuAlbum).where(m.KifuAlbum.id == 12).values(source_path="temporary-original"))
        conn.execute(m.KifuAlbum.__table__.insert().values(**before))
        conn.execute(update(m.KifuAlbumSource).where(m.KifuAlbumSource.album_id == 12).values(album_id=1234))
        conn.execute(m.KifuAlbum.__table__.delete().where(m.KifuAlbum.id == 12))
    with engine.connect() as conn:
        second = freeze(conn, game())["rank_snapshots"]["black"]
    assert first == second


def test_unrelated_older_history_does_not_expand_frozen_material_cohort(tmp_path):
    engine = make_engine(tmp_path / "material.db")
    seed_prior(engine, raw="九段", day="2026-10-08")
    for i in range(20):
        seed_prior(engine, raw="七段", day=f"2025-01-{i+1:02d}", ident=100 + i)
    with engine.connect() as conn:
        snapshot = freeze(conn, game())["rank_snapshots"]["black"]
    assert snapshot["display_rank"] == "9段"
    assert len(snapshot["source_proof"]["qualification"]["original_observations"]) == 1


@pytest.mark.parametrize(
    "damage", ["missing_parent_journal", "child_journal", "child_binding", "parent_disposition", "basis_body"]
)
def test_native_correction_damaged_authority_fails_closed(tmp_path, damage):
    from katrain.kifu_ingest import catalog
    from tests.web_ui.test_kifu_incremental_catalog import publish

    engine = make_engine(tmp_path / (damage + ".db"))
    seed_prior(engine, raw="九段", day="2026-10-08")
    parent, receipt, child = correction_fixture(engine)
    if damage == "missing_parent_journal":
        with engine.begin() as conn:
            conn.execute(
                m.KifuNameChange.__table__.delete().where(
                    m.KifuNameChange.batch_id == receipt["batch_id"],
                    m.KifuNameChange.target_table == m.KifuAlbumRankSnapshot.__tablename__,
                )
            )
        with pytest.raises(ValueError, match="journal"):
            publish(engine, child)
        return
    corrected = publish(engine, child)
    with engine.begin() as conn:
        if damage == "child_journal":
            row = (
                conn.execute(
                    select(m.KifuNameChange.__table__).where(
                        m.KifuNameChange.batch_id == corrected["batch_id"],
                        m.KifuNameChange.target_table == m.KifuAlbumRankSnapshot.__tablename__,
                    )
                )
                .mappings()
                .first()
            )
            before = deepcopy(row["before_image"])
            before["snapshot_sha256"] = "f" * 64
            conn.execute(update(m.KifuNameChange).where(m.KifuNameChange.id == row["id"]).values(before_image=before))
        elif damage in {"child_binding", "parent_disposition"}:
            batch_id = corrected["batch_id"] if damage == "child_binding" else receipt["batch_id"]
            artifact = deepcopy(
                conn.scalar(select(m.KifuNameBatch.reviewed_artifact).where(m.KifuNameBatch.id == batch_id))
            )
            if damage == "child_binding":
                artifact["source_dated_rank_bindings"][0]["basis"]["album_id"] = 999
            else:
                artifact["rank_dispositions"][0]["outcome"]["status"] = "retained"
            conn.execute(
                update(m.KifuNameBatch).where(m.KifuNameBatch.id == batch_id).values(reviewed_artifact=artifact)
            )
        else:
            conn.execute(
                update(m.KifuAlbum)
                .where(m.KifuAlbum.id == 12)
                .values(sgf_content="(;PB[Black Alias]PW[White Alias]BR[八段]DT[2026-10-08];B[aa])")
            )
    with pytest.raises(ValueError):
        publish(engine, parent)
    with pytest.raises(ValueError):
        catalog.resolve_rank_publication_context(engine, canonical_sha256(parent), canonical_sha256(receipt))


def test_fixed_six_correction_preparation_is_read_only_and_cas_bound(tmp_path):
    from katrain.kifu_ingest import ranks
    from tests.web_ui.test_kifu_incremental_catalog import publish
    from sqlalchemy import event

    engine = make_engine(tmp_path / "fixed.db")
    seed_prior(engine, raw="九段", day="2026-10-08")
    values = [game(item, day=f"2026-11-0{i+1}") for i, item in enumerate(("92176443", "92225286", "92228997"))]
    for i, value in enumerate(values):
        value["sgf_content"] = value["sgf_content"].replace("B[aa]", f"B[a{chr(98+i)}]")
        value["sgf_sha256"] = sha256(value["sgf_content"].encode()).hexdigest()
        value["metadata"] = derive_metadata(value["sgf_content"], value["source_metadata"])
    with engine.connect() as conn:
        decisions = ranks.freeze_historical_game_ranks(conn, values, matched_at=WHEN)
    parent = {
        "format": ranks.FORMAT_V2,
        "publication_key": "fixed-original",
        "decisions": [],
        "rank_facts": {},
        "games": [
            {**g, **{k: d[k] for k in ("rank_snapshots", "rank_observations")}} for g, d in zip(values, decisions)
        ],
    }
    receipt = publish(engine, parent)
    expected = {
        g["source_item_id"]: {s: v["content_sha256"] for s, v in g["rank_snapshots"].items()} for g in parent["games"]
    }
    writes = []

    @event.listens_for(engine, "before_cursor_execute")
    def record(_conn, _cursor, statement, *_args):
        if statement.lstrip().split()[0].upper() in {"INSERT", "UPDATE", "DELETE", "CREATE", "ALTER"}:
            writes.append(statement)

    with engine.connect() as conn:
        prepare = getattr(adapter(), "prepare_fixed_rank_correction", None)
        assert prepare is not None, "fixed read-only preparation is missing"
        correction = prepare(
            conn,
            original_manifest_sha256=canonical_sha256(parent),
            expected_snapshots=expected,
            publication_key="fixed-new-policy",
            matched_at=WHEN,
        )
    assert correction["mode"] == "rank_only" and len(correction["games"]) == 3
    assert writes == []
    assert {g["source_item_id"] for g in correction["games"]} == set(expected)
    assert all(
        s["policy_version"] == adapter().POLICY_VERSION
        for g in correction["games"]
        for s in g["rank_snapshots"].values()
    )
    expected["92176443"]["black"] = "f" * 64
    with engine.connect() as conn, pytest.raises(ValueError, match="CAS"):
        prepare(
            conn,
            original_manifest_sha256=canonical_sha256(parent),
            expected_snapshots=expected,
            publication_key="fixed-new-policy",
            matched_at=WHEN,
        )
    assert writes == []


def test_material_proof_cannot_drop_selected_original_even_when_resigned(tmp_path):
    from katrain.kifu_ingest.ranks import snapshot_sha256

    engine = make_engine(tmp_path / "qualification-tamper.db")
    seed_prior(engine, raw="九段", day="2026-10-08")
    with engine.connect() as conn:
        snapshot = freeze(conn, game())["rank_snapshots"]["black"]
    snapshot["source_proof"]["qualification"]["original_observations"] = []
    snapshot["source_proof"]["content_sha256"] = canonical_sha256(
        {k: v for k, v in snapshot["source_proof"].items() if k != "content_sha256"}
    )
    snapshot["content_sha256"] = snapshot_sha256(snapshot)
    with pytest.raises(ValueError, match="selected original"):
        adapter().validate_snapshot(snapshot)


def test_same_batch_stored_original_is_only_a_veto_not_a_positive_prior(tmp_path):
    engine = make_engine(tmp_path / "incoming-no-positive.db")
    seed_prior(engine, raw="9p", day="2026-10-08")
    incoming = game("12", day="2026-10-08", dt="2026-10-08", raw="9p")
    # The existing stored game's source member is also in this incoming batch.
    with engine.connect() as conn:
        result = adapter().freeze_source_dated_game_ranks(conn, [game(), incoming], matched_at=WHEN)
    assert result[0]["rank_snapshots"]["black"]["origin"] == "unknown"


def test_initial_correction_rejects_changed_original_logical_manifest(tmp_path):
    from tests.web_ui.test_kifu_incremental_catalog import publish

    engine = make_engine(tmp_path / "changed-parent.db")
    seed_prior(engine, raw="九段", day="2026-10-08")
    parent, receipt, child = correction_fixture(engine)
    with engine.begin() as conn:
        artifact = deepcopy(
            conn.scalar(select(m.KifuNameBatch.reviewed_artifact).where(m.KifuNameBatch.id == receipt["batch_id"]))
        )
        artifact["logical_manifest"]["publication_key"] = "changed-frozen-parent"
        conn.execute(
            update(m.KifuNameBatch).where(m.KifuNameBatch.id == receipt["batch_id"]).values(reviewed_artifact=artifact)
        )
    with pytest.raises(ValueError, match="parent|manifest"):
        publish(engine, child)


def test_candidate_body_limit_and_budget_leave_unknown(tmp_path):
    from sqlalchemy import event
    from katrain.web.kifu.historical_ranks import EvidenceBudget

    engine = make_engine(tmp_path / "bounded.db")
    seed_prior(engine, raw="九段", day="2026-10-01")
    for ident, day in ((13, "2026-10-02"), (14, "2026-10-03"), (15, "2026-10-04")):
        seed_prior(engine, raw="九段", day=day, ident=ident)
        with engine.begin() as conn:
            original = conn.scalar(select(m.KifuAlbum.sgf_content).where(m.KifuAlbum.id == ident))
            conn.execute(
                update(m.KifuAlbum)
                .where(m.KifuAlbum.id == ident)
                .values(sgf_content=original.replace(f"DT[{day}]", ""))
            )
    body_reads = []

    @event.listens_for(engine, "before_cursor_execute")
    def reads(_conn, _cursor, statement, *_args):
        if statement.startswith("SELECT kifu_albums.sgf_content "):
            body_reads.append(statement)

    with engine.connect() as conn:
        result = freeze(conn, game())["rank_snapshots"]["black"]
    assert result["origin"] == "unknown" and len(body_reads) == 3
    value = game()
    with engine.connect() as conn:
        result = adapter().freeze_source_dated_game_ranks(
            conn, [value], matched_at=WHEN, resource=EvidenceBudget(max_bytes=len(value["sgf_content"].encode()))
        )[0]["rank_snapshots"]["black"]
    assert result["origin"] == "unknown" and result["source_proof"]["refusal_reason"] == "resource_deferred"


def test_selected_original_reuses_exact_dated_database_fact_without_profile_selection(tmp_path, monkeypatch):
    from katrain.web.kifu import player_ranks as pr
    from sqlalchemy import event

    engine = make_engine(tmp_path / "existing-fact.db")
    seed_prior(engine, raw="8p", day="2026-10-08")
    seed_prior(engine, raw="9p", day="2026-11-04", ident=13)
    with engine.begin() as conn:
        for ident, rank, day in ((12, "8p", "2026-10-08"), (13, "9p", "2026-11-04")):
            body = conn.scalar(select(m.KifuAlbum.sgf_content).where(m.KifuAlbum.id == ident))
            fact = pr.build_source_rank_fact(
                canonical_name="Black",
                raw_rank=rank,
                sgf_content=body,
                slot="black",
                source_ref={"source_key": "19x19", "source_item_id": str(ident)},
                source_as_of=day,
                observed_at="2026-11-01T00:00:00+00:00",
            )
            pr.apply_rank_fact(conn, 17, fact)
    hits, writes = [], []
    original_reader = pr._row_fact

    def cached(row, canonical_name):
        hits.append(row["id"])
        return original_reader(row, canonical_name)

    monkeypatch.setattr(pr, "_row_fact", cached)

    @event.listens_for(engine, "before_cursor_execute")
    def record(_conn, _cursor, statement, *_args):
        if statement.lstrip().split()[0].upper() in {"INSERT", "UPDATE", "DELETE"}:
            writes.append(statement)

    with engine.connect() as conn:
        decision = freeze(conn, game())
        before_count = conn.scalar(select(func.count()).select_from(m.KifuPlayerRankHistory))
        current = conn.execute(
            select(m.KifuPlayerRankHistory.rank_value).where(m.KifuPlayerRankHistory.is_current)
        ).scalar_one()
    snapshot = decision["rank_snapshots"]["black"]
    assert snapshot["display_rank"] == "8p" and snapshot["source_as_of"] == "2026-10-08"
    assert len(hits) == 1, "the exact selected dated DB fact must be read and validated"
    assert current == 9 and before_count == 2 and writes == []
    assert decision["rank_facts"][snapshot["rank_fact_sha256"]]["observed_at"] == WHEN


@pytest.mark.parametrize("context", ["legacy_comment", "excluded_play_time"])
def test_untrusted_source_date_keeps_original_numeric_rank_and_other_side_unknown(tmp_path, context):
    from katrain.kifu_ingest import ranks
    from tests.web_ui.test_kifu_incremental_catalog import publish

    engine = make_engine(tmp_path / (context + "-raw.db"))
    value = game(
        raw="8p",
        comment="2002年出版的棋谱" if context == "legacy_comment" else "",
        day="2002-11-30" if context == "excluded_play_time" else "2026-11-03",
    )
    with engine.connect() as conn:
        decision = ranks.freeze_prepared_game_ranks(conn, [value], matched_at=WHEN)[0]
    black, white = (decision["rank_snapshots"][side] for side in ("black", "white"))
    assert (black["origin"], black["display_rank"], black["source_as_of"]) == ("source", "8p", None)
    assert black["source_proof"]["target"]["day"] is None
    assert black["source_proof"]["basis"]["date_authority"]["day"] is None
    assert black["source_proof"]["refusal_reason"] in {"untrusted_source_date_context", "untrusted_target_date"}
    assert white["origin"] == "unknown" and white["source_proof"]["target"]["day"] is None
    manifest = {
        "format": ranks.FORMAT_V2,
        "publication_key": "raw-untrusted-" + context,
        "decisions": [],
        "games": [{**value, **{k: decision[k] for k in ("rank_snapshots", "rank_observations")}}],
        "rank_facts": decision["rank_facts"],
    }
    receipt = publish(engine, manifest)
    assert publish(engine, manifest) == receipt


def source_dated_manifest(engine, item="99001"):
    from katrain.kifu_ingest import ranks

    value = game(item)
    with engine.connect() as conn:
        decision = freeze(conn, value)
    return {
        "format": ranks.FORMAT_V2,
        "publication_key": "source-dated-retain-" + item,
        "decisions": [],
        "games": [{**value, **{k: decision[k] for k in ("rank_snapshots", "rank_observations")}}],
        "rank_facts": decision["rank_facts"],
    }


@pytest.mark.parametrize("had_snapshot", [False, True])
def test_new_policy_duplicate_source_retains_exact_original_or_deferred_absence(tmp_path, had_snapshot):
    from katrain.kifu_ingest import catalog, ranks
    from tests.web_ui.test_kifu_incremental_catalog import publish
    from tests.web_ui.test_kifu_rank_snapshots_api import detail
    from sqlalchemy.orm import Session

    engine = make_engine(tmp_path / ("retained-new-policy-" + str(had_snapshot) + ".db"))
    seed_prior(engine, raw="九段", day="2026-10-08")
    first = source_dated_manifest(engine)
    if not had_snapshot:
        first["format"] = catalog.FORMAT
        first.pop("rank_facts")
        first["games"][0].pop("rank_snapshots")
        first["games"][0].pop("rank_observations")
    receipt = publish(engine, first)
    album_id = receipt["games"][0]["album_id"]
    with engine.connect() as conn:
        before = [dict(r) for r in conn.execute(select(m.KifuAlbumRankSnapshot.__table__)).mappings()]
        facts_before = list(conn.scalars(select(m.KifuPlayerRankHistory.id)))
    second = source_dated_manifest(engine, "99002")
    again = publish(engine, second)
    assert again["games"][0]["album_id"] == album_id
    assert {r["status"] for r in again["rank_outcomes"]} == ({"retained"} if had_snapshot else {"deferred"})
    ranks.validate_rank_outcomes(second, again)
    assert publish(engine, second) == again
    context = catalog.resolve_rank_publication_context(engine, canonical_sha256(second), canonical_sha256(again))
    assert context["slots"] == []
    with Session(engine) as db:
        card = detail(db, album_id)
        assert card.display_black_rank == ("9段" if had_snapshot else "")
        if had_snapshot:
            assert card.black_rank_source["source_ref"]["source_item_id"] == "99001"
    with engine.connect() as conn:
        assert [dict(r) for r in conn.execute(select(m.KifuAlbumRankSnapshot.__table__)).mappings()] == before
        assert list(conn.scalars(select(m.KifuPlayerRankHistory.id))) == facts_before
        artifact = conn.scalar(select(m.KifuNameBatch.reviewed_artifact).where(m.KifuNameBatch.id == again["batch_id"]))
        assert artifact.get("source_dated_rank_bindings", []) == []
    # The frozen retained/deferred state is a CAS, including honest absence.
    with engine.begin() as conn:
        if had_snapshot:
            conn.execute(
                update(m.KifuAlbumRankSnapshot)
                .where(m.KifuAlbumRankSnapshot.album_id == album_id)
                .values(publication_key="changed")
            )
        else:
            snapshot = source_dated_manifest(engine)["games"][0]["rank_snapshots"]["black"]
            conn.execute(
                m.KifuAlbumRankSnapshot.__table__.insert().values(
                    album_id=album_id,
                    side="black",
                    snapshot=snapshot,
                    snapshot_sha256=snapshot["content_sha256"],
                    publication_key="later",
                    native_batch_id=receipt["batch_id"],
                )
            )
    with pytest.raises(ValueError, match="CAS|journal|binding"):
        publish(engine, second)
    with pytest.raises(ValueError, match="CAS|journal|binding"):
        catalog.resolve_rank_publication_context(engine, canonical_sha256(second), canonical_sha256(again))
    with Session(engine) as db:
        assert detail(db, album_id).display_black_rank == ""


def test_frozen_professional_capture_survives_another_approved_same_person_capture(tmp_path):
    from tests.test_kifu_rank_sources import seed_owner
    from tests.test_kifu_player_rank_official_subjects import japanese_capture
    from katrain.web.kifu import player_ranks as pr
    from tests.web_ui.test_kifu_incremental_catalog import publish

    engine = make_engine(tmp_path / "frozen-capture.db")
    name = "福岡航太朗"
    capture = {
        "canonical_name": name,
        "approved_name": name,
        "original_name": name,
        "capture": japanese_capture(name, "ki000488.html", "八"),
        "capture_path": "research.source_checks[0].identity_corroboration",
    }
    with engine.begin() as conn:
        seed_owner(conn, capture, player_id=99)
        evidence = dict(
            conn.execute(select(m.KifuNameResearchEvidence.__table__).where(m.KifuNameResearchEvidence.player_id == 99))
            .mappings()
            .one()
        )
        name_row = dict(
            conn.execute(select(m.KifuPlayerName.__table__).where(m.KifuPlayerName.player_id == 99)).mappings().one()
        )
        for i, lang in enumerate(("tw", "jp", "ko", "en")):
            copied = {**evidence, "id": 100 + i, "lang": lang}
            conn.execute(m.KifuNameResearchEvidence.__table__.insert().values(**copied))
            copied_name = {k: v for k, v in name_row.items() if k != "id"}
            copied_name.update(lang=lang, evidence_id=100 + i)
            conn.execute(m.KifuPlayerName.__table__.insert().values(**copied_name))
    seed_prior(engine, raw="八段", day="2026-10-08")
    with engine.begin() as conn:
        body = conn.scalar(select(m.KifuAlbum.sgf_content).where(m.KifuAlbum.id == 12))
        conn.execute(
            update(m.KifuAlbum)
            .where(m.KifuAlbum.id == 12)
            .values(black_player_id=99, player_black=name, sgf_content=body.replace("Black Alias", name))
        )
    value = game()
    value["sgf_content"] = value["sgf_content"].replace("Black Alias", name)
    value["sgf_sha256"] = sha256(value["sgf_content"].encode()).hexdigest()
    value["metadata"] = derive_metadata(value["sgf_content"], value["source_metadata"])
    value["identities"]["black"] = {"canonical_name": name}
    with engine.connect() as conn:
        decision = freeze(conn, value)
    manifest = {
        "format": "kifu-incremental-manifest-v2",
        "publication_key": "frozen-capture",
        "decisions": [],
        "games": [{**value, **{k: decision[k] for k in ("rank_snapshots", "rank_observations")}}],
        "rank_facts": decision["rank_facts"],
    }
    receipt = publish(engine, manifest)
    frozen_capture = decision["rank_snapshots"]["black"]["source_proof"]["basis"]["identity_capture_sha256"]
    with engine.begin() as conn:
        evidence = deepcopy(
            conn.scalar(
                select(m.KifuNameResearchEvidence.research_payload).where(m.KifuNameResearchEvidence.player_id == 99)
            )
        )
        # Multiple approved captures in the same retained evidence record are
        # real input supported by _approved_context; preserve the frozen one.
        checks = evidence["research"]["source_checks"]
        for i in range(100):
            extra = japanese_capture(name, "ki000488.html", "九")
            extra["body_excerpt"] += f" additional official capture {i}"
            extra["body_sha256"] = sha256(extra["body_excerpt"].encode()).hexdigest()
            proof = pr._identity_proof(name, name, name, extra, "research.source_checks[1].identity_corroboration")
            if proof["capture_sha256"] < frozen_capture:
                checks.append({"identity_corroboration": extra})
                break
        else:
            pytest.fail("fixture did not produce a distinct lower capture hash")
        conn.execute(
            update(m.KifuNameResearchEvidence)
            .where(m.KifuNameResearchEvidence.player_id == 99)
            .values(research_payload=evidence)
        )
        old_fact = decision["rank_facts"][decision["rank_snapshots"]["black"]["rank_fact_sha256"]]
        assert pr.verify_rank_fact_for_player(conn, 99, old_fact) == old_fact
    assert publish(engine, manifest) == receipt
    with engine.begin() as conn:
        evidence["research"]["source_checks"] = evidence["research"]["source_checks"][1:]
        conn.execute(
            update(m.KifuNameResearchEvidence)
            .where(m.KifuNameResearchEvidence.player_id == 99)
            .values(research_payload=evidence)
        )
    with pytest.raises(ValueError, match="capture|evidence|identity|proof"):
        publish(engine, manifest)


def test_frozen_native_date_survives_exact_rank_only_overlay_and_fresh_lookup(tmp_path):
    from katrain.kifu_ingest import ranks
    from tests.web_ui.test_kifu_incremental_catalog import publish

    engine = make_engine(tmp_path / "frozen-native-date.db")
    original_receipt, original = publish_originals(engine, [game("98001", day="2026-11-02", raw="八段")])
    target = source_dated_manifest(engine)
    target_receipt = publish(engine, target)
    source = deepcopy(original["games"][0])
    source.pop("rank_snapshots")
    source.pop("rank_observations")
    newer = ranks.freeze_game_ranks(source, matched_at="2026-11-04T00:01:00+00:00")
    child = {
        "format": ranks.FORMAT_V2,
        "mode": "rank_only",
        "publication_key": "prior-overlay-child",
        "decisions": [],
        "rank_facts": newer["rank_facts"],
        "games": [
            {
                **source,
                **{k: newer[k] for k in ("rank_snapshots", "rank_observations")},
                "rank_correction": {
                    "original_manifest_sha256": canonical_sha256(original),
                    "expected_snapshots": {
                        s: v["content_sha256"] for s, v in original["games"][0]["rank_snapshots"].items()
                    },
                },
            }
        ],
    }
    publish(engine, child)
    assert publish(engine, target) == target_receipt
    fresh = source_dated_manifest(engine, "99002")
    assert fresh["games"][0]["rank_snapshots"]["black"]["display_rank"] == "8段"
    assert fresh["games"][0]["rank_snapshots"]["black"]["source_proof"]["basis"]["date_authority"][
        "native_manifest_sha256"
    ] == canonical_sha256(original)
    with engine.begin() as conn:
        conn.execute(
            update(m.KifuNameBatch).where(m.KifuNameBatch.id == original_receipt["batch_id"]).values(status="undone")
        )
    with pytest.raises(ValueError, match="date|native|authority"):
        publish(engine, target)


def test_independently_frozen_times_publish_without_rewriting_checkpoints(tmp_path):
    from katrain.kifu_ingest import ranks
    from tests.web_ui.test_kifu_incremental_catalog import publish

    engine = make_engine(tmp_path / "mixed-times.db")
    seed_prior(engine, raw="9p", day="2026-10-08")
    values = [game("99001"), game("99002")]
    values[1]["sgf_content"] = values[1]["sgf_content"].replace("B[aa]", "B[bb]")
    values[1]["sgf_sha256"] = sha256(values[1]["sgf_content"].encode()).hexdigest()
    values[1]["metadata"] = derive_metadata(values[1]["sgf_content"], values[1]["source_metadata"])
    with engine.connect() as conn:
        decisions = [
            adapter().freeze_source_dated_game_ranks(conn, [g], matched_at=when)[0]
            for g, when in zip(values, (WHEN, "2026-11-04T00:01:00+00:00"))
        ]
    manifest = {
        "format": ranks.FORMAT_V2,
        "publication_key": "mixed-frozen-times",
        "decisions": [],
        "games": [
            {**g, **{k: d[k] for k in ("rank_snapshots", "rank_observations")}} for g, d in zip(values, decisions)
        ],
        "rank_facts": ranks.merge_rank_facts(*(d["rank_facts"] for d in decisions)),
    }
    before = deepcopy(manifest)
    receipt = publish(engine, manifest)
    assert publish(engine, manifest) == receipt and manifest == before


def test_retained_new_policy_cannot_lose_its_immutable_fact_link(tmp_path):
    from tests.web_ui.test_kifu_incremental_catalog import publish

    engine = make_engine(tmp_path / "retained-fact-link.db")
    seed_prior(engine, raw="九段", day="2026-10-08")
    receipt = publish(engine, source_dated_manifest(engine))
    with engine.begin() as conn:
        row = (
            conn.execute(select(m.KifuAlbumRankSnapshot.__table__).where(m.KifuAlbumRankSnapshot.side == "black"))
            .mappings()
            .one()
        )
        after = {**dict(row), "rank_fact_id": None}
        conn.execute(
            update(m.KifuAlbumRankSnapshot).where(m.KifuAlbumRankSnapshot.id == row["id"]).values(rank_fact_id=None)
        )
        conn.execute(
            update(m.KifuNameChange)
            .where(
                m.KifuNameChange.batch_id == receipt["batch_id"],
                m.KifuNameChange.target_table == m.KifuAlbumRankSnapshot.__tablename__,
                m.KifuNameChange.target_row_id == row["id"],
            )
            .values(after_image=after)
        )
    with pytest.raises(ValueError, match="fact"):
        publish(engine, source_dated_manifest(engine, "99002"))


@pytest.mark.parametrize("excluded_day", ["2002-11-30", "1900-01-01"])
def test_excluded_precise_root_date_preserves_literal_source_rank_without_inference_basis(tmp_path, excluded_day):
    from katrain.kifu_ingest import ranks
    from tests.web_ui.test_kifu_incremental_catalog import publish

    engine = make_engine(tmp_path / ("excluded-root-" + excluded_day + ".db"))
    value = game(day=excluded_day, dt=excluded_day, raw="8p")
    with engine.connect() as conn:
        frozen = ranks.freeze_prepared_game_ranks(conn, [value], matched_at=WHEN)[0]
    black, white = (frozen["rank_snapshots"][side] for side in ("black", "white"))
    assert (black["origin"], black["display_rank"], black["source_as_of"]) == ("source", "8p", None)
    assert black["rank_fact_sha256"] is None and black["source_proof"]["basis"] is None
    assert black["source_proof"]["target"]["day"] is None
    assert black["source_proof"]["refusal_reason"] == "untrusted_target_date"
    assert white["origin"] == "unknown" and white["source_proof"]["basis"] is None
    # The exact root literal can remain an independent original observation;
    # the excluded date never becomes this snapshot's inference authority.
    observation = frozen["rank_observations"]["black"]
    assert observation and frozen["rank_facts"][observation]["source_as_of"] == excluded_day
    manifest = {
        "format": ranks.FORMAT_V2,
        "publication_key": "excluded-root-" + excluded_day,
        "decisions": [],
        "games": [{**value, **{k: frozen[k] for k in ("rank_snapshots", "rank_observations")}}],
        "rank_facts": frozen["rank_facts"],
    }
    receipt = publish(engine, manifest)
    assert publish(engine, manifest) == receipt
    with engine.connect() as conn:
        later = freeze(conn, game("99002"))["rank_snapshots"]["black"]
    assert later["origin"] == "unknown" and later["source_proof"]["basis"] is None


def test_undo_publication_blocks_when_retained_source_dated_binding_depends_on_prior(tmp_path):
    from katrain.kifu_ingest import catalog, orchestration, staging
    from tests.test_kifu_incremental_decision_resume import ReviewedNames, _qualified_target
    from tests.web_ui.test_kifu_incremental_catalog import publish
    import asyncio

    engine = make_engine(tmp_path / "undo-source-dated-dep.db")
    with engine.begin() as conn:
        conn.execute(m.KifuSource.__table__.insert().values(source_key="19x19"))

    # Batch A publishes a bare-grade FORMAT_V1 prior ("九段") using disjoint event "Prior Open".
    prior_sgf = "(;FF[4]GM[1]SZ[19]PB[Black Alias]PW[White Alias]BR[九段]EV[Prior Open]DT[2026-10-08];B[ab])"
    stage_a = staging.Stage(tmp_path / "stage-a")
    stage_a.remember({"id": 98001})
    stage_a.save_sgf("98001", prior_sgf)

    class PriorNames(ReviewedNames):
        async def translate_and_review(self, kind, key, members, *, sources, context):
            if kind == "raw_event":
                context = {
                    **(context or {}),
                    "verified_reuse_displays": {
                        "cn": "先期赛",
                        "tw": "先期賽",
                        "jp": "前期杯",
                        "ko": "전기배",
                        "en": "Prior Open",
                    },
                    "verified_reuse_methods": {lang: "translation" for lang in ("cn", "tw", "jp", "ko", "en")},
                }
            return await super().translate_and_review(kind, key, members, sources=sources, context=context)

    batch_a = asyncio.run(
        orchestration.prepare_staged_games(
            stage_a.items(),
            engine=engine,
            client=None,
            names=PriorNames("prior-v1"),
            decision_store=stage_a,
            check_identities=_qualified_target,
        )
    )
    batch_a["format"] = catalog.FORMAT
    batch_a.pop("rank_facts", None)
    for g in batch_a["games"]:
        g.pop("rank_snapshots", None)
        g.pop("rank_observations", None)
    receipt_a = publish(engine, batch_a)

    # Batch B publishes a source-dated game that binds Batch A's album/source as its basis and observation.
    batch_b = source_dated_manifest(engine, "99001")
    assert batch_b["games"][0]["rank_snapshots"]["black"]["display_rank"] == "9段"
    receipt_b = publish(engine, batch_b)
    assert receipt_b["status"] == "applied"

    # Undo of Batch A must be rejected because Batch B's retained source_dated_rank_bindings depend on it.
    with pytest.raises(ValueError, match="blocks compensation"):
        catalog.undo_publication(engine, receipt_a["batch_id"])
    # Once Batch B itself is undone, compensating Batch A succeeds cleanly.
    assert catalog.undo_publication(engine, receipt_b["batch_id"])["status"] == "undone"
    assert catalog.undo_publication(engine, receipt_a["batch_id"])["status"] == "undone"


def test_same_batch_no_dt_incoming_vetoes_fully_resolved_v3_sibling(tmp_path):
    from katrain.kifu_ingest import ranks

    engine = make_engine(tmp_path / "same-batch-veto.db")
    seed_prior(engine, raw="8p", day="2026-10-01")
    v3_resolved = game("99001", day="2026-10-10", dt="2026-10-10", raw="")
    v3_resolved["sgf_content"] = v3_resolved["sgf_content"].replace("BR[]", "WR[9p]")
    v3_resolved["sgf_sha256"] = sha256(v3_resolved["sgf_content"].encode()).hexdigest()
    v3_resolved["metadata"] = derive_metadata(v3_resolved["sgf_content"])

    no_dt_conflict = game("99002", day="2026-10-08", dt="", raw="9p")
    with engine.connect() as conn:
        first_pass = ranks.freeze_prepared_game_ranks(conn, [v3_resolved, no_dt_conflict], matched_at=WHEN)
        retry_pass = ranks.freeze_prepared_game_ranks(
            conn, [v3_resolved], matched_at=WHEN, incoming_games=[v3_resolved, no_dt_conflict]
        )
    assert first_pass[0]["rank_snapshots"]["black"]["origin"] == "unknown"
    assert first_pass[0]["rank_snapshots"]["black"]["source_proof"]["refusal_reason"] == "incoming_original_conflict"
    assert first_pass[0]["rank_snapshots"] == retry_pass[0]["rank_snapshots"]
