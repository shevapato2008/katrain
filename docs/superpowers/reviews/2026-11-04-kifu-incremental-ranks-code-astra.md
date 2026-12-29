# Incremental source-dated ranks — independent code review

**Verdict: APPROVED.** Spec compliance passes; the subsequent focused code-quality review has no remaining important findings. This approves the reviewed implementation, not a production correction, deployment or job run.

Reviewed final HEAD `2c218cbe3541cede3c325f17a25d4928a9bfeb27` against base `fb916f12516dd510080fb736a48a825dc206bc37`, the R2-approved plan (SHA-256 `de932b419a251f850f4ef775ceba8c273147698a37e05221d8f37e2c298258c6`) and the exact-history-fact steering. Recheck covered the corrections in `b8b4f8807b746ca5d1ba1d986f5a90fc6d2b4396` and the final excluded-root-date fix. All four original important findings are closed:

- Rejected inference dates preserve an explicit source rank. Rootless legacy-book/fresh-playTime and excluded playTime cases keep honest undated source facts. Excluded precise root DT keeps the literal rank and independent original observation, while the snapshot has no dated inference basis; it cannot become a later prior.
- The new policy explicitly participates in exact-source retained/deferred dispositions. Duplicate source members preserve the canonical overlay or its frozen absence, without inserting proposed rank facts. This does not broaden `is_historical_snapshot`.
- Applied replay resolves the exact frozen history fact, approved capture and original native manifest SHA. Adding another valid capture or applying a legitimate single-hop rank-only overlay does not change the frozen authority. Revoked evidence, undone parents and damaged bindings still fail. Fresh no-DT discovery validates the child's exact original parent within the existing bounds.
- Mixed checkpoint timestamps remain immutable. Initial publication rechecks qualification over the complete incoming manifest, and cached incoming originals remain available to veto new decisions.

Independent validation:

- At `b8b4f8807`: adapter plus hourly orchestration suite — **67 passed** in 21.83 seconds.
- At final HEAD: original-rank/refused-date and excluded precise root-DT regressions — **4 passed, 41 deselected** in 1.59 seconds. These cover initial native publication, replay and exclusion from later inference.
- Separately replayed the original local v3→new-policy basis-correction reproduction: the dependent target's original receipt remained valid and fresh preparation still returned `8段`.

Both protected modules remain byte-identical: `historical_ranks.py` SHA-256 `b719462b4fcbc939b44745c0c54085e530b33e29a9887c8745546a7eb91395c8`; `historical_rank_repair.py` SHA-256 `8e0c985594446d9cc4bd9b6a05568f584a0f484dc7fecac5bfd55e62a362b2a2`.

Review was limited to safe code/tests/docs and temporary local fixtures. The parent's broader suite and fixed-six remote read-only validation were not independently repeated. No album filesystem access, remote scan, production write, deployment, model call or real job execution was performed, and this review does not claim production is repaired.
