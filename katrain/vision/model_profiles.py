"""Per-model vision profile loading, matching, and parameter resolution."""

from __future__ import annotations

import copy
import json
import logging
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

PROFILE_FIELDS: tuple[str, ...] = (
    "confidence_threshold",
    "confidence_keep",
    "confidence_sustain",
    "ambiguous_confidence",
    "move_confirm_fast_confidence",
    "move_confirm_fast_frames",
    "move_confirm_frames",
    "frame_average",
    "enhance",
)

VISION_PROFILES_PATH: Path = Path(__file__).resolve().parent / "models" / "vision_profiles.json"

# Keep identical to katrain/vision/models/vision_profiles.json for single-file Nuitka .so runtimes
# where JSON data files are not packaged on disk alongside the compiled module.
_BUILTIN_PROFILES: dict[str, Any] = {
    "default": {
        "confidence_threshold": 0.5,
        "confidence_keep": None,
        "confidence_sustain": None,
        "ambiguous_confidence": 0.65,
        "move_confirm_fast_confidence": 0.70,
        "move_confirm_fast_frames": 3,
        "move_confirm_frames": 5,
        "frame_average": 8,
        "enhance": "clahe",
    },
    "profiles": {
        "repvgg_grid19": {
            "match": {
                "profiles": ["repvgg_grid19"],
                "formats": ["rknn_grid19", "onnx_grid19", "grid19"],
                "archs": ["repvgg_grid19"],
                "sources": ["repvgg_grid19"],
                "stems": ["repvgg_grid19"],
            },
            "params": {
                "confidence_threshold": 0.65,
                "confidence_keep": 0.45,
                "confidence_sustain": 0.25,
                "ambiguous_confidence": 0.75,
                "move_confirm_fast_confidence": 0.85,
                "move_confirm_fast_frames": 2,
                "move_confirm_frames": 4,
                "frame_average": 1,
                "enhance": "off",
            },
        },
    },
}


def _validate_profiles_data(data: Any, source: Path) -> dict[str, Any]:
    if not isinstance(data, dict):
        raise ValueError(f"Vision profiles config must be a JSON object: {source}")
    default_section = data.get("default")
    profiles_section = data.get("profiles")
    if not isinstance(default_section, dict) or not isinstance(profiles_section, dict):
        raise ValueError(f"Vision profiles config must contain 'default' and 'profiles' dicts: {source}")
    for name, entry in profiles_section.items():
        if not isinstance(entry, dict):
            raise ValueError(f"Vision profile {name!r} must be a dict: {source}")
        match_spec = entry.get("match")
        if match_spec is not None and not isinstance(match_spec, dict):
            raise ValueError(f"Vision profile '{name}.match' must be a dict: {source}")
        params_spec = entry.get("params")
        if params_spec is not None and not isinstance(params_spec, dict):
            raise ValueError(f"Vision profile '{name}.params' must be a dict: {source}")
    return data


def load_vision_profiles(profiles_path: str | Path | None = None) -> dict[str, Any]:
    """Load vision profiles JSON, falling back to built-in profiles only when default path is absent."""
    target = Path(profiles_path) if profiles_path is not None else Path(VISION_PROFILES_PATH)
    if profiles_path is None and not target.exists() and not target.is_symlink():
        return copy.deepcopy(_BUILTIN_PROFILES)
    raw = target.read_text(encoding="utf-8")
    data = json.loads(raw)
    return _validate_profiles_data(data, target)


def read_model_sidecar(model_path: str | Path) -> dict[str, Any]:
    """Read `{model}.meta.json` or `{model}.json` sidecar metadata; return `{}` if missing or invalid."""
    if not model_path:
        return {}
    path_str = str(model_path).strip()
    if not path_str:
        return {}
    model = Path(path_str)
    if not model.name:
        return {}

    for candidate in (model.with_suffix(".meta.json"), model.with_suffix(".json")):
        if candidate == model or not candidate.is_file():
            continue
        try:
            parsed = json.loads(candidate.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, ValueError) as exc:
            logger.warning("Failed to parse vision model sidecar %s: %s", candidate, exc)
            continue
        if not isinstance(parsed, dict):
            logger.warning("Vision model sidecar %s must contain a JSON object", candidate)
            continue
        return parsed
    return {}


def _build_profile_params(
    default_section: dict[str, Any], profile_params: dict[str, Any] | None = None
) -> dict[str, Any]:
    merged: dict[str, Any] = dict(_BUILTIN_PROFILES["default"])
    merged.update(default_section)
    if profile_params:
        merged.update(profile_params)
    return {field: merged[field] for field in PROFILE_FIELDS}


def _normalized_patterns(match_spec: dict[str, Any], key: str) -> list[str]:
    raw_items = match_spec.get(key) or ()
    return [str(item).strip().lower() for item in raw_items if str(item).strip()]


def match_vision_profile(
    model_path: str | Path = "",
    *,
    meta: dict[str, Any] | None = None,
    profiles_data: dict[str, Any] | None = None,
) -> tuple[str, dict[str, Any]]:
    """Match a vision model to a profile using sidecar metadata and filename stem."""
    data = profiles_data if profiles_data is not None else load_vision_profiles()
    default_section = data.get("default") or {}
    profiles: dict[str, dict[str, Any]] = data.get("profiles") or {}

    resolved_meta = meta if meta is not None else read_model_sidecar(model_path)
    if not isinstance(resolved_meta, dict):
        resolved_meta = {}

    raw_profile = str(resolved_meta.get("profile") or "").strip().lower()
    if raw_profile:
        if raw_profile == "default":
            return "default", _build_profile_params(default_section)
        for profile_name, entry in profiles.items():
            match_spec = entry.get("match") or {}
            if raw_profile == profile_name.lower() or raw_profile in _normalized_patterns(match_spec, "profiles"):
                return profile_name, _build_profile_params(default_section, entry.get("params"))
        logger.warning("Unknown vision profile %r in model metadata; falling back to auto-match", raw_profile)

    fmt_val = str(resolved_meta.get("format") or "").strip().lower()
    if fmt_val:
        for profile_name, entry in profiles.items():
            if fmt_val in _normalized_patterns(entry.get("match") or {}, "formats"):
                return profile_name, _build_profile_params(default_section, entry.get("params"))

    arch_val = str(resolved_meta.get("arch") or "").strip().lower()
    source_val = str(resolved_meta.get("source") or "").strip().lower()
    stem_val = Path(str(model_path).strip()).stem.lower() if model_path and str(model_path).strip() else ""
    for signal_val, match_key in ((arch_val, "archs"), (source_val, "sources"), (stem_val, "stems")):
        if not signal_val:
            continue
        for profile_name, entry in profiles.items():
            if any(pat in signal_val for pat in _normalized_patterns(entry.get("match") or {}, match_key)):
                return profile_name, _build_profile_params(default_section, entry.get("params"))

    return "default", _build_profile_params(default_section)


def resolve_vision_profile(
    model_path: str | Path = "",
    overrides: dict[str, Any] | None = None,
    *,
    meta: dict[str, Any] | None = None,
    profiles_path: str | Path | None = None,
) -> tuple[str, dict[str, Any]]:
    """Resolve effective vision profile parameters with explicit override precedence."""
    profiles_data = load_vision_profiles(profiles_path)
    profile_name, resolved = match_vision_profile(model_path, meta=meta, profiles_data=profiles_data)
    if overrides:
        for key in PROFILE_FIELDS:
            if key in overrides:
                resolved[key] = overrides[key]
    return profile_name, resolved
