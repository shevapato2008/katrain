#!/usr/bin/env python3
"""Build RK3562 ARM64 katrain.so via Nuitka inside Docker with ccache enabled by default."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

BASE_IMAGE = "smartbox-nuitka-toolchain:arm64"
DEFAULT_CCACHE_IMAGE = "smartbox-nuitka-toolchain:arm64-ccache"
DEFAULT_JOBS = 8
DEFAULT_CCACHE_MAXSIZE = "4G"
DEFAULT_SMARTBOX_PYTEST_PYTHON = Path("/opt/miniconda3/envs/py311_smartbox/bin/python")
CONTAINER_CCACHE_ROOT = "/root/.cache/Nuitka"
CONTAINER_CCACHE_DIR = "/root/.cache/Nuitka/ccache/3.11"

NUITKA_SO_NAME = "katrain.cpython-311-aarch64-linux-gnu.so"
IGNORED_WORKING_TREE_RELDIRS = {
    Path("web/ui/node_modules"),
    Path("web/static"),
    Path("web/static-kiosk-2d"),
}


def collect_katrain_modules(source_root: Path) -> list[str]:
    """Scan ``source_root/katrain`` for Python modules and return a sorted unique list."""
    katrain_dir = source_root / "katrain"
    if not katrain_dir.is_dir():
        raise FileNotFoundError(f"katrain package directory not found: {katrain_dir}")

    modules: set[str] = set()
    for py_file in katrain_dir.rglob("*.py"):
        if "-" in py_file.stem:
            continue
        rel = py_file.relative_to(source_root)
        if py_file.name == "__init__.py":
            modules.add(".".join(rel.parent.parts))
        else:
            modules.add(".".join(rel.with_suffix("").parts))
    return sorted(modules)


def parse_ccache_stats(output: str) -> dict[str, int | float | str | None]:
    """Parse ``ccache -s`` (ccache 4.2 format) output into structured metrics."""

    def _match_int(pattern: str) -> int | None:
        match = re.search(pattern, output, flags=re.MULTILINE)
        return int(match.group(1)) if match else None

    def _match_float(pattern: str) -> float | None:
        match = re.search(pattern, output, flags=re.MULTILINE)
        return float(match.group(1)) if match else None

    def _match_str(pattern: str) -> str | None:
        match = re.search(pattern, output, flags=re.MULTILINE)
        return match.group(1).strip() if match else None

    hits_direct = _match_int(r"^\s*cache hit \(direct\)\s+(\d+)\s*$")
    hits_preprocessed = _match_int(r"^\s*cache hit \(preprocessed\)\s+(\d+)\s*$")
    if hits_direct is not None or hits_preprocessed is not None:
        hits: int | None = (hits_direct or 0) + (hits_preprocessed or 0)
    else:
        hits = None

    return {
        "hits_direct": hits_direct,
        "hits_preprocessed": hits_preprocessed,
        "hits": hits,
        "misses": _match_int(r"^\s*cache miss\s+(\d+)\s*$"),
        "hit_rate_pct": _match_float(r"^\s*cache hit rate\s+([0-9]+(?:\.[0-9]+)?)\s*%\s*$"),
        "files_in_cache": _match_int(r"^\s*files in cache\s+(\d+)\s*$"),
        "cache_size": _match_str(r"^\s*cache size\s+(.+?)\s*$"),
    }


def build_docker_nuitka_command(
    *,
    snap_dir: Path,
    compiler_dir: Path,
    modules: list[str],
    image: str,
    jobs: int,
    use_ccache: bool,
    ccache_dir: Path | None,
    ccache_maxsize: str,
) -> list[str]:
    """Construct the ``docker run`` command that executes Nuitka inside the ARM64 toolchain."""
    cmd = [
        "docker",
        "run",
        "--rm",
        "--platform",
        "linux/arm64",
        "-v",
        f"{snap_dir}:/src:ro",
        "-v",
        f"{compiler_dir}:/build:rw",
        "-w",
        "/src",
        "-e",
        "CCFLAGS=-g0 -march=armv8-a",
    ]
    if use_ccache:
        if ccache_dir is None:
            raise ValueError("ccache_dir must be provided when use_ccache=True")
        cmd.extend(
            [
                "-v",
                f"{ccache_dir}:{CONTAINER_CCACHE_ROOT}:rw",
                "-e",
                f"CCACHE_DIR={CONTAINER_CCACHE_DIR}",
                "-e",
                f"CCACHE_MAXSIZE={ccache_maxsize}",
            ]
        )

    cmd.extend(
        [
            image,
            "python3",
            "-m",
            "nuitka",
            "--module",
            "katrain",
            "--include-package=katrain",
            *[f"--include-module={module}" for module in modules],
            "--no-pyi-file",
            "--file-reference-choice=runtime",
            "--output-dir=/build/katrain-runtime",
            f"--jobs={jobs}",
            "--lto=no",
            "--report=/build/katrain-runtime/compilation-report.xml",
        ]
    )
    return cmd


def _docker_image_exists(image: str) -> bool:
    result = subprocess.run(
        ["docker", "image", "inspect", image],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        check=False,
    )
    return result.returncode == 0


def ensure_toolchain_image(image: str, dockerfile: Path, *, use_ccache: bool) -> None:
    """Ensure the requested ARM64 toolchain Docker image exists, building the ccache layer if needed."""
    if _docker_image_exists(image):
        return

    if use_ccache and image == DEFAULT_CCACHE_IMAGE:
        if not _docker_image_exists(BASE_IMAGE):
            raise RuntimeError(
                f"Base toolchain image '{BASE_IMAGE}' not found. "
                "Load or build the base ARM64 toolchain image before building the ccache layer."
            )
        if not dockerfile.is_file():
            raise FileNotFoundError(f"ccache Dockerfile not found: {dockerfile}")
        subprocess.run(
            [
                "docker",
                "build",
                "--platform",
                "linux/arm64",
                "-t",
                image,
                "-f",
                str(dockerfile),
                str(dockerfile.parent),
            ],
            check=True,
        )
        return

    raise RuntimeError(f"Toolchain Docker image '{image}' not found.")


def _resolve_git_ref(repo: Path, ref: str) -> tuple[str, str]:
    full_sha = subprocess.check_output(
        ["git", "-C", str(repo), "rev-parse", "--verify", f"{ref}^{{commit}}"],
        text=True,
    ).strip()
    short_sha = subprocess.check_output(
        ["git", "-C", str(repo), "rev-parse", "--short=9", full_sha],
        text=True,
    ).strip()
    return full_sha, short_sha


def _snapshot_git_ref(repo: Path, ref: str, snap_dir: Path) -> None:
    snap_dir.mkdir(parents=True, exist_ok=True)
    archive = subprocess.Popen(
        ["git", "-C", str(repo), "archive", ref, "--", "katrain"],
        stdout=subprocess.PIPE,
    )
    assert archive.stdout is not None
    try:
        tar = subprocess.run(
            ["tar", "-x", "-C", str(snap_dir)],
            stdin=archive.stdout,
            check=True,
        )
    finally:
        archive.stdout.close()
    rc = archive.wait()
    if rc != 0 or tar.returncode != 0:
        raise RuntimeError(f"Failed to archive git ref '{ref}' from {repo} (git rc={rc})")


def _snapshot_working_tree(repo: Path, snap_dir: Path) -> None:
    src_katrain = repo / "katrain"
    if not src_katrain.is_dir():
        raise FileNotFoundError(f"katrain package directory not found: {src_katrain}")

    def _ignore(dirpath: str, names: list[str]) -> set[str]:
        rel_dir = Path(dirpath).relative_to(src_katrain)
        ignored: set[str] = set()
        for name in names:
            if name == "__pycache__" or name.endswith(".pyc"):
                ignored.add(name)
                continue
            rel_path = Path(name) if rel_dir == Path(".") else rel_dir / name
            if rel_path in IGNORED_WORKING_TREE_RELDIRS:
                ignored.add(name)
        return ignored

    snap_dir.mkdir(parents=True, exist_ok=True)
    shutil.copytree(src_katrain, snap_dir / "katrain", ignore=_ignore, symlinks=True)


def _run_ccache_in_container(image: str, ccache_dir: Path, ccache_maxsize: str, ccache_args: list[str]) -> str:
    cmd = [
        "docker",
        "run",
        "--rm",
        "--platform",
        "linux/arm64",
        "-v",
        f"{ccache_dir}:{CONTAINER_CCACHE_ROOT}:rw",
        "-e",
        f"CCACHE_DIR={CONTAINER_CCACHE_DIR}",
        "-e",
        f"CCACHE_MAXSIZE={ccache_maxsize}",
        image,
        "ccache",
        *ccache_args,
    ]
    result = subprocess.run(cmd, check=True, capture_output=True, text=True)
    return result.stdout


def _compute_phase_timings(
    *,
    runtime_dir: Path,
    so_path: Path,
    start_ts: float,
    end_ts: float,
) -> dict[str, float | None]:
    build_dir = runtime_dir / "katrain.build"
    c_mtimes: list[float] = []
    os_mtimes: list[float] = []
    if build_dir.is_dir():
        for path in build_dir.rglob("*.c"):
            if not path.is_symlink() and path.is_file():
                c_mtimes.append(path.stat().st_mtime)
        for path in build_dir.rglob("*.os"):
            if not path.is_symlink() and path.is_file():
                os_mtimes.append(path.stat().st_mtime)

    elapsed_s = round(end_ts - start_ts, 2)
    c_max = max(c_mtimes) if c_mtimes else None
    os_max = max(os_mtimes) if os_mtimes else None
    so_mtime = so_path.stat().st_mtime if so_path.is_file() else None

    phase1_s = round(c_max - start_ts, 2) if c_max is not None else None
    phase2_s = round(os_max - c_max, 2) if (os_max is not None and c_max is not None) else None
    phase3_s = round(so_mtime - os_max, 2) if (so_mtime is not None and os_max is not None) else None

    return {
        "elapsed_s": elapsed_s,
        "phase1_s": phase1_s,
        "phase2_s": phase2_s,
        "phase3_s": phase3_s,
    }


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def resolve_preflight_python(explicit: Path | None = None) -> Path:
    """Resolve the host Python interpreter used for pre-compile contract tests."""
    if explicit is not None:
        resolved = explicit.expanduser().resolve()
        if not resolved.is_file():
            raise FileNotFoundError(f"Preflight python not found: {resolved}")
        return resolved

    env_py = os.environ.get("SMARTBOX_PYTEST_PYTHON", "").strip()
    if env_py:
        resolved = Path(env_py).expanduser().resolve()
        if not resolved.is_file():
            raise FileNotFoundError(f"SMARTBOX_PYTEST_PYTHON not found: {resolved}")
        return resolved

    if DEFAULT_SMARTBOX_PYTEST_PYTHON.is_file():
        return DEFAULT_SMARTBOX_PYTEST_PYTHON

    return Path(sys.executable).resolve()


def _run_snapshot_pytest_group(
    *,
    python_exe: Path,
    snap_dir: Path,
    extra_paths: list[Path],
    cwd: Path,
    targets: list[Path],
    label: str,
) -> None:
    """Run pytest while pinning *snap_dir* at sys.path[0] and asserting katrain resolves inside it."""
    missing = [str(t) for t in targets if not t.is_file()]
    if missing:
        raise FileNotFoundError(f"Missing preflight test target(s) for {label}: {missing}")

    ordered_paths = [str(snap_dir.resolve()), *[str(p.resolve()) for p in extra_paths]]
    bootstrap = (
        "import json, pathlib, sys, pytest\n"
        "snap = pathlib.Path(sys.argv[1]).resolve()\n"
        "extra = json.loads(sys.argv[2])\n"
        "pytest_args = json.loads(sys.argv[3])\n"
        "sys.path[:0] = [str(snap), *extra]\n"
        "import katrain\n"
        "katrain_file = pathlib.Path(katrain.__file__).resolve()\n"
        "if not katrain_file.is_relative_to(snap):\n"
        "    raise RuntimeError(f'katrain imported outside snapshot: {katrain_file} not in {snap}')\n"
        "raise SystemExit(pytest.main(pytest_args))\n"
    )
    pytest_args = [
        "-o",
        f"pythonpath={' '.join(ordered_paths)}",
        "--override-ini=asyncio_mode=auto",
        "-q",
        *[str(t.resolve()) for t in targets],
    ]
    cmd = [
        str(python_exe),
        "-c",
        bootstrap,
        str(snap_dir.resolve()),
        json.dumps(ordered_paths[1:]),
        json.dumps(pytest_args),
    ]
    env = {**os.environ, "PYTHONDONTWRITEBYTECODE": "1"}
    proc = subprocess.run(cmd, cwd=str(cwd), env=env, capture_output=True, text=True, check=False)
    if proc.returncode != 0:
        detail = "\n".join(part for part in (proc.stdout.strip(), proc.stderr.strip()) if part)
        raise RuntimeError(f"Preflight contract gate '{label}' failed (exit {proc.returncode}):\n{detail}")


def run_preflight_contract_tests(*, repo: Path, snap_dir: Path, python_exe: Path) -> dict[str, object]:
    """Run Go vision and cross-repo Gomoku contract tests against the exact staged snapshot."""
    t0 = time.time()
    katrain_targets = [
        repo / "tests" / "test_vision" / "test_sync_regressions.py",
        repo / "tests" / "test_vision" / "test_worker_safety.py",
    ]
    _run_snapshot_pytest_group(
        python_exe=python_exe,
        snap_dir=snap_dir,
        extra_paths=[repo],
        cwd=repo,
        targets=katrain_targets,
        label="katrain-vision",
    )

    gomoku_contract = repo.parent.parent / "gomoku" / "api" / "tests" / "test_vision_katrain_contract.py"
    gomoku_target_str: str | None = None
    if gomoku_contract.is_file():
        gomoku_api_dir = gomoku_contract.parents[1]
        _run_snapshot_pytest_group(
            python_exe=python_exe,
            snap_dir=snap_dir,
            extra_paths=[gomoku_api_dir],
            cwd=gomoku_api_dir,
            targets=[gomoku_contract],
            label="gomoku-katrain-contract",
        )
        gomoku_target_str = str(gomoku_contract)

    return {
        "passed": True,
        "python": str(python_exe),
        "katrain_vision_tests": [str(t) for t in katrain_targets],
        "gomoku_contract_test": gomoku_target_str,
        "elapsed_s": round(time.time() - t0, 2),
    }


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    default_repo = Path(__file__).resolve().parents[1]
    parser = argparse.ArgumentParser(
        description="Build RK3562 ARM64 katrain.so with Nuitka using ccache and --jobs=8 by default.",
    )
    parser.add_argument(
        "--ref",
        default="HEAD",
        help="Git ref to snapshot cleanly via `git archive` (default: HEAD).",
    )
    parser.add_argument(
        "--working-tree",
        action="store_true",
        help="Snapshot <repo>/katrain from the working tree instead of a git ref.",
    )
    parser.add_argument(
        "--repo",
        type=Path,
        default=default_repo,
        help=f"Path to katrain repository (default: {default_repo}).",
    )
    parser.add_argument(
        "--output",
        type=Path,
        default=None,
        help="Output path for katrain.so (default: /tmp/rk3562-katrain-build/<short-sha-or-wt>/katrain.so).",
    )
    parser.add_argument(
        "--work-dir",
        type=Path,
        default=None,
        help="Working directory for source snapshot and Nuitka build artifacts (cleaned up unless --keep-work-dir).",
    )
    parser.add_argument(
        "--image",
        default=None,
        help=f"Docker toolchain image (default: {DEFAULT_CCACHE_IMAGE}, or {BASE_IMAGE} with --no-ccache).",
    )
    parser.add_argument(
        "--jobs",
        type=int,
        default=DEFAULT_JOBS,
        help=f"Parallel C compiler jobs for Nuitka (default: {DEFAULT_JOBS}).",
    )
    parser.add_argument(
        "--ccache-dir",
        type=Path,
        default=Path.home() / ".cache" / "smartbox-nuitka-ccache",
        help="Persistent host ccache directory mounted to /root/.cache/Nuitka.",
    )
    parser.add_argument(
        "--ccache-maxsize",
        default=DEFAULT_CCACHE_MAXSIZE,
        help=f"CCACHE_MAXSIZE inside container (default: {DEFAULT_CCACHE_MAXSIZE}).",
    )
    parser.add_argument(
        "--no-ccache",
        action="store_true",
        help="Disable ccache mount/env and default to the base toolchain image.",
    )
    parser.add_argument(
        "--keep-work-dir",
        action="store_true",
        help="Keep the temporary work directory after the build finishes.",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Print the resolved configuration and Docker command as JSON without running Docker.",
    )
    parser.add_argument(
        "--skip-preflight-tests",
        action="store_true",
        help="Skip pre-compile Go + Gomoku vision contract tests (emergency bypass only).",
    )
    parser.add_argument(
        "--preflight-python",
        type=Path,
        default=None,
        help="Python interpreter to run preflight pytest contract tests (auto-detects py311_smartbox).",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    repo = args.repo.resolve()
    use_ccache = not args.no_ccache
    image = args.image or (DEFAULT_CCACHE_IMAGE if use_ccache else BASE_IMAGE)
    ccache_dir = args.ccache_dir.expanduser().resolve() if use_ccache else None
    dockerfile = Path(__file__).resolve().parent / "rk3562-nuitka-ccache.Dockerfile"
    preflight_python = resolve_preflight_python(args.preflight_python) if not args.skip_preflight_tests else None

    if args.working_tree:
        full_sha = None
        short_id = "working-tree"
        source_mode = "working-tree"
    else:
        full_sha, short_id = _resolve_git_ref(repo, args.ref)
        source_mode = "git-ref"

    output_path = (
        args.output.expanduser().resolve()
        if args.output is not None
        else Path("/tmp/rk3562-katrain-build") / short_id / "katrain.so"
    )

    if args.work_dir is not None:
        work_dir = args.work_dir.expanduser().resolve()
        work_dir.mkdir(parents=True, exist_ok=True)
    else:
        work_dir = Path(tempfile.mkdtemp(prefix=f"rk3562-katrain-{short_id}-", dir="/tmp"))

    snap_dir = work_dir / "src"
    compiler_dir = work_dir / "build"

    try:
        if args.working_tree:
            if args.dry_run:
                modules = collect_katrain_modules(repo)
            else:
                _snapshot_working_tree(repo, snap_dir)
                modules = collect_katrain_modules(snap_dir)
        else:
            _snapshot_git_ref(repo, args.ref, snap_dir)
            modules = collect_katrain_modules(snap_dir)

        nuitka_cmd = build_docker_nuitka_command(
            snap_dir=snap_dir,
            compiler_dir=compiler_dir,
            modules=modules,
            image=image,
            jobs=args.jobs,
            use_ccache=use_ccache,
            ccache_dir=ccache_dir,
            ccache_maxsize=args.ccache_maxsize,
        )

        if args.dry_run:
            summary = {
                "dry_run": True,
                "repo": str(repo),
                "source_mode": source_mode,
                "ref": None if args.working_tree else args.ref,
                "commit": full_sha,
                "image": image,
                "use_ccache": use_ccache,
                "jobs": args.jobs,
                "ccache_dir": str(ccache_dir) if ccache_dir is not None else None,
                "ccache_maxsize": args.ccache_maxsize if use_ccache else None,
                "module_count": len(modules),
                "preflight_tests_enabled": not args.skip_preflight_tests,
                "preflight_python": str(preflight_python) if preflight_python is not None else None,
                "output": str(output_path),
                "work_dir": str(work_dir),
                "command": nuitka_cmd,
            }
            print(json.dumps(summary, indent=2))
            return 0

        preflight_summary: dict[str, object] | None = None
        if not args.skip_preflight_tests:
            assert preflight_python is not None
            preflight_summary = run_preflight_contract_tests(
                repo=repo,
                snap_dir=snap_dir,
                python_exe=preflight_python,
            )

        ensure_toolchain_image(image, dockerfile, use_ccache=use_ccache)
        compiler_dir.mkdir(parents=True, exist_ok=True)

        if use_ccache:
            assert ccache_dir is not None
            ccache_dir.mkdir(parents=True, exist_ok=True)
            _run_ccache_in_container(image, ccache_dir, args.ccache_maxsize, ["-z"])

        build_log = work_dir / "build.log"
        start_ts = time.time()
        with build_log.open("wb") as log_handle:
            proc = subprocess.run(
                nuitka_cmd,
                stdout=log_handle,
                stderr=subprocess.STDOUT,
                check=False,
            )
        end_ts = time.time()

        if proc.returncode != 0:
            log_text = build_log.read_text(encoding="utf-8", errors="replace")
            tail = log_text[-4000:]
            print(f"Nuitka build failed (exit {proc.returncode}). Tail of {build_log}:\n{tail}", file=sys.stderr)
            return proc.returncode

        runtime_dir = compiler_dir / "katrain-runtime"
        so_src = runtime_dir / NUITKA_SO_NAME
        if not so_src.is_file():
            raise FileNotFoundError(f"Expected compiled artifact not found: {so_src}")

        timings = _compute_phase_timings(
            runtime_dir=runtime_dir,
            so_path=so_src,
            start_ts=start_ts,
            end_ts=end_ts,
        )

        output_path.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(so_src, output_path)
        os.chmod(output_path, 0o644)

        sha256 = _sha256_file(output_path)
        size_bytes = output_path.stat().st_size

        ccache_stats = None
        if use_ccache:
            assert ccache_dir is not None
            raw_stats = _run_ccache_in_container(image, ccache_dir, args.ccache_maxsize, ["-s"])
            ccache_stats = parse_ccache_stats(raw_stats)

        summary = {
            "dry_run": False,
            "repo": str(repo),
            "source_mode": source_mode,
            "ref": None if args.working_tree else args.ref,
            "commit": full_sha,
            "image": image,
            "use_ccache": use_ccache,
            "jobs": args.jobs,
            "ccache_dir": str(ccache_dir) if ccache_dir is not None else None,
            "ccache_maxsize": args.ccache_maxsize if use_ccache else None,
            "module_count": len(modules),
            "preflight_tests": preflight_summary,
            "output": str(output_path),
            "sha256": sha256,
            "size_bytes": size_bytes,
            **timings,
            "ccache": ccache_stats,
        }
        if args.keep_work_dir:
            summary["work_dir"] = str(work_dir)
            summary["build_log"] = str(build_log)
        print(json.dumps(summary, indent=2))
        return 0
    finally:
        if not args.keep_work_dir and work_dir.exists():
            shutil.rmtree(work_dir, ignore_errors=True)


if __name__ == "__main__":
    raise SystemExit(main())
