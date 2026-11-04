"""Original numeric ranks as of an explicitly qualified immutable source date.

This is a separate policy. The historical v3 resolver and its receipts are never
rewritten. Incoming observations can veto a prior; they cannot supply a prior.
"""

from copy import deepcopy
from datetime import date
from hashlib import sha256
import re

from sqlalchemy import select

from katrain.core.sgf_parser import SGF
from katrain.kifu_ingest.preparation import derive_metadata
from katrain.kifu_ingest.recent import match_time
from katrain.web.core import models_db as m
from katrain.web.kifu import historical_ranks as h, player_ranks as pr
from katrain.web.kifu.name_candidates import canonical_sha256 as digest
from katrain.web.kifu.source_rank_normalization import trusted_source_link

POLICY_VERSION = "source-dated-rank-as-of-v1"
PROOF_VERSION = "source-dated-rank-proof-v1"
_TARGET = {"day", "kind", "source_key", "source_item_id", "raw_sha256", "sgf_sha256", "source_metadata_sha256"}
_QUAL = {
    "player_ref",
    "target_date",
    "latest_day",
    "professional_max",
    "same_day_ranks",
    "original_observations",
    "incoming_disqualifiers",
}
_SHA = re.compile(r"[0-9a-f]{64}\Z")
_PORTABLE_SCALARS = tuple(k for k in h._SCALARS if k != "id" and not k.endswith("_player_id"))


def is_source_dated_snapshot(value):
    return (
        isinstance(value, dict)
        and value.get("version") == "kifu-rank-snapshot-v1"
        and value.get("policy_version") == POLICY_VERSION
    )


def _hash(value, *, nullable=False):
    return nullable and value is None or isinstance(value, str) and bool(_SHA.fullmatch(value))


def _precise(value):
    if not isinstance(value, str) or not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", value):
        return None
    try:
        return date.fromisoformat(value).isoformat()
    except ValueError:
        return None


def _ref(key, item, body, side):
    return {"source_key": key, "source_item_id": item, "sgf_sha256": sha256(body.encode()).hexdigest(), "slot": side}


def _item(link):
    prefix = f"data/kifu-album/{link['source_key']}/"
    path = link["origin_path"]
    if not isinstance(path, str) or not path.startswith(prefix) or not path.endswith(".sgf"):
        return None
    item = path[len(prefix) : -4]
    return item if re.fullmatch(r"[A-Za-z0-9_-]{1,64}", item) else None


def target_day(game):
    """Return the portable authority and refusal; never substitute an album day."""
    authority = {
        "day": None,
        "kind": "sgf_dt",
        "source_key": game["source_key"],
        "source_item_id": game["source_item_id"],
        "raw_sha256": game.get("raw_sha256"),
        "sgf_sha256": game["sgf_sha256"],
        "source_metadata_sha256": game.get("source_metadata_sha256"),
    }
    try:
        body = game["sgf_content"]
        h.require(isinstance(body, str) and 0 < len(body.encode()) <= h.MAX_SGF_BYTES, "source SGF limit")
        h.require(sha256(body.encode()).hexdigest() == game["sgf_sha256"], "source SGF hash")
        root = SGF.parse_sgf(body)
        raw = root.get_property("DT", "") or ""
        day = _precise(raw)
        metadata = game.get("source_metadata")
        if raw:
            h.require(day is not None, "imprecise DT")
            h.require(game["metadata"].get("date_played") == raw, "root date differs")
            if metadata is not None:
                h.require(
                    derive_metadata(body, metadata, game["source_key"]) == game["metadata"], "derived metadata differs"
                )
                authority["source_metadata_sha256"] = digest(metadata)
                h.require(
                    game.get("source_metadata_sha256", digest(metadata)) == digest(metadata), "metadata hash differs"
                )
        else:
            authority["kind"] = "19x19_play_time"
            h.require(game["source_key"] == "19x19" and isinstance(metadata, dict), "source date missing")
            h.require(str(metadata.get("id")) == game["source_item_id"], "source metadata id differs")
            h.require(game.get("source_metadata_sha256") == digest(metadata), "source metadata hash is not pinned")
            h.require(_hash(game.get("raw_sha256")), "original raw hash missing")
            when = match_time(metadata)
            h.require(when is not None, "source playTime incomplete")
            day = when.date().isoformat()
            h.require(derive_metadata(body, metadata, "19x19") == game["metadata"], "derived metadata differs")
            stack = [root]
            while stack:
                node = stack.pop()
                for prop in ("C", "GC"):
                    for comment in node.get_list_property(prop) or []:
                        if re.search(r"(?<![0-9])2002(?![0-9])", comment):
                            return authority, "untrusted_source_date_context"
                stack.extend(node.children)
        h.require(day not in h.EXCLUDED_INFERENCE_DATES, "excluded source date")
        authority["day"] = day
        return authority, None
    except (TypeError, KeyError, ValueError, AttributeError):
        return authority, "untrusted_target_date"


def _authority_reader(conn, resource):
    # Import lazily: catalog also imports this module for explicit policy paths.
    from katrain.kifu_ingest.catalog import _RankPublicationProof

    return _RankPublicationProof(conn, resource, lock=False)


def _native_manifest_body(conn, artifact, authority, sha):
    full = deepcopy(artifact["logical_manifest"])
    h.require(0 < len(full["games"]) <= 100, "native date manifest game limit")
    for g in full["games"]:
        members = [
            s
            for s in artifact["sources"]
            if (s["source_key"], s["source_item_id"]) == (g["source_key"], g["source_item_id"])
        ]
        h.require(len(members) == 1, "native date member source missing")
        source = members[0]
        h.require(
            all(source.get(k) == g.get(k) for k in ("origin_path", "raw_sha256", "sgf_sha256"))
            and source.get("album_sgf_sha256") == g["sgf_sha256"],
            "native date member source differs",
        )
        a = m.KifuAlbum.__table__
        rows = authority.rows(
            a,
            a.c.id == source["album_id"],
            limit=1,
            columns=[*[a.c[k] for k in h._SCALARS], h._body_length(conn, a.c.sgf_content).label("sgf_bytes")],
        )
        h.require(
            len(rows) == 1
            and rows[0]["source_path"] == g["origin_path"]
            and all(
                rows[0].get(k) == g["metadata"].get(k)
                for k in h._SCALARS
                if k not in {"id", "black_player_id", "white_player_id", "source_path"}
            ),
            "native date member raw changed",
        )
        for side in ("black", "white"):
            pid = rows[0][f"{side}_player_id"]
            canonical = conn.scalar(select(m.KifuPlayer.canonical_name).where(m.KifuPlayer.id == pid)) if pid else None
            h.require(
                g.get("identities", {}).get(side) == ({"canonical_name": canonical} if pid else None),
                "native date member owner changed",
            )
        g["sgf_content"] = h.load_rank_body(conn, rows[0], resource=authority.resource, expected_sha=g["sgf_sha256"])
    h.require(digest(full) == sha, "native date immutable manifest changed")
    return full


def _native_source_parent(conn, album, link, child, authority):
    artifact, sha = child["reviewed_artifact"], child["bundle_sha256"]
    manifest, receipt = artifact.get("logical_manifest"), artifact.get("receipt")
    h.require(
        isinstance(manifest, dict)
        and manifest.get("mode") == "rank_only"
        and artifact.get("publication_format") == "kifu-incremental-manifest-v2"
        and artifact.get("manifest_sha256") == sha
        and isinstance(receipt, dict)
        and receipt.get("status") == "applied"
        and receipt.get("manifest_sha256") == sha
        and receipt.get("batch_id") == child["id"]
        and artifact.get("undo_guard", {}).get("receipt_sha256") == digest(receipt)
        and artifact.get("undo_guard", {}).get("sources_sha256") == digest(artifact.get("sources")),
        "native date child authority changed",
    )
    _native_manifest_body(conn, artifact, authority, sha)
    games = [
        g for g in manifest["games"] if (g["source_key"], g["source_item_id"]) == (link["source_key"], _item(link))
    ]
    h.require(len(games) == 1, "native date child source membership changed")
    game = games[0]
    parent_sha = game.get("rank_correction", {}).get("original_manifest_sha256")
    h.require(_hash(parent_sha), "native date exact parent missing")
    parents = authority.rows(m.KifuNameBatch.__table__, m.KifuNameBatch.bundle_sha256 == parent_sha, limit=1)
    h.require(len(parents) == 1 and parents[0]["status"] == "applied", "native date parent missing or undone")
    parent = dict(parents[0])
    original = parent["reviewed_artifact"].get("logical_manifest", {})
    h.require(not original.get("mode"), "native date discovery allows only one parent hop")
    members = [
        g
        for g in original.get("games", [])
        if (g["source_key"], g["source_item_id"]) == (link["source_key"], _item(link))
    ]
    h.require(
        len(members) == 1
        and all(
            game.get(k) == members[0].get(k)
            for k in ("origin_path", "raw_sha256", "sgf_sha256", "metadata", "source_metadata", "identities")
        )
        and game["rank_correction"].get("expected_snapshots")
        == {side: s["content_sha256"] for side, s in members[0].get("rank_snapshots", {}).items()},
        "native date child exact parent/source changed",
    )
    t = m.KifuAlbumRankSnapshot.__table__
    current = authority.rows(t, t.c.album_id == album["id"], limit=2)
    h.require(len(current) == 2, "native date child current slots missing")
    for row in current:
        h.require(
            row["native_batch_id"] == child["id"]
            and row["snapshot"] == game["rank_snapshots"].get(row["side"])
            and row["snapshot_sha256"] == row["snapshot"]["content_sha256"],
            "native date child current slot changed",
        )
        journal = authority.journal(child["id"], row["id"])
        h.require(
            journal["after_image"] == dict(row)
            and journal["before_image"] == authority.journal(parent["id"], row["id"])["after_image"],
            "native date child single-hop journal changed",
        )
    return parent


def _native_game(conn, album, link, authority, *, expected_manifest_sha256=None):
    """Resolve only this album's bounded current native memberships, not a scan."""
    a = m.KifuAlbum.__table__
    full_album = authority.rows(a, a.c.id == album["id"], limit=1, columns=[c for c in a.c if c.name != "sgf_content"])
    h.require(len(full_album) == 1, "native date source album missing")
    album = {**dict(full_album[0]), "sgf_content": album["sgf_content"]}
    if expected_manifest_sha256 is not None:
        batches = authority.rows(
            m.KifuNameBatch.__table__, m.KifuNameBatch.bundle_sha256 == expected_manifest_sha256, limit=1
        )
        h.require(
            len(batches) == 1 and batches[0]["status"] == "applied", "frozen native date parent missing or undone"
        )
        ids = {batches[0]["id"]}
        authority.batches[batches[0]["id"]] = dict(batches[0])
    else:
        t = m.KifuAlbumRankSnapshot.__table__
        ids = {
            row[0]
            for row in conn.execute(select(t.c.native_batch_id).where(t.c.album_id == album["id"]))
            if row[0] is not None
        }
        h.require(len(ids) <= 2, "native source date authority ambiguous")
    found = []
    for batch_id in sorted(ids):
        batch = authority.batch(batch_id)
        if not batch or batch["status"] != "applied":
            continue
        artifact = batch["reviewed_artifact"]
        if expected_manifest_sha256 is None and artifact.get("publication_mode") == "rank_only":
            batch = _native_source_parent(conn, album, link, batch, authority)
            artifact = batch["reviewed_artifact"]
            batch_id = batch["id"]
        manifest = artifact.get("logical_manifest")
        receipt = artifact.get("receipt")
        if (
            not isinstance(manifest, dict)
            or not isinstance(receipt, dict)
            or artifact.get("publication_format") != "kifu-incremental-manifest-v2"
            or manifest.get("mode")
            or artifact.get("publication_mode")
        ):
            continue
        sha = batch["bundle_sha256"]
        h.require(
            artifact.get("manifest_sha256") == receipt.get("manifest_sha256") == sha
            and receipt.get("batch_id") == batch_id
            and receipt.get("status") == "applied"
            and artifact.get("undo_guard", {}).get("receipt_sha256") == digest(receipt)
            and artifact.get("undo_guard", {}).get("sources_sha256") == digest(artifact.get("sources")),
            "native source date receipt changed",
        )
        item = _item(link)
        games = [
            g
            for g in manifest.get("games", [])
            if (g.get("source_key"), g.get("source_item_id")) == (link["source_key"], item)
        ]
        sources = [
            s
            for s in artifact.get("sources", [])
            if (s.get("source_key"), s.get("source_item_id"), s.get("album_id"))
            == (link["source_key"], item, album["id"])
        ]
        members = [
            r
            for r in receipt.get("games", [])
            if (r.get("source_key"), r.get("source_item_id"), r.get("album_id"))
            == (link["source_key"], item, album["id"])
        ]
        if len(games) != 1 or len(sources) != 1 or len(members) != 1:
            continue
        game = {**games[0], "sgf_content": album["sgf_content"]}
        h.require(
            game.get("origin_path") == link["origin_path"] == album["source_path"]
            and all(sources[0].get(k) == game.get(k) for k in ("raw_sha256", "sgf_sha256", "origin_path"))
            and sources[0].get("album_sgf_sha256") == game["sgf_sha256"],
            "native date source changed",
        )
        # Native manifests freeze all original metadata, so their immutable hash
        # pins this value even when an older format has no duplicate digest field.
        game["source_metadata_sha256"] = digest(game.get("source_metadata"))
        authority_date, refusal = target_day(game)
        h.require(
            refusal is None and all(album.get(k) == v for k, v in game["metadata"].items()),
            "native date metadata changed",
        )
        _native_manifest_body(conn, artifact, authority, sha)
        found.append((authority_date, sha))
    h.require(len({digest(x) for x in found}) <= 1, "native date source authority ambiguous")
    return found[0] if found else None


def _candidate(conn, item, resource, authority, *, expected_date_authority=None):
    album, side, link = deepcopy(item["album"]), item["side"], item["link"]
    album["sgf_content"] = h.load_rank_body(conn, album, resource=resource)
    original = h.validate_rank_source_metadata(album, resource=resource)
    source_item = _item(link)
    h.require(source_item is not None, "original source item invalid")
    raw_dt = original["raw_date"]
    if raw_dt:
        day = _precise(raw_dt)
        if day is None or day in h.EXCLUDED_INFERENCE_DATES:
            return None
        auth = {
            "day": day,
            "kind": "sgf_dt",
            "source_key": link["source_key"],
            "source_item_id": source_item,
            "raw_sha256": None,
            "sgf_sha256": sha256(album["sgf_content"].encode()).hexdigest(),
            "source_metadata_sha256": None,
            "native_manifest_sha256": None,
        }
    else:
        native = _native_game(
            conn,
            album,
            link,
            authority,
            expected_manifest_sha256=(expected_date_authority or {}).get("native_manifest_sha256"),
        )
        if native is None:
            return None
        auth, native_sha = native
        auth = {**auth, "native_manifest_sha256": native_sha}
    h.require(auth["day"] == item["day"], "original scalar date differs")
    return {
        **item,
        "album": album,
        "date_authority": auth,
        "source_ref": {
            "kind": "explicit_album_rank",
            **_ref(link["source_key"], source_item, album["sgf_content"], side),
        },
    }


def _observation(item, authority=None):
    album, side, grade = item["album"], item["side"], item["grade"]
    value = {
        "source_ref": {
            "source_key": item["link"]["source_key"],
            "origin_path": item["link"]["origin_path"],
            "slot": side,
        },
        "player_ref": item["owner"],
        "raw_name": album.get(f"player_{side}"),
        "raw_rank": album.get(f"{side}_rank") or "",
        "day": item["day"],
        "date_authority": authority,
        "rank_value": grade["rank_value"] if grade else None,
        "rank_system": grade["rank_system"] if grade else None,
        "scalar_sha256": digest({k: album.get(k) for k in _PORTABLE_SCALARS}),
    }
    value["content_sha256"] = digest(value)
    return value


def _incompatible(left, right):
    return left["rank_value"] != right["rank_value"] or (
        left["rank_system"] != right["rank_system"]
        and "dan_unspecified" not in (left["rank_system"], right["rank_system"])
    )


def _source_observations(game, *, matched_at):
    """Keep a literal original grade even when source playTime is untrusted."""
    from katrain.kifu_ingest.ranks import freeze_game_ranks

    _authority, refusal = target_day(game)
    original = game
    if refusal and not (SGF.parse_sgf(game["sgf_content"]).get_property("DT", "") or ""):
        # A rootless original grade has no date of its own. A refused album
        # playTime must not leak into its immutable fact as an as-of date.
        original = {**game, "metadata": {**game["metadata"], "date_sort": None}}
    return freeze_game_ranks(original, matched_at=matched_at)


def _reuse_selected_fact(authority, player_id, fact, cache):
    """Reuse only the exact immutable dated fact, never the current projection."""
    if fact is None:
        return None
    key = player_id, fact["content_sha256"]
    if key not in cache:
        table = m.KifuPlayerRankHistory.__table__
        rows = authority.rows(
            table, (table.c.player_id == player_id) & (table.c.content_sha256 == fact["content_sha256"]), limit=1
        )
        cache[key] = None
        if rows and rows[0]["status"] == "qualified":
            stored = pr._row_fact(rows[0], fact["player_ref"]["canonical_name"])
            authority.resource.remember_body(stored["evidence"]["grade"]["sgf_content"])
            h.require(
                {k: v for k, v in stored.items() if k != "observed_at"}
                == {k: v for k, v in fact.items() if k != "observed_at"},
                "stored selected original rank fact changed",
            )
            cache[key] = stored
    stored = cache[key]
    return {**deepcopy(stored), "observed_at": fact["observed_at"]} if stored is not None else fact


def freeze_source_dated_game_ranks(conn, games, *, matched_at=None, resource=None, incoming_games=None):
    """Read-only bounded preparation; no inferred snapshot is positive evidence."""
    from katrain.kifu_ingest.ranks import freeze_game_ranks, snapshot_sha256, _display, _utc, historical_game_targets

    h.require(isinstance(games, (list, tuple)) and 0 < len(games) <= 100, "source-date incoming limit")
    incoming_games = games if incoming_games is None else incoming_games
    h.require(
        isinstance(incoming_games, (list, tuple)) and 0 < len(incoming_games) <= 100,
        "source-date incoming context limit",
    )
    h.require(
        {(g["source_key"], g["source_item_id"]) for g in games}
        <= {(g["source_key"], g["source_item_id"]) for g in incoming_games},
        "source-date incoming context missing target",
    )
    resource = resource or h.EvidenceBudget()
    when = _utc(matched_at)
    targets = historical_game_targets(games)
    owners = [h._owner(conn, entry) for entry in targets]
    h.require(len({o["canonical_name"] for o, _ in owners if o}) <= 200, "source-date owner limit")
    dates = [target_day(game) for game in games]
    incoming_dates = [target_day(game) for game in incoming_games]
    owner_dates = {}
    for index, (owner, pid) in enumerate(owners):
        auth, reason = dates[index // 2]
        if pid and not reason:
            owner_dates[pid] = max(auth["day"], owner_dates.get(pid, auth["day"]))
    authority = _authority_reader(conn, resource)
    for pid in owner_dates:
        authority.preflight_fact_owner(pid)
    identity = pr.lookup_professional_identity_evidence(conn, set(owner_dates))
    scalar_before_cohort = authority.scalar_bytes
    try:
        with h._bounded_queries(conn):
            cohort, _links, index = h._cohort(conn, owner_dates)
        authority.scalar_bytes += h._json_size(cohort)
        if authority.scalar_bytes > h.MAX_SCALAR_BYTES:
            raise h._Deferred("source-date scalar resource budget")
        deferred = False
    except h._Deferred:
        authority.scalar_bytes = scalar_before_cohort
        cohort, index, deferred = [], {}, True
    incoming_paths = {g["origin_path"] for g in incoming_games}
    fact_cache = {}
    result = []
    for gi, game in enumerate(games):
        resource.remember_body(game["sgf_content"])
        source = _source_observations(game, matched_at=when)
        snapshots, facts = {}, deepcopy(source["rank_facts"])
        for si, side in enumerate(("black", "white")):
            owner, pid = owners[2 * gi + si]
            target, date_reason = dates[gi]
            original = source["rank_snapshots"][side]
            reason, selected, fact = date_reason, None, None
            observations, incoming = [], []
            candidates = [
                x
                for x in cohort
                if x["player_id"] == pid
                and target["day"]
                and x["day"] <= target["day"]
                and x["album"]["source_path"] not in incoming_paths
            ]
            candidates.sort(key=lambda x: (x["day"], h._tie(x)), reverse=True)
            qual = {
                "player_ref": deepcopy(owner),
                "target_date": target["day"],
                "latest_day": None,
                "professional_max": None,
                "same_day_ranks": [],
                "original_observations": observations,
                "incoming_disqualifiers": incoming,
            }
            if original["raw_rank"]:
                fact = facts.get(original["rank_fact_sha256"])
                reason = date_reason or (None if fact else "invalid_source_rank")
                if date_reason and fact is not None and fact["source_as_of"] != target["day"]:
                    # A precise literal DT can remain an original observation,
                    # while an excluded inference date supplies no basis here.
                    fact = None
            elif not reason:
                if not owner or not pid:
                    reason = "unusable_identity"
                elif deferred:
                    reason = "resource_deferred"
                else:
                    candidate_deferred = False
                    for ci, candidate in enumerate(candidates):
                        qualified = None
                        if ci < 3 and (selected is None or candidate["day"] >= selected["day"]):
                            try:
                                qualified = _candidate(conn, candidate, resource, authority)
                            except h._Deferred:
                                candidate_deferred = True
                            except (ValueError, TypeError, KeyError):
                                qualified = None
                        obs = _observation(candidate, qualified["date_authority"] if qualified else None)
                        observations.append(obs)
                        if selected is None and qualified is not None and candidate["grade"]:
                            selected = qualified
                    # Freeze only the nearer interval and a necessary older
                    # professional maximum anchor; old unrelated scalars are
                    # a bounded discovery input, not permanent card evidence.
                    pro = [c for c in candidates if c["grade"] and c["grade"]["rank_system"] == "professional_dan"]
                    pro_max = max((c["grade"]["rank_value"] for c in pro), default=None)
                    anchor = next((c for c in pro if c["grade"]["rank_value"] == pro_max), None)
                    material_keys = {
                        (c["link"]["origin_path"], c["side"])
                        for c in candidates
                        if selected
                        and c["day"] >= selected["day"]
                        or not selected
                        and c in candidates[:3]
                        or anchor is c
                    }
                    observations[:] = [
                        o
                        for o in observations
                        if (o["source_ref"]["origin_path"], o["source_ref"]["slot"]) in material_keys
                    ]
                    reason = (
                        ("resource_deferred" if candidate_deferred else "no_prior_original")
                        if selected is None
                        else None
                    )
                    if selected is not None:
                        grade = selected["grade"]
                        latest = [c for c in candidates if c["day"] == selected["day"] and c["grade"]]
                        qual["latest_day"] = selected["day"]
                        qual["same_day_ranks"] = h._rank_set(latest)
                        professional = [
                            c["grade"]["rank_value"]
                            for c in candidates
                            if c["grade"] and c["grade"]["rank_system"] == "professional_dan"
                        ]
                        qual["professional_max"] = max(professional, default=None)
                        if h._conflict(latest):
                            reason = "same_day_conflict"
                        elif any(c.get("refusal_reason") for c in candidates if c["day"] >= selected["day"]):
                            reason = "root_name_rank_conflict"
                        elif (
                            qual["professional_max"]
                            and grade["rank_system"] in {"professional_dan", "dan_unspecified"}
                            and grade["rank_value"] < qual["professional_max"]
                        ):
                            reason = "professional_grade_decrease"
                        elif any(
                            c["day"] >= selected["day"] and c["grade"] and _incompatible(c["grade"], grade)
                            for c in candidates
                        ):
                            reason = "incompatible_original_observation"
                        for ii, other in enumerate(incoming_games):
                            oa, refusal = incoming_dates[ii]
                            if refusal or oa["day"] > target["day"]:
                                continue
                            for oside in ("black", "white"):
                                if other.get("identities", {}).get(oside) != owner:
                                    continue
                                raw = other["metadata"].get(f"{oside}_rank") or ""
                                observed, invalid = h._grade(
                                    other["metadata"].get(f"player_{oside}"), raw, other["source_key"]
                                )
                                decrease = (
                                    observed
                                    and observed["rank_system"] == "professional_dan"
                                    and grade["rank_system"] in {"professional_dan", "dan_unspecified"}
                                    and observed["rank_value"] > grade["rank_value"]
                                )
                                if (
                                    invalid
                                    or decrease
                                    or oa["day"] >= selected["day"]
                                    and observed
                                    and _incompatible(observed, grade)
                                ):
                                    incoming.append(
                                        {
                                            "source_ref": _ref(
                                                other["source_key"],
                                                other["source_item_id"],
                                                other["sgf_content"],
                                                oside,
                                            ),
                                            "day": oa["day"],
                                            "raw_rank": raw,
                                            "refusal_reason": invalid,
                                            **{k: (observed or {}).get(k) for k in ("rank_value", "rank_system")},
                                        }
                                    )
                        if incoming:
                            reason = "incoming_original_conflict"
                        if not reason:
                            fact = pr.build_source_rank_fact(
                                canonical_name=owner["canonical_name"],
                                raw_rank=selected["album"][f"{selected['side']}_rank"],
                                sgf_content=selected["album"]["sgf_content"],
                                slot=selected["side"],
                                source_ref=selected["source_ref"],
                                source_as_of=selected["day"],
                                identity_evidence=identity.get(pid),
                                observed_at=when,
                            )
            if selected is not None and fact is not None:
                fact = _reuse_selected_fact(authority, pid, fact, fact_cache)
            basis = None
            if fact:
                facts.setdefault(fact["content_sha256"], fact)
                da = selected["date_authority"] if selected else {**target, "native_manifest_sha256": None}
                basis = {
                    "fact_sha256": fact["content_sha256"],
                    "source_ref": deepcopy(fact["source_ref"]),
                    "date_authority": da,
                    "identity_capture_sha256": (fact["evidence"]["professional_identity"] or {}).get("capture_sha256"),
                }
            proof_bytes = h._json_size({"target": target, "basis": basis, "qualification": qual})
            if authority.scalar_bytes + proof_bytes > h.MAX_SCALAR_BYTES and not original["raw_rank"]:
                reason, fact, basis = "resource_deferred", None, None
                qual = {
                    "player_ref": deepcopy(owner),
                    "target_date": target["day"],
                    "latest_day": None,
                    "professional_max": None,
                    "same_day_ranks": [],
                    "original_observations": [],
                    "incoming_disqualifiers": [],
                }
                facts = {
                    key: value
                    for key, value in facts.items()
                    if key in source["rank_facts"] or any(s["rank_fact_sha256"] == key for s in snapshots.values())
                }
                proof_bytes = h._json_size({"target": target, "basis": basis, "qualification": qual})
            authority.scalar_bytes += proof_bytes
            h.require(authority.scalar_bytes <= h.MAX_SCALAR_BYTES, "source-date scalar proof resource budget")
            proof = {
                "version": PROOF_VERSION,
                "target": deepcopy(target),
                "basis": basis,
                "qualification": qual,
                "refusal_reason": reason,
            }
            proof["content_sha256"] = digest(proof)
            snapshot = {
                **original,
                "policy_version": POLICY_VERSION,
                "origin": "source" if original["raw_rank"] else "historical_prior" if fact else "unknown",
                "display_rank": original["display_rank"] if original["raw_rank"] else _display(fact) if fact else "",
                "rank_value": fact["rank_value"] if fact else original["rank_value"],
                "rank_system": fact["rank_system"] if fact else original["rank_system"],
                "rank_fact_sha256": fact["content_sha256"] if fact else None,
                "source_as_of": fact["source_as_of"] if fact else None,
                "valid_from": None,
                "observed_at": fact["observed_at"] if fact else when,
                "source_proof": proof,
            }
            snapshot["content_sha256"] = snapshot_sha256(snapshot)
            validate_snapshot(snapshot)
            snapshots[side] = snapshot
        result.append(
            {"rank_snapshots": snapshots, "rank_observations": source["rank_observations"], "rank_facts": facts}
        )
    return result


def _validate_authority(value, *, basis=False):
    h.require(
        isinstance(value, dict) and set(value) == (_TARGET | {"native_manifest_sha256"} if basis else _TARGET),
        "source-date authority shape",
    )
    h.require(
        value["kind"] in {"sgf_dt", "19x19_play_time"}
        and (value["day"] is None or _precise(value["day"]) == value["day"]),
        "source-date authority date",
    )
    h.require(
        isinstance(value["source_key"], str)
        and re.fullmatch(r"[a-z0-9_-]{1,64}", value["source_key"])
        and isinstance(value["source_item_id"], str)
        and re.fullmatch(r"[A-Za-z0-9_-]{1,64}", value["source_item_id"])
        and _hash(value["sgf_sha256"])
        and all(_hash(value[k], nullable=True) for k in ("raw_sha256", "source_metadata_sha256")),
        "source-date authority source",
    )
    if basis:
        h.require(
            value["day"] is not None
            and value["day"] not in h.EXCLUDED_INFERENCE_DATES
            and _hash(value["native_manifest_sha256"], nullable=True),
            "source-date basis date",
        )
        if value["kind"] == "19x19_play_time":
            h.require(
                all(_hash(value[k]) for k in ("raw_sha256", "source_metadata_sha256", "native_manifest_sha256")),
                "source-date native basis missing",
            )


def validate_snapshot(snapshot):
    from katrain.kifu_ingest.ranks import _FIELDS, snapshot_sha256, _display, _utc

    h.require(is_source_dated_snapshot(snapshot) and set(snapshot) == _FIELDS, "source-date snapshot shape")
    h.require(snapshot["content_sha256"] == snapshot_sha256(snapshot), "source-date snapshot hash")
    proof = snapshot["source_proof"]
    h.require(
        isinstance(proof, dict)
        and set(proof) == {"version", "target", "basis", "qualification", "refusal_reason", "content_sha256"}
        and proof["version"] == PROOF_VERSION
        and proof["content_sha256"] == digest({k: v for k, v in proof.items() if k != "content_sha256"}),
        "source-date proof envelope/hash",
    )
    h.require(h._json_size(proof) <= h.MAX_SCALAR_BYTES, "source-date proof budget")
    _validate_authority(proof["target"])
    q, basis, ref = proof["qualification"], proof["basis"], snapshot["source_ref"]
    h.require(
        isinstance(q, dict)
        and set(q) == _QUAL
        and q["player_ref"] == snapshot["player_ref"]
        and q["target_date"] == proof["target"]["day"],
        "source-date qualification shape",
    )
    h.require(q["latest_day"] is None or _precise(q["latest_day"]) is not None, "source-date qualification day")
    h.require(
        q["professional_max"] is None or type(q["professional_max"]) is int and 1 <= q["professional_max"] <= 9,
        "source-date qualification maximum",
    )
    h.require(
        all(
            isinstance(q[k], list) and len(q[k]) <= h.MAX_SCALAR_ROWS
            for k in ("same_day_ranks", "original_observations", "incoming_disqualifiers")
        ),
        "source-date qualification bounds",
    )
    for observation in q["original_observations"]:
        h.require(
            isinstance(observation, dict)
            and set(observation)
            == {
                "source_ref",
                "player_ref",
                "raw_name",
                "raw_rank",
                "day",
                "date_authority",
                "rank_value",
                "rank_system",
                "scalar_sha256",
                "content_sha256",
            }
            and observation["content_sha256"] == digest({k: v for k, v in observation.items() if k != "content_sha256"})
            and observation["player_ref"] == snapshot["player_ref"]
            and _precise(observation["day"]) is not None
            and _hash(observation["scalar_sha256"]),
            "source-date original observation proof",
        )
        oref = observation["source_ref"]
        h.require(
            isinstance(oref, dict)
            and set(oref) == {"source_key", "origin_path", "slot"}
            and isinstance(oref["origin_path"], str)
            and 0 < len(oref["origin_path"]) <= 1024
            and oref["slot"] in {"black", "white"},
            "source-date observation source",
        )
        if observation["date_authority"] is not None:
            _validate_authority(observation["date_authority"], basis=True)
    for observed in q["incoming_disqualifiers"]:
        h.require(
            isinstance(observed, dict)
            and set(observed) == {"source_ref", "day", "raw_rank", "refusal_reason", "rank_value", "rank_system"}
            and isinstance(observed["source_ref"], dict)
            and set(observed["source_ref"]) == {"source_key", "source_item_id", "sgf_sha256", "slot"}
            and _hash(observed["source_ref"]["sgf_sha256"])
            and _precise(observed["day"]) is not None,
            "source-date incoming disqualifier proof",
        )
    h.require(
        isinstance(ref, dict)
        and set(ref) == {"source_key", "source_item_id", "sgf_sha256", "slot"}
        and all(ref[k] == proof["target"][k] for k in ("source_key", "source_item_id", "sgf_sha256"))
        and ref["slot"] in {"black", "white"},
        "source-date snapshot source",
    )
    h._validate_owner(snapshot["player_ref"])
    h.require(
        snapshot["origin"] in {"source", "historical_prior", "unknown"}
        and all(isinstance(snapshot[k], str) and len(snapshot[k]) <= 128 for k in ("raw_rank", "display_rank")),
        "source-date display",
    )
    if snapshot["origin"] == "unknown":
        h.require(
            not snapshot["raw_rank"]
            and snapshot["display_rank"] == ""
            and basis is None
            and snapshot["rank_fact_sha256"] is None
            and snapshot["rank_value"] is None
            and snapshot["rank_system"] is None
            and snapshot["source_as_of"] is None
            and isinstance(proof["refusal_reason"], str)
            and 0 < len(proof["refusal_reason"]) <= 64,
            "source-date unknown",
        )
    elif basis is not None:
        h.require(
            set(basis) == {"fact_sha256", "source_ref", "date_authority", "identity_capture_sha256"}
            and basis["fact_sha256"] == snapshot["rank_fact_sha256"]
            and _hash(basis["fact_sha256"])
            and _hash(basis["identity_capture_sha256"], nullable=True),
            "source-date basis shape",
        )
        if snapshot["origin"] == "source":
            h.require(
                bool(snapshot["raw_rank"])
                and basis["source_ref"] == {"kind": "explicit_album_rank", **ref}
                and basis["date_authority"] == {**proof["target"], "native_manifest_sha256": None},
                "source-date current source binding",
            )
            _validate_authority(proof["target"])
        else:
            _validate_authority(basis["date_authority"], basis=True)
        h.require(
            snapshot["source_as_of"] == basis["date_authority"]["day"]
            and (snapshot["origin"] == "source" or snapshot["source_as_of"] <= proof["target"]["day"])
            and type(snapshot["rank_value"]) is int
            and snapshot["rank_system"] in {"dan_unspecified", "professional_dan", "amateur_dan", "kyu"}
            and 1 <= snapshot["rank_value"] <= (30 if snapshot["rank_system"] == "kyu" else 9),
            "source-date grade/date",
        )
        if snapshot["origin"] == "historical_prior":
            h.require(
                not snapshot["raw_rank"]
                and snapshot["display_rank"] == _display(snapshot)
                and proof["refusal_reason"] is None,
                "source-date inferred display",
            )
            h.require(
                q["latest_day"] == snapshot["source_as_of"]
                and any(
                    o["date_authority"] == basis["date_authority"]
                    and o["source_ref"]
                    == {
                        "source_key": basis["source_ref"]["source_key"],
                        "origin_path": pr._source_path(basis["source_ref"]),
                        "slot": basis["source_ref"]["slot"],
                    }
                    for o in q["original_observations"]
                ),
                "source-date selected original missing",
            )
    else:
        h.require(
            snapshot["origin"] == "source" and bool(snapshot["raw_rank"]) and snapshot["rank_fact_sha256"] is None,
            "source-date original rank",
        )
    h.require(snapshot["valid_from"] is None, "source-date cannot establish promotion")
    _utc(snapshot["observed_at"])
    _utc(snapshot["matched_at"])
    return snapshot


def validate_game_slot(game, side, snapshot, observations, facts, used):
    """Portable validation does not confer local native publication authority."""
    from katrain.kifu_ingest.ranks import freeze_game_ranks, _display

    validate_snapshot(snapshot)
    authority, reason = target_day(game)
    h.require(
        snapshot["source_proof"]["target"] == authority
        and snapshot["source_ref"] == _ref(game["source_key"], game["source_item_id"], game["sgf_content"], side)
        and snapshot["player_ref"] == game.get("identities", {}).get(side),
        "source-date target binding changed",
    )
    original = _source_observations(game, matched_at=snapshot["matched_at"])
    h.require(
        snapshot["raw_rank"] == original["rank_snapshots"][side]["raw_rank"]
        and observations[side] == original["rank_observations"][side],
        "source-date original observation changed",
    )
    for reference in (observations[side], snapshot["rank_fact_sha256"]):
        if reference:
            h.require(
                reference in facts and facts[reference]["player_ref"] == snapshot["player_ref"],
                "source-date fact owner/reference changed",
            )
            used.add(reference)
    fact = facts.get(snapshot["rank_fact_sha256"])
    basis = snapshot["source_proof"]["basis"]
    if fact:
        h.require(
            basis is not None
            and basis["source_ref"] == fact["source_ref"]
            and all(snapshot[k] == fact[k] for k in ("rank_value", "rank_system", "source_as_of", "valid_from"))
            and basis["identity_capture_sha256"]
            == (fact["evidence"]["professional_identity"] or {}).get("capture_sha256"),
            "source-date fact basis changed",
        )
        if snapshot["origin"] == "source":
            h.require(
                snapshot["rank_fact_sha256"] == observations[side]
                and snapshot["display_rank"] == original["rank_snapshots"][side]["display_rank"],
                "source-date raw precedence changed",
            )
        else:
            h.require(
                reason is None and snapshot["display_rank"] == _display(fact), "source-date inferred grade changed"
            )
    if observations[side]:
        reference = observations[side]
        h.require(
            {k: v for k, v in facts[reference].items() if k != "observed_at"}
            == {k: v for k, v in original["rank_facts"][reference].items() if k != "observed_at"},
            "source-date raw fact changed",
        )


def verify_initial(conn, manifest, *, resource=None):
    """Recheck qualification in the caller's existing publication writer lock."""
    resource = resource or h.EvidenceBudget()
    decisions = freeze_source_dated_game_ranks(
        conn,
        manifest["games"],
        matched_at=next(
            s["matched_at"]
            for g in manifest["games"]
            for s in g["rank_snapshots"].values()
            if is_source_dated_snapshot(s)
        ),
        resource=resource,
    )
    for game, current in zip(manifest["games"], decisions):
        for side, frozen in game["rank_snapshots"].items():
            if is_source_dated_snapshot(frozen):
                from katrain.kifu_ingest.ranks import snapshot_sha256

                checked = {
                    **current["rank_snapshots"][side],
                    "matched_at": frozen["matched_at"],
                    "observed_at": frozen["observed_at"],
                }
                checked["content_sha256"] = snapshot_sha256(checked)
                h.require(frozen == checked, "source-date qualification/cohort changed")


def bind_snapshot(conn, game, side, snapshot, album_id, *, resource=None, authority=None):
    """Bind frozen inputs only. No candidate selection or newer rank discovery."""
    validate_snapshot(snapshot)
    resource = resource or h.EvidenceBudget()
    authority = authority or _authority_reader(conn, resource)
    a = m.KifuAlbum.__table__

    def album(path):
        rows = authority.rows(
            a,
            a.c.source_path == path,
            limit=1,
            columns=[*[a.c[k] for k in h._SCALARS], h._body_length(conn, a.c.sgf_content).label("sgf_bytes")],
        )
        h.require(len(rows) == 1, "source-date exact original missing")
        return dict(rows[0])

    target = album(game["origin_path"])
    owner = snapshot["player_ref"]
    pid = target[f"{side}_player_id"]
    canonical = conn.scalar(select(m.KifuPlayer.canonical_name).where(m.KifuPlayer.id == pid)) if pid else None
    h.require(
        target["id"] == album_id and owner == ({"canonical_name": canonical} if pid else None),
        "source-date local target owner changed",
    )
    body = h.load_rank_body(conn, target, resource=resource, expected_sha=game["sgf_sha256"])
    h.require(
        body == game["sgf_content"]
        and all(
            target.get(k) == game["metadata"].get(k)
            for k in h._SCALARS
            if k not in {"id", "black_player_id", "white_player_id", "source_path"}
        ),
        "source-date local target raw changed",
    )
    links = h._links(conn, [album_id])
    link = trusted_source_link({**target, "sgf_content": body}, links.get(album_id, []))
    h.require(
        link is not None and _item(link) == game["source_item_id"] and link["source_key"] == game["source_key"],
        "source-date target source changed",
    )
    value = {
        "target": {
            "album_id": album_id,
            "side": side,
            "snapshot_sha256": snapshot["content_sha256"],
            "player_id": pid,
            "source_link_id": link["id"],
            "source_id": link["source_id"],
            "sgf_sha256": game["sgf_sha256"],
            "scalar_preimage": {k: target[k] for k in h._SCALARS},
        },
        "basis": None,
        "observations": [],
    }
    for observation in snapshot["source_proof"]["qualification"]["original_observations"]:
        ref = observation["source_ref"]
        prior = album(ref["origin_path"])
        h.require(
            digest({k: prior[k] for k in _PORTABLE_SCALARS}) == observation["scalar_sha256"],
            "source-date frozen observation changed",
        )
        value["observations"].append(
            {"album_id": prior["id"], "side": ref["slot"], "scalar_preimage": {k: prior[k] for k in h._SCALARS}}
        )
    basis = snapshot["source_proof"]["basis"]
    if basis is not None:
        ref = basis["source_ref"]
        prior = album(pr._source_path(ref))
        pside = ref["slot"]
        h.require(prior[f"{pside}_player_id"] == pid, "source-date basis owner changed")
        prior_links = h._links(conn, [prior["id"]])
        plink = trusted_source_link(prior, prior_links.get(prior["id"], []))
        h.require(plink is not None, "source-date basis source changed")
        observed = {"album": prior, "side": pside, "link": plink, "day": basis["date_authority"]["day"]}
        if snapshot["origin"] == "source":
            qualified = {
                "album": {**prior, "sgf_content": body},
                "date_authority": {**snapshot["source_proof"]["target"], "native_manifest_sha256": None},
                "source_ref": {"kind": "explicit_album_rank", **snapshot["source_ref"]},
            }
        else:
            qualified = _candidate(conn, observed, resource, authority, expected_date_authority=basis["date_authority"])
        h.require(
            qualified is not None
            and qualified["date_authority"] == basis["date_authority"]
            and qualified["source_ref"] == ref,
            "source-date frozen date authority changed",
        )
        authority.preflight_fact_owner(pid)
        history = m.KifuPlayerRankHistory.__table__
        rows = authority.rows(
            history, (history.c.player_id == pid) & (history.c.content_sha256 == basis["fact_sha256"]), limit=1
        )
        h.require(len(rows) == 1, "source-date frozen original fact missing")
        fact = pr._row_fact(rows[0], owner["canonical_name"])
        h.require(
            fact["content_sha256"] == basis["fact_sha256"]
            and fact["source_ref"] == ref
            and fact["source_as_of"] == snapshot["source_as_of"]
            and fact["evidence"]["grade"]["sgf_content"] == qualified["album"]["sgf_content"]
            and fact["evidence"]["grade"]["raw_rank"] == qualified["album"][f"{pside}_rank"]
            and (fact["evidence"]["professional_identity"] or {}).get("capture_sha256")
            == basis["identity_capture_sha256"],
            "source-date frozen original fact changed",
        )
        authority.preflight_fact_owner(pid)
        authority.preflight_fact_source(fact, pid, [])
        pr.verify_rank_fact_for_player(
            conn,
            pid,
            fact,
            identity_index=authority.fact_identity_index({"rank_facts": {fact["content_sha256"]: fact}}),
        )
        value["basis"] = {
            "album_id": prior["id"],
            "side": pside,
            "player_id": pid,
            "source_link_id": plink["id"],
            "source_id": plink["source_id"],
            "sgf_sha256": ref["sgf_sha256"],
            "native_manifest_sha256": basis["date_authority"]["native_manifest_sha256"],
            "date_authority": deepcopy(basis["date_authority"]),
            "scalar_preimage": {k: prior[k] for k in h._SCALARS},
        }
    value["content_sha256"] = digest(value)
    return value


def manifest_bindings(conn, manifest, results, *, resource=None, rank_dispositions=None):
    by_source = {(r["source_key"], r["source_item_id"]): r["album_id"] for r in results}
    resource = resource or h.EvidenceBudget()
    retained = {
        (x["outcome"]["source_key"], x["outcome"]["source_item_id"], x["outcome"]["side"])
        for x in rank_dispositions or []
        if x["outcome"]["status"] != "applied"
    }
    return [
        bind_snapshot(
            conn, game, side, snapshot, by_source[game["source_key"], game["source_item_id"]], resource=resource
        )
        for game in manifest["games"]
        for side, snapshot in game["rank_snapshots"].items()
        if is_source_dated_snapshot(snapshot) and (game["source_key"], game["source_item_id"], side) not in retained
    ]


FIXED_SOURCE_IDS = frozenset({"92176443", "92225286", "92228997"})


def prepare_fixed_rank_correction(
    conn, *, original_manifest_sha256, expected_snapshots, publication_key, matched_at=None
):
    """Prepare exactly the three reviewed source members; performs no writes.

    The caller supplies the pinned parent SHA and all six audited beforeimage
    SHAs and owns the read-only transaction. This returns an ordinary rank_only
    manifest; applying it is a separate, explicit native publication operation.
    """
    from katrain.kifu_ingest import catalog, ranks

    h.require(
        _hash(original_manifest_sha256)
        and isinstance(expected_snapshots, dict)
        and set(expected_snapshots) == FIXED_SOURCE_IDS
        and all(
            isinstance(slots, dict) and set(slots) == {"black", "white"} and all(_hash(v) for v in slots.values())
            for slots in expected_snapshots.values()
        ),
        "fixed correction exact six CAS scope invalid",
    )
    h.require(
        isinstance(publication_key, str) and 0 < len(publication_key) <= 160, "fixed correction publication key invalid"
    )
    resource = h.EvidenceBudget()
    authority = _authority_reader(conn, resource)
    batches = authority.rows(
        m.KifuNameBatch.__table__, m.KifuNameBatch.bundle_sha256 == original_manifest_sha256, limit=1
    )
    h.require(len(batches) == 1 and batches[0]["status"] == "applied", "fixed correction parent missing")
    batch = dict(batches[0])
    artifact = batch["reviewed_artifact"]
    original = deepcopy(artifact.get("logical_manifest"))
    receipt, sources, guard = artifact.get("receipt"), artifact.get("sources"), artifact.get("undo_guard", {})
    h.require(
        isinstance(original, dict)
        and original.get("format") == ranks.FORMAT_V2
        and not original.get("mode")
        and isinstance(receipt, dict)
        and receipt.get("batch_id") == batch["id"]
        and receipt.get("status") == "applied"
        and receipt.get("manifest_sha256") == artifact.get("manifest_sha256") == original_manifest_sha256
        and guard.get("receipt_sha256") == digest(receipt)
        and guard.get("sources_sha256") == digest(sources),
        "fixed correction parent authority changed",
    )
    h.require(
        0 < len(original.get("games", [])) <= 100
        and isinstance(sources, list)
        and len(sources) == len(original["games"]),
        "fixed correction parent membership invalid",
    )
    for game in original["games"]:
        members = [
            s for s in sources if (s["source_key"], s["source_item_id"]) == (game["source_key"], game["source_item_id"])
        ]
        h.require(
            len(members) == 1
            and all(members[0].get(k) == game.get(k) for k in ("origin_path", "raw_sha256", "sgf_sha256"))
            and members[0].get("album_sgf_sha256") == game["sgf_sha256"],
            "fixed correction parent source changed",
        )
        a = m.KifuAlbum.__table__
        albums = authority.rows(
            a,
            a.c.id == members[0]["album_id"],
            limit=1,
            columns=[
                *[c for c in a.c if c.name != "sgf_content"],
                h._body_length(conn, a.c.sgf_content).label("sgf_bytes"),
            ],
        )
        h.require(len(albums) == 1, "fixed correction source missing")
        game["sgf_content"] = h.load_rank_body(conn, albums[0], resource=resource, expected_sha=game["sgf_sha256"])
    catalog._validate_manifest(original, original_manifest_sha256)
    catalog._check_source_receipts(conn, sources, resource=resource)
    games = [
        deepcopy(g) for g in original["games"] if g["source_key"] == "19x19" and g["source_item_id"] in FIXED_SOURCE_IDS
    ]
    h.require(
        len(games) == 3 and {g["source_item_id"] for g in games} == FIXED_SOURCE_IDS,
        "fixed correction missing/extra target",
    )
    for game in games:
        h.require(
            all(hs.get("version") == "kifu-rank-snapshot-v3" for hs in game.get("rank_snapshots", {}).values())
            and expected_snapshots[game["source_item_id"]]
            == {side: snapshot["content_sha256"] for side, snapshot in game["rank_snapshots"].items()},
            "fixed correction original CAS changed",
        )
        game["source_metadata_sha256"] = digest(game.get("source_metadata"))
    decisions = freeze_source_dated_game_ranks(conn, games, matched_at=matched_at, resource=resource)
    for game, decision in zip(games, decisions):
        game.update({k: decision[k] for k in ("rank_snapshots", "rank_observations")})
        game["rank_correction"] = {
            "original_manifest_sha256": original_manifest_sha256,
            "expected_snapshots": deepcopy(expected_snapshots[game["source_item_id"]]),
        }
    correction = {
        "format": ranks.FORMAT_V2,
        "mode": "rank_only",
        "publication_key": publication_key,
        "games": games,
        "decisions": [],
        "rank_facts": ranks.merge_rank_facts(*(d["rank_facts"] for d in decisions)),
    }
    catalog._validate_manifest(correction, digest(correction))
    catalog._rank_correction_sources(conn, correction, check_cas=True, resource=resource)
    return correction
