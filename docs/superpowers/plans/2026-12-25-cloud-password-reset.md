# Cloud Password Recovery & Galaxy Web UI Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Synchronize the cloud `modelstella.com` backend (`vendor/katrain`) and Galaxy web UI with the approved SmartBox box-side SMS password-reset contract (`feat/password-reset-20261224`): `>= 6` char ASCII letter+digit new-password policy, `users.token_version` JWT revocation, `sms_challenges.purpose='reset'` with dual-dialect PG/SQLite migrations, atomic `POST /api/v1/auth/phone/reset-password`, Galaxy inline `"忘记密码？"` reset flow, post-login unbound-phone banner, and recompiled gettext `.mo` catalogs.

**Architecture:** Strictly two file-disjoint tasks inside isolated worktree `/Users/fan/Repositories/smartbox-wt-katrain-password-reset-20261225` (branch `feat/cloud-password-reset-20261225` off `7794baad7`). Task A1 owns the Python backend (`public_identity.py`, `models_db.py`, `migrations.py`, `auth.py`, `phone_otp.py`, `endpoints/auth.py`, `endpoints/phone_auth.py`, `remote_client.py`, backend tests). Task A2 owns the React/TypeScript Galaxy UI, `katrain/i18n/locales/*/LC_MESSAGES/katrain.{po,mo}`, `scripts/phone_otp_translations.json`, and UI tests.

**Tech Stack:** FastAPI, SQLAlchemy (SQLite + PostgreSQL), Pydantic v2, python-jose (HS256 JWT), passlib/bcrypt, polib, pytest, React + TypeScript + MUI, Vitest, Vite.

**Spec:**
- Box-side approved contract: branch `feat/password-reset-20261224` (`8e321405`) in `/Users/fan/Repositories/smartbox-wt-password-reset-20261224`.
- Alignment survey: session `3e547538-849e-4db1-8e24-eda6cdc71b60` (`67778797`).
- Product plan: `/Users/fan/.gemini/antigravity-cli/brain/3e547538-849e-4db1-8e24-eda6cdc71b60/account-recovery-and-hermes-isolation-plan.md`.

## Global Constraints

- Work strictly inside `/Users/fan/Repositories/smartbox-wt-katrain-password-reset-20261225` (branch `feat/cloud-password-reset-20261225`). Do NOT modify `/Users/fan/Repositories/smartbox-software/vendor/katrain` or any sibling worktree.
- Do NOT merge or push without explicit user sign-off.
- **Exact new-password policy (matches box `new_password_ok`):** `len >= 6`, at least one ASCII letter `[A-Za-z]`, at least one ASCII digit `[0-9]`, no `\0`, UTF-8 byte length `<= 72`. Existing `/auth/login`, `/phone/bind` (`current_password`), and `/phone/continue` (`current_password`) stay unconstrained for legacy accounts. (Lone UTF-16 surrogates in JS match box `launcher.js` behavior: server rejects via `UnicodeEncodeError`.)
- **Rolling-upgrade safety (HARD CONSTRAINT):** Keep `POST /api/v1/auth/phone/password` returning strict HTTP `204` empty body, accepting `purpose="login"`, and **do NOT bump `users.token_version`** on `/phone/password` (existing boxes hard-assert `204` without refreshing stored JWTs).
- **Box allowlist & anti-enumeration:** On `POST /api/v1/auth/phone/reset-password`, unbound phone OR ineligible account (admin/guest/shadow) MUST return HTTP `400` `{"detail": {"code": "challenge_invalid"}}` — NEVER `404` or any code outside box `PHONE_CODES`. (Note: skipping bcrypt in Phase 1 on unbound/ineligible accounts matches `register`/`set_password` and is an accepted minor timing boundary after OTP verification.)
- **Legacy JWT compatibility:** Missing `"tv"` claim defaults to `0` (`payload.get("tv", 0)`); legacy user dicts missing `"token_version"` default to `0`; reject non-int including `bool` (`type(tv) is not int or tv < 0`). Never expose `token_version` in `/auth/me` JSON (`katrain/web/models.py:User`). Already-open `/ws/lobby` and `/ws/{session_id}` sockets stay alive until reconnect; new handshakes enforce `tv` via `get_user_from_token`.
- **Two-phase DB locking:** Never hold DB locks across bcrypt hashing (`get_password_hash`) in `PhoneOtpService.reset_password`. Run `_proof_error` (committing `error_count`/`blocked_until`) BEFORE checking `PhoneIdentity`/eligibility.
- **Strict box-kiosk isolation:** When `strict_box_sso_enabled()`, `POST /api/v1/auth/phone/challenges` with `purpose="reset"` and `POST /api/v1/auth/phone/reset-password` MUST return `403 bind_not_allowed`, and `PhoneBindBanner` must NOT render. `katrain/web/core/identity_go_contract.py` intentionally stays untouched.
- **No nested MUI `<Dialog>`:** Render password reset inline inside `LoginMethods.tsx` (`mode === 'reset'`) reusing `AuthField` (already includes eye toggle) so it works cleanly inside Galaxy `LoginModal` and kiosk `LoginPage`.
- **Tracked gettext `.mo` catalogs:** `/api/translations` serves compiled `.mo` files. Only `cn` and `en` `.mo` files are tracked in git (`.gitignore:51` ignores `*.mo`; the other 9 locales are generated at build/deploy time). Whenever `.po` files change, recompile all 11 locales with `/opt/miniconda3/bin/python scripts/compile_gettext_catalogs.py` (`polib 1.2.0` is installed in `/opt/miniconda3/bin/python`, NOT in `py311_smartbox`). Commit the updated `cn`/`en` `.mo` files; deploy packaging runs `compile_gettext_catalogs.py` for all 11.
- Python env: `/opt/miniconda3/envs/py311_smartbox/bin/pytest`.
- Node/npm path: `PATH="/Users/fan/.hermes/node/bin:$PATH"`.
- Note: `katrain/web/ui/node_modules` lives in `/Users/fan/Repositories/smartbox-software/vendor/katrain/katrain/web/ui/node_modules` — symlink temporarily during UI tests/builds and remove cleanly via `trap EXIT` before committing.

## Review Focus

1. **Purpose cross-use attack (login OTP used for unauthenticated reset, or reset OTP used to login):** `PhoneOtpService.reset_password` must strictly require `purpose="reset"` and `actor_id=None`, and `login`/`register`/`set_password` must reject `purpose="reset"` with `400 challenge_invalid`. Pinned by `test_reset_rejects_login_challenge_and_login_rejects_reset_challenge` in Task A1.
2. **Legacy SQLite/PG `sms_challenges` table missing `'reset'` in CHECK constraints:** Existing databases have `purpose IN ('login', 'bind')` and `(purpose = 'login' AND bind_user_id IS NULL) OR (purpose = 'bind' AND bind_user_id IS NOT NULL)`. `migrate_phone_auth_schema` must upgrade both SQLite (`BEGIN IMMEDIATE`, `DROP INDEX IF EXISTS "ix_sms_challenge_phone"`, explicit column-list copy-rebuild, row-count check) and PostgreSQL (`pg_advisory_xact_lock`, fast no-op check, `DROP`/`ADD CONSTRAINT` validated) idempotently, and `verify_phone_auth_schema` must inspect CHECK SQL text dialect-awarely (not exact string equality that breaks PG `ANY (ARRAY[...])`). Pinned by `test_migrate_legacy_sms_challenges_allows_reset_preserving_rows` in Task A1.
3. **Boolean/non-int/negative `"tv"` claim or stale refresh token surviving password reset:** `{"tv": false}`, `{"tv": null}`, `{"tv": 0.0}`, `{"tv": -1}` must return `401`. After `reset-password`, both the old access token AND the old refresh token MUST fail with `401`, while a legacy token without `"tv"` still works for `token_version == 0` accounts. Pinned by `test_token_version_revokes_old_access_and_refresh_and_rejects_bool_tv` in Task A1.
4. **Unbound phone or admin account on `reset-password`:** Must run `_proof_error` first, then return `400 {"detail": {"code": "challenge_invalid"}}` (never `404`, never silently creating an account, never mutating admin password or `token_version`). Pinned by `test_reset_unbound_and_admin_return_challenge_invalid` in Task A1.
5. **Banner dismissal, mobile ownership & stale identity race in Galaxy UI:** Dismissing `PhoneBindBanner` must persist per-user under `smartbox_bind_banner_v1:u:${(user.uuid || user.username).trim()}` (7d × 2, then 30d; intentional origin-local divergence from box username key), wrapped in `try/catch`; must own its own `<PhoneBindDialog />` (since `GalaxySidebar` unmounts on mobile); must abort/ignore stale `phoneStatus` fetches on changes to **both `identityKey` and `token`**; and `MainLayout.test.tsx` must stay green. Pinned by `PhoneBindBanner.test.tsx` and `MainLayout.test.tsx` in Task A2.

---

### Task A1: Cloud Backend Password Policy, `token_version`, Migrations & `POST /phone/reset-password`

**Files:**
- Modify: `katrain/web/core/public_identity.py` (`validate_signup_password`)
- Modify: `katrain/web/core/models_db.py` (`User.token_version` + `CheckConstraint("token_version >= 0", name="ck_user_token_version")`, `SmsChallenge` CHECK constraints)
- Modify: `katrain/web/core/migrations.py` (`migrate_token_version_schema`, `migrate_phone_auth_schema`, `verify_phone_auth_schema`)
- Modify: `katrain/web/core/auth.py` (`init_db`, `_to_dict`, `create_access_token`/`create_refresh_token` `"tv"` support)
- Modify: `katrain/web/core/phone_otp.py` (`_public_user`, `request_challenge`, `reset_password`)
- Modify: `katrain/web/api/v1/endpoints/auth.py` (`get_user_from_token`, `/refresh`, all 5 minting sites)
- Modify: `katrain/web/api/v1/endpoints/phone_auth.py` (`PhoneChallengeRequest.purpose`, `PhoneResetPasswordRequest`, `POST /reset-password`, all 3 existing minting sites)
- Modify: `katrain/web/core/remote_client.py` (`phone_reset_password`)
- Modify: `tests/web_ui/test_public_username_pg.py`, `tests/web_ui/test_phone_signup_pg.py`, `tests/web_ui/test_phone_continue_pg.py`, `tests/web_ui/test_phone_otp_api_pg.py` (update 15-char letter-only passwords to satisfy `>=6` ASCII letter+digit)
- Create: `tests/web_ui/test_phone_reset_password.py`

**Interfaces:**
- Consumes: Existing `SmsPhoneState`, `SmsChallenge`, `PhoneOtpService._locked_challenge`, `_proof_error`, `_phone_user`, `get_password_hash`, `validate_signup_password`, `_issue_loopback_sso_cookie`.
- Produces:
  - `validate_signup_password(password: str) -> None` (keeps existing contract: returns `None` on valid input, raises `ValueError("password_invalid")` on invalid; exact rule: `len >= 6`, ASCII alpha, ASCII digit, no `\0`, UTF-8 bytes `<= 72`).
  - `User.token_version: int` (`nullable=False, default=0, server_default="0"`, `ck_user_token_version: token_version >= 0`).
  - `migrate_token_version_schema(engine)` called from `SQLAlchemyUserRepository.init_db()` **after** `add_missing_columns(engine)` (mirroring `migrate_membership_schema` at `migrations.py:1688-1716`: guard `if "users" not in tables: return`; handle missing or nullable column; backfill `NULL -> 0`; PG `SET DEFAULT 0` / `SET NOT NULL` / `ADD CONSTRAINT ck_user_token_version CHECK (token_version >= 0)`; SQLite validate rows + `DROP TRIGGER IF EXISTS` + `CREATE TRIGGER` for `INSERT`/`UPDATE`).
  - `verify_phone_auth_schema(engine)`: dialect-aware SQL check on `ck_sms_challenge_purpose` (must allow `'reset'`, `'login'`, `'bind'` without negated comparisons) and `ck_sms_challenge_actor` (must permit `'reset'` with `bind_user_id IS NULL` and `'bind'` with `bind_user_id IS NOT NULL`) — must accept PostgreSQL's `ANY (ARRAY[...])` rewritten form AND reject legacy `('login', 'bind')`-only constraints or negated SQL like `!= 'reset'`.
  - `migrate_phone_auth_schema(engine)`:
    - SQLite: when `sms_challenges` exists with legacy `ck_sms_challenge_purpose`/`ck_sms_challenge_actor`, run `conn.exec_driver_sql("BEGIN IMMEDIATE")`, `DROP INDEX IF EXISTS "ix_sms_challenge_phone"`, create rebuilt table with model constraints, explicit column-list `INSERT ... SELECT`, verify row counts match, drop old table, rename new table, recreate `ix_sms_challenge_phone`, commit.
    - PostgreSQL: take a distinct `pg_advisory_xact_lock` (NOT `706364764`, which is already used at `migrations.py:293`), fast no-op check if constraints already allow `'reset'`, else `ALTER TABLE sms_challenges DROP CONSTRAINT ...` + `ADD CONSTRAINT ...` (validated).
  - `create_access_token(..., token_version: int | None = None)` and `create_refresh_token(..., token_version: int | None = None)`: when `token_version is None`, `to_encode.setdefault("tv", 0)`; when explicitly provided, reject non-int / `bool` / `< 0` with `ValueError` and set `to_encode["tv"] = token_version`.
  - All 9 JWT minting sites pass `token_version`: `endpoints/auth.py:403` (`box_sso_bootstrap`), `:452` (`box_sso_guest_bootstrap`), `:499-500` (`login`), `:537` (`refresh`), `:563-564` (`_install_board_login`); `endpoints/phone_auth.py:269-270` (`phone_login`), `:296-297` (`phone_register`), `:343-344` (`phone_continue`), and new `phone_reset_password`.
  - `get_user_from_token` & `/auth/refresh`:
    ```python
    raw_tv = payload.get("tv", 0)
    user_tv = user_dict.get("token_version", 0)
    if type(raw_tv) is not int or raw_tv < 0 or type(user_tv) is not int or user_tv < 0 or raw_tv != user_tv:
        raise credentials_exception
    ```
  - `PhoneOtpService.request_challenge`: allow `purpose in {"login", "bind", "reset"}`; require `actor_id is None` when `purpose in {"login", "reset"}`; do NOT query `PhoneIdentity` for `purpose="reset"`.
  - `PhoneOtpService.reset_password(challenge_id, code, flow_id, new_password)`:
    - Validate `new_password` via `validate_signup_password` → `400 invalid_password`.
    - Two-phase locking (never hold DB lock during `get_password_hash`).
    - Do **NOT** reuse `_bind_actor` (it raises `403 bind_not_allowed`). Run `_proof_error` (committing `error_count`/`blocked_until`) **before** checking `PhoneIdentity`/account eligibility in both Phase 1 and Phase 2.
    - If phone is unbound OR bound user is admin/guest/shadow (`user is None`, `is_admin`, `username` in `{"guest", "admin"}` or starting with `"admin:"`, or `hashed_password == "SHADOW_USER_NO_LOCAL_AUTH"`) → raise `400 challenge_invalid`.
    - Recheck `_utc(challenge.expires_at) <= _now()` after locking `user` and after `db.flush()`.
    - Atomically update `user.hashed_password = password_hash`, `user.token_version = int(user.token_version or 0) + 1`, `challenge.state = "consumed"`, `challenge.consumed_at = now`, return `self._public_user(user)`.
  - `POST /api/v1/auth/phone/reset-password`: `PhoneResetPasswordRequest(PhoneLoginRequest)` with `extra="forbid"` and `new_password: str = Field(strict=True, min_length=1, max_length=1024)`. Reject `strict_box_sso_enabled()` with `403 bind_not_allowed`. Forward in non-strict board mode via `remote_client.phone_reset_password(data) -> RemoteLoginCandidate` (delegating to `self._login_candidate("/api/v1/auth/phone/reset-password", data)`) + `_install_board_login`. Return `200 Token` with `Cache-Control: no-store`.
  - `POST /api/v1/auth/phone/password` remains `204` empty body, `purpose="login"`, does NOT bump `token_version`.

- [ ] **Step 1: Write failing tests in `tests/web_ui/test_phone_reset_password.py`**
  - `test_validate_signup_password_matches_box_contract`
  - `test_reset_password_happy_path_and_revokes_old_tokens`
  - `test_reset_rejects_login_challenge_and_login_rejects_reset_challenge`
  - `test_reset_unbound_and_admin_return_challenge_invalid` (asserting `_proof_error` still runs, `token_version` unchanged, cross-purpose login rejected)
  - `test_reset_wrong_otp_locks_phone` (`400 invalid_code` → 5× → `429 otp_locked`)
  - `test_token_version_revokes_old_access_and_refresh_and_rejects_bool_tv` (missing `"tv"` OK at `tv=0`, `false`/`null`/`0.0`/`-1` rejected `401`, bumped `tv=1` revokes missing & `0` on `/auth/me` & `/auth/refresh`, `"token_version"` absent from `/auth/me`)
  - `test_phone_password_keeps_204_without_bumping_token_version`
  - `test_migrate_legacy_sms_challenges_allows_reset_preserving_rows` (SQLite copy-rebuild, idempotent, preserves row & `ix_sms_challenge_phone`, rejects `purpose='reset', bind_user_id=1`, `verify_phone_auth_schema` raises on un-migrated table AND accepts PG-style `ANY (ARRAY['login'::character varying, 'bind'::character varying, 'reset'::character varying]::text[])` SQL)
  - `test_strict_box_sso_blocks_reset_challenge_and_reset_password`

- [ ] **Step 2: Run new tests to verify failure**
  Run: `cd /Users/fan/Repositories/smartbox-wt-katrain-password-reset-20261225 && /opt/miniconda3/envs/py311_smartbox/bin/pytest tests/web_ui/test_phone_reset_password.py -v`

- [ ] **Step 3: Implement backend changes & update legacy 15-char test fixtures**

- [ ] **Step 4: Run Task A1 verification tests**
  Run:
  ```bash
  cd /Users/fan/Repositories/smartbox-wt-katrain-password-reset-20261225 && \
  /opt/miniconda3/envs/py311_smartbox/bin/pytest \
    tests/web_ui/test_phone_reset_password.py \
    tests/web_ui/test_auth_api.py \
    tests/web_ui/test_phone_otp_api.py \
    tests/web_ui/test_phone_auth_remote.py \
    tests/web_ui/test_board_auth.py \
    tests/web_ui/test_box_sso.py \
    tests/web_ui/test_event_loop_and_sqlite.py \
    tests/web_ui/test_admin_auth.py \
    tests/web_ui/test_migrations.py -v
  ```
  (Note: if `TEST_DATABASE_URL` is configured locally, also run `test_phone_otp_schema_pg.py`, `test_phone_otp_limits_pg.py`, `test_phone_signup_pg.py`, `test_phone_continue_pg.py`, `test_phone_continue_api_pg.py`, `test_phone_otp_api_pg.py`, `test_public_username_pg.py`, `test_phone_bind_pg.py`.)

---

### Task A2: Galaxy Web UI Password Rule, Inline SMS Reset Flow, Phone Bind Banner & Compiled i18n

**Files:**
- Modify: `katrain/web/ui/src/features/auth/namedSignupValidation.ts`
- Modify: `katrain/web/ui/src/api.ts` (do **NOT** widen `createPhonePasswordChallenge`'s request type — keep it locked to `purpose: 'login'`; widen only `createPhoneChallenge` to `'login' | 'reset'`, add `PhoneResetPasswordRequest` to `phoneAuthPost` union, and add `API.phoneResetPassword`)
- Modify: `katrain/web/ui/src/context/AuthContext.tsx` (`resetPasswordPhone` reusing `authenticatePhone`)
- Modify: `katrain/web/ui/src/features/auth/LoginMethods.tsx` (add `'reset'` to `mode`, `'reset'` `<h1>` title branch, render `<PhoneResetForm />` before `tab === 'phone'` ternary, `"忘记密码？"` button under password tab, reset on `identityKey` change)
- Create: `katrain/web/ui/src/features/auth/PhoneResetForm.tsx` (reuse `AuthField` for eye toggle; default `onNotice = showAuthNotice`)
- Modify: `katrain/web/ui/src/features/auth/PhoneOtpForm.tsx` (upfront password rule hint + `invalid_password` text)
- Modify: `katrain/web/ui/src/features/auth/PhonePasswordDialog.tsx` (upfront password rule hint + `invalid_password` text)
- Modify: `katrain/web/ui/src/features/auth/PhoneBindDialog.tsx` (unconditionally dispatch `window.dispatchEvent(new CustomEvent('smartbox:phone-bound', { detail: { identityKey, masked_phone } }))` on success)
- Modify: `katrain/web/ui/src/features/auth/PhoneBindingEntry.tsx` (listen for `smartbox:phone-bound` filtered by matching `identityKey`)
- Create: `katrain/web/ui/src/features/auth/PhoneBindBanner.tsx` (owns its own `<PhoneBindDialog />`; keeps `<PhoneBindDialog open={open} ... />` mounted even after `status.bound` flips to `true` while `open === true` so the 20-point grant confirmation stays visible; guards `phoneStatus` on changes to both `identityKey` AND `token`; listens to `smartbox:phone-bound` filtered by `identityKey`; wraps `localStorage` in `try/catch`; renders banner strip only when `canBindPhone(user, isGuest) && !isStrictBoxKiosk && status?.bound === false`; dismiss key `smartbox_bind_banner_v1:u:${(user.uuid || user.username).trim()}`)
- Modify: `katrain/web/ui/src/galaxy/components/layout/MainLayout.tsx` (mount `<PhoneBindBanner />` as `flex: 'none'` strip between `<GalaxyTopBar />` and the main flex row)
- Modify: `katrain/web/ui/src/galaxy/components/layout/MainLayout.test.tsx` (mock `useAuth` / `PhoneBindBanner` and verify banner placement without breaking single-scrollbar layout)
- Modify: `scripts/phone_otp_translations.json` (update `auth:new_password_invalid` from 15 chars to 6+ letter+digit)
- Modify: `katrain/i18n/locales/{cn,tw,en,jp,ko}/LC_MESSAGES/katrain.po` (new reset/banner keys + updated `auth:new_password_invalid`) and `{de,es,fr,ru,tr,ua}/LC_MESSAGES/katrain.po` (update `auth:new_password_invalid` so none still say 15 chars)
- Regenerate: `katrain/i18n/locales/{en,cn,tw,jp,ko,de,es,fr,ru,tr,ua}/LC_MESSAGES/katrain.mo` via `scripts/compile_gettext_catalogs.py` (only `cn` and `en` `.mo` are tracked in git; the other 9 are gitignored by `.gitignore:51`)
- Modify: `katrain/web/ui/src/features/auth/namedSignupValidation.test.ts`
- Modify: `katrain/web/ui/src/features/auth/PhoneOtpForm.test.tsx`
- Modify: `katrain/web/ui/src/features/auth/PhonePasswordDialog.test.tsx`
- Modify: `katrain/web/ui/src/features/auth/NamedSignup.test.tsx`
- Modify: `katrain/web/ui/src/api.phoneBinding.test.ts`
- Create: `katrain/web/ui/src/features/auth/PhoneResetForm.test.tsx`
- Create: `katrain/web/ui/src/features/auth/PhoneBindBanner.test.tsx`

- [ ] **Step 1: Write failing tests**
  - Update `namedSignupValidation.test.ts`, `PhoneOtpForm.test.tsx`, `PhonePasswordDialog.test.tsx`, `NamedSignup.test.tsx`, `api.phoneBinding.test.ts`, and `MainLayout.test.tsx`.
  - Create `PhoneResetForm.test.tsx` (upfront rule hint, `purpose: 'reset'`, `API.phoneResetPassword`, `challenge_invalid` retires proof with clear copy, back button, `AuthField` eye toggle, default `showAuthNotice` when `onNotice` omitted, `onSuccess`).
  - Create `PhoneBindBanner.test.tsx` (hidden for guest/admin/strict-box-kiosk/bound user; visible for unbound real user; dismiss 7d×2 then 30d under `smartbox_bind_banner_v1:u:<uuid>`; owns `<PhoneBindDialog />`; refreshes on `smartbox:phone-bound` matching `identityKey`; aborts/ignores stale `phoneStatus` on `identityKey` or `token` change; handles `localStorage` throwing).

- [ ] **Step 2: Run UI tests to verify failure** (with temporary `node_modules` symlink cleaned via `trap EXIT`)

- [ ] **Step 3: Implement UI updates, `.po` updates, `scripts/phone_otp_translations.json`, and recompile `.mo` catalogs**
  Run: `cd /Users/fan/Repositories/smartbox-wt-katrain-password-reset-20261225 && /opt/miniconda3/bin/python scripts/compile_gettext_catalogs.py`

- [ ] **Step 4: Run Task A2 verification tests & production builds**
  Run:
  ```bash
  cd /Users/fan/Repositories/smartbox-wt-katrain-password-reset-20261225/katrain/web/ui && \
  PATH="/Users/fan/.hermes/node/bin:$PATH" npx vitest run src/features/auth/ src/context/AuthContext.test.tsx src/api.phoneBinding.test.ts src/galaxy/components/layout/MainLayout.test.tsx src/galaxy/components/layout/GalaxySidebar.test.tsx && \
  PATH="/Users/fan/.hermes/node/bin:$PATH" npm run build && \
  PATH="/Users/fan/.hermes/node/bin:$PATH" npm run build:smartbox-kiosk-2d
  ```
  (Remove temporary `node_modules` symlink afterwards.)
  Expected: PASS (0 failures, clean builds).
