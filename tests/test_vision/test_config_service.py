import katrain.vision.config_service as config_service
from katrain.vision.config_service import VisionServiceConfig, resolve_profile


class TestVisionServiceConfigDefaults:
    def test_default_auto_exposure_is_hardware(self):
        cfg = VisionServiceConfig()
        assert cfg.auto_exposure == "hardware"
        worker_cfg = cfg.to_worker_config()
        assert worker_cfg["auto_exposure"] == "hardware"
        assert "ae_target_lo" not in worker_cfg
        assert "ae_target_hi" not in worker_cfg
        assert not hasattr(config_service, "parse_ae_target")

    def test_deprecated_ae_target_kwarg_accepted_as_noop_and_off_forwards(self):
        cfg = VisionServiceConfig(auto_exposure="off", ae_target="145")
        worker_cfg = cfg.to_worker_config()
        assert worker_cfg["auto_exposure"] == "off"
        assert "ae_target_lo" not in worker_cfg
        assert "ae_target_hi" not in worker_cfg


class TestVisionServiceConfigProfiles:
    def test_resolve_profile_distinguishes_repvgg_grid19_and_go4_s(self):
        go4_name, go4_params = resolve_profile("/opt/models/go4_s.rknn")
        assert go4_name == "default"
        assert go4_params["frame_average"] == 8
        assert go4_params["enhance"] == "clahe"
        assert go4_params["move_confirm_fast_frames"] == 3

        repvgg_name, repvgg_params = resolve_profile("/opt/models/repvgg_grid19_320_kl.rknn")
        assert repvgg_name == "repvgg_grid19"
        assert repvgg_params["frame_average"] == 1
        assert repvgg_params["enhance"] == "off"
        assert repvgg_params["move_confirm_fast_frames"] == 2
        assert repvgg_params["move_confirm_frames"] == 4

    def test_vision_service_config_switches_profile_and_preserves_explicit_overrides(self):
        go4_cfg = VisionServiceConfig(model_path="/opt/models/go4_s.rknn")
        assert go4_cfg.resolved_profile == "default"
        assert go4_cfg.frame_average == 8
        assert go4_cfg.enhance == "clahe"
        assert go4_cfg.move_confirm_fast_frames == 3
        assert go4_cfg.move_confirm_frames == 5

        repvgg_cfg = VisionServiceConfig(
            model_path="/opt/models/repvgg_grid19_320_kl.rknn",
            move_confirm_fast_frames=3,
        )
        assert repvgg_cfg.resolved_profile == "repvgg_grid19"
        assert repvgg_cfg.frame_average == 1
        assert repvgg_cfg.enhance == "off"
        assert repvgg_cfg.move_confirm_fast_frames == 3
        assert repvgg_cfg.move_confirm_frames == 4

        switched = repvgg_cfg.apply_profile("/opt/models/go4_s.rknn")
        assert switched == "default"
        assert repvgg_cfg.resolved_profile == "default"
        assert repvgg_cfg.frame_average == 8
        assert repvgg_cfg.enhance == "clahe"
        assert repvgg_cfg.move_confirm_frames == 5
        assert repvgg_cfg.move_confirm_fast_frames == 3
