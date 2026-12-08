"""Vision service configuration."""

from __future__ import annotations

import dataclasses
from dataclasses import dataclass
import functools
import inspect
from typing import Any

from katrain.vision.model_profiles import PROFILE_FIELDS, resolve_vision_profile

# Sustain tier for stones already on the board (owner decision 2026-09-22; see
# VisionServiceConfig.confidence_sustain). Far-side white stones in a dense cluster were measured
# dropping below the 0.30 keep threshold for up to 45 s in a static scene on the RK3562.
DEFAULT_CONFIDENCE_SUSTAIN = 0.20


def resolve_profile(model_path: str = "", **overrides: Any) -> tuple[str, dict[str, Any]]:
    """Resolve the matching vision profile and effective parameters for *model_path*."""
    return resolve_vision_profile(model_path, overrides)


@dataclass
class VisionServiceConfig:
    """Configuration for the vision service."""

    enabled: bool = False
    backend: str = "onnx"  # "onnx" | "rknn" | "ultralytics"
    model_path: str = ""
    camera_device: int | str = 0
    camera_width: int = 1280
    camera_height: int = 720
    board_size: int = 19
    confidence_threshold: float = 0.5
    # Hysteresis "keep" threshold: a cell already holding a same-color stone in the last
    # stable board keeps it at this lower confidence; empty cells need the full
    # confidence_threshold to gain a stone. None derives max(0.25, threshold - 0.15).
    confidence_keep: float | None = None
    # Presence "sustain" tier (2026-09-22): a stone already on the stable board is kept alive by
    # detections down to this confidence. Only board assignment ever sees these sub-keep detections
    # (where they cannot add a stone); new stones, confirmation cards and the confidence statistics
    # still see only detections >= confidence_keep. None -> min(DEFAULT_CONFIDENCE_SUSTAIN, keep).
    confidence_sustain: float | None = None
    # Pre-inference enhancement of the warped frame: "clahe" (validated weak-light win) | "off"
    enhance: str = "clahe"
    # Consecutive stable-board frames a single new stone must persist before MoveDetector
    # confirms it as a move (on top of the 2-frame per-cell voting). Raised from the
    # MoveDetector default of 3 after a warp-margin object briefly crossing the add
    # threshold was injected as a phantom corner move.
    move_confirm_frames: int = 5
    # Fast path: a pending move whose peak confidence has already reached
    # `move_confirm_fast_confidence` confirms after this many frames instead of
    # `move_confirm_frames`. Confirmation is the whole recognition latency — nothing is
    # computed during the wait, the detector is just counting — so at ~2.3 fps the full
    # 5 frames cost 1.73s between the stone landing and the board reacting.
    move_confirm_fast_frames: int = 3
    # Measured on the box from a real 117-move game (peak_conf per confirmed move):
    # min 0.55, p25 0.72, median 0.75, p75 0.81, max 0.88. At 0.70, 80% of real moves
    # take the fast path; the remaining 20% are the genuinely marginal ones that the
    # extra frames exist for. Set above the observed max to disable the fast path.
    move_confirm_fast_confidence: float = 0.70
    # Consecutive ABSENT frames a pending move survives with its count frozen (marginal
    # stones blink; zero tolerance made them permanently unconfirmable).
    move_miss_grace: int = 2
    # Rolling average of the last N warped frames before inference (static scene only —
    # reset on motion). Measured 4.7x temporal-noise reduction at 8 in weak light, which
    # stabilizes confidence and box centers. 0/1 disables.
    frame_average: int = 8
    # A confirmed move below this confidence is routed to the on-screen confirmation
    # card instead of auto-playing. Far-side stones on the Mac rig meter ~0.36-0.45,
    # so a strict gate turns every far move into a manual confirmation — tune per rig.
    ambiguous_confidence: float = 0.65
    # Consecutive frames a sub-add-confidence detection must persist on an empty cell
    # before it is promoted to an ambiguous_stone confirmation prompt (a real stone
    # stuck below the add threshold otherwise has NO path onto the board).
    ambiguous_promote_frames: int = 12
    # Auto-exposure mode ("hardware" | "off"): hardware UVC AE manages sensor exposure natively.
    auto_exposure: str = "hardware"
    # Deprecated no-op kept solely for cross-repo callers (e.g. smartbox-software/gomoku/api).
    ae_target: str | None = None
    # Reference-frame check ("off" | "shadow" | "on", 2026-09-23): compare each cell against the last
    # frame whose raw board matched the game record and keep the occupancy of cells that look
    # unchanged, bounded per cell. "shadow" computes and logs it without touching recognition — the
    # default until board data in daylight sets the threshold and the two hold limits.
    # See superpowers/tracks/vision-optimizations/reference-frame/design.md.
    reference_check: str = "shadow"
    imgsz: int = 960
    use_clahe: bool = False
    intrinsics_file: str | None = None  # persistent camera calibration .npz
    process_mode: str = "worker"  # "worker" (subprocess) | "inprocess" (dev)
    capture_fps: int = 15
    # Stone-parallax correction {"nadir_fx", "nadir_fy", "k"} for the geometry-lock extractor, or None.
    # Never set by hand: server.py fills it at startup from <hardware-vision-dir>/parallax/
    # go-19x19.json, written by the optional katrain.vision.tools.calibrate_parallax. Wins over the
    # lock-derived correction below.
    parallax: dict | None = None
    # Without a calibration file, derive the ver9 mount's parallax from every geometry lock the worker
    # receives (parallax.mount_parallax_for_lock; owner decision 2026-09-22). False = no correction at all.
    parallax_enabled: bool = True

    @property
    def effective_confidence_keep(self) -> float:
        if self.confidence_keep is not None:
            return self.confidence_keep
        return max(0.25, self.confidence_threshold - 0.15)

    @property
    def effective_confidence_sustain(self) -> float:
        value = DEFAULT_CONFIDENCE_SUSTAIN if self.confidence_sustain is None else self.confidence_sustain
        return min(value, self.effective_confidence_keep)

    @property
    def resolved_profile(self) -> str:
        return getattr(self, "_resolved_profile", "default")

    def apply_profile(self, model_path: str | None = None, **overrides: Any) -> str:
        """Re-resolve profile parameters while preserving explicit overrides."""
        if model_path is not None:
            object.__setattr__(self, "model_path", model_path)
        explicit_fields = set(getattr(self, "_explicit_fields", set()))
        effective_overrides: dict[str, Any] = {
            name: getattr(self, name) for name in explicit_fields if name in PROFILE_FIELDS
        }
        for key, value in overrides.items():
            if key in PROFILE_FIELDS:
                effective_overrides[key] = value
                explicit_fields.add(key)
            elif key in _ALL_FIELD_NAMES and key != "model_path":
                object.__setattr__(self, key, value)
            else:
                raise TypeError(f"apply_profile() got an unexpected keyword argument {key!r}")
        profile_name, resolved = resolve_vision_profile(self.model_path, effective_overrides)
        for field_name in PROFILE_FIELDS:
            object.__setattr__(self, field_name, resolved[field_name])
        object.__setattr__(self, "_resolved_profile", profile_name)
        object.__setattr__(self, "_explicit_fields", explicit_fields)
        return profile_name

    def to_worker_config(self) -> dict:
        """Convert to dict for passing to worker process."""
        return {
            "backend": self.backend,
            "model_path": self.model_path,
            "camera_device": self.camera_device,
            "camera_width": self.camera_width,
            "camera_height": self.camera_height,
            "confidence_threshold": self.confidence_threshold,
            "confidence_keep": self.effective_confidence_keep,
            "confidence_sustain": self.effective_confidence_sustain,
            "enhance": self.enhance,
            "move_confirm_frames": self.move_confirm_frames,
            "move_confirm_fast_frames": self.move_confirm_fast_frames,
            "move_confirm_fast_confidence": self.move_confirm_fast_confidence,
            "move_miss_grace": self.move_miss_grace,
            "ambiguous_confidence": self.ambiguous_confidence,
            "frame_average": self.frame_average,
            "ambiguous_promote_frames": self.ambiguous_promote_frames,
            "auto_exposure": self.auto_exposure,
            "use_clahe": self.use_clahe,
            "capture_fps": self.capture_fps,
            "parallax": self.parallax,
            "parallax_auto": self.parallax_enabled,
            "reference_check": self.reference_check,
        }


_DATACLASS_INIT = VisionServiceConfig.__init__
_INIT_SIGNATURE = inspect.signature(_DATACLASS_INIT)
_ALL_FIELD_NAMES = frozenset(f.name for f in dataclasses.fields(VisionServiceConfig))


@functools.wraps(_DATACLASS_INIT)
def _vision_service_config_init(self: VisionServiceConfig, *args: Any, **kwargs: Any) -> None:
    bound = _INIT_SIGNATURE.bind(self, *args, **kwargs)
    explicit_profile = {k: v for k, v in bound.arguments.items() if k != "self" and k in PROFILE_FIELDS}
    _DATACLASS_INIT(self, *args, **kwargs)
    profile_name, resolved = resolve_vision_profile(self.model_path, explicit_profile)
    for field_name in PROFILE_FIELDS:
        if field_name not in explicit_profile:
            object.__setattr__(self, field_name, resolved[field_name])
    object.__setattr__(self, "_resolved_profile", profile_name)
    object.__setattr__(self, "_explicit_fields", set(explicit_profile.keys()))


VisionServiceConfig.__init__ = _vision_service_config_init  # type: ignore[method-assign]
