"""Three-tier physical board identity resolution (hardware > camera > env > manual)."""

from __future__ import annotations

from dataclasses import dataclass
import json
import math
import os
from pathlib import Path
import tempfile
import time
from typing import Callable, Mapping

VALID_PHYSICAL_BOARDS = frozenset({"go", "chess", "xiangqi", "none"})
HARDWARE_BOARD_NAMES = frozenset({"go", "chess", "xiangqi"})
DEFAULT_PHYSICAL_BOARD_PATH = Path("/run/smartbox-device-appearance/physical_board.json")
DEFAULT_CAMERA_TTL_SECONDS = 30.0

_MAX_STATE_BYTES = 65536
_MAX_FUTURE_SKEW_SECONDS = 60.0
_SKIP_TRUE_VALUES = frozenset({"1", "true", "yes", "on"})
_EXPECTED_BOARD_MAP = {
    "go": "go",
    "gomoku": "go",
    "chess": "chess",
    "xiangqi": "xiangqi",
}


@dataclass(frozen=True)
class BoardIdentitySnapshot:
    expected_board: str
    detected_board: str
    source: str
    matched: bool


def expected_board_family(board: str) -> str:
    """Map a game module name to its canonical physical board family."""
    if not isinstance(board, str):
        raise ValueError(f"invalid board name: {board!r}")
    normalized = board.strip().lower()
    family = _EXPECTED_BOARD_MAP.get(normalized)
    if family is None:
        raise ValueError(f"unknown board name: {board!r}")
    return family


def skip_board_match_enabled(env: Mapping[str, str] | None = None) -> bool:
    """Return True when the dev escape hatch SMARTBOX_LED_SKIP_BOARD_MATCH is enabled."""
    env_map = os.environ if env is None else env
    raw = env_map.get("SMARTBOX_LED_SKIP_BOARD_MATCH", "")
    return raw.strip().lower() in _SKIP_TRUE_VALUES


def default_physical_board_path(env: Mapping[str, str] | None = None) -> Path:
    """Resolve the manual physical_board.json path."""
    env_map = os.environ if env is None else env
    explicit = env_map.get("SMARTBOX_PHYSICAL_BOARD_PATH", "").strip()
    if explicit:
        return Path(explicit)
    settings_path = env_map.get("SMARTBOX_SETTINGS_PATH", "").strip()
    if settings_path:
        return Path(settings_path).with_name("physical_board.json")
    return DEFAULT_PHYSICAL_BOARD_PATH


def default_camera_board_path(env: Mapping[str, str] | None = None) -> Path | None:
    """Resolve the optional separate camera detection JSON path."""
    env_map = os.environ if env is None else env
    raw = env_map.get("SMARTBOX_CAMERA_BOARD_PATH", "").strip()
    return Path(raw) if raw else None


def _read_bounded_json_dict(path: Path) -> tuple[bool, dict | None]:
    """Read a UTF-8 JSON object up to 64 KiB.

    Returns ``(exists, data)``:
    - ``(False, None)`` only when the file does not exist.
    - ``(True, dict)`` on a valid JSON object within size limit.
    - ``(True, None)`` on unreadable, oversized, non-UTF-8, corrupt, or non-dict files.
    """
    try:
        with open(path, "rb") as handle:
            raw = handle.read(_MAX_STATE_BYTES + 1)
    except FileNotFoundError:
        return False, None
    except OSError:
        return True, None
    if len(raw) > _MAX_STATE_BYTES:
        return True, None
    try:
        text = raw.decode("utf-8")
        data = json.loads(text)
    except (UnicodeError, ValueError):
        return True, None
    if not isinstance(data, dict):
        return True, None
    return True, data


def _is_finite_number(value: object) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


def _normalize_hw_board(value: object) -> str | None:
    if not isinstance(value, str):
        return None
    normalized = value.strip().lower()
    return normalized if normalized in HARDWARE_BOARD_NAMES else None


def read_camera_board_detection(
    path: Path | None = None,
    *,
    now: float | None = None,
    camera_ttl: float = DEFAULT_CAMERA_TTL_SECONDS,
    env: Mapping[str, str] | None = None,
) -> str | None:
    """Read a fresh camera board detection from ``path`` or return None."""
    target = path if path is not None else default_camera_board_path(env=env)
    if target is None:
        return None
    exists, data = _read_bounded_json_dict(target)
    if not exists or data is None:
        return None
    board = data.get("camera_board")
    if not isinstance(board, str) or board not in HARDWARE_BOARD_NAMES:
        return None
    updated_at = data.get("camera_updated_at")
    if not _is_finite_number(updated_at):
        return None
    current = time.time() if now is None else now
    if not _is_finite_number(current):
        return None
    age = float(current) - float(updated_at)
    if age > camera_ttl or float(updated_at) > float(current) + _MAX_FUTURE_SKEW_SECONDS:
        return None
    return board


def write_camera_board_detection(
    board: str,
    *,
    path: Path,
    confidence: float = 1.0,
    now: float | None = None,
) -> None:
    """Atomically write a camera board detection to an explicit camera state path.

    Never writes to ``DEFAULT_PHYSICAL_BOARD_PATH`` (S4 root-owned manual projection).
    """
    if not isinstance(board, str) or board not in HARDWARE_BOARD_NAMES:
        raise ValueError(f"invalid camera board: {board!r}")
    if not _is_finite_number(confidence):
        raise ValueError(f"invalid camera confidence: {confidence!r}")
    target = Path(path)
    if target.resolve() == DEFAULT_PHYSICAL_BOARD_PATH.resolve():
        raise ValueError("camera detection must not write to the root-owned physical_board.json path")
    timestamp = time.time() if now is None else now
    if not _is_finite_number(timestamp):
        raise ValueError(f"invalid camera timestamp: {timestamp!r}")

    payload = json.dumps(
        {
            "camera_board": board,
            "camera_updated_at": float(timestamp),
            "camera_confidence": float(confidence),
        }
    ).encode("utf-8")

    target.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(dir=str(target.parent), prefix=".camera-board-")
    try:
        try:
            os.fchmod(fd, 0o644)
        except OSError:
            pass
        os.write(fd, payload)
        os.fsync(fd)
        os.close(fd)
        fd = -1
        os.replace(tmp_name, target)
    except Exception:
        if fd >= 0:
            try:
                os.close(fd)
            except OSError:
                pass
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def read_shared_physical_board(
    path: Path | None = None,
    *,
    env: Mapping[str, str] | None = None,
) -> tuple[str, str]:
    """Read env override or shared manual physical_board.json.

    Missing manual file defaults to ``("go", "default")``.
    Invalid env or corrupt/unreadable/oversized/non-dict/invalid JSON fails closed
    with ``("unknown", "none")``.
    """
    env_map = os.environ if env is None else env
    raw_env = env_map.get("SMARTBOX_PHYSICAL_BOARD")
    if raw_env is not None:
        normalized_env = raw_env.strip().lower()
        if normalized_env:
            if normalized_env in VALID_PHYSICAL_BOARDS:
                return normalized_env, "env"
            return "unknown", "none"

    target = path if path is not None else default_physical_board_path(env=env_map)
    exists, data = _read_bounded_json_dict(target)
    if not exists:
        return "go", "default"
    if data is None:
        return "unknown", "none"
    board = data.get("board")
    if not isinstance(board, str) or board not in VALID_PHYSICAL_BOARDS:
        return "unknown", "none"
    return board, "manual"


def resolve_board_identity(
    *,
    expected_board: str,
    link_up: bool,
    hw_board: str | None = None,
    camera_detector: Callable[[], str | None] | None = None,
    camera_state_path: Path | None = None,
    skip_match: bool | None = None,
    state_path: Path | None = None,
    now: float | None = None,
    camera_ttl: float = DEFAULT_CAMERA_TTL_SECONDS,
    env: Mapping[str, str] | None = None,
) -> BoardIdentitySnapshot:
    """Resolve physical board identity using hardware > camera > env > manual precedence."""
    expected = expected_board_family(expected_board)
    if not link_up:
        return BoardIdentitySnapshot(
            expected_board=expected,
            detected_board="none",
            source="none",
            matched=False,
        )

    effective_skip = skip_board_match_enabled(env=env) if skip_match is None else bool(skip_match)

    detected: str | None = _normalize_hw_board(hw_board)
    source = "hardware" if detected is not None else "none"

    if detected is None and camera_detector is not None:
        try:
            cam_val = camera_detector()
        except Exception:
            cam_val = None
        detected = _normalize_hw_board(cam_val)
        if detected is not None:
            source = "camera"

    if detected is None:
        cam_file_val = read_camera_board_detection(
            camera_state_path,
            now=now,
            camera_ttl=camera_ttl,
            env=env,
        )
        if cam_file_val is not None:
            detected = cam_file_val
            source = "camera"

    if detected is None:
        detected, source = read_shared_physical_board(state_path, env=env)

    matched = True if effective_skip else (detected == expected)
    return BoardIdentitySnapshot(
        expected_board=expected,
        detected_board=detected,
        source=source,
        matched=matched,
    )
