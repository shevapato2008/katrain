# Repository Guidelines

## Project Structure & Module Organization
- `katrain/` holds the application: `core/` links game logic to the KataGo engine; `gui/` is the Kivy/MD interface; `i18n/` contains `.po` locales; assets live in `img/`, `fonts/`, `models/`, `sounds/`, and the bundled `KataGo/` binaries/configs.
- `katrain/web/` hosts the FastAPI server and web session glue; `katrain/web/ui/` is the React/Vite frontend; `katrain/web/static/` is the built web UI output.
- `tests/` contains the pytest suite for board rules, SGF parsing, and AI integration, with fixtures in `tests/data/`.
- `themes/` and `THEMES.md` document UI theme files; `spec/` (plus `spec/KaTrain.spec`) and `test_katrain.spec` support PyInstaller builds.
- `docs/` contains planning/PRD notes for the web UI, multi-player, and dual-engine work; top-level docs (`README.md`, `INSTALL.md`, `ENGINE.md`, `CONTRIBUTIONS.md`) cover usage and troubleshooting.

## Build, Test, and Development Commands
- Install deps: `uv sync` (includes dev tools per `pyproject.toml`), or `pip install .` for runtime only and `pip install black pytest` for tooling.
- Run the app from source after installing deps: `python -m katrain` (defaults to web UI) or `python -m katrain --ui desktop` for Kivy. Use a terminal to view KataGo logs.
- Web server deps: `pip install -r requirements.txt` (or `pip install fastapi uvicorn pydantic`) before running the web UI.
- Web server run (manual): `python katrain/web/server.py --host 127.0.0.1 --port 8001`.
- Web UI dev server: `npm install` then `npm run dev` in `katrain/web/ui` (build outputs to `katrain/web/static`).
- Docker (web UI): `docker build -t katrain .` then `docker run -d -p 8001:8001 katrain`.
- RK3562 ARM64 native build: `python3 scripts/build_rk3562_katrain_so.py --ref <git-ref> --output <path>` (defaults to `smartbox-nuitka-toolchain:arm64-ccache`, `--jobs=8`, persistent host cache `~/.cache/smartbox-nuitka-ccache`, and pre-compile Go + Gomoku vision contract tests on the snapshot; ~2.5 min incremental vs ~10 min cold). Do not overwrite `smartbox-nuitka-toolchain:arm64` (pinned by `smartbox-software` golden-image lock) and do not hand-run uncached `--jobs=4` Nuitka commands.
- Format: `black -l 120 katrain tests`.
- Tests: `pytest` for the full suite. The AI test expects a working KataGo/OpenCL setup; set `CI=true pytest` to skip it on machines without GPU support.
- Package (optional): `pyinstaller test_katrain.spec` creates a desktop bundle; ensure assets and KataGo binaries are present.

## Coding Style & Naming Conventions
- Python code follows Black with 120-character lines; prefer idiomatic snake_case for functions/variables and PascalCase for classes.
- Keep UI changes aligned with existing Kivy widget patterns in `katrain/gui/`; reuse shared widgets and themes rather than duplicating styles.
- Localize user-facing strings through `katrain/i18n` and keep placeholders (`{}`) intact.

## Testing Guidelines
- Add or extend `tests/test_*.py` alongside new features; place SGF/NGF fixtures in `tests/data/`.
- When touching engine interactions, verify both parser tests and the AI test if GPU support is available; otherwise document skipped coverage in the PR.
- Favor small, deterministic game fragments to keep test runtime short.
- Web backend coverage lives in `tests/web_ui`; frontend Playwright specs live in `katrain/web/ui/tests`.

## Commit & Pull Request Guidelines
- Commit messages are short, present-tense summaries (e.g., `allow 3.13`, `add mac app icon (#774)`); reference issues/PRs with `#` when applicable.
- For PRs, include: intent summary, test results (`pytest` and manual app run/OS tested), and screenshots or screen recordings for UI changes.
- For larger features, open an issue or start a discussion before implementation (see `CONTRIBUTIONS.md`); call out engine/KataGo config impacts explicitly.

## Integration & Deployment Workflow

When the user requests feature integration and release, complete these steps in order:

1. Fetch the latest `develop`, merge it into the feature branch, resolve conflicts, verify the combined result, commit, and push the feature branch.
2. Merge the feature branch into `develop` and push `develop`.
3. Update `smartbox-software/vendor/katrain` to the published `develop` commit; commit and push the parent repository's submodule pointer. Preserve unrelated working-tree changes.
4. Deploy the integrated release to both `home-ubuntu` and `ucloud-v100`; verify service health and representative actual Galaxy/kiosk pages.

When deploying to RK3562 hardware (`rk3562-v2-local`), always compile `katrain.so` via `python3 scripts/build_rk3562_katrain_so.py --ref <develop-sha>` (from `smartbox-software`, prefer `bash scripts/deploy-katrain-so-to-rk3562.sh --host rk3562-v2-local --ref <develop-sha>`) so pre-compile Go + Gomoku contract tests, `ccache` + `--jobs=8`, staged on-board `.so` smoke verification, and automatic rollback are used.

Report the published commits and deployed version. A deployed feature branch is not a completed merge into `develop`.
