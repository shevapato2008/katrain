import katrain.vision.config_service as config_service
from katrain.vision.config_service import VisionServiceConfig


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
