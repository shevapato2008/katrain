from __future__ import annotations

import dataclasses
import json
import logging
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from katrain.vision.model_profiles import (
    _BUILTIN_PROFILES,
    PROFILE_FIELDS,
    VISION_PROFILES_PATH,
    load_vision_profiles,
    match_vision_profile,
    read_model_sidecar,
    resolve_vision_profile,
)


def test_builtin_profiles_match_json_file():
    disk_data = json.loads(VISION_PROFILES_PATH.read_text(encoding="utf-8"))
    assert disk_data == _BUILTIN_PROFILES
    assert load_vision_profiles() == _BUILTIN_PROFILES

    assert disk_data["default"] == {
        "confidence_threshold": 0.5,
        "confidence_keep": None,
        "confidence_sustain": None,
        "ambiguous_confidence": 0.65,
        "move_confirm_fast_confidence": 0.70,
        "move_confirm_fast_frames": 3,
        "move_confirm_frames": 5,
        "frame_average": 8,
        "enhance": "clahe",
    }
    assert disk_data["profiles"]["repvgg_grid19"]["params"] == {
        "confidence_threshold": 0.50,
        "confidence_keep": 0.35,
        "confidence_sustain": 0.20,
        "ambiguous_confidence": 0.60,
        "move_confirm_fast_confidence": 0.80,
        "move_confirm_fast_frames": 2,
        "move_confirm_frames": 4,
        "frame_average": 1,
        "enhance": "off",
    }
    assert set(PROFILE_FIELDS) == set(disk_data["default"].keys())


def test_missing_default_json_uses_deepcopy_builtin_but_corrupt_raises(tmp_path, monkeypatch):
    import katrain.vision.model_profiles as mp

    monkeypatch.setattr(mp, "VISION_PROFILES_PATH", tmp_path / "absent.json")
    loaded = mp.load_vision_profiles()
    assert loaded == mp._BUILTIN_PROFILES
    loaded["default"]["confidence_threshold"] = 0.99
    assert mp._BUILTIN_PROFILES["default"]["confidence_threshold"] == 0.5

    bad = tmp_path / "bad.json"
    bad.write_text("{invalid", encoding="utf-8")
    monkeypatch.setattr(mp, "VISION_PROFILES_PATH", bad)
    with pytest.raises(ValueError):
        mp.load_vision_profiles()

    bad_schema = tmp_path / "bad_schema.json"
    bad_schema.write_text('{"default": []}', encoding="utf-8")
    monkeypatch.setattr(mp, "VISION_PROFILES_PATH", bad_schema)
    with pytest.raises(ValueError):
        mp.load_vision_profiles()

    with pytest.raises(FileNotFoundError):
        mp.load_vision_profiles(tmp_path / "explicit_missing.json")


@pytest.mark.parametrize(
    "model_path,meta,expected_name",
    [
        ("", None, "default"),
        ("go4_s.rknn", {"format": "rknn_split", "source": "go4_s_best"}, "default"),
        ("/opt/smartbox/share/katrain-vision/repvgg_grid19_320_kl.rknn", None, "repvgg_grid19"),
        ("custom_model.rknn", {"source": "go5_19g_repvgg_grid19_320"}, "repvgg_grid19"),
        ("custom_model.rknn", {"format": "rknn_grid19"}, "repvgg_grid19"),
        ("custom_model.onnx", {"format": "onnx_grid19"}, "repvgg_grid19"),
        ("custom_model.rknn", {"format": "grid19"}, "repvgg_grid19"),
        ("custom_model.rknn", {"arch": "repvgg_grid19"}, "repvgg_grid19"),
        ("custom_model.rknn", {"profile": "repvgg_grid19"}, "repvgg_grid19"),
        ("repvgg_grid19_320_kl.rknn", {"profile": "default"}, "default"),
    ],
)
def test_match_vision_profile_metadata_and_stem_and_fallback(model_path, meta, expected_name):
    name, params = match_vision_profile(model_path, meta=meta)
    assert name == expected_name
    assert set(params.keys()) == set(PROFILE_FIELDS)


def test_sidecar_discovery_handles_meta_json_json_and_corrupt_sidecar(tmp_path, caplog):
    assert read_model_sidecar("") == {}

    # .meta.json wins over .json when both are present
    both_model = tmp_path / "both_model.rknn"
    both_model.write_bytes(b"")
    (tmp_path / "both_model.meta.json").write_text(json.dumps({"format": "rknn_grid19"}), encoding="utf-8")
    (tmp_path / "both_model.json").write_text(json.dumps({"profile": "default"}), encoding="utf-8")
    assert read_model_sidecar(both_model) == {"format": "rknn_grid19"}
    assert match_vision_profile(both_model)[0] == "repvgg_grid19"

    # Fallback .json discovery when .meta.json is absent
    json_only = tmp_path / "custom_grid.rknn"
    json_only.write_bytes(b"")
    (tmp_path / "custom_grid.json").write_text(json.dumps({"arch": "repvgg_grid19"}), encoding="utf-8")
    assert read_model_sidecar(json_only) == {"arch": "repvgg_grid19"}
    assert match_vision_profile(json_only)[0] == "repvgg_grid19"

    # Corrupt .meta.json logs warning and falls back cleanly without crashing
    corrupt_stem_model = tmp_path / "repvgg_grid19_320_kl.rknn"
    corrupt_stem_model.write_bytes(b"")
    (tmp_path / "repvgg_grid19_320_kl.meta.json").write_text("{corrupt", encoding="utf-8")
    caplog.clear()
    with caplog.at_level(logging.WARNING, logger="katrain.vision.model_profiles"):
        assert read_model_sidecar(corrupt_stem_model) == {}
        matched_name, _ = match_vision_profile(corrupt_stem_model)
    assert any(r.levelno == logging.WARNING for r in caplog.records)
    assert "repvgg_grid19_320_kl.meta.json" in caplog.text
    assert matched_name == "repvgg_grid19"

    # Corrupt sidecar on non-matching stem falls back to default without crashing
    corrupt_other = tmp_path / "other_model.rknn"
    corrupt_other.write_bytes(b"")
    (tmp_path / "other_model.json").write_text('["not", "a", "dict"]', encoding="utf-8")
    caplog.clear()
    with caplog.at_level(logging.WARNING, logger="katrain.vision.model_profiles"):
        assert read_model_sidecar(corrupt_other) == {}
        matched_other, _ = match_vision_profile(corrupt_other)
    assert any(r.levelno == logging.WARNING for r in caplog.records)
    assert "other_model.json" in caplog.text
    assert matched_other == "default"


def test_checked_in_model_sidecars_resolve_expected_profiles():
    models_dir = Path(__file__).resolve().parents[2] / "katrain" / "vision" / "models"
    go4_name, go4_params = resolve_vision_profile(models_dir / "go4_s.rknn")
    assert go4_name == "default"
    assert go4_params["frame_average"] == 8
    assert go4_params["enhance"] == "clahe"

    repvgg_name, repvgg_params = resolve_vision_profile(models_dir / "repvgg_grid19_320_kl.rknn")
    assert repvgg_name == "repvgg_grid19"
    assert repvgg_params == {
        "confidence_threshold": 0.50,
        "confidence_keep": 0.35,
        "confidence_sustain": 0.20,
        "ambiguous_confidence": 0.60,
        "move_confirm_fast_confidence": 0.80,
        "move_confirm_fast_frames": 2,
        "move_confirm_frames": 4,
        "frame_average": 1,
        "enhance": "off",
    }


def test_resolve_vision_profile_overrides_and_non_profile_keys():
    name, params = resolve_vision_profile(
        "repvgg_grid19_320_kl.rknn",
        overrides={
            "confidence_threshold": 0.42,
            "confidence_keep": None,
            "ambiguous_confidence": 0.65,
            "move_confirm_fast_confidence": 0.70,
            "move_confirm_fast_frames": 3,
            "unrelated_key": 123,
        },
    )
    assert name == "repvgg_grid19"
    assert params["confidence_threshold"] == 0.42
    assert params["confidence_keep"] is None
    assert params["ambiguous_confidence"] == 0.65
    assert params["move_confirm_fast_confidence"] == 0.70
    assert params["move_confirm_fast_frames"] == 3
    assert params["frame_average"] == 1
    assert params["enhance"] == "off"
    assert "unrelated_key" not in params


def test_vision_service_config_profile_precedence_and_cli_integration(monkeypatch):
    from katrain.vision.config_service import VisionServiceConfig
    from katrain.web import server

    # 1) Default / go4_s.rknn preserves legacy defaults
    for model_path in ("", "/opt/smartbox/share/katrain-vision/go4_s.rknn"):
        cfg = VisionServiceConfig(model_path=model_path)
        assert cfg.resolved_profile == "default"
        assert cfg.confidence_threshold == 0.5
        assert cfg.confidence_keep is None
        assert cfg.confidence_sustain is None
        assert cfg.ambiguous_confidence == 0.65
        assert cfg.move_confirm_fast_confidence == 0.70
        assert cfg.move_confirm_fast_frames == 3
        assert cfg.move_confirm_frames == 5
        assert cfg.frame_average == 8
        assert cfg.enhance == "clahe"

    # 2) repvgg_grid19_320_kl.rknn gets exact calibrated values without CLI overrides
    repvgg_cfg = VisionServiceConfig(model_path="/opt/smartbox/share/katrain-vision/repvgg_grid19_320_kl.rknn")
    assert repvgg_cfg.resolved_profile == "repvgg_grid19"
    assert repvgg_cfg.confidence_threshold == 0.50
    assert repvgg_cfg.confidence_keep == 0.35
    assert repvgg_cfg.confidence_sustain == 0.20
    assert repvgg_cfg.ambiguous_confidence == 0.60
    assert repvgg_cfg.move_confirm_fast_confidence == 0.80
    assert repvgg_cfg.move_confirm_fast_frames == 2
    assert repvgg_cfg.move_confirm_frames == 4
    assert repvgg_cfg.frame_average == 1
    assert repvgg_cfg.enhance == "off"
    worker_cfg = repvgg_cfg.to_worker_config()
    assert worker_cfg["confidence_keep"] == 0.35
    assert worker_cfg["confidence_sustain"] == 0.20
    assert worker_cfg["frame_average"] == 1
    assert worker_cfg["enhance"] == "off"

    # 3) Explicit overrides (including default literals & non-default values) win over matched repvgg_grid19 profile
    override_cfg = VisionServiceConfig(
        model_path="repvgg_grid19_320_kl.rknn",
        confidence_threshold=0.42,
        ambiguous_confidence=0.65,
        move_confirm_fast_confidence=0.70,
        move_confirm_fast_frames=3,
        confidence_keep=None,
    )
    assert override_cfg.resolved_profile == "repvgg_grid19"
    assert override_cfg.confidence_threshold == 0.42
    assert override_cfg.ambiguous_confidence == 0.65
    assert override_cfg.move_confirm_fast_confidence == 0.70
    assert override_cfg.move_confirm_fast_frames == 3
    assert override_cfg.confidence_keep is None
    assert override_cfg.frame_average == 1
    assert override_cfg.enhance == "off"
    assert override_cfg.move_confirm_frames == 4

    # Class defaults & dataclasses.replace remain compatible
    assert VisionServiceConfig.frame_average == 8
    assert VisionServiceConfig.enhance == "clahe"
    replaced = dataclasses.replace(repvgg_cfg, parallax={"nadir_fx": 0.5, "nadir_fy": 0.5, "k": 0.01})
    assert replaced.resolved_profile == "repvgg_grid19"
    assert replaced.frame_average == 1
    assert replaced.enhance == "off"
    assert replaced.move_confirm_fast_frames == 2
    assert replaced.parallax == {"nadir_fx": 0.5, "nadir_fy": 0.5, "k": 0.01}

    # 4) server.build_parser() / server.run_web() CLI integration
    parser = server.build_parser()
    parsed = parser.parse_args(["--vision-model", "/opt/models/repvgg_grid19_320_kl.rknn"])
    assert parsed.vision_move_fast_frames is None
    assert parsed.vision_move_frames is None
    assert parsed.vision_frame_average is None
    assert parsed.vision_enhance is None

    monkeypatch.setattr(server, "build_frontend", lambda **kwargs: None)
    monkeypatch.setattr(server, "create_app", lambda **kwargs: object())
    monkeypatch.setitem(
        sys.modules,
        "uvicorn",
        SimpleNamespace(
            config=SimpleNamespace(LOGGING_CONFIG={"formatters": {"default": {}, "access": {}}}),
            run=lambda app, **kwargs: None,
        ),
    )

    def _reset_settings():
        for attr in (
            "_vision_config",
            "_led_config",
            "_capture_config",
            "_physical_play_config",
            "_hardware_vision_dir",
        ):
            monkeypatch.setattr(server.settings, attr, None, raising=False)
        monkeypatch.setattr(server.settings, "_baipu_fiducial_mode", None, raising=False)
        monkeypatch.setattr(server.settings, "_baipu_collect", False, raising=False)

    _reset_settings()
    monkeypatch.setattr(sys, "argv", ["katrain", "--vision-model", "/opt/models/repvgg_grid19_320_kl.rknn"])
    server.run_web()
    cfg_cli = server.settings._vision_config
    assert cfg_cli is not None
    assert cfg_cli.resolved_profile == "repvgg_grid19"
    assert cfg_cli.confidence_threshold == 0.50
    assert cfg_cli.confidence_keep == 0.35
    assert cfg_cli.confidence_sustain == 0.20
    assert cfg_cli.ambiguous_confidence == 0.60
    assert cfg_cli.move_confirm_fast_confidence == 0.80
    assert cfg_cli.move_confirm_fast_frames == 2
    assert cfg_cli.move_confirm_frames == 4
    assert cfg_cli.frame_average == 1
    assert cfg_cli.enhance == "off"

    _reset_settings()
    monkeypatch.setattr(
        sys,
        "argv",
        ["katrain", "--vision-model", "/opt/models/repvgg_grid19_320_kl.rknn", "--vision-move-fast-frames", "3"],
    )
    server.run_web()
    cfg_override_cli = server.settings._vision_config
    assert cfg_override_cli is not None
    assert cfg_override_cli.resolved_profile == "repvgg_grid19"
    assert cfg_override_cli.move_confirm_fast_frames == 3
    assert cfg_override_cli.move_confirm_frames == 4
    assert cfg_override_cli.frame_average == 1
    assert cfg_override_cli.enhance == "off"
    assert cfg_override_cli.confidence_threshold == 0.50

    _reset_settings()
    monkeypatch.setattr(sys, "argv", ["katrain", "--vision-model", "/opt/models/go4_s.rknn"])
    server.run_web()
    cfg_go4_cli = server.settings._vision_config
    assert cfg_go4_cli is not None
    assert cfg_go4_cli.resolved_profile == "default"
    assert cfg_go4_cli.frame_average == 8
    assert cfg_go4_cli.enhance == "clahe"
    assert cfg_go4_cli.move_confirm_fast_frames == 3
    assert cfg_go4_cli.move_confirm_frames == 5
