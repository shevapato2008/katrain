"""Local confirmation uses the production pipeline, with one isolated observation window."""

import time
from threading import Event
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import numpy as np
import pytest

from katrain.vision.camera import FrameMetadata
from katrain.vision.board_state import BoardStateExtractor
from katrain.vision.config import BoardConfig, DEFAULT_MARGIN_CELLS
from katrain.vision.config_service import VisionServiceConfig
from katrain.vision.ipc import CommandType, ConfirmedMove, WorkerCommand
from katrain.vision.service import VisionService
from katrain.vision.stone_detector import Detection
from katrain.vision.worker_inprocess import InProcessAdapter


CONFIG = BoardConfig(margin_cells=DEFAULT_MARGIN_CELLS)


class Camera:
    is_connected = True

    def __init__(self):
        self.worker = None
        self.script = []
        self.reads = 0

    def read_frame_identified(self):
        self.reads += 1
        seq, ts, frame = self.script.pop(0)
        if not self.script:
            self.worker._running = False
        return frame, seq, ts

    def is_frame_metadata_current(self, metadata):
        return self.is_connected and metadata.stream_generation == 1 and self.controls_effective is not None

    controls_effective = True

    def read_frame_with_metadata(self):
        image, seq, ts = self.read_frame_identified()
        effective = self.controls_effective
        return image, FrameMetadata(1, seq, ts, 1, 1 if effective is not None else 0, effective, 0.0, True)

    def read_frame(self):
        raise AssertionError("local mode must read the camera identity")


def board(stones=()):
    result = np.zeros((19, 19), dtype=int)
    for row, col, color in stones:
        result[row, col] = color
    return result


def frame():
    return np.random.default_rng(7).integers(80, 200, (240, 240, 3), dtype=np.uint8)


def detection(row=3, col=3, color=1, confidence=0.9):
    x = (CONFIG.border_width_mm + col * CONFIG.grid_spacing_w) / CONFIG.total_width * 240
    y = (CONFIG.border_length_mm + row * CONFIG.grid_spacing_l) / CONFIG.total_length * 240
    return Detection(
        x_center=x, y_center=y, class_id=color - 1, confidence=confidence, bbox=(x - 5, y - 5, x + 5, y + 5)
    )


def worker(*, pose_locked=True, lighting_owner=None):
    camera = Camera()
    with patch("katrain.vision.worker_inprocess.StoneDetector"):
        result = InProcessAdapter(
            {"enhance": "off", "auto_exposure": "off", "reference_check": "on", "capture_fps": 100000},
            camera=camera,
            lighting_owner=lighting_owner,
            lighting_disabled=lighting_owner is None,
        )
    camera.worker = result
    result._bound = True
    result._geometry = SimpleNamespace(points=None)
    result._expected_np = board()
    result._move_detector.force_sync(board())
    result._sync.bind()
    if pose_locked:
        result._sync.confirm_pose_lock()
    result._warp_frame = lambda image: (image, True)
    result._motion_is_stable = MagicMock(return_value=True)
    result._maybe_send_preview = MagicMock()
    result._active_extractor = lambda: BoardStateExtractor(CONFIG)
    result._detector.detect.return_value = []
    command(result, "BIND", binding_epoch=1, source_nonce="source", worker_generation="worker")
    command(
        result,
        "SET_EXPECTED_BOARD",
        board=board().tolist(),
        binding_epoch=1,
        expected_revision=1,
        expected_node_id=12,
        source_nonce="source",
        worker_generation="worker",
    )
    if pose_locked:
        result._sync.confirm_pose_lock()
    return result, camera


def command(result, name, **data):
    result.send_command(WorkerCommand(action=getattr(CommandType, name), data=data))
    result._drain_commands()


def run(result, camera, *, n=1, image=None, identities=None):
    image = frame() if image is None else image
    now = time.monotonic()
    camera.script = identities or [(99 + camera.reads + i, now + 0.001 * i, image) for i in range(n)]
    result._running = True
    result._loop()


def prepare(result, camera):
    command(result, "SET_LOCAL_CONFIRMATION_MODE", enabled=True, session_id="session")
    run(result, camera, n=2)
    assert result.get_status().local_confirmation_ready
    result._detector.reset_mock()


def open_window(result, token="turn", *, opened=None):
    command(
        result,
        "OPEN_LOCAL_WINDOW",
        token=token,
        expected_board=board().tolist(),
        expected_node_id=12,
        expected_color=1,
        opened_monotonic=time.monotonic() if opened is None else opened,
        deadline_monotonic=time.monotonic() + 10,
    )


def events(result):
    output = []
    while (event := result.get_event()) is not None:
        output.append(event)
    return output


def test_bootstrap_stops_inference_when_reference_is_ready_and_emits_no_move_or_sync_events():
    result, camera = worker()
    command(result, "SET_LOCAL_CONFIRMATION_MODE", enabled=True, session_id="session")
    run(result, camera, n=4)
    assert result._reference is not None
    assert result._detector.detect.call_count == 3
    assert result.get_status().local_confirmation_ready
    assert events(result) == []
    assert camera.reads == 4


def test_open_and_cancel_preserve_reference_denials_and_suspicion_but_reset_window_accumulators():
    result, camera = worker()
    prepare(result, camera)
    reference = result._reference
    denial = np.ones(10)
    result._denied[(4, 4)] = denial
    result._move_detector.charge_carded_confirmation(3, 3)
    result._conf_peak.observe((3, 3, 1), {(3, 3): 0.95})
    result._averager.add(frame())
    open_window(result)
    assert result._reference is reference
    assert result._denied[(4, 4)] is denial
    assert result._move_detector.suspicion_of(3, 3) == 1
    assert result._move_detector.pending_move is None
    assert result._conf_peak.peak_for((3, 3, 1)) is None
    assert len(result._averager._frames) == 0
    command(result, "CANCEL_LOCAL_WINDOW", token="stale")
    assert result._local_window is not None
    command(result, "CANCEL_LOCAL_WINDOW", token="turn")
    assert result._local_window is None
    assert result._reference is reference


def test_reference_veto_is_applied_inside_local_window_even_when_free_play_is_paused():
    result, camera = worker()
    prepare(result, camera)
    result._paused = True
    result._detector.detect.return_value = [detection()]
    open_window(result)
    run(result, camera, n=6)
    local = events(result)
    assert len(local) == 6
    assert all(event.token == "turn" for event in local)
    assert local[0].board == board().tolist()
    assert local[-1].candidate is not None  # conflict witness sees the stone: ordinary confirmation resumes
    assert not result._ref_disputed[3, 3]
    assert result._detector.detect.call_count == 8  # six ordinary + conflict + candidate


def test_window_uses_multiframe_confidence_candidate_and_never_emits_a_normal_confirmed_move():
    result, camera = worker()
    prepare(result, camera)
    result._detector.detect.return_value = [detection()]
    # Actual occupancy changes the pixels, so the reference must not veto it.
    changed = frame().copy()
    changed[35:65, 35:65] = 15
    open_window(result)
    run(result, camera, n=5, image=changed)
    local = events(result)
    assert len(local) == 5
    assert all(not isinstance(event, ConfirmedMove) for event in local)
    assert local[0].candidate is None and local[1].candidate is None
    assert local[2].candidate == ConfirmedMove(
        col=3, row=3, color=1, observation_seq=5, binding_epoch=1, expected_revision=1
    )
    assert local[-1].candidate == local[2].candidate
    assert local[-1].board == board([(3, 3, 1)]).tolist()
    assert local[-1].camera_seq == 105


def test_click_prefers_new_camera_frames_and_duplicate_camera_ids_never_count_as_observations():
    result, camera = worker()
    prepare(result, camera)
    opened = time.monotonic()
    open_window(result, opened=opened)
    before = result._observation_seq
    run(
        result,
        camera,
        identities=[
            (101, opened - 0.01, frame()),
            (102, opened + 0.01, frame()),
            (102, opened + 0.01, frame()),
            (103, opened + 0.03, frame()),
        ],
    )
    local = events(result)
    assert [event.camera_seq for event in local] == [102, 103]
    assert result._observation_seq == before + 2
    assert result._detector.detect.call_count == 2


def test_complete_refreshes_reference_using_the_last_raw_window_frame_and_no_new_inference():
    result, camera = worker()
    prepare(result, camera)
    result._detector.detect.return_value = [detection()]
    changed = frame().copy()
    changed[35:65, 35:65] = 15
    open_window(result)
    run(result, camera, n=3, image=changed)
    expected = board([(3, 3, 1)])
    reads, inferences = camera.reads, result._detector.detect.call_count
    command(
        result,
        "SET_EXPECTED_BOARD",
        board=expected.tolist(),
        expected_node_id=13,
        binding_epoch=1,
        expected_revision=2,
        source_nonce="source",
        worker_generation="worker",
    )
    command(
        result,
        "COMPLETE_LOCAL_WINDOW",
        token="turn",
        accepted_board=expected.tolist(),
        expected_node_id=13,
        accepted_target=result._reference_target,
        source_nonce="source",
        worker_generation="worker",
    )
    assert result._local_window is None
    assert np.array_equal(result._expected_np, expected)
    assert np.array_equal(result._reference.board, expected)
    assert camera.reads == reads and result._detector.detect.call_count == inferences


def test_repeated_mode_command_does_not_restart_bootstrap_or_destroy_reference():
    result, camera = worker()
    prepare(result, camera)
    reference = result._reference
    command(result, "SET_LOCAL_CONFIRMATION_MODE", enabled=True, session_id="session")
    run(result, camera, n=2)
    assert result._reference is reference
    result._detector.detect.assert_not_called()


def test_expired_bootstrap_stops_inference_and_reports_unavailable():
    result, camera = worker()
    command(result, "SET_LOCAL_CONFIRMATION_MODE", enabled=True, session_id="session")
    result._local_bootstrap_deadline = time.monotonic() - 1
    run(result, camera)
    result._detector.detect.assert_not_called()
    assert not result.get_status().local_confirmation_ready
    assert result.get_status().local_confirmation_bootstrap_state == "unavailable"


def test_shadow_reference_mode_cannot_claim_physical_confirmation_capability():
    result, camera = worker()
    result._ref_mode = "shadow"
    assert result.supports_local_confirmation is False
    command(result, "SET_LOCAL_CONFIRMATION_MODE", enabled=True, session_id="s")
    run(result, camera)
    result._detector.detect.assert_not_called()
    assert result.get_status().local_confirmation_bootstrap_state == "unavailable"


def test_sub_add_real_stone_is_pending_before_ambiguous_promotion_and_cannot_become_a_candidate():
    result, camera = worker()
    prepare(result, camera)
    result._detector.detect.return_value = [detection(confidence=0.4)]
    changed = frame().copy()
    changed[35:65, 35:65] = 15
    open_window(result)
    run(result, camera, n=4, image=changed)
    local = events(result)
    assert all(event.candidate is None and event.pending for event in local)
    assert all(event.board == board().tolist() for event in local)


def test_complete_does_not_capture_a_raw_disagreement_corrected_only_by_the_reference():
    result, camera = worker()
    prepare(result, camera)
    original = result._reference
    result._detector.detect.return_value = [detection()]
    open_window(result)
    run(result, camera, n=3)
    result._ref_taken_at = time.monotonic() - 61
    command(result, "COMPLETE_LOCAL_WINDOW", token="turn", accepted_board=board().tolist(), expected_node_id=13)
    assert result._reference is original


def test_expired_window_stops_inference_and_old_cancel_cannot_close_the_next_one():
    result, camera = worker()
    prepare(result, camera)
    open_window(result, token="one")
    result._local_window.deadline_monotonic = time.monotonic() - 1
    run(result, camera)
    assert result._local_window is None
    result._detector.detect.assert_not_called()
    open_window(result, token="two")
    command(result, "CANCEL_LOCAL_WINDOW", token="one")
    assert result._local_window.token == "two"


def test_complete_cannot_capture_a_frame_that_was_lit_even_if_the_lamps_are_now_off():
    result, camera = worker()
    prepare(result, camera)
    original = result._reference
    result._detector.detect.return_value = [detection()]
    changed = frame().copy()
    changed[35:65, 35:65] = 15
    open_window(result)
    result._lit_points = {(0, 0)}
    run(result, camera, n=3, image=changed)
    result._lit_points.clear()
    command(
        result, "COMPLETE_LOCAL_WINDOW", token="turn", accepted_board=board([(3, 3, 1)]).tolist(), expected_node_id=13
    )
    assert result._reference is original


def test_service_routes_only_the_current_local_window_and_rejects_unsupported_workers():
    from katrain.vision.ipc import LocalWindowObservation

    service = VisionService(VisionServiceConfig(enabled=True))
    service._worker = SimpleNamespace(supports_local_confirmation=False)
    assert service.set_local_confirmation_mode(True, session_id="s") is False
    assert (
        service.open_local_window(
            "a", board(), expected_node_id=1, expected_color=1, deadline_monotonic=time.monotonic() + 10
        )
        is False
    )
    result, camera = worker()
    prepare(result, camera)
    service._worker = result
    assert service.set_local_confirmation_mode(True, session_id="s") is True
    publish_local_target(service)
    result._drain_commands()
    run(result, camera, n=2)
    assert service.open_local_window(
        "b", board(), expected_node_id=1, expected_color=1, deadline_monotonic=time.monotonic() + 10
    )
    stale = LocalWindowObservation(token="a", board=board().tolist(), observation_seq=1, camera_seq=1, camera_ts=1)
    fresh = LocalWindowObservation(
        token="b",
        board=board().tolist(),
        observation_seq=2,
        camera_seq=2,
        camera_ts=time.monotonic() + 1,
        session_id="s",
    )
    result._event_queue.put(stale)
    result._event_queue.put(ConfirmedMove(3, 3, 1))
    result._event_queue.put(fresh)
    assert service.poll_events() == []
    assert service.get_confirmed_move() is None
    assert service.get_local_window_observation("b") == fresh
    assert service.get_local_window_observation("b") is None


def test_service_cannot_treat_another_sessions_ready_status_as_its_bootstrap_result():
    result, camera = worker()
    prepare(result, camera)
    service = VisionService(VisionServiceConfig(enabled=True))
    service._worker = result
    service._source_nonce = "source"
    service._worker_generation = "worker"
    service.set_local_confirmation_mode(True, session_id="new-session")
    assert service.local_confirmation_ready is False


def test_duplicate_camera_frame_does_not_advance_the_motion_stability_accumulator():
    result, camera = worker()
    prepare(result, camera)
    opened = time.monotonic()
    open_window(result, opened=opened)
    result._motion_is_stable.reset_mock()
    image = frame()
    run(result, camera, identities=[(101, opened + 0.01, image), (101, opened + 0.01, image)])
    assert result._motion_is_stable.call_count == 1


def test_cancel_removes_the_stale_confirmation_that_would_keep_idle_exposure_muted():
    result, camera = worker()
    prepare(result, camera)
    open_window(result)
    result._move_detector.detect_new_move(board([(3, 3, 1)]))
    result._move_detector.detect_new_move(board([(3, 3, 1)]))
    assert result._move_detector.about_to_confirm
    command(result, "CANCEL_LOCAL_WINDOW", token="turn")
    assert not result._move_detector.about_to_confirm


def test_a_disconnected_camera_cannot_reuse_reference_readiness():
    result, camera = worker()
    prepare(result, camera)
    camera.is_connected = False
    result._publish_status(None)
    assert result.get_status().camera_ready is False
    assert result.get_status().local_confirmation_ready is False


def test_same_session_new_game_rebuilds_reference_and_same_game_reconnect_preserves_it():
    result, camera = worker()
    service = VisionService(VisionServiceConfig(enabled=True))
    service._worker = result
    service._source_nonce = "source"
    service._worker_generation = "worker"
    service.set_local_confirmation_mode(True, session_id="session", game_id="game-one")
    publish_local_target(service)
    result._drain_commands()
    run(result, camera, n=2)
    assert service.local_confirmation_ready
    reference = result._reference

    service.set_local_confirmation_mode(True, session_id="session", game_id="game-one")
    publish_local_target(service)
    result._drain_commands()
    assert result._reference is reference and service.local_confirmation_ready

    service.set_local_confirmation_mode(True, session_id="session", game_id="game-two")
    assert not service.local_confirmation_ready
    assert service.local_confirmation_bootstrap_state == "bootstrap"
    publish_local_target(service)
    result._drain_commands()
    assert result._reference is None
    assert not service.local_confirmation_ready
    run(result, camera, n=2)
    assert service.local_confirmation_ready and result._reference is not reference


def test_explicit_bootstrap_retry_waits_for_the_new_attempt_instead_of_old_unavailable_status():
    result, camera = worker()
    service = VisionService(VisionServiceConfig(enabled=True))
    service._worker = result
    service._source_nonce = "source"
    service._worker_generation = "worker"
    service.set_local_confirmation_mode(True, session_id="session")
    publish_local_target(service)
    result._drain_commands()
    result._local_bootstrap_deadline = time.monotonic() - 1
    run(result, camera)
    assert service.local_confirmation_bootstrap_state == "unavailable"

    service.set_local_confirmation_mode(False, session_id="session")
    service.set_local_confirmation_mode(True, session_id="session")
    assert service.local_confirmation_bootstrap_state == "bootstrap"
    assert not service.local_confirmation_ready
    publish_local_target(service)
    result._drain_commands()
    assert service.local_confirmation_bootstrap_state == "bootstrap"
    run(result, camera, n=2)
    assert service.local_confirmation_ready


def publish_local_target(service, expected_node_id=12):
    if service._bound_session is None:
        session = SimpleNamespace(katrain=SimpleNamespace(game=object()))
        service.bind_session(service._local_confirmation_session_id or "session", session=session)
    session = service._bound_session
    service.publish_expected_from_stones(
        service.capture_binding_source(service.bound_session_id, session), [], expected_node_id=expected_node_id
    )


def bound_local(result, session_id="session", game_id="game", *, lighting_owner=None):
    service = VisionService(VisionServiceConfig(enabled=True), lighting_owner=lighting_owner)
    service._worker = result
    session = SimpleNamespace(katrain=SimpleNamespace(game=SimpleNamespace(game_id=game_id), game_type="pvp_local"))
    service.bind_session(session_id, session=session)
    service.set_local_confirmation_mode(True, session_id=session_id, game_id=game_id)
    service.publish_expected_from_stones(service.capture_binding_source(session_id, session), [], expected_node_id=12)
    publish_local_target(service)
    result._drain_commands()
    return service


def test_real_bind_bootstrap_locks_pose_then_first_confirmation_closes_without_idle_inference(monkeypatch):
    from tests.test_led_service import BootFakeSerial, LedService, LedServiceConfig

    serial = BootFakeSerial()
    owner = LedService(LedServiceConfig(enabled=True, serial_port="local-bootstrap"), serial_factory=lambda: serial)
    allow_queue = Event()
    real_worker = owner._worker

    def process_queue():
        allow_queue.wait()
        real_worker()

    monkeypatch.setattr(owner, "_worker", process_queue)
    monkeypatch.setattr(owner, "clear", MagicMock(wraps=owner.clear))
    owner.start()
    try:
        _check_real_bind_bootstrap(owner, serial, allow_queue)
    finally:
        allow_queue.set()
        owner.stop()


def _check_real_bind_bootstrap(owner, serial, allow_queue):
    assert serial.written == ["CLEAR", "SHOW", "BRIGHT 255"]
    assert owner.is_connected() and not owner.reference_lighting_snapshot().all_dark
    result, camera = worker(pose_locked=False, lighting_owner=owner)
    service = bound_local(result, lighting_owner=owner)
    assert result._sync.state.value == "calibrating"
    run(result, camera, n=2)
    assert result._reference is None and not service.local_confirmation_ready
    assert result._reference_attempt.spent == 0
    owner.clear.assert_called_once_with(strict=False)
    assert serial.written == ["CLEAR", "SHOW", "BRIGHT 255"]

    allow_queue.set()
    deadline = time.monotonic() + 2
    while not owner.reference_lighting_snapshot().all_dark and time.monotonic() < deadline:
        time.sleep(0.001)
    lighting = owner.reference_lighting_snapshot()
    assert lighting.all_dark and lighting.shown_at is not None
    run(result, camera, identities=[(101, lighting.shown_at + 0.1, frame())])
    assert result._reference is None and result._reference_attempt.spent == 0
    time.sleep(max(0, lighting.shown_at + 0.201 - time.monotonic()))
    run(result, camera, identities=[(102, time.monotonic(), frame())])
    assert result._reference is None and result._reference_attempt.spent == 0
    run(result, camera, identities=[(103, time.monotonic(), frame())])
    assert result._reference is not None and service.local_confirmation_ready
    assert result.get_status().pose_lock_status == "locked"
    assert result.get_status().sync_state == "synced"
    assert result._reference_attempt.spent == 1 and events(result) == []

    reference = result._reference
    service.set_local_confirmation_mode(True, session_id="session", game_id="game")
    service.bind_session("session", session=service._bound_session)
    publish_local_target(service)
    result._drain_commands()
    owner.clear.assert_called_once_with(strict=False)
    assert result._reference is reference and service.local_confirmation_ready

    opened = time.monotonic()
    assert service.open_local_window(
        "first", board(), expected_node_id=12, expected_color=1, deadline_monotonic=opened + 8
    )
    publish_local_target(service)
    result._drain_commands()
    result._detector.detect.return_value = [detection()]
    changed = frame().copy()
    changed[35:65, 35:65] = 15
    run(result, camera, n=3, image=changed)
    observation = service.get_local_window_observation("first")
    assert observation.candidate is not None
    service.complete_local_window("first", board([(3, 3, 1)]), expected_node_id=13)
    result._drain_commands()
    assert result._local_window is None
    inferences = result._detector.detect.call_count
    run(result, camera, n=3, image=changed)
    assert result._detector.detect.call_count == inferences and events(result) == []

    service.set_local_confirmation_mode(False, session_id="session", game_id="game")
    owner.clear.assert_called_once_with(strict=False)
    service.set_local_confirmation_mode(True, session_id="session", game_id="game")
    assert owner.clear.call_count == 2
    assert owner.clear.call_args.kwargs == {"strict": False}


def test_early_first_stone_rejects_reference_then_explicit_retry_prepares_real_empty_reference():
    result, camera = worker(pose_locked=False)
    service = bound_local(result)
    result._detector.detect.return_value = [detection()]
    run(result, camera, n=2)
    assert result._reference is None and not service.local_confirmation_ready
    result._local_bootstrap_deadline = time.monotonic() - 1
    run(result, camera)
    assert service.local_confirmation_bootstrap_state == "unavailable"
    assert result.get_status().pose_lock_status == "unlocked"
    result._detector.detect.return_value = []
    service.set_local_confirmation_mode(False, session_id="session", game_id="game")
    service.set_local_confirmation_mode(True, session_id="session", game_id="game")
    publish_local_target(service)
    result._drain_commands()
    run(result, camera, n=3)
    assert service.local_confirmation_ready and np.array_equal(result._reference.board, board())
    assert result.get_status().pose_lock_status == "locked"
    assert result.get_status().sync_state == "synced" and events(result) == []


@pytest.mark.parametrize("value,reason", [(255, "frame_overexposed"), (10, "frame_underexposed")])
def test_severe_raw_window_frames_emit_honest_lighting_evidence_and_clear_candidate_immediately(value, reason):
    result, camera = worker()
    prepare(result, camera)
    opened = time.monotonic()
    open_window(result, opened=opened)
    result._local_window.candidate = ConfirmedMove(col=3, row=3, color=1)
    severe = np.full_like(frame(), value)
    run(result, camera, identities=[(101 + i, opened + t, severe) for i, t in enumerate((0.01, 0.2, 0.4, 1.02))])
    local = events(result)
    assert len(local) == 4
    assert all(event.candidate is None and event.board == [] for event in local)
    assert [event.exposure["confirmed"] for event in local] == [False, False, False, True]
    assert local[-1].exposure["reason"] == reason
    assert local[-1].exposure["bad_frames"] == 4
    assert local[-1].exposure["span_ms"] >= 1000
    result._detector.detect.assert_not_called()


@pytest.mark.parametrize("interrupt", ["normal", "motion", "missing", "duplicate", "late", "direction", "controls"])
def test_lighting_continuity_is_reset_by_raw_worker_interruptions(interrupt):
    result, camera = worker()
    prepare(result, camera)
    opened = time.monotonic()
    open_window(result, opened=opened)
    severe = np.full_like(frame(), 255)
    run(result, camera, identities=[(101, opened + 0.01, severe), (102, opened + 0.2, severe)])
    events(result)
    image, seq, ts = severe, 103, opened + 0.4
    if interrupt == "normal":
        image = frame()
    elif interrupt == "motion":
        result._motion_is_stable.return_value = False
    elif interrupt == "missing":
        image = None
    elif interrupt == "duplicate":
        seq, ts = 102, opened + 0.2
    elif interrupt == "late":
        ts = opened - 0.1
    elif interrupt == "direction":
        image = np.full_like(frame(), 10)
    elif interrupt == "controls":
        camera.controls_effective = None
        camera.request_controls = MagicMock()
    run(result, camera, identities=[(seq, ts, image)])
    events(result)
    result._motion_is_stable.return_value = True
    camera.controls_effective = True
    run(result, camera, identities=[(104, opened + 1.5, severe), (105, opened + 2, severe)])
    local = events(result)
    assert local[-1].exposure["bad_frames"] == 2
    assert local[-1].exposure["confirmed"] is False


@pytest.mark.parametrize("value", [100, 190])
def test_mild_exposure_outside_ae_target_preserves_the_normal_board_pipeline(value):
    result, camera = worker()
    prepare(result, camera)
    open_window(result)
    run(result, camera, image=np.full_like(frame(), value))
    local = events(result)
    assert len(local) == 1 and local[0].exposure["reason"] is None
    assert local[0].board == board().tolist()
    result._detector.detect.assert_called_once()


def test_lighting_uses_raw_board_warp_before_average_and_enhancement():
    result, camera = worker()
    prepare(result, camera)
    open_window(result)
    severe = np.full_like(frame(), 255)
    result._warp_frame = lambda image: (severe, True)
    with patch("katrain.vision.worker_inprocess.enhance_for_inference", return_value=frame()) as enhance:
        run(result, camera, image=frame())
    local = events(result)
    assert local[0].exposure["reason"] == "frame_overexposed"
    assert local[0].exposure["median"] == 255
    enhance.assert_not_called()


def test_old_mode_generation_and_geometry_loss_cannot_publish_local_pose_ready():
    result, camera = worker(pose_locked=False)
    service = bound_local(result)
    run(result, camera)
    generation = result._local_mode_generation
    service.set_local_confirmation_mode(True, session_id="session", game_id="new-game")
    publish_local_target(service)
    result._drain_commands()
    command(
        result,
        "SET_LOCAL_CONFIRMATION_MODE",
        enabled=True,
        session_id="session",
        game_id="game",
        mode_generation=generation,
    )
    assert not service.local_confirmation_ready and result._reference is None
    assert result.get_status().pose_lock_status == "unlocked"
    run(result, camera, n=2)
    assert service.local_confirmation_ready
    result.set_geometry(None)
    result._publish_status(None)
    assert not service.local_confirmation_ready
    assert result.get_status().pose_lock_status == "unlocked"


def test_lighting_metadata_is_optional_and_survives_ipc_pickle_roundtrip():
    import pickle
    from katrain.vision.ipc import LocalWindowObservation

    observation = LocalWindowObservation(token="turn", board=[], observation_seq=1, camera_seq=1, camera_ts=1)
    assert observation.exposure is None
    observation.exposure = {"reason": "frame_overexposed", "bad_frames": 3, "span_ms": 1000, "confirmed": True}
    assert pickle.loads(pickle.dumps(observation)).exposure == observation.exposure


def test_stale_or_mismatched_completion_cannot_roll_back_the_authoritative_board():
    result, camera = worker()
    prepare(result, camera)
    open_window(result)
    original = result._expected_np.copy()
    command(
        result,
        "COMPLETE_LOCAL_WINDOW",
        token="turn",
        accepted_board=board([(3, 3, 1)]).tolist(),
        expected_node_id=13,
        accepted_target=result._reference_target,
        source_nonce="source",
        worker_generation="worker",
    )
    assert np.array_equal(result._expected_np, original)


def test_local_confirmation_allows_rapid_black_white_one_move_at_a_time_when_legal():
    import asyncio
    import threading
    from katrain.core.game import BaseGame
    from katrain.core.sgf_parser import Move
    from katrain.vision.ipc import LocalWindowObservation
    from katrain.web.core.local_confirmation import LocalConfirmationController
    from katrain.web.models import LocalConfirmRequest

    class LocalKatrain:
        def __init__(self):
            self.ai_ladder_commit_lock = threading.RLock()
            self.game_type = "pvp_local"
            self.local_geometry_paused = False
            self.local_confirmation_in_progress = False
            self.local_confirmation_state = {"status": "idle", "reason": None, "points": []}
            self.game = BaseGame(self, game_properties={"SZ": 19, "RU": "japanese"}, bypass_config=True)
            self.game.terminal = None

        def config(self, *_):
            return None

        def clock_exhausted(self):
            return False

        def start_clock(self):
            return True

        def update_timer(self):
            pass

        def update_state(self):
            pass

        def __call__(self, command, coords=None, guard=False, expected_player=None):
            if command == "play":
                assert expected_player == self.game.current_node.next_player
                self.game.play(Move(coords=coords, player=expected_player))

    katrain = LocalKatrain()
    session = SimpleNamespace(session_id="s-local", katrain=katrain, lock=threading.RLock())
    controller = LocalConfirmationController(session)

    rapid_board = board([(3, 3, 1), (4, 4, 2)])  # Black (3,15) + White (4,14) placed rapidly
    completed_boards = []

    class RapidWindowVision:
        bound_session_id = "s-local"
        supports_local_confirmation = True
        local_confirmation_ready = True
        local_confirmation_frames = 3

        def __init__(self):
            self._seq = 0
            self._token = None
            self._expected_color = 1

        def open_local_window(self, token, expected_board, *, expected_node_id, expected_color, deadline_monotonic):
            self._token = token
            self._expected_color = expected_color
            return True

        def get_local_window_observation(self, token):
            self._seq += 1
            if self._expected_color == 1:
                cand = ConfirmedMove(col=3, row=3, color=1, observation_seq=self._seq) if self._seq >= 2 else None
            else:
                cand = ConfirmedMove(col=4, row=4, color=2, observation_seq=self._seq)
            return LocalWindowObservation(
                token=token,
                board=rapid_board.tolist(),
                observation_seq=self._seq,
                camera_seq=self._seq,
                camera_ts=time.monotonic() + 10.0,
                candidate=cand,
                session_id="s-local",
            )

        def complete_local_window(self, token, accepted_board, *, expected_node_id, expected_player=None):
            completed_boards.append((np.asarray(accepted_board, dtype=int).copy(), expected_player))

        def cancel_local_window(self, token):
            pass

    vision = RapidWindowVision()
    controller.ready(katrain.game.game_id, "physical", vision)

    def commit(coords, color):
        katrain("play", coords=coords, guard=True, expected_player=color)

    req_b = LocalConfirmRequest(
        session_id="s-local",
        expected_game_id=katrain.game.game_id,
        expected_node_id=id(katrain.game.current_node),
        color="B",
        request_id="req-b",
        input="physical",
        action="move",
    )
    accepted_b = asyncio.run(controller.confirm(req_b, vision, commit))
    assert accepted_b is True
    assert katrain.game.current_node.depth == 1
    assert katrain.game.current_node.move.coords == (3, 15)
    assert len(completed_boards) == 1
    assert completed_boards[0][0][3, 3] == 1 and completed_boards[0][0][4, 4] == 0
    assert completed_boards[0][1] == "W"

    req_w = LocalConfirmRequest(
        session_id="s-local",
        expected_game_id=katrain.game.game_id,
        expected_node_id=id(katrain.game.current_node),
        color="W",
        request_id="req-w",
        input="physical",
        action="move",
    )
    accepted_w = asyncio.run(controller.confirm(req_w, vision, commit))
    assert accepted_w is True
    assert katrain.game.current_node.depth == 2
    assert katrain.game.current_node.move.coords == (4, 14)
    assert len(completed_boards) == 2
    assert completed_boards[1][1] == "B"

    # Same-color two stones must still be rejected as multiple_stones.
    same_color_board = rapid_board.copy()
    same_color_board[5, 5] = 1
    same_color_board[6, 6] = 1
    rapid_board[:] = same_color_board
    req_bad = LocalConfirmRequest(
        session_id="s-local",
        expected_game_id=katrain.game.game_id,
        expected_node_id=id(katrain.game.current_node),
        color="B",
        request_id="req-bad",
        input="physical",
        action="move",
    )
    accepted_bad = asyncio.run(controller.confirm(req_bad, vision, commit))
    assert accepted_bad is False
    assert katrain.local_confirmation_state["reason"] == "multiple_stones"
    assert katrain.game.current_node.depth == 2


def test_inprocess_local_window_honors_window_expected_color_and_complete_preserves_next_player():
    """Real InProcessAdapter + MoveDetector + VisionService.complete_local_window:
    1) Active _LocalWindow.expected_color overrides stale self._expected_color for move detection,
       local_window pending flag, AE guard, and promoter.
    2) complete_local_window(..., expected_player='W') preserves _expected_color=WHITE instead of
       wiping it to None, allowing rapid alternating turns without stale color interference.
    """
    from katrain.vision.ipc import LocalWindowObservation

    result, camera = worker()
    result._averager.n = 1
    result._config["move_confirm_frames"] = 3
    result._move_detector.consistency_frames = 3
    result._fast_confirm_frames = 3

    svc = VisionService(VisionServiceConfig(enabled=True))
    svc._worker = result
    session = SimpleNamespace(
        session_id="s-local",
        katrain=SimpleNamespace(game=SimpleNamespace(game_id="g-local"), game_type="pvp_local"),
    )
    svc.bind_session("s-local", session=session)
    assert svc.set_local_confirmation_mode(True, session_id="s-local", game_id="g-local")
    source = svc.capture_binding_source("s-local", session)
    svc.publish_expected_from_stones(source, [], expected_node_id=10, expected_player="W")
    result._drain_commands()
    result._sync.confirm_pose_lock()
    assert result._expected_color == 2  # Deliberately stale WHITE before opening BLACK window

    # Bootstrap reference on empty board so local_bootstrap_state becomes "ready"
    img = frame()
    t0 = time.monotonic() + 1.0
    result._detector.detect.return_value = []
    run(result, camera, identities=[(10, t0, img), (11, t0 + 0.1, img), (12, t0 + 0.2, img)])
    svc.refresh_status()
    assert result._local_bootstrap_state == "ready"
    assert svc.local_confirmation_ready is True

    # Open BLACK local window while worker._expected_color was stale WHITE (or overridden by SET_EXPECTED_BOARD)
    assert svc.open_local_window(
        "tok-b",
        board(),
        expected_node_id=10,
        expected_color=1,
        deadline_monotonic=t0 + 60.0,
    )
    result._drain_commands()
    # Simulate a stale/background SET_EXPECTED_BOARD setting _expected_color to WHITE while window is open
    result._expected_color = 2

    # First frame: only opposite-color WHITE at (4,4) -> must NOT set pending=True on BLACK window!
    changed_w = img.copy()
    changed_w[45:75, 45:75] = 240
    result._detector.detect.return_value = [detection(4, 4, color=2, confidence=0.92)]
    run(result, camera, identities=[(20, t0 + 1.0, changed_w), (21, t0 + 1.1, changed_w)])
    obs_list = []
    while True:
        ev = result.get_event()
        if ev is None:
            break
        if isinstance(ev, LocalWindowObservation):
            obs_list.append(ev)
    assert obs_list
    assert obs_list[-1].candidate is None
    assert obs_list[-1].pending is False

    # Next frames: rapid alternating — both BLACK (3,3) and WHITE (4,4) present on the board.
    # Because _LocalWindow.expected_color == BLACK (1), BLACK (3,3) must confirm (not WHITE!).
    changed_both = changed_w.copy()
    changed_both[30:60, 30:60] = 15
    result._detector.detect.return_value = [
        detection(3, 3, color=1, confidence=0.92),
        detection(4, 4, color=2, confidence=0.92),
    ]
    run(
        result,
        camera,
        identities=[
            (22, t0 + 1.2, changed_both),
            (23, t0 + 1.3, changed_both),
            (24, t0 + 1.4, changed_both),
            (25, t0 + 1.5, changed_both),
        ],
    )
    obs_list = []
    while True:
        ev = result.get_event()
        if ev is None:
            break
        if isinstance(ev, LocalWindowObservation):
            obs_list.append(ev)
    confirmed_obs = [o for o in obs_list if o.candidate is not None]
    assert confirmed_obs, "Expected BLACK candidate to confirm despite stale _expected_color=WHITE"
    assert (confirmed_obs[-1].candidate.row, confirmed_obs[-1].candidate.col, confirmed_obs[-1].candidate.color) == (
        3,
        3,
        1,
    )

    # Complete BLACK window with expected_player="W": must preserve _published_expected_player and worker._expected_color
    after_b = board([(3, 3, 1)])
    assert svc.complete_local_window("tok-b", after_b, expected_node_id=11, expected_player="W")
    assert svc._published_expected_player == "W"
    result._drain_commands()
    assert result._expected_color == 2  # Preserved WHITE, NOT wiped to None!

    # Open WHITE local window and verify WHITE (4,4) confirms cleanly
    assert svc.open_local_window(
        "tok-w",
        after_b,
        expected_node_id=11,
        expected_color=2,
        deadline_monotonic=t0 + 120.0,
    )
    result._drain_commands()
    run(
        result,
        camera,
        identities=[
            (30, t0 + 2.0, changed_both),
            (31, t0 + 2.1, changed_both),
            (32, t0 + 2.2, changed_both),
            (33, t0 + 2.3, changed_both),
        ],
    )
    obs_w = []
    while True:
        ev = result.get_event()
        if ev is None:
            break
        if isinstance(ev, LocalWindowObservation):
            obs_w.append(ev)
    confirmed_w = [o for o in obs_w if o.candidate is not None]
    assert confirmed_w, "Expected WHITE candidate to confirm on the following alternating turn"
    assert (confirmed_w[-1].candidate.row, confirmed_w[-1].candidate.col, confirmed_w[-1].candidate.color) == (4, 4, 2)
