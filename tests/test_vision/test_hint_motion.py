"""Hint auto-dismiss uses hand motion even while move detection is paused."""

from types import SimpleNamespace
from unittest.mock import MagicMock

import numpy as np
import pytest

from katrain.vision.config_service import VisionServiceConfig
from katrain.vision.motion_filter import MotionFilter
from katrain.vision.service import VisionService
from katrain.vision.worker import _VisionWorkerLoop
from katrain.vision.worker_inprocess import InProcessAdapter


@pytest.mark.parametrize("worker_type", [_VisionWorkerLoop, InProcessAdapter])
def test_paused_worker_records_hand_motion_but_not_small_hint_lamp_blink(worker_type):
    worker = worker_type.__new__(worker_type)
    worker._paused = True
    worker._motion_filter = MotionFilter()
    worker._motion_mask = lambda frame: np.ones(frame.shape[:2], dtype=bool)
    worker._averager = MagicMock()
    worker._last_motion_log = None
    worker._last_motion_at = None
    frame = np.zeros((200, 200, 3), dtype=np.uint8)
    assert worker._motion_is_stable(frame)

    lamps = frame.copy()
    for row, col in ((30, 30), (30, 150), (150, 30), (150, 150), (90, 90)):
        lamps[row : row + 5, col : col + 5] = 255
    assert worker._motion_is_stable(lamps)
    assert worker._last_motion_at is None

    hand = lamps.copy()
    hand[50:130, 60:140] = 200
    assert not worker._motion_is_stable(hand)
    assert worker._last_motion_at is not None


def test_vision_service_reads_latest_worker_motion_without_a_websocket_viewer():
    service = VisionService(VisionServiceConfig())
    service._worker = MagicMock()
    service._worker.get_status.return_value = SimpleNamespace(last_motion_at=123.0)

    assert getattr(service, "last_motion_at", None) == 123.0


@pytest.mark.parametrize("placement", [(9, 3), (17, 17)])
def test_lit_cell_stone_evidence_triggers_blackout_before_the_move_pipeline(placement):
    from katrain.vision.gating import HintObservationGate

    gate = HintObservationGate()
    gate.begin("hint", {(9, 3)}, started_at=10.0)
    expected = np.zeros((19, 19), dtype=np.uint8)
    expected[3, 3] = 1
    gate.observe_stones({(3, 3): 0.9}, expected, threshold=0.4)
    assert gate.status == ("hint", False) and gate.holds_moves
    assert gate.status_with_motion(9.0) == ("hint", False)
    assert gate.status_with_motion(11.0) == ("hint", True)
    gate.observe_stones({placement: 0.8}, expected, threshold=0.4)
    assert gate.status == ("hint", True) and gate.holds_moves


def test_unlit_confirmation_rejects_ack_old_frames_duplicates_and_old_tokens():
    from katrain.vision.gating import HintObservationGate

    gate = HintObservationGate()
    gate.begin("current", {(9, 3)}, started_at=10.0)
    assert gate.allows_frame(camera_seq=50, camera_ts=11.0)
    assert not gate.finish("previous", shown_at=12.0)
    assert gate.holds_moves
    assert gate.finish("current", shown_at=12.0)
    assert not gate.allows_frame(camera_seq=51, camera_ts=11.9)
    assert not gate.allows_frame(camera_seq=51, camera_ts=12.0)
    assert gate.allows_frame(camera_seq=52, camera_ts=12.1)
    assert not gate.allows_frame(camera_seq=52, camera_ts=12.1)
    assert gate.allows_frame(camera_seq=53, camera_ts=12.2)


def test_unknown_blackout_retains_the_move_fence_until_proven_dark():
    from katrain.vision.gating import HintObservationGate

    gate = HintObservationGate()
    gate.begin("hint", {(9, 3)}, started_at=10.0)
    assert not gate.finish("hint", shown_at=12.0, dark=False)
    assert gate.holds_moves and gate.cells == {(9, 3)}
    assert gate.allows_frame(camera_seq=20, camera_ts=13.0)
    assert gate.holds_moves
    assert gate.finish("hint", shown_at=14.0, dark=True)
    assert not gate.allows_frame(camera_seq=21, camera_ts=14.0)
    assert gate.allows_frame(camera_seq=22, camera_ts=14.1)


def test_vision_service_waits_for_explicit_blackout_receipt_after_failure():
    from katrain.vision.ipc import CommandType, WorkerStatus

    service = VisionService(VisionServiceConfig(), lighting_owner=MagicMock())
    service._lighting_owner.hint_recovery_blackout_at.return_value = None
    service._worker = MagicMock()
    service._worker.get_status.return_value = WorkerStatus()
    service._worker.get_event.return_value = None
    service._hint_camera_token = "hint"

    service.defer_hint_blackout("hint", attempted_at=10.0, connection_generation=3)
    service.refresh_status()
    assert service._hint_camera_token == "hint"
    service._worker.send_command.assert_not_called()

    service._lighting_owner.hint_recovery_blackout_at.return_value = 14.0
    service.refresh_status()
    assert service._hint_camera_token is None
    command = service._worker.send_command.call_args.args[0]
    assert command.action == CommandType.FINISH_HINT_LIGHTING
    assert command.data == {"token": "hint", "shown_at": 14.0, "dark": True}
