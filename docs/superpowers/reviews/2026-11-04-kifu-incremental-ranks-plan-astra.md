# Incremental source-dated ranks — plan review

**Verdict: R2 PASS.** Two review rounds completed; no open plan blocker. Implementation may proceed within the plan's local, bounded scope. This is not approval to apply corrections or run production jobs.

Reviewed plan: `docs/superpowers/plans/2026-11-04-kifu-incremental-source-dated-ranks.md`, SHA-256 `de932b419a251f850f4ef775ceba8c273147698a37e05221d8f37e2c298258c6`.

R1 checked the proposed adapter against the actual fact, snapshot, checkpoint, catalog, replay, API and formatter code. The plan initially omitted concrete compatibility work in five places. R2 resolves these:

- The new policy has a strict proof envelope and separate local native bindings; legacy v1/v2/v3 validation stays separate. Root-DT evidence need not invent a native raw digest; no-DT evidence requires the complete original native date authority.
- The v3 `origin_path` and v1 `source_item_id` references normalize only through the exact original native member before correction CAS checks.
- Original v3 → native rank-only child gets an explicit single-hop path. Original journal/basis/dispositions and the child fact-backed row are verified separately; changed rows cannot fall through unchanged-v3 checks.
- Page authority loading and the actual API endpoint get an explicit new-policy branch, with compact provenance and suppression of unproved overlays.
- Rootless 2002 book annotations, future or conflicting grades, same-batch disqualifying originals, frozen retries and bounded reads have focused negative coverage. Existing Chinese rank formatting is reused.

The six-slot correction remains fixed to the three named sources and original TEST/PROD parents. No global backfill, old artifact re-signing, professional classification by reputation, or current-grade back-projection is authorized. Neutral `9段` for the two unproved Taiwan identities is an honest result; qualified values remain conditional on original date evidence.

Both protected module hashes were checked and match the required values:

- `historical_ranks.py`: `b719462b4fcbc939b44745c0c54085e530b33e29a9887c8745546a7eb91395c8`
- `historical_rank_repair.py`: `8e0c985594446d9cc4bd9b6a05568f584a0f484dc7fecac5bfd55e62a362b2a2`

Review used safe code and the fixed read-only evidence files only. No product edits, album filesystem access, model calls, database writes, production runs or execution tests were performed. Independent implementation review must verify the named authority branches and focused tests before completion.
