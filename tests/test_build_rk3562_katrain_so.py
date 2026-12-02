"""Unit tests for scripts/build_rk3562_katrain_so.py."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPTS_DIR = REPO_ROOT / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import build_rk3562_katrain_so as builder  # noqa: E402


REAL_CCACHE_4_2_STATS = """\
cache directory                     /root/.cache/Nuitka/ccache/3.11
primary config                      /root/.cache/Nuitka/ccache/3.11/ccache.conf
secondary config (readonly)         /etc/ccache.conf
stats updated                       Wed Dec  2 09:57:50 2026
stats zeroed                        Wed Dec  2 09:55:29 2026
cache hit (direct)                   471
cache hit (preprocessed)               0
cache miss                             5
cache hit rate                     98.95 %
cleanups performed                     0
files in cache                       962
cache size                          38.2 MB
max cache size                       5.0 GB
"""


def test_collect_katrain_modules_skips_hyphenated_and_maps_packages(tmp_path: Path) -> None:
    (tmp_path / "katrain" / "core").mkdir(parents=True)
    (tmp_path / "katrain" / "web" / "ui" / "scripts").mkdir(parents=True)
    (tmp_path / "katrain" / "__init__.py").write_text("", encoding="utf-8")
    (tmp_path / "katrain" / "__main__.py").write_text("", encoding="utf-8")
    (tmp_path / "katrain" / "core" / "__init__.py").write_text("", encoding="utf-8")
    (tmp_path / "katrain" / "core" / "game.py").write_text("", encoding="utf-8")
    (tmp_path / "katrain" / "web" / "ui" / "scripts" / "build-kiosk-cjk-fonts.py").write_text("", encoding="utf-8")

    modules = builder.collect_katrain_modules(tmp_path)

    assert modules == [
        "katrain",
        "katrain.__main__",
        "katrain.core",
        "katrain.core.game",
    ]


def test_parse_ccache_stats_real_ccache_4_2_output() -> None:
    parsed = builder.parse_ccache_stats(REAL_CCACHE_4_2_STATS)

    assert parsed == {
        "hits_direct": 471,
        "hits_preprocessed": 0,
        "hits": 471,
        "misses": 5,
        "hit_rate_pct": 98.95,
        "files_in_cache": 962,
        "cache_size": "38.2 MB",
    }


def test_build_docker_nuitka_command_default_with_ccache() -> None:
    cmd = builder.build_docker_nuitka_command(
        snap_dir=Path("/tmp/work/src"),
        compiler_dir=Path("/tmp/work/build"),
        modules=["katrain", "katrain.core.game"],
        image=builder.DEFAULT_CCACHE_IMAGE,
        jobs=builder.DEFAULT_JOBS,
        use_ccache=True,
        ccache_dir=Path("/Users/fan/.cache/smartbox-nuitka-ccache"),
        ccache_maxsize=builder.DEFAULT_CCACHE_MAXSIZE,
    )

    assert cmd[:5] == ["docker", "run", "--rm", "--platform", "linux/arm64"]
    assert "/tmp/work/src:/src:ro" in cmd
    assert "/tmp/work/build:/build:rw" in cmd
    assert "CCFLAGS=-g0 -march=armv8-a" in cmd
    assert "/Users/fan/.cache/smartbox-nuitka-ccache:/root/.cache/Nuitka:rw" in cmd
    assert f"CCACHE_DIR={builder.CONTAINER_CCACHE_DIR}" in cmd
    assert f"CCACHE_MAXSIZE={builder.DEFAULT_CCACHE_MAXSIZE}" in cmd
    assert builder.DEFAULT_CCACHE_IMAGE in cmd
    assert "--include-module=katrain" in cmd
    assert "--include-module=katrain.core.game" in cmd
    assert "--jobs=8" in cmd
    assert "--output-dir=/build/katrain-runtime" in cmd
    assert "--report=/build/katrain-runtime/compilation-report.xml" in cmd


def test_build_docker_nuitka_command_no_ccache() -> None:
    cmd = builder.build_docker_nuitka_command(
        snap_dir=Path("/tmp/work/src"),
        compiler_dir=Path("/tmp/work/build"),
        modules=["katrain"],
        image=builder.BASE_IMAGE,
        jobs=4,
        use_ccache=False,
        ccache_dir=None,
        ccache_maxsize="4G",
    )

    assert builder.BASE_IMAGE in cmd
    assert "--jobs=4" in cmd
    assert not any("CCACHE_DIR=" in part for part in cmd)
    assert not any("CCACHE_MAXSIZE=" in part for part in cmd)
    assert not any("/root/.cache/Nuitka" in part for part in cmd)


def test_cli_dry_run_against_repo() -> None:
    proc = subprocess.run(
        [
            sys.executable,
            str(SCRIPTS_DIR / "build_rk3562_katrain_so.py"),
            "--repo",
            str(REPO_ROOT),
            "--ref",
            "HEAD",
            "--dry-run",
        ],
        check=True,
        capture_output=True,
        text=True,
    )
    payload = json.loads(proc.stdout)

    assert payload["dry_run"] is True
    assert payload["use_ccache"] is True
    assert payload["jobs"] == 8
    assert payload["image"] == builder.DEFAULT_CCACHE_IMAGE
    assert payload["module_count"] > 400
    assert payload["ccache_dir"].endswith("/.cache/smartbox-nuitka-ccache")
    assert "--jobs=8" in payload["command"]
    assert f"CCACHE_DIR={builder.CONTAINER_CCACHE_DIR}" in payload["command"]
    assert not Path(payload["work_dir"]).exists()
