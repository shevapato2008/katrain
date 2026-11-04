# Incremental source-dated ranks

New preparation uses `source-dated-rank-as-of-v1` when the historical v3 policy cannot resolve the source-date/raw-rank gap. Existing v1/v3 checkpoints, including unknown decisions, are loaded first and remain frozen. The audited historical resolver and repair modules are unchanged.

The existing PostgreSQL `kifu_player_rank_history` table remains the immutable fact store. After selecting and validating an original source as of the game date, the adapter performs a bounded owner+content-SHA lookup and validates the exact dated stored fact with `_row_fact`. A qualified exact hit is reused; a miss is built from the verified original and deduplicated into that same table by normal native publication. Preparation performs no profile writes, and the portable observation timestamp belongs to the new freeze. An undated or future `is_current` row cannot supply a historical grade.

The numeric value always comes from an exact original SGF slot. Approved professional identity can type the selected original numeric value; it never supplies today's grade or turns the whole historical bare-grade cohort into professional ranks. Without that identity proof, 九段 stays `9段`. Incoming originals can veto an inference and cannot become its positive basis.

A precise root DT is sufficient date authority. With DT genuinely absent, only complete 19x19 playTime, an exact source ID, pinned complete metadata, matching derived columns and original hashes qualify. Partial/invalid DT, the excluded dates, and a standalone `2002` in any C/GC comment refuse inference. A prior without DT additionally needs its original committed native manifest and receipt; a generic album date is insufficient.

The portable proof uses the existing v1 snapshot fields and an explicit `source-dated-rank-proof-v1` envelope. It includes only material nearer observations and an older explicit professional maximum anchor when necessary. Local album/player/source-link IDs occur only in `source_dated_rank_bindings`. API `rank_source` remains compact. Repeated source IDs that deduplicate to a different original retain that original’s exact overlay or record a deferred absence; they cannot overwrite its snapshot or insert their proposed facts.

Replay checks the frozen fact/capture and original native manifest SHA, including after an approved same-person capture is added or an exact rank-only overlay changes. Revoked evidence and damaged original authority still fail. Mixed checkpoint timestamps are preserved, and cached incoming originals remain veto evidence for newly prepared slots.

An `origin=source` observation refers to the current game's own exact raw SGF rank. Its basis is the current source/slot/body and target metadata; `native_manifest_sha256=null` avoids a circular self-hash before publication. This exception cannot authorize a historical prior: a missing-DT `historical_prior` still requires the already committed original native manifest hash.

## Fixed six-slot preparation

The reviewed parents are TEST batch 3006 and PROD batch 2537, both with original manifest SHA `1fb95223f7d303b6bc9ec94fdf5cc568cc8c9562ca6b926b515f8a07f4438fcb`. The exact sources are `92176443`, `92225286` and `92228997`; each has black and white snapshot beforeimages. The original manifests, receipts and checkpoints remain immutable.

Within a repeatable read, read-only connection, call:

```python
from katrain.kifu_ingest.source_dated_ranks import prepare_fixed_rank_correction

manifest = prepare_fixed_rank_correction(
    conn,
    original_manifest_sha256=parent_sha256,
    expected_snapshots={
        # Exactly these three keys; values are the six audited original SHAs.
        "92176443": {"black": black_before_1, "white": white_before_1},
        "92225286": {"black": black_before_2, "white": white_before_2},
        "92228997": {"black": black_before_3, "white": white_before_3},
    },
    publication_key="rank-only-source-dated-92176443-92225286-92228997-v1",
    matched_at=frozen_utc_timestamp,
)
```

The helper performs reads only and returns a standard native `mode=rank_only` manifest. It checks the exact parent/member/source metadata, original body, canonical owner, all six CAS values, original v3 journal/basis/dispositions and bounded dated originals. It never searches album files or constructs a real ingest job. A bounded unknown remains an honest result.

Freeze the returned manifest and audit report once with its canonical digest. The matching scope file for the existing correction tool contains the same publication key and three `originals` entries with `source_item_id`, exact target `sgf_sha256`, and `manifest_sha256` equal to the parent SHA above.

After separate authorization, the existing TEST operation is:

```sh
python scripts/kifu_rank_correction.py apply-existing \
  --manifest <frozen-manifest.json> \
  --expected-sha256 <canonical-manifest-sha256> \
  --scope-file <exact-three-source-scope.json> \
  --apply --target test
```

PROD uses the existing verified native receiver after TEST verification. Preparation does not authorize either apply operation, a real job run, a deployment or a restart. An applied correction is a single native child of the original v3 parent; changed/missing journals, source/basis damage, stale CAS and a second hop are refused. Original receipt verification reads that child as a separately validated current-rank supplement.
