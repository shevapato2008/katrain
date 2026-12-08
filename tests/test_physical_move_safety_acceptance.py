"""End-to-end release safety acceptance suite for RK3562 physical board move protection.

Exercises real production classes across the full pipeline — BoardStateExtractor,
MoveDetector, PendingConfidencePeak, ReferenceFrame, FrameAverager, SyncStateMachine,
InProcessAdapter, VisionService, LedPlanner, LocalConfirmationController,
validate_physical_parent_board, server._handle_confirmed_move,
server.submit_physical_review_move, PlatformManager, PlatformCommandGateway, and BaseGame —
with separated metric counters (wrong_history_sends, stateful_duplicate_sends,
logical_submits, local_game_moves). Only camera hardware frames, YOLO detection output,
and remote network transport are scripted.
"""

from __future__ import annotations

import asyncio
import logging
import threading
import time
from dataclasses import dataclass, field
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import numpy as np
import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient

from katrain.core.constants import PLAYER_AI, PLAYER_HUMAN
from katrain.core.game import BaseGame
from katrain.core.sgf_parser import Move
from katrain.vision.board_state import BLACK, EMPTY, WHITE, BoardStateExtractor
from katrain.vision.camera import FrameMetadata
from katrain.vision.config import DEFAULT_MARGIN_CELLS, BoardConfig
from katrain.vision.config_service import VisionServiceConfig
from katrain.vision.ipc import CommandType, ConfirmedMove, WorkerCommand
from katrain.vision.move_detector import MoveDetector
from katrain.vision.reference_frame import ReferenceFrame, build_sampler, to_gray
from katrain.vision.service import VisionService
from katrain.vision.stone_detector import Detection
from katrain.vision.sync import SyncState, game_state_stones_to_board
from katrain.vision.worker_inprocess import InProcessAdapter
from katrain.web import server as web_server
from katrain.web.core.local_confirmation import LocalConfirmationController
from katrain.web.core.move_validation import legal_capture_cells, validate_physical_parent_board
from katrain.web.core.physical_play import LedPlanner, PhysicalPlayConfig
from katrain.web.core.physical_play_orchestrator import PhysicalPlayOrchestrator
from katrain.web.models import LocalConfirmRequest
from katrain.web.platforms.gateway import PlatformCommandGateway, PlatformMoveRejectedError
from katrain.web.platforms.manager import PlatformManager
from katrain.web.platforms.models import GamePhase, PlatformGameContext, PlatformGameSnapshot, PlatformMove
from katrain.web.server import _handle_confirmed_move, create_app, submit_physical_review_move
from tests.test_vision.board_state_corpus import grid_to_px

LOG = logging.getLogger("test_physical_move_safety_acceptance")
SIZE = 1056
BOARD_SIZE = 19
CONFIG = BoardConfig(margin_cells=DEFAULT_MARGIN_CELLS)
GTP_LETTERS = "ABCDEFGHJKLMNOPQRST"


@dataclass
class AcceptanceMetrics:
    """Separated release-gate counters required by Task 7."""

    wrong_history_sends: int = 0
    stateful_duplicate_sends: int = 0
    logical_submits: int = 0
    local_game_moves: int = 0
    remote_history: list[tuple[str, int, int]] = field(default_factory=list)
    _stateful_seen: set[tuple[str, int, int, int]] = field(default_factory=set)

    def record_remote_send(
        self,
        platform: str,
        col: int,
        row: int,
        *,
        expected_coords: tuple[int, int] | None,
        is_stateful: bool,
        move_slot: int,
        logical_accepted: bool = True,
    ) -> None:
        self.remote_history.append((platform, col, row))
        if expected_coords is not None and (col, row) != expected_coords:
            self.wrong_history_sends += 1
        if is_stateful:
            key = (platform, move_slot, col, row)
            if key in self._stateful_seen:
                self.stateful_duplicate_sends += 1
            else:
                self._stateful_seen.add(key)
        if logical_accepted:
            self.logical_submits += 1


def label_to_vision(label: str, size: int = BOARD_SIZE) -> tuple[int, int]:
    """Convert Go label like 'E11', 'O17', 'G11', 'R17' to vision (row, col)."""
    col = GTP_LETTERS.index(label[0].upper())
    rank = int(label[1:])
    return size - rank, col


def vision_to_gtp(row: int, col: int, size: int = BOARD_SIZE) -> tuple[int, int]:
    """Convert vision (row, col) to KaTrain GTP (col, row)."""
    return col, size - 1 - row


def gtp_to_vision(col: int, gtp_row: int, size: int = BOARD_SIZE) -> tuple[int, int]:
    """Convert KaTrain GTP (col, row) to vision (row, col)."""
    return size - 1 - gtp_row, col


def _cell_centre(row: int, col: int) -> tuple[int, int]:
    x_mm = CONFIG.border_width_mm + col * CONFIG.grid_spacing_w
    y_mm = CONFIG.border_length_mm + row * CONFIG.grid_spacing_l
    return int(round(x_mm / CONFIG.total_width * SIZE)), int(round(y_mm / CONFIG.total_length * SIZE))


def _board_frame(stones=(), seed: int = 0) -> np.ndarray:
    rng = np.random.default_rng(seed)
    frame = np.full((SIZE, SIZE, 3), 150, np.uint8)
    frame[..., 0] = 120
    frame = np.clip(frame.astype(np.int16) + rng.integers(0, 25, frame.shape), 0, 255).astype(np.uint8)
    for i in range(BOARD_SIZE):
        x, y = _cell_centre(i, i)
        frame[max(0, y - 1) : y + 1, :] = 90
        frame[:, max(0, x - 1) : x + 1] = 90
    yy, xx = np.mgrid[0:SIZE, 0:SIZE]
    for row, col, colour in stones:
        x, y = _cell_centre(row, col)
        frame[(xx - x) ** 2 + (yy - y) ** 2 <= 24**2] = 235 if colour == WHITE else 25
    return frame


def _det(row: float, col: float, color: int, conf: float = 0.92) -> Detection:
    x, y = grid_to_px(CONFIG, float(col), float(row))
    cls = 0 if color == BLACK else 1
    return Detection(x_center=x, y_center=y, class_id=cls, confidence=conf, bbox=(x - 20, y - 20, x + 20, y + 20))


def _dets_from_board(board: np.ndarray, *, conf: float = 0.92) -> list[Detection]:
    dets: list[Detection] = []
    for r, c in zip(*np.where(board != EMPTY)):
        dets.append(_det(int(r), int(c), int(board[r, c]), conf=conf))
    return dets


def _board_from_stones(stones: list[tuple[int, int, int]]) -> np.ndarray:
    arr = np.zeros((BOARD_SIZE, BOARD_SIZE), dtype=int)
    for r, c, clr in stones:
        arr[r, c] = clr
    return arr


class _ScriptedCamera:
    """Deterministic metadata camera feeding real InProcessAdapter."""

    is_connected = True

    def __init__(self, entries=()):
        self._entries = list(entries)
        self.worker: InProcessAdapter | None = None
        self.reads = 0

    def is_frame_metadata_current(self, metadata: FrameMetadata) -> bool:
        return metadata.stream_generation == 1

    def enqueue(self, entries) -> None:
        self._entries.extend(entries)

    def read_frame_with_metadata(self):
        self.reads += 1
        frame, stream_gen, seq, ts = self._entries.pop(0)
        if not self._entries and self.worker is not None:
            self.worker._running = False
        return frame, FrameMetadata(stream_gen, seq, ts, 1, 1, True, 0.0, True)

    def read_frame_identified(self):
        frame, metadata = self.read_frame_with_metadata()
        return frame, metadata.frame_seq, metadata.camera_read_monotonic


class AcceptanceKatrain:
    """Real KaTrain BaseGame owner tracking local_game_moves cleanly."""

    def __init__(
        self,
        metrics: AcceptanceMetrics,
        *,
        game_type: str = "free",
        black_human: bool = True,
        white_human: bool = False,
        initial_moves: list[tuple[tuple[int, int] | None, str]] = (),
        platform_engine_color: str | None = None,
    ):
        self.metrics = metrics
        self.ai_ladder_commit_lock = threading.RLock()
        self.update_state_callback = None
        self.game_type = game_type
        self.platform_engine_color = platform_engine_color
        self.local_geometry_paused = False
        self.local_confirmation_in_progress = False
        self.local_confirmation_state = {"status": "idle", "reason": None, "points": []}
        self.players_info = {
            "B": SimpleNamespace(
                human=black_human,
                ai=not black_human,
                player_type=PLAYER_HUMAN if black_human else PLAYER_AI,
            ),
            "W": SimpleNamespace(
                human=white_human,
                ai=not white_human,
                player_type=PLAYER_HUMAN if white_human else PLAYER_AI,
            ),
        }
        self.game = BaseGame(self, game_properties={"SZ": BOARD_SIZE, "RU": "japanese"}, bypass_config=True)
        self.game.terminal = None
        for coords, player in initial_moves:
            self.game.play(Move(coords=coords, player=player))

    def config(self, *_):
        return None

    def clock_exhausted(self):
        return False

    def start_clock(self):
        return True

    def update_timer(self):
        pass

    def update_state(self):
        if self.update_state_callback:
            self.update_state_callback(self.get_state())

    def get_state(self):
        return {
            "game_id": self.game.game_id,
            "current_node_id": id(self.game.current_node),
            "board_size": [BOARD_SIZE, BOARD_SIZE],
            "player_to_move": self.game.current_node.next_player,
            "end_result": self.game.end_result,
            "stones": [[m.player, list(m.coords), None, i + 1] for i, m in enumerate(self.game.stones)],
        }

    def expected_board_np(self) -> np.ndarray:
        return game_state_stones_to_board([[m.player, list(m.coords)] for m in self.game.stones], BOARD_SIZE)

    def next_player_to_move(self):
        return self.game.current_node.next_player

    @property
    def next_player_info(self):
        return SimpleNamespace(player=self.game.current_node.next_player)

    def __call__(self, command, coords=None, **kwargs):
        with self.ai_ladder_commit_lock:
            if command == "play":
                expected_player = kwargs.get("expected_player")
                player = expected_player or self.game.current_node.next_player
                if kwargs.get("guard") and player != self.game.current_node.next_player:
                    return None
                self.game.play(Move(coords=coords, player=player))
                self.metrics.local_game_moves += 1
            elif command == "pass":
                player = self.game.current_node.next_player
                self.game.play(Move(coords=None, player=player))
                self.metrics.local_game_moves += 1
            elif command == "end_by_resignation":
                self.game.current_node.end_state = f"{kwargs['winner']}+R"
            elif command == "end_without_result":
                self.game.current_node.end_state = "?"
            else:
                raise AssertionError(f"Unexpected katrain command: {command}")
        self.update_state()
        return True


def _drain_events(worker: InProcessAdapter) -> list:
    out = []
    while (evt := worker.get_event()) is not None:
        out.append(evt)
    return out


def _make_worker(
    camera: _ScriptedCamera,
    *,
    ref_mode: str = "off",
    averager_n: int = 1,
    consistency_frames: int = 3,
    fast_frames: int | None = None,
    miss_grace: int | None = None,
    lighting_owner=None,
) -> InProcessAdapter:
    with patch("katrain.vision.worker_inprocess.StoneDetector"):
        worker = InProcessAdapter(
            {
                "board_size": BOARD_SIZE,
                "enhance": "off",
                "auto_exposure": "off",
                "capture_fps": 100000,
                "reference_check": ref_mode,
                "frame_average": averager_n,
                "move_confirm_frames": consistency_frames,
                "move_confirm_fast_frames": consistency_frames if fast_frames is None else fast_frames,
            },
            camera=camera,
            lighting_owner=lighting_owner,
            lighting_disabled=lighting_owner is None,
        )
    if miss_grace is not None:
        worker._move_detector = MoveDetector(consistency_frames=consistency_frames, miss_grace=miss_grace)
    camera.worker = worker
    worker.needs_frames = lambda: True
    worker._geometry = SimpleNamespace(points=None)
    worker._active_extractor = lambda: BoardStateExtractor(CONFIG)
    worker._motion_is_stable = MagicMock(return_value=True)
    worker._maybe_send_preview = MagicMock()
    worker._warp_frame = lambda img: (img, True)
    return worker


def _bind_real_pipeline(
    metrics: AcceptanceMetrics,
    *,
    game_type: str = "free",
    black_human: bool = True,
    white_human: bool = False,
    initial_moves: list[tuple[tuple[int, int] | None, str]] = (),
    platform: str | None = None,
    my_color: str = "B",
    is_engine: bool = False,
    adapter=None,
    ref_mode: str = "off",
    averager_n: int = 1,
    consistency_frames: int = 3,
    fast_frames: int | None = None,
    miss_grace: int | None = None,
    lighting_owner=None,
    with_orchestrator: bool = False,
):
    """Build a real end-to-end pipeline: InProcessAdapter -> VisionService -> server -> Gateway -> BaseGame."""
    katrain = AcceptanceKatrain(
        metrics,
        game_type=game_type,
        black_human=black_human,
        white_human=white_human,
        initial_moves=initial_moves,
        platform_engine_color=("W" if my_color == "B" else "B") if is_engine else None,
    )
    session = SimpleNamespace(
        session_id="s1",
        game_type=game_type,
        mode="play",
        player_b_id=None,
        player_w_id=None,
        user_id=7,
        katrain=katrain,
        last_state=katrain.get_state(),
        lock=threading.RLock(),
    )
    katrain.update_state_callback = lambda state: setattr(session, "last_state", state)
    broadcasts: list[tuple[str, dict]] = []
    sm = SimpleNamespace(
        get_session=lambda sid: session if sid == "s1" else (_ for _ in ()).throw(KeyError(sid)),
        broadcast_to_session=lambda sid, msg: broadcasts.append((sid, msg)),
    )

    camera = _ScriptedCamera()
    worker = _make_worker(
        camera,
        ref_mode=ref_mode,
        averager_n=averager_n,
        consistency_frames=consistency_frames,
        fast_frames=fast_frames,
        miss_grace=miss_grace,
        lighting_owner=lighting_owner,
    )
    vision = VisionService(VisionServiceConfig())
    vision._worker = worker
    vision.bind_session("s1", session=session)
    source = vision.capture_binding_source("s1", session)
    vision.publish_expected_from_stones(
        source,
        katrain.get_state()["stones"],
        expected_node_id=id(katrain.game.current_node),
        expected_player=katrain.next_player_to_move(),
    )
    worker._drain_commands()
    worker._sync.confirm_pose_lock()
    worker._move_detector.force_sync(katrain.expected_board_np())

    gateway = None
    pm = None
    ctx = None
    if platform is not None:
        pm = PlatformManager(sm)
        pm._adapters[platform] = adapter
        ctx = PlatformGameContext(
            session_id="s1",
            platform=platform,
            remote_game_id="g1",
            my_color=my_color,
            is_engine=is_engine,
            last_confirmed_move=len(initial_moves),
        )
        pm._active_games["g1"] = ctx
        pm._session_to_game["s1"] = "g1"
        gateway = PlatformCommandGateway(pm, sm)

    orch = None
    if with_orchestrator:
        orch = PhysicalPlayOrchestrator(config=PhysicalPlayConfig(), led=None, vision=vision, session_manager=sm)
        orch.on_bind("s1", session)
        worker._drain_commands()
        worker._sync.confirm_pose_lock()

    app = SimpleNamespace(
        state=SimpleNamespace(
            session_manager=sm,
            platform_gateway=gateway,
            physical_play=orch,
            vision=vision,
            engine_recovery=None,
            pvp_box_bridge=None,
            ranked_vision_binding=None,
        )
    )
    return {
        "app": app,
        "session": session,
        "katrain": katrain,
        "sm": sm,
        "broadcasts": broadcasts,
        "camera": camera,
        "worker": worker,
        "vision": vision,
        "source": source,
        "pm": pm,
        "ctx": ctx,
        "gateway": gateway,
        "orch": orch,
    }


def _run_frames(
    worker: InProcessAdapter,
    camera: _ScriptedCamera,
    frame_specs: list[tuple[np.ndarray, list[Detection], int, int, float]],
):
    """Run scripted `(frame, detections, stream_gen, frame_seq, ts)` entries through real InProcessAdapter."""
    det_queue = [dets for _, dets, _, _, _ in frame_specs]
    camera.enqueue([(img, gen, seq, ts) for img, _, gen, seq, ts in frame_specs])

    def _detect(_img):
        return det_queue.pop(0) if det_queue else []

    worker._detector.detect.side_effect = _detect
    worker._running = True
    worker._loop()
    return _drain_events(worker)


def _step_worker_frame(
    worker: InProcessAdapter,
    camera: _ScriptedCamera,
    img: np.ndarray,
    dets: list[Detection],
    seq: int,
    ts: float,
) -> None:
    """Process a single scripted frame on real InProcessAdapter without draining worker events.

    Leaves emitted LocalWindowObservation / status events queued for VisionService to consume.
    """
    camera.enqueue([(img, 1, seq, ts)])
    worker._detector.detect.side_effect = [dets]
    worker._running = True
    worker._loop()


def _bootstrap_real_local_confirmation(
    metrics: AcceptanceMetrics,
    *,
    initial_expected_player: str = "B",
    consistency_frames: int = 3,
):
    """Build a real pvp_local pipeline using VisionService + InProcessAdapter local confirmation mode."""
    env = _bind_real_pipeline(
        metrics,
        game_type="pvp_local",
        black_human=True,
        white_human=True,
        ref_mode="on",
        consistency_frames=consistency_frames,
        fast_frames=consistency_frames,
    )
    vision, worker, camera, katrain, session = (
        env["vision"],
        env["worker"],
        env["camera"],
        env["katrain"],
        env["session"],
    )
    assert vision.supports_local_confirmation is True
    assert vision.set_local_confirmation_mode(True, session_id="s1", game_id=katrain.game.game_id) is True
    source = vision.capture_binding_source("s1", session)
    vision.publish_expected_from_stones(
        source,
        katrain.get_state()["stones"],
        expected_node_id=id(katrain.game.current_node),
        expected_player=initial_expected_player,
    )
    worker._drain_commands()
    worker._sync.confirm_pose_lock()

    # Bootstrap reference on empty board so local_bootstrap_state reaches "ready".
    empty_frame = _board_frame()
    t0 = time.monotonic()
    _run_frames(
        worker,
        camera,
        [(empty_frame, [], 1, 1 + i, t0 + 0.01 * (i + 1)) for i in range(3)],
    )
    vision.refresh_status()
    assert worker._local_bootstrap_state == "ready"
    assert vision.local_confirmation_ready is True

    controller = LocalConfirmationController(session)
    controller.ready(katrain.game.game_id, "physical", vision)
    env["controller"] = controller
    env["next_seq"] = 10
    return env


async def _confirm_local_move_through_real_worker(
    controller: LocalConfirmationController,
    request: LocalConfirmRequest,
    vision: VisionService,
    worker: InProcessAdapter,
    camera: _ScriptedCamera,
    commit_fn,
    frames_and_dets: list[tuple[np.ndarray, list[Detection]]],
    *,
    start_seq: int,
    on_window_opened=None,
) -> tuple[bool, int]:
    """Drive LocalConfirmationController.confirm() concurrently with real InProcessAdapter frames."""
    task = asyncio.create_task(controller.confirm(request, vision, commit_fn))
    for _ in range(50):
        if vision._local_window_token is not None or task.done():
            break
        await asyncio.sleep(0)
    assert vision._local_window_token is not None, "Expected VisionService.open_local_window to open a window"

    worker._drain_commands()
    expected_num = BLACK if request.color == "B" else WHITE
    assert worker._local_window is not None
    assert worker._local_window.expected_color == expected_num
    if on_window_opened is not None:
        on_window_opened(worker)

    seq = start_seq
    for idx, (img, dets) in enumerate(frames_and_dets):
        if task.done():
            break
        seq += 1
        # camera_ts must be strictly after opened_at and strictly increasing across frames.
        ts = time.monotonic() + 0.5 + idx * 0.05
        _step_worker_frame(worker, camera, img, dets, seq, ts)
        # Yield past LocalConfirmationController's 50ms poll interval so each frame is observed in order.
        await asyncio.sleep(0.06)

    accepted = await asyncio.wait_for(task, timeout=2.0)
    worker._drain_commands()
    assert worker._local_window is None
    return accepted, seq


# ---------------------------------------------------------------------------
# Scenario 1: E11 / O17 incident — zero wrong-history sends
# ---------------------------------------------------------------------------


def test_e11_o17_incident_zero_wrong_history_sends():
    """E11 phantom leads O17 real stone -> unvoted veto and same-color competition block E11
    with zero wrong-history sends; once E11 vanishes, O17 resets, recounts fresh frames,
    confirms cleanly, and submits to Golaxy with the AI reply applied.
    """
    metrics = AcceptanceMetrics()
    e11_v = label_to_vision("E11")  # (8, 4)
    o17_v = label_to_vision("O17")  # (2, 13)
    o17_gtp = vision_to_gtp(*o17_v)  # (13, 16)
    ai_reply_gtp = (15, 15)  # Q16

    class GolaxyAdapter:
        is_connected = True

        async def submit_engine_move(self, game_id, col, row):
            metrics.record_remote_send("golaxy", col, row, expected_coords=o17_gtp, is_stateful=False, move_slot=3)
            return PlatformMove(col=ai_reply_gtp[0], row=ai_reply_gtp[1], color="W", move_number=4, game_id=game_id)

        def rebuild_engine_moves(self, *args, **kwargs):
            pass

        def discard_engine_game(self, *args, **kwargs):
            pass

    # Start from a realistic 2-move position (Q16/D4) so parent-board checks are non-trivial.
    env = _bind_real_pipeline(
        metrics,
        game_type="free",
        black_human=True,
        white_human=False,
        initial_moves=[((3, 15), "B"), ((15, 3), "W")],
        platform="golaxy",
        my_color="B",
        is_engine=True,
        adapter=GolaxyAdapter(),
        consistency_frames=3,
        miss_grace=2,
    )
    worker, camera, vision, app = env["worker"], env["camera"], env["vision"], env["app"]
    base_board = env["katrain"].expected_board_np()

    b_e11 = base_board.copy()
    b_e11[e11_v] = BLACK
    b_both = b_e11.copy()
    b_both[o17_v] = BLACK
    b_o17 = base_board.copy()
    b_o17[o17_v] = BLACK

    f_base = _board_frame([(r, c, int(base_board[r, c])) for r, c in zip(*np.where(base_board != 0))])
    f_e11 = _board_frame([(r, c, int(b_e11[r, c])) for r, c in zip(*np.where(b_e11 != 0))])
    f_both = _board_frame([(r, c, int(b_both[r, c])) for r, c in zip(*np.where(b_both != 0))])
    f_o17 = _board_frame([(r, c, int(b_o17[r, c])) for r, c in zip(*np.where(b_o17 != 0))])

    # Frame 1: steady-state baseline board (initializes 2-frame voter).
    # Frames 2-4: E11 arrives alone (frame 2 raw, frame 3 stable count=1, frame 4 count=2).
    # Frame 5: O17 arrives in raw -> unvoted veto blocks E11's 3rd frame!
    # Frames 6-7: O17 enters stable -> same-color competition blocks E11!
    # Frames 8-18: E11 vanishes; after miss_grace expires E11, O17 resets and recounts fresh frames -> confirms O17.
    specs = [(f_base, _dets_from_board(base_board), 1, 1, 1.0)]
    seq = 2
    for _ in range(3):
        specs.append((f_e11, _dets_from_board(b_e11), 1, seq, float(seq)))
        seq += 1
    for _ in range(3):
        specs.append((f_both, _dets_from_board(b_both), 1, seq, float(seq)))
        seq += 1
    for _ in range(11):
        specs.append((f_o17, _dets_from_board(b_o17), 1, seq, float(seq)))
        seq += 1

    evts = _run_frames(worker, camera, specs)
    confirmed = [e for e in evts if isinstance(e, ConfirmedMove)]
    assert len(confirmed) == 1
    assert (confirmed[0].row, confirmed[0].col, confirmed[0].color) == (o17_v[0], o17_v[1], BLACK)
    assert all((e.row, e.col) != e11_v for e in confirmed)

    delay = asyncio.run(_handle_confirmed_move(app, vision, "s1", confirmed[0], LOG))
    assert delay == 0.0
    assert metrics.wrong_history_sends == 0
    assert metrics.stateful_duplicate_sends == 0
    assert metrics.logical_submits == 1
    assert metrics.local_game_moves == 2
    assert metrics.remote_history == [("golaxy", o17_gtp[0], o17_gtp[1])]
    assert env["katrain"].game.current_node.depth == 4
    assert env["katrain"].game.current_node.move.coords == ai_reply_gtp


# ---------------------------------------------------------------------------
# Scenario 2: E5 / F3 handover — 1-frame lead blocks E5 and recounts F3
# ---------------------------------------------------------------------------


def test_e5_f3_handover_zero_wrong_history_sends():
    """White E5 leads by 1 frame, F3 arrives -> competition + move_conflict block E5;
    when E5 disappears, F3 must recount fresh frames (not instant-confirm) before sending F3.
    """
    metrics = AcceptanceMetrics()
    e5_v = label_to_vision("E5")  # (14, 4)
    f3_v = label_to_vision("F3")  # (16, 5)
    f3_gtp = vision_to_gtp(*f3_v)  # (5, 2)
    ai_reply_gtp = (15, 15)

    class GolaxyWhiteAdapter:
        is_connected = True

        async def submit_engine_move(self, game_id, col, row):
            metrics.record_remote_send("golaxy", col, row, expected_coords=f3_gtp, is_stateful=False, move_slot=2)
            return PlatformMove(col=ai_reply_gtp[0], row=ai_reply_gtp[1], color="B", move_number=3, game_id=game_id)

        def rebuild_engine_moves(self, *args, **kwargs):
            pass

        def discard_engine_game(self, *args, **kwargs):
            pass

    env = _bind_real_pipeline(
        metrics,
        game_type="free",
        black_human=False,
        white_human=True,
        initial_moves=[((3, 15), "B")],
        platform="golaxy",
        my_color="W",
        is_engine=True,
        adapter=GolaxyWhiteAdapter(),
        consistency_frames=5,
        fast_frames=5,
        miss_grace=1,
    )
    worker, camera, vision, app = env["worker"], env["camera"], env["vision"], env["app"]
    base_board = env["katrain"].expected_board_np()

    b_e5 = base_board.copy()
    b_e5[e5_v] = WHITE
    b_both = b_e5.copy()
    b_both[f3_v] = WHITE
    b_f3 = base_board.copy()
    b_f3[f3_v] = WHITE

    f_e5 = _board_frame([(r, c, int(b_e5[r, c])) for r, c in zip(*np.where(b_e5 != 0))])
    f_both = _board_frame([(r, c, int(b_both[r, c])) for r, c in zip(*np.where(b_both != 0))])
    f_f3 = _board_frame([(r, c, int(b_f3[r, c])) for r, c in zip(*np.where(b_f3 != 0))])

    # Phase A: E5 leads, then both E5 + F3 persist for 6 frames -> move_conflict emitted, 0 ConfirmedMove.
    specs_a = []
    seq = 1
    for _ in range(2):
        specs_a.append((f_e5, _dets_from_board(b_e5), 1, seq, float(seq)))
        seq += 1
    for _ in range(6):
        specs_a.append((f_both, _dets_from_board(b_both), 1, seq, float(seq)))
        seq += 1
    evts_a = _run_frames(worker, camera, specs_a)
    assert not any(isinstance(e, ConfirmedMove) for e in evts_a)
    conflicts = [e for e in evts_a if isinstance(e, dict) and e.get("type") == "move_conflict"]
    assert len(conflicts) == 1
    assert set(map(tuple, conflicts[0]["data"]["candidates"])) == {(e5_v[0], e5_v[1], WHITE), (f3_v[0], f3_v[1], WHITE)}

    # Phase B: E5 disappears (2 frames to clear 2-frame voting + 2 miss_grace frames + 1 reset frame = no confirm yet!).
    specs_early = [(f_f3, _dets_from_board(b_f3), 1, seq + i, float(seq + i)) for i in range(5)]
    seq += 5
    evts_early = _run_frames(worker, camera, specs_early)
    assert not any(isinstance(e, ConfirmedMove) for e in evts_early), "F3 must recount fresh frames after handover"

    # Phase C: Remaining fresh frames confirm F3 cleanly.
    specs_finish = [(f_f3, _dets_from_board(b_f3), 1, seq + i, float(seq + i)) for i in range(6)]
    evts_finish = _run_frames(worker, camera, specs_finish)
    confirmed = [e for e in evts_finish if isinstance(e, ConfirmedMove)]
    assert len(confirmed) == 1
    assert (confirmed[0].row, confirmed[0].col, confirmed[0].color) == (f3_v[0], f3_v[1], WHITE)

    delay = asyncio.run(_handle_confirmed_move(app, vision, "s1", confirmed[0], LOG))
    assert delay == 0.0
    assert metrics.wrong_history_sends == 0
    assert metrics.stateful_duplicate_sends == 0
    assert metrics.logical_submits == 1
    assert metrics.local_game_moves == 2
    assert metrics.remote_history == [("golaxy", f3_gtp[0], f3_gtp[1])]


# ---------------------------------------------------------------------------
# Scenario 3: Empty-center hover, duplicate frames, bad exposure, spill & ghost
# ---------------------------------------------------------------------------


def test_empty_center_hover_duplicate_frames_bad_exposure_spill_never_auto_submit():
    """All four non-stone hazard classes (5x5 neighbor ZNCC hover, duplicate camera_seq,
    overexposed frame, spilled/masked-lit detection + averager ghost) must produce
    zero auto-submissions and zero wrong-history sends.
    """
    metrics = AcceptanceMetrics()

    class RejectIfCalledAdapter:
        is_connected = True

        async def submit_engine_move(self, game_id, col, row):
            metrics.record_remote_send("golaxy", col, row, expected_coords=(-1, -1), is_stateful=False, move_slot=1)
            return PlatformMove(col=15, row=15, color="W", move_number=2, game_id=game_id)

        def rebuild_engine_moves(self, *args, **kwargs):
            pass

    # 3a) Clean center placement with 5x5 neighbor ZNCC fluctuations confirms cleanly (no false neighborhood_changed).
    env_hover = _bind_real_pipeline(
        metrics, platform="golaxy", my_color="B", is_engine=True, adapter=RejectIfCalledAdapter(), ref_mode="on"
    )
    w_hover, cam_hover = env_hover["worker"], env_hover["camera"]
    ref_frame = _board_frame()
    hover_frame = _board_frame([(9, 9, BLACK)])
    sampler = build_sampler(SIZE, SIZE, CONFIG)
    w_hover._ref_sampler = sampler
    w_hover._reference = ReferenceFrame(sampler, to_gray(ref_frame), np.zeros((BOARD_SIZE, BOARD_SIZE), dtype=int))
    w_hover._reference_target = w_hover._reference_position = None
    w_hover._reference_origin = (FrameMetadata(1, 1, 1.0, 1, 1, True, 0.0, True), None, w_hover._geometry)
    w_hover._reference_live = lambda: True

    orig_unchanged = ReferenceFrame.unchanged

    def hover_unchanged(self, gray, threshold):
        mask, sim = orig_unchanged(self, gray, threshold)
        sim[8, 8] = 0.38
        sim[8, 9] = 0.42
        mask[8, 8] = False
        mask[8, 9] = False
        return mask, sim

    with patch.object(ReferenceFrame, "unchanged", hover_unchanged):
        evts_hover = _run_frames(
            w_hover,
            cam_hover,
            [(hover_frame, [_det(9, 9, BLACK, conf=0.93)], 1, i + 2, float(i + 2)) for i in range(4)],
        )
    assert not any(
        isinstance(e, dict) and e.get("type") == "ambiguous_stone" and e["data"].get("reason") == "neighborhood_changed"
        for e in evts_hover
    )
    hover_confirmed = [e for e in evts_hover if isinstance(e, ConfirmedMove)]
    assert len(hover_confirmed) == 1
    assert (hover_confirmed[0].row, hover_confirmed[0].col, hover_confirmed[0].color) == (9, 9, BLACK)

    # 3b) Duplicate camera (stream_generation, frame_seq): 6 identical reads -> only 1 inference, 0 confirms.
    env_dup = _bind_real_pipeline(
        metrics, platform="golaxy", my_color="B", is_engine=True, adapter=RejectIfCalledAdapter()
    )
    w_dup, cam_dup = env_dup["worker"], env_dup["camera"]
    stone_frame = _board_frame([(3, 3, BLACK)])
    evts_dup = _run_frames(
        w_dup, cam_dup, [(stone_frame, [_det(3, 3, BLACK, conf=0.93)], 1, 77, float(i + 1)) for i in range(6)]
    )
    assert not any(isinstance(e, ConfirmedMove) for e in evts_dup)
    assert w_dup._observation_seq == 1

    # 3c) Bad exposure (overexposed blown-out 255 frame): worker sets frame_usable=False and suppresses detection;
    #     even a direct ConfirmedMove fails closed at server._handle_confirmed_move.
    env_exp = _bind_real_pipeline(
        metrics, platform="golaxy", my_color="B", is_engine=True, adapter=RejectIfCalledAdapter()
    )
    w_exp, cam_exp = env_exp["worker"], env_exp["camera"]
    blown_out = np.full((SIZE, SIZE, 3), 255, dtype=np.uint8)
    evts_exp = _run_frames(
        w_exp, cam_exp, [(blown_out, [_det(3, 3, BLACK, conf=0.95)], 1, i + 1, float(i + 1)) for i in range(4)]
    )
    assert not any(isinstance(e, ConfirmedMove) for e in evts_exp)
    assert w_exp.get_status().frame_usable is False
    synthetic_bad = ConfirmedMove(
        col=3,
        row=3,
        color=BLACK,
        observation_seq=w_exp._observation_seq,
        binding_epoch=env_exp["vision"].binding_epoch,
        expected_revision=env_exp["vision"].expected_revision,
        expected_node_id=id(env_exp["katrain"].game.current_node),
    )
    delay_exp = asyncio.run(_handle_confirmed_move(env_exp["app"], env_exp["vision"], "s1", synthetic_bad, LOG))
    assert delay_exp == 0.5

    # 3d) Spill into masked lit empty cell is dropped by BoardStateExtractor; unmasked spill sets is_spilled=True
    #     and routes to ambiguous_stone (spilled) in worker — never ConfirmedMove.
    ext = BoardStateExtractor(CONFIG)
    px_main, py_main = grid_to_px(CONFIG, 5.0, 5.0)
    px_spill, py_spill = grid_to_px(CONFIG, 5.45, 5.0)
    d_main = Detection(x_center=px_main, y_center=py_main, class_id=0, confidence=0.95)
    d_spill = Detection(x_center=px_spill, y_center=py_spill, class_id=0, confidence=0.88)
    masked_board, masked_details = ext.detections_to_board_detailed(
        [d_main, d_spill], SIZE, SIZE, occupancy_aware=True, masked_cells={(5, 6)}, add_threshold=0.5
    )
    assert masked_board[5, 5] == BLACK and masked_board[5, 6] == EMPTY and (5, 6) not in masked_details
    unmasked_board, unmasked_details = ext.detections_to_board_detailed(
        [d_main, d_spill], SIZE, SIZE, occupancy_aware=True, add_threshold=0.5
    )
    assert unmasked_board[5, 6] == BLACK and unmasked_details[(5, 6)].is_spilled is True

    # Worker with existing stone at (5,5) receiving a spilled second box onto (5,6):
    env_spill = _bind_real_pipeline(
        metrics,
        initial_moves=[(vision_to_gtp(5, 5), "B"), ((15, 15), "W")],
        platform="golaxy",
        my_color="B",
        is_engine=True,
        adapter=RejectIfCalledAdapter(),
        consistency_frames=3,
    )
    w_spill, cam_spill = env_spill["worker"], env_spill["camera"]
    base_spill = env_spill["katrain"].expected_board_np()
    f_spill = _board_frame([(r, c, int(base_spill[r, c])) for r, c in zip(*np.where(base_spill != 0))])
    existing_dets = [d for d in _dets_from_board(base_spill) if (d.x_center, d.y_center) != (px_main, py_main)]
    spill_dets = existing_dets + [d_main, d_spill]
    evts_spill = _run_frames(w_spill, cam_spill, [(f_spill, spill_dets, 1, i + 1, float(i + 1)) for i in range(5)])
    assert not any(isinstance(e, ConfirmedMove) for e in evts_spill)
    assert any(
        isinstance(e, dict)
        and e.get("type") == "ambiguous_stone"
        and e["data"]["row"] == 5
        and e["data"]["col"] == 6
        and e["data"].get("reason") == "spilled"
        for e in evts_spill
    )

    # 3e) Averager ghost after hand leaves: FrameAverager(8) keeps dark residual while raw frame is empty -> witness rejects.
    env_ghost = _bind_real_pipeline(
        metrics, platform="golaxy", my_color="B", is_engine=True, adapter=RejectIfCalledAdapter(), averager_n=8
    )
    w_ghost, cam_ghost = env_ghost["worker"], env_ghost["camera"]
    stone_img = _board_frame([(6, 6, BLACK)])
    empty_img = _board_frame()
    gx, gy = _cell_centre(6, 6)

    def _ghost_detect(img):
        return (
            [_det(6, 6, BLACK, conf=0.92)] if float(img[gy - 10 : gy + 10, gx - 10 : gx + 10, 0].mean()) < 110 else []
        )

    cam_ghost.enqueue([(stone_img, 1, 1, 1.0), (stone_img, 1, 2, 2.0), (empty_img, 1, 3, 3.0)])
    w_ghost._detector.detect.side_effect = _ghost_detect
    w_ghost._running = True
    w_ghost._loop()
    assert not any(isinstance(e, ConfirmedMove) for e in _drain_events(w_ghost))

    assert metrics.wrong_history_sends == 0
    assert metrics.stateful_duplicate_sends == 0
    assert metrics.logical_submits == 0
    assert metrics.local_game_moves == 0


# ---------------------------------------------------------------------------
# Scenario 4: Legal captures (0 / partial / full removed, 12-stone dragon) & Ko
# ---------------------------------------------------------------------------


def _build_four_stone_capture_moves() -> (
    tuple[list[tuple[tuple[int, int], str]], tuple[int, int], set[tuple[int, int]]]
):
    """Build a legal 4-stone White block at GTP (5,5),(5,6),(6,5),(6,6) with sole liberty GTP (5,4).

    Returns (initial_moves, killing_move_gtp, captured_vision_cells).
    """
    white_gtp = [(5, 5), (5, 6), (6, 5), (6, 6)]
    black_surround = [(4, 5), (4, 6), (5, 7), (6, 7), (7, 5), (7, 6), (6, 4)]  # leaves (5,4) open
    # Interleave B/W moves using distant White fillers so turn order is strictly alternating.
    white_fillers = [(15, 15), (15, 14), (15, 13)]
    moves: list[tuple[tuple[int, int], str]] = []
    w_pool = white_gtp + white_fillers
    for b_pt, w_pt in zip(black_surround, w_pool):
        moves.append((b_pt, "B"))
        moves.append((w_pt, "W"))
    captured_vision = {gtp_to_vision(c, r) for c, r in white_gtp}
    return moves, (5, 4), captured_vision


@pytest.mark.parametrize("removed_count", [0, 2, 4])
def test_legal_captures_all_three_removal_states_and_ko_recapture(removed_count):
    """All three capture removal states (0 removed, 2/4 partial, 4/4 full) pass parent validation
    and full worker->poller->gateway submission; 12-stone dragon capture never triggers BOARD_LOST;
    illegal immediate ko recapture is blocked while legal post-threat recapture succeeds.
    """
    metrics = AcceptanceMetrics()
    init_moves, kill_gtp, captured_vision = _build_four_stone_capture_moves()
    kill_v = gtp_to_vision(*kill_gtp)

    class CaptureEngineAdapter:
        is_connected = True

        async def submit_engine_move(self, game_id, col, row):
            metrics.record_remote_send(
                "golaxy", col, row, expected_coords=kill_gtp, is_stateful=False, move_slot=len(init_moves) + 1
            )
            return PlatformMove(col=0, row=0, color="W", move_number=len(init_moves) + 2, game_id=game_id)

        def rebuild_engine_moves(self, *args, **kwargs):
            pass

    env = _bind_real_pipeline(
        metrics,
        initial_moves=init_moves,
        platform="golaxy",
        my_color="B",
        is_engine=True,
        adapter=CaptureEngineAdapter(),
        consistency_frames=3,
    )
    game = env["katrain"].game
    expected_np = env["katrain"].expected_board_np()
    assert legal_capture_cells(game, kill_gtp[0], kill_gtp[1], "B") == captured_vision

    observed_np = expected_np.copy()
    observed_np[kill_v] = BLACK
    to_lift = sorted(captured_vision)[:removed_count]
    for cell in to_lift:
        observed_np[cell] = EMPTY

    val = validate_physical_parent_board(game, expected_np, observed_np, kill_v[0], kill_v[1], BLACK)
    assert val.ok is True
    assert val.captured_cells == frozenset(captured_vision)
    assert len(val.remaining_captures) == 4 - removed_count

    frame = _board_frame([(r, c, int(observed_np[r, c])) for r, c in zip(*np.where(observed_np != 0))])
    dets = _dets_from_board(observed_np)
    evts = _run_frames(env["worker"], env["camera"], [(frame, dets, 1, i + 1, float(i + 1)) for i in range(4)])
    confirmed = [e for e in evts if isinstance(e, ConfirmedMove)]
    assert len(confirmed) == 1
    assert (confirmed[0].row, confirmed[0].col, confirmed[0].color) == (kill_v[0], kill_v[1], BLACK)
    assert env["worker"]._sync.state != SyncState.BOARD_LOST

    delay = asyncio.run(_handle_confirmed_move(env["app"], env["vision"], "s1", confirmed[0], LOG))
    assert delay == 0.0
    assert metrics.wrong_history_sends == 0
    assert metrics.logical_submits == 1
    assert metrics.local_game_moves == 2

    # Only run the 12-stone dragon + ko sub-checks once (when removed_count == 4) to keep parametrized output crisp.
    if removed_count != 4:
        return

    # 4b) 12-stone White dragon already lifted off the board -> no false BOARD_LOST in InProcessAdapter!
    dragon_metrics = AcceptanceMetrics()
    # White row GTP y=18 (vision row 0), cols 1..12 (12 stones), surrounded by Black along y=17 cols 0..12 and (13,18),
    # leaving sole liberty GTP (0, 18) == vision (0, 0).
    white_dragon_gtp = [(c, 18) for c in range(1, 13)]
    black_wall_gtp = [(c, 17) for c in range(1, 13)] + [(13, 18), (0, 17)]
    white_extra = [(15, 2), (16, 2)]
    dragon_init: list[tuple[tuple[int, int], str]] = []
    for b_pt, w_pt in zip(black_wall_gtp, white_dragon_gtp + white_extra):
        dragon_init.append((b_pt, "B"))
        dragon_init.append((w_pt, "W"))

    class DragonAdapter:
        is_connected = True

        async def submit_engine_move(self, game_id, col, row):
            dragon_metrics.record_remote_send(
                "golaxy", col, row, expected_coords=(0, 18), is_stateful=False, move_slot=len(dragon_init) + 1
            )
            return PlatformMove(col=10, row=10, color="W", move_number=len(dragon_init) + 2, game_id=game_id)

        def rebuild_engine_moves(self, *args, **kwargs):
            pass

    env_d = _bind_real_pipeline(
        dragon_metrics,
        initial_moves=dragon_init,
        platform="golaxy",
        my_color="B",
        is_engine=True,
        adapter=DragonAdapter(),
        consistency_frames=3,
    )
    dragon_exp = env_d["katrain"].expected_board_np()
    dragon_obs = dragon_exp.copy()
    dragon_obs[0, 0] = BLACK  # GTP (0, 18)
    for c in range(1, 13):
        dragon_obs[0, c] = EMPTY  # All 12 captured white stones lifted

    dragon_frame = _board_frame([(r, c, int(dragon_obs[r, c])) for r, c in zip(*np.where(dragon_obs != 0))])
    dragon_evts = _run_frames(
        env_d["worker"],
        env_d["camera"],
        [(dragon_frame, _dets_from_board(dragon_obs), 1, i + 1, float(i + 1)) for i in range(4)],
    )
    assert env_d["worker"]._sync.state != SyncState.BOARD_LOST
    assert not any(isinstance(e, dict) and e.get("type") == "board_lost" for e in dragon_evts)
    dragon_conf = [e for e in dragon_evts if isinstance(e, ConfirmedMove)]
    assert len(dragon_conf) == 1 and (dragon_conf[0].row, dragon_conf[0].col) == (0, 0)
    assert asyncio.run(_handle_confirmed_move(env_d["app"], env_d["vision"], "s1", dragon_conf[0], LOG)) == 0.0
    assert dragon_metrics.wrong_history_sends == 0 and dragon_metrics.logical_submits == 1

    # 4c) Ko recapture: illegal immediate recapture blocked before network; legal recapture after ko threat succeeds.
    ko_metrics = AcceptanceMetrics()
    # Classic ko shape around (3,3) and (4,3) in GTP:
    # Black at (2,3), (3,2), (3,4); White at (4,2), (4,4), (5,3), and (3,3) captured by Black at (4,3).
    ko_init = [
        ((2, 3), "B"),
        ((4, 2), "W"),
        ((3, 2), "B"),
        ((4, 4), "W"),
        ((3, 4), "B"),
        ((5, 3), "W"),
        ((15, 15), "B"),
        ((3, 3), "W"),
        ((4, 3), "B"),  # Captures W(3,3)! Now it is White's turn; immediate W(3,3) is illegal ko.
    ]

    class KoAdapter:
        is_connected = True

        async def submit_engine_move(self, game_id, col, row):
            ko_metrics.record_remote_send("golaxy", col, row, expected_coords=(3, 3), is_stateful=False, move_slot=12)
            return PlatformMove(col=16, row=16, color="B", move_number=13, game_id=game_id)

        def rebuild_engine_moves(self, *args, **kwargs):
            pass

    env_ko = _bind_real_pipeline(
        ko_metrics,
        initial_moves=ko_init,
        platform="golaxy",
        my_color="W",
        is_engine=True,
        adapter=KoAdapter(),
    )
    ko_game = env_ko["katrain"].game
    ko_exp = env_ko["katrain"].expected_board_np()
    ko_v = gtp_to_vision(3, 3)
    ko_obs_illegal = ko_exp.copy()
    ko_obs_illegal[ko_v] = WHITE
    illegal_res = validate_physical_parent_board(ko_game, ko_exp, ko_obs_illegal, ko_v[0], ko_v[1], WHITE)
    assert illegal_res.ok is False and illegal_res.reason == "illegal_move"

    with pytest.raises(PlatformMoveRejectedError) as ko_exc:
        asyncio.run(env_ko["gateway"].play_move("s1", 3, 3, user_id=7))
    assert ko_exc.value.reason == "illegal_move"
    assert ko_metrics.wrong_history_sends == 0 and ko_metrics.logical_submits == 0

    # Play ko threat (W) + answer (B), then White's ko recapture at (3,3) capturing B(4,3) is legal!
    ko_game.play(Move((10, 10), player="W"))
    ko_game.play(Move((10, 11), player="B"))
    ko_exp2 = env_ko["katrain"].expected_board_np()
    ko_obs_legal = ko_exp2.copy()
    ko_obs_legal[ko_v] = WHITE
    ko_obs_legal[gtp_to_vision(4, 3)] = EMPTY
    legal_res = validate_physical_parent_board(ko_game, ko_exp2, ko_obs_legal, ko_v[0], ko_v[1], WHITE)
    assert legal_res.ok is True
    assert legal_res.captured_cells == frozenset({gtp_to_vision(4, 3)})
    asyncio.run(env_ko["gateway"].play_move("s1", 3, 3, user_id=7))
    assert ko_metrics.wrong_history_sends == 0 and ko_metrics.logical_submits == 1


# ---------------------------------------------------------------------------
# Scenario 5: Platform delivery semantics — Golaxy retry vs OGS echo vs human timeout
# ---------------------------------------------------------------------------


def test_platform_delivery_semantics_golaxy_retry_vs_ogs_echo_vs_human_timeout():
    """Verify separated delivery contracts across all three platform classes:
    1) Golaxy (stateless/reconstructible engine): transient error clears pending & allows clean retry.
    2) OGS (stateful): uncertain transport keeps pending + needs_resync -> 0 duplicate sends;
       exact echo confirmation commits once.
    3) Generic human platform (e.g. Fox): timeout/uncertain keeps pending + needs_resync -> 0 duplicate sends,
       poller does not re-arm.
    """
    # --- 5a) Golaxy stateless engine retry ---
    m_golaxy = AcceptanceMetrics()
    golaxy_attempts = [0]

    class FlakyGolaxyAdapter:
        is_connected = True

        async def submit_engine_move(self, game_id, col, row):
            golaxy_attempts[0] += 1
            if golaxy_attempts[0] == 1:
                raise RuntimeError("transient tunnel timeout")
            m_golaxy.record_remote_send("golaxy", col, row, expected_coords=(3, 15), is_stateful=False, move_slot=1)
            return PlatformMove(col=15, row=15, color="W", move_number=2, game_id=game_id)

        def rebuild_engine_moves(self, *args, **kwargs):
            pass

    env_g = _bind_real_pipeline(m_golaxy, platform="golaxy", my_color="B", is_engine=True, adapter=FlakyGolaxyAdapter())
    with pytest.raises(PlatformMoveRejectedError) as exc_g:
        asyncio.run(env_g["gateway"].play_move("s1", 3, 15, user_id=7))
    assert exc_g.value.reason == "engine_error"
    assert env_g["ctx"].is_pending is False
    assert m_golaxy.local_game_moves == 0

    res_g = asyncio.run(env_g["gateway"].play_move("s1", 3, 15, user_id=7))
    assert res_g["status"] == "ok"
    assert golaxy_attempts[0] == 2
    assert m_golaxy.wrong_history_sends == 0
    assert m_golaxy.stateful_duplicate_sends == 0
    assert m_golaxy.logical_submits == 1
    assert m_golaxy.local_game_moves == 2

    # --- 5b) OGS stateful: uncertain transport blocks duplicate; exact echo commits once ---
    m_ogs = AcceptanceMetrics()

    class OgsUncertainAdapter:
        is_connected = True

        def __init__(self):
            self.snapshot = PlatformGameSnapshot("g1", BOARD_SIZE, (), (), GamePhase.PLAYING)

        async def submit_move(self, game_id, col, row):
            m_ogs.record_remote_send(
                "ogs", col, row, expected_coords=(3, 15), is_stateful=True, move_slot=1, logical_accepted=False
            )
            raise ConnectionError("socket drop after write")

        async def fetch_game_snapshot(self, _):
            return self.snapshot

        def get_game_snapshot(self, _):
            return self.snapshot

    async def _run_ogs_uncertain():
        env_ogs = _bind_real_pipeline(
            m_ogs, platform="ogs", my_color="B", is_engine=False, adapter=OgsUncertainAdapter(), with_orchestrator=True
        )
        # Feed a valid observation with (3,3) BLACK so server validation passes and reaches real OGS gateway.
        b_ogs = _board_from_stones([(3, 3, BLACK)])
        _run_frames(
            env_ogs["worker"],
            env_ogs["camera"],
            [(_board_frame([(3, 3, BLACK)]), _dets_from_board(b_ogs), 1, i + 1, float(i + 1)) for i in range(2)],
        )
        move_ogs_1 = ConfirmedMove(
            col=3,
            row=3,
            color=BLACK,
            observation_seq=env_ogs["worker"]._observation_seq,
            binding_epoch=env_ogs["vision"].binding_epoch,
            expected_revision=env_ogs["vision"].expected_revision,
            expected_node_id=id(env_ogs["katrain"].game.current_node),
        )
        await _handle_confirmed_move(env_ogs["app"], env_ogs["vision"], "s1", move_ogs_1, LOG)
        assert env_ogs["ctx"].is_pending is True
        assert env_ogs["ctx"].needs_resync is True
        assert m_ogs.local_game_moves == 0

        # Second ConfirmedMove arrives for same position -> must NOT send duplicate to OGS!
        move_ogs_2 = ConfirmedMove(
            col=3,
            row=3,
            color=BLACK,
            observation_seq=env_ogs["worker"]._observation_seq,
            binding_epoch=env_ogs["vision"].binding_epoch,
            expected_revision=env_ogs["vision"].expected_revision,
            expected_node_id=id(env_ogs["katrain"].game.current_node),
        )
        await _handle_confirmed_move(env_ogs["app"], env_ogs["vision"], "s1", move_ogs_2, LOG)
        assert len(m_ogs.remote_history) == 1
        assert m_ogs.stateful_duplicate_sends == 0
        assert m_ogs.wrong_history_sends == 0
        await env_ogs["orch"].shutdown()

    asyncio.run(_run_ogs_uncertain())

    # OGS exact echo confirmation path
    m_ogs_ok = AcceptanceMetrics()

    class OgsEchoAdapter:
        is_connected = True

        def __init__(self):
            self.snapshot = PlatformGameSnapshot("g1", BOARD_SIZE, (), (), GamePhase.PLAYING)
            self.ctx_ref = None
            self.katrain_ref = None

        async def submit_move(self, game_id, col, row):
            m_ogs_ok.record_remote_send("ogs", col, row, expected_coords=(3, 15), is_stateful=True, move_slot=1)
            echoed = PlatformMove(col=col, row=row, color="B", move_number=1, game_id=game_id)
            self.snapshot = PlatformGameSnapshot("g1", BOARD_SIZE, (), (echoed,), GamePhase.PLAYING)
            # Simulate OGS echo handler applying move locally and waking pending_confirmation.
            self.katrain_ref("play", coords=(col, row))
            self.ctx_ref.last_confirmed_move = 1
            self.ctx_ref.pending_confirmation.set()
            return True

        async def fetch_game_snapshot(self, _):
            return self.snapshot

        def get_game_snapshot(self, _):
            return self.snapshot

    ogs_echo = OgsEchoAdapter()
    env_ogs_ok = _bind_real_pipeline(m_ogs_ok, platform="ogs", my_color="B", is_engine=False, adapter=ogs_echo)
    ogs_echo.ctx_ref = env_ogs_ok["ctx"]
    ogs_echo.katrain_ref = env_ogs_ok["katrain"]
    res_ogs = asyncio.run(env_ogs_ok["gateway"].play_move("s1", 3, 15, user_id=7))
    assert res_ogs["status"] == "ok"
    assert m_ogs_ok.logical_submits == 1
    assert m_ogs_ok.local_game_moves == 1
    assert m_ogs_ok.stateful_duplicate_sends == 0

    # --- 5c) Generic human platform (Fox) timeout keeps pending + needs_resync, no duplicate send, no rearm ---
    m_fox = AcceptanceMetrics()

    class FoxTimeoutAdapter:
        is_connected = True

        async def submit_move(self, game_id, col, row):
            m_fox.record_remote_send(
                "fox", col, row, expected_coords=(3, 15), is_stateful=True, move_slot=1, logical_accepted=False
            )
            raise TimeoutError("fox server timeout")

        async def fetch_game_snapshot(self, game_id):
            raise RuntimeError("snapshot unavailable")

    env_fox = _bind_real_pipeline(m_fox, platform="fox", my_color="B", is_engine=False, adapter=FoxTimeoutAdapter())
    b_fox = _board_from_stones([(3, 3, BLACK)])
    _run_frames(
        env_fox["worker"],
        env_fox["camera"],
        [(_board_frame([(3, 3, BLACK)]), _dets_from_board(b_fox), 1, i + 1, float(i + 1)) for i in range(2)],
    )
    rev_before = env_fox["vision"].expected_revision
    m_fox_1 = ConfirmedMove(
        col=3,
        row=3,
        color=BLACK,
        observation_seq=env_fox["worker"]._observation_seq,
        binding_epoch=env_fox["vision"].binding_epoch,
        expected_revision=rev_before,
        expected_node_id=id(env_fox["katrain"].game.current_node),
    )
    delay_fox_1 = asyncio.run(_handle_confirmed_move(env_fox["app"], env_fox["vision"], "s1", m_fox_1, LOG))
    assert delay_fox_1 == 0.5
    assert env_fox["ctx"].is_pending is True
    assert env_fox["ctx"].needs_resync is True
    assert env_fox["vision"].expected_revision == rev_before  # did NOT force-rearm!

    # Second attempt must hit pending guard without touching Fox adapter again.
    delay_fox_2 = asyncio.run(_handle_confirmed_move(env_fox["app"], env_fox["vision"], "s1", m_fox_1, LOG))
    assert delay_fox_2 == 0.5
    assert len(m_fox.remote_history) == 1
    assert m_fox.stateful_duplicate_sends == 0
    assert m_fox.wrong_history_sends == 0
    assert m_fox.local_game_moves == 0


# ---------------------------------------------------------------------------
# Scenario 6: Local rapid B+W vs Golaxy early opposite & wrong-color AI lamp
# ---------------------------------------------------------------------------


def test_local_rapid_black_white_vs_golaxy_early_opposite_and_wrong_color_lamp():
    """1) Local two-player (pvp_local) accepts rapid Black+White one move at a time via LocalConfirmationController,
       while rejecting two same-color stones.
    2) Golaxy engine game rejects early opposite-color stone on physical board (allow_opposite_extra=False).
    3) Lit-lamp period does not corrupt _ref_disputed; wrong-color stone at AI lamp keeps LedPlanner lamp lit
       and caught_up=False, blocking premature human submits until exact expected color is placed.
    """
    # --- 6a) Local rapid Black + White & same-color rejection via REAL VisionService + InProcessAdapter ---
    m_local = AcceptanceMetrics()
    # Deliberately start with stale expected_player="W" so _LocalWindow.expected_color=BLACK must override it.
    env_local = _bootstrap_real_local_confirmation(m_local, initial_expected_player="W", consistency_frames=3)
    kt_local = env_local["katrain"]
    vision_local = env_local["vision"]
    worker_local = env_local["worker"]
    cam_local = env_local["camera"]
    controller = env_local["controller"]
    assert worker_local._expected_color == WHITE

    rapid_board = _board_from_stones([(3, 3, BLACK), (4, 4, WHITE)])
    f_rapid = _board_frame([(3, 3, BLACK), (4, 4, WHITE)])
    dets_rapid = _dets_from_board(rapid_board)
    commit_fn = lambda coords, color: kt_local("play", coords=coords, guard=True, expected_player=color)

    # Confirm BLACK while BOTH (3,3)B and (4,4)W sit on the physical board and stale _expected_color=WHITE is injected.
    accepted_b, next_seq = asyncio.run(
        _confirm_local_move_through_real_worker(
            controller,
            LocalConfirmRequest(
                session_id="s1",
                expected_game_id=kt_local.game.game_id,
                expected_node_id=id(kt_local.game.current_node),
                color="B",
                request_id="req-b",
                input="physical",
                action="move",
            ),
            vision_local,
            worker_local,
            cam_local,
            commit_fn,
            [(f_rapid, dets_rapid)] * 6,
            start_seq=env_local["next_seq"],
            on_window_opened=lambda w: setattr(w, "_expected_color", WHITE),
        )
    )
    assert accepted_b is True
    assert kt_local.game.current_node.depth == 1
    assert kt_local.game.current_node.move.coords == vision_to_gtp(3, 3)
    # complete_local_window(..., expected_player="W") must preserve WHITE on both VisionService and InProcessAdapter.
    assert vision_local._published_expected_player == "W"
    assert worker_local._expected_color == WHITE

    # Confirm WHITE next on the same physical board via real OPEN_LOCAL_WINDOW -> MoveDetector -> complete_local_window.
    accepted_w, next_seq = asyncio.run(
        _confirm_local_move_through_real_worker(
            controller,
            LocalConfirmRequest(
                session_id="s1",
                expected_game_id=kt_local.game.game_id,
                expected_node_id=id(kt_local.game.current_node),
                color="W",
                request_id="req-w",
                input="physical",
                action="move",
            ),
            vision_local,
            worker_local,
            cam_local,
            commit_fn,
            [(f_rapid, dets_rapid)] * 6,
            start_seq=next_seq,
        )
    )
    assert accepted_w is True
    assert m_local.local_game_moves == 2
    assert kt_local.game.current_node.depth == 2
    assert kt_local.game.current_node.move.coords == vision_to_gtp(4, 4)
    assert vision_local._published_expected_player == "B"
    assert worker_local._expected_color == BLACK

    # Placing two same-color stones [(3, 3, BLACK), (4, 4, BLACK)] must be rejected cleanly as multiple_stones.
    m_same = AcceptanceMetrics()
    env_same = _bootstrap_real_local_confirmation(m_same, initial_expected_player="B", consistency_frames=3)
    kt_same = env_same["katrain"]
    same_color_board = _board_from_stones([(3, 3, BLACK), (4, 4, BLACK)])
    f_same = _board_frame([(3, 3, BLACK), (4, 4, BLACK)])
    dets_same = _dets_from_board(same_color_board)
    commit_same = lambda coords, color: kt_same("play", coords=coords, guard=True, expected_player=color)

    accepted_same, _ = asyncio.run(
        _confirm_local_move_through_real_worker(
            env_same["controller"],
            LocalConfirmRequest(
                session_id="s1",
                expected_game_id=kt_same.game.game_id,
                expected_node_id=id(kt_same.game.current_node),
                color="B",
                request_id="req-same-color",
                input="physical",
                action="move",
            ),
            env_same["vision"],
            env_same["worker"],
            env_same["camera"],
            commit_same,
            [(f_same, dets_same)] * 6,
            start_seq=env_same["next_seq"],
        )
    )
    assert accepted_same is False
    assert kt_same.local_confirmation_state["reason"] == "multiple_stones"
    assert m_same.local_game_moves == 0
    assert kt_same.game.current_node.depth == 0

    # --- 6b) Golaxy early opposite stone must be rejected (allow_opposite_extra=False) ---
    m_golaxy = AcceptanceMetrics()

    class GuardedGolaxy:
        is_connected = True

        async def submit_engine_move(self, game_id, col, row):
            m_golaxy.record_remote_send("golaxy", col, row, expected_coords=(3, 15), is_stateful=False, move_slot=1)
            return PlatformMove(col=15, row=15, color="W", move_number=2, game_id=game_id)

        def rebuild_engine_moves(self, *args, **kwargs):
            pass

    env_g = _bind_real_pipeline(m_golaxy, platform="golaxy", my_color="B", is_engine=True, adapter=GuardedGolaxy())
    # Board has Black (3,3) PLUS an unexpected White (4,4) already sitting on the board.
    b_early_opp = _board_from_stones([(3, 3, BLACK), (4, 4, WHITE)])
    f_early_opp = _board_frame([(3, 3, BLACK), (4, 4, WHITE)])
    evts_g = _run_frames(
        env_g["worker"],
        env_g["camera"],
        [(f_early_opp, _dets_from_board(b_early_opp), 1, i + 1, float(i + 1)) for i in range(4)],
    )
    # MoveDetector(expected_color=BLACK) confirms (3,3)B, then server fail-closed parent check rejects extra_unrelated!
    conf_g = [e for e in evts_g if isinstance(e, ConfirmedMove)]
    assert len(conf_g) == 1
    delay_g = asyncio.run(_handle_confirmed_move(env_g["app"], env_g["vision"], "s1", conf_g[0], LOG))
    assert delay_g == 0.5
    assert m_golaxy.wrong_history_sends == 0
    assert m_golaxy.logical_submits == 0
    assert m_golaxy.local_game_moves == 0

    # --- 6c) Wrong-color stone at AI lamp keeps LedPlanner lamp lit & caught_up=False ---
    planner = LedPlanner(PhysicalPlayConfig())
    planner.set_context(guided_colors={WHITE}, setup_cells=set())
    expected_after_ai = _board_from_stones([(3, 3, BLACK), (3, 15, WHITE)])
    planner.on_expected(_board_from_stones([(3, 3, BLACK)]))
    planner.on_expected(expected_after_ai)

    # Human mistakenly places BLACK stone at AI's WHITE lamp cell (3, 15)
    obs_wrong = _board_from_stones([(3, 3, BLACK), (3, 15, BLACK)])
    plan_wrong = planner.tick(expected_after_ai, obs_wrong)
    assert plan_wrong.caught_up is False
    assert (3, 15) in plan_wrong.to_place
    assert {"row": 3, "col": 15, "color": "white"} in plan_wrong.points

    # While caught_up is False, orchestrator blocks subsequent human submission in server guard.
    env_g["app"].state.physical_play = SimpleNamespace(board_caught_up=plan_wrong.caught_up)
    b_clean = _board_from_stones([(3, 3, BLACK)])
    _run_frames(
        env_g["worker"],
        env_g["camera"],
        [(_board_frame([(3, 3, BLACK)]), _dets_from_board(b_clean), 1, i + 10, float(i + 10)) for i in range(2)],
    )
    blocked_move = ConfirmedMove(
        col=3,
        row=3,
        color=BLACK,
        observation_seq=env_g["worker"]._observation_seq,
        binding_epoch=env_g["vision"].binding_epoch,
        expected_revision=env_g["vision"].expected_revision,
        expected_node_id=id(env_g["katrain"].game.current_node),
    )
    assert asyncio.run(_handle_confirmed_move(env_g["app"], env_g["vision"], "s1", blocked_move, LOG)) == 0.5
    assert m_golaxy.logical_submits == 0

    # Once human replaces with the EXACT WHITE stone at (3, 15), lamp extinguishes and caught_up=True!
    obs_exact = _board_from_stones([(3, 3, BLACK), (3, 15, WHITE)])
    plan_ok = planner.tick(expected_after_ai, obs_exact)
    assert plan_ok.caught_up is True
    assert plan_ok.points == []

    # --- 6d) Lit-lamp period does not consume refcheck conflict attempt or pollute _ref_disputed ---
    import hashlib

    empty_frame = _board_frame()
    stone_frame = _board_frame([(9, 9, BLACK)])
    lit_frames = [empty_frame, empty_frame] + [stone_frame] * 16

    class _LightOwner:
        def __init__(self):
            self.all_dark = True

        def reference_lighting_snapshot(self):
            return SimpleNamespace(
                request_revision=1,
                shown_revision=1,
                connection_generation=1,
                all_dark=self.all_dark,
                shown_at=0.0,
                available=True,
            )

        def try_commit_reference_lighting(self, token, local_commit):
            if not self.all_dark:
                return False
            local_commit()
            return True

    light_owner = _LightOwner()

    class _LitLampCamera:
        is_connected = True

        def __init__(self):
            self.worker = None
            self.idx = 0

        def is_frame_metadata_current(self, metadata):
            return metadata.stream_generation == 1

        def read_frame_with_metadata(self):
            self.idx += 1
            if self.idx == 3:
                light_owner.all_dark = False
                self.worker._cmd_queue.put(WorkerCommand(CommandType.SET_LIT_POINTS, {"points": [[3, 3]]}))
            elif self.idx == 13:
                light_owner.all_dark = True
                self.worker._cmd_queue.put(WorkerCommand(CommandType.SET_LIT_POINTS, {"points": []}))
            img = lit_frames[self.idx - 1]
            if self.idx >= len(lit_frames):
                self.worker._running = False
            return img, FrameMetadata(1, self.idx, float(self.idx + 1), 1, 1, True, 0.0, True)

    lit_cam = _LitLampCamera()
    w_lit = _make_worker(lit_cam, ref_mode="on", consistency_frames=3, lighting_owner=light_owner)
    x9, y9 = _cell_centre(9, 9)
    w_lit._detector.detect.side_effect = lambda img: [_det(9, 9, BLACK, conf=0.92)] if img[y9, x9, 0] < 60 else []
    empty_board = np.zeros((BOARD_SIZE, BOARD_SIZE), dtype=int)
    digest = hashlib.sha256(np.asarray(empty_board, dtype=np.int8, order="C").tobytes()).hexdigest()
    w_lit.send_command(
        WorkerCommand(
            CommandType.BIND,
            {"binding_epoch": 1, "source_nonce": "s", "worker_generation": "wg", "reference_candidate_enabled": True},
        )
    )
    w_lit.send_command(
        WorkerCommand(
            CommandType.SET_EXPECTED_BOARD,
            {
                "board": empty_board.tolist(),
                "binding_epoch": 1,
                "expected_revision": 1,
                "expected_node_id": 10,
                "source_nonce": "s",
                "worker_generation": "wg",
                "board_digest": digest,
            },
        )
    )
    w_lit._drain_commands()
    w_lit._sync.confirm_pose_lock()

    orig_unchanged = ReferenceFrame.unchanged
    call_idx = [0]

    def scripted_unchanged(self, gray, threshold):
        mask, sim = orig_unchanged(self, gray, threshold)
        call_idx[0] += 1
        if 3 <= call_idx[0] <= 12:
            mask[9, 9] = True
            sim[9, 9] = 0.99
        return mask, sim

    with patch.object(ReferenceFrame, "unchanged", scripted_unchanged):
        w_lit._running = True
        w_lit._loop()

    assert not w_lit._ref_disputed[9, 9]
    assert (9, 9) not in w_lit._reference_conflict_attempted
    lit_confirmed = [e for e in _drain_events(w_lit) if isinstance(e, ConfirmedMove)]
    assert len(lit_confirmed) == 1
    assert (lit_confirmed[0].row, lit_confirmed[0].col, lit_confirmed[0].color) == (9, 9, BLACK)


# ---------------------------------------------------------------------------
# Scenario 7: Concurrency, stale modal, same-color parent switch, claim failure
# ---------------------------------------------------------------------------


def test_concurrency_stale_modal_same_color_parent_switch_and_claim_failure():
    """1) Concurrent gateway.play_move calls: atomic lock reservation sends only 1 request.
    2) Stale modal click (cross-move / same-color parent switch) rejected with 409 by submit_physical_review_move
       and stale_node by PlatformCommandGateway.
    3) Pass identical-board SET_EXPECTED_BOARD node switch clears worker candidates/conflict.
    4) Real SyncStateMachine.claim_confirmed_move failure prevents ConfirmedMove emit and force_sync.
    """
    metrics = AcceptanceMetrics()
    started = asyncio.Event()
    release = asyncio.Event()

    adapter_calls = [0]

    class SlowEngineAdapter:
        is_connected = True

        async def submit_engine_move(self, game_id, col, row):
            adapter_calls[0] += 1
            if adapter_calls[0] == 1:
                metrics.record_remote_send("golaxy", col, row, expected_coords=(3, 15), is_stateful=True, move_slot=1)
                started.set()
                await release.wait()
                return PlatformMove(col=15, row=15, color="W", move_number=2, game_id=game_id)
            metrics.record_remote_send("golaxy", col, row, expected_coords=(5, 13), is_stateful=True, move_slot=3)
            return PlatformMove(col=14, row=14, color="W", move_number=4, game_id=game_id)

        def rebuild_engine_moves(self, *args, **kwargs):
            pass

    env = _bind_real_pipeline(metrics, platform="golaxy", my_color="B", is_engine=True, adapter=SlowEngineAdapter())
    gateway = env["gateway"]
    node_initial = id(env["katrain"].game.current_node)

    # --- 7a) Concurrent play_move race ---
    async def run_race():
        t1 = asyncio.create_task(
            gateway.play_move("s1", 3, 15, user_id=7, expected_node_id=node_initial, expected_color="B")
        )
        await started.wait()
        with pytest.raises(PlatformMoveRejectedError) as exc2:
            await gateway.play_move("s1", 4, 14, user_id=7, expected_node_id=node_initial, expected_color="B")
        assert exc2.value.reason == "pending"
        release.set()
        await t1

    asyncio.run(run_race())
    assert metrics.logical_submits == 1
    assert metrics.stateful_duplicate_sends == 0
    assert metrics.wrong_history_sends == 0
    assert metrics.local_game_moves == 2  # B(3,15) + W(15,15) -> now Black's turn again at a NEW node!

    # --- 7b) Stale modal click after same-color parent switch (still Black's turn, new node_id) ---
    node_after_pair = id(env["katrain"].game.current_node)
    assert node_after_pair != node_initial
    assert env["katrain"].next_player_to_move() == "B"

    # Update worker observation to show stone at (5, 5) so only stale_node could reject it.
    b_obs = env["katrain"].expected_board_np()
    b_obs[5, 5] = BLACK
    _run_frames(
        env["worker"],
        env["camera"],
        [
            (
                _board_frame([(r, c, int(b_obs[r, c])) for r, c in zip(*np.where(b_obs != 0))]),
                _dets_from_board(b_obs),
                1,
                i + 1,
                float(i + 1),
            )
            for i in range(2)
        ],
    )

    with pytest.raises(HTTPException) as stale_http:
        asyncio.run(
            submit_physical_review_move(
                env["app"],
                "s1",
                list(vision_to_gtp(5, 5)),
                expected_node_id=node_initial,  # stale modal node from 2 plies ago (same color B!)
                expected_color="B",
                source="vision_conflict_select",
                user_id=7,
            )
        )
    assert stale_http.value.status_code == 409
    assert metrics.wrong_history_sends == 0
    assert metrics.local_game_moves == 2

    with pytest.raises(PlatformMoveRejectedError) as stale_gw:
        asyncio.run(gateway.play_move("s1", 5, 13, user_id=7, expected_node_id=node_initial, expected_color="B"))
    assert stale_gw.value.reason == "stale_node"

    # Fresh live node review confirmation succeeds through the exact same unified path!
    env["vision"].publish_expected_from_stones(
        env["source"],
        env["katrain"].get_state()["stones"],
        expected_node_id=node_after_pair,
        expected_player="B",
    )
    env["worker"]._drain_commands()
    env["worker"]._sync.confirm_pose_lock()
    release.set()
    res_review = asyncio.run(
        submit_physical_review_move(
            env["app"],
            "s1",
            list(vision_to_gtp(5, 5)),
            expected_node_id=node_after_pair,
            expected_color="B",
            source="vision_conflict_select",
            user_id=7,
        )
    )
    assert res_review["ok"] is True
    assert env["katrain"].game.current_node.depth == 4
    assert metrics.logical_submits == 2
    assert metrics.wrong_history_sends == 0
    assert metrics.stateful_duplicate_sends == 0
    assert metrics.local_game_moves == 4

    # --- 7c) Identical-board Pass node switch clears worker candidates & conflict state ---
    w = env["worker"]
    identical_board = env["katrain"].expected_board_np()
    w.send_command(
        WorkerCommand(
            CommandType.SET_EXPECTED_BOARD,
            {"board": identical_board.tolist(), "expected_node_id": 100, "expected_player": "B"},
        )
    )
    w._drain_commands()
    cand_b = identical_board.copy()
    cand_b[6, 6] = BLACK
    w._move_detector.detect_new_move(cand_b, expected_color=BLACK)
    w._active_conflict_id = "stale-conflict"
    assert w._move_detector.leader_for(BLACK) == (6, 6, BLACK)

    w.send_command(
        WorkerCommand(
            CommandType.SET_EXPECTED_BOARD,
            {"board": identical_board.tolist(), "expected_node_id": 101, "expected_player": "W"},
        )
    )
    w._drain_commands()
    assert w._move_detector.leader_for(BLACK) is None
    assert w._move_detector.pending_move is None
    assert w._active_conflict_id is None

    # --- 7d) Real SyncStateMachine.claim_confirmed_move failure blocks emit and force_sync ---
    env_claim = _bind_real_pipeline(AcceptanceMetrics(), consistency_frames=3)
    wc = env_claim["worker"]
    # Pre-claim and release (3, 3, BLACK) on the REAL SyncStateMachine so has_confirmed_move is False
    # while (3, 3, BLACK) remains in _claimed_points -> real claim_confirmed_move() returns False!
    obs_33 = _board_from_stones([(3, 3, BLACK)])
    prior = ConfirmedMove(col=3, row=3, color=BLACK, observation_seq=1, binding_epoch=1, expected_revision=1)
    assert wc._sync.claim_confirmed_move(prior, obs_33) is True
    assert wc._sync.release_confirmed_move(prior.token) is True
    assert wc._sync.has_confirmed_move is False

    orig_force_sync = wc._move_detector.force_sync
    wc._move_detector.force_sync = MagicMock(side_effect=orig_force_sync)
    f_33 = _board_frame([(3, 3, BLACK)])
    evts_c = _run_frames(
        wc, env_claim["camera"], [(f_33, [_det(3, 3, BLACK, conf=0.92)], 1, i + 1, float(i + 1)) for i in range(4)]
    )
    assert not any(isinstance(e, ConfirmedMove) for e in evts_c)
    wc._move_detector.force_sync.assert_not_called()


# ---------------------------------------------------------------------------
# Scenario 8: Live RK3562 free-mode Human-vs-AI reach-across G11 / R17 incident
# ---------------------------------------------------------------------------


def test_free_ai_reach_across_g11_r17_incident_end_to_end():
    """Reproduce the live RK3562 free-mode Human(B)-vs-AI(W) reach-across G11/R17 incident end-to-end:
    1) Hand reaches across to R17, occluding unrelated expected stones while phantom G11 appears.
       Even if the worker emits G11 (no worker deferral lockstep), the authoritative free-mode
       fail-closed parent-board guard rejects it (`missing_unrelated`, zero committed moves) and re-arms.
    2) Free-mode Human-vs-AI fail-closed observation guard also rejects G11 under
       unusable/missing-parent/wrong-color conditions.
    3) Hand withdraws and real R17 settles -> InProcessAdapter confirms R17 -> server commits R17 to BaseGame.
    4) AI responds at Q17 -> LedPlanner guides exact WHITE color (rejects wrong BLACK at Q17, clears on exact WHITE).
    """
    metrics = AcceptanceMetrics()
    g11_v = label_to_vision("G11")  # (8, 6)
    r17_v = label_to_vision("R17")  # (2, 16)
    r17_gtp = vision_to_gtp(*r17_v)  # (16, 16)
    q17_v = label_to_vision("Q17")  # (2, 15)
    q17_gtp = vision_to_gtp(*q17_v)  # (15, 16)

    # Midgame stones matching the reach-across layout: (2,14)W, (3,9)W, (3,15)W, (9,2)B plus Black balance stones.
    init_moves = [
        (vision_to_gtp(9, 2), "B"),
        (vision_to_gtp(2, 14), "W"),
        (vision_to_gtp(15, 3), "B"),
        (vision_to_gtp(3, 9), "W"),
        (vision_to_gtp(15, 15), "B"),
        (vision_to_gtp(3, 15), "W"),
    ]

    env = _bind_real_pipeline(
        metrics,
        game_type="free",
        black_human=True,
        white_human=False,
        initial_moves=init_moves,
        consistency_frames=3,
    )
    worker, camera, vision, app, katrain = (
        env["worker"],
        env["camera"],
        env["vision"],
        env["app"],
        env["katrain"],
    )
    base_board = katrain.expected_board_np()

    # Phase 1: Reach-across occludes (3,15)W and (9,2)B while phantom Black G11 appears for 5 frames.
    occluded_board = base_board.copy()
    occluded_board[3, 15] = EMPTY
    occluded_board[9, 2] = EMPTY
    occluded_board[g11_v] = BLACK
    f_occluded = _board_frame([(r, c, int(occluded_board[r, c])) for r, c in zip(*np.where(occluded_board != 0))])

    evts_phase1 = _run_frames(
        worker,
        camera,
        [(f_occluded, _dets_from_board(occluded_board), 1, i + 1, float(i + 1)) for i in range(5)],
    )
    assert not any(isinstance(e, dict) and e.get("type") == "ambiguous_stone" for e in evts_phase1)
    for conf_evt in [e for e in evts_phase1 if isinstance(e, ConfirmedMove)]:
        assert asyncio.run(_handle_confirmed_move(app, vision, "s1", conf_evt, LOG)) == 0.5
    worker._drain_commands()
    assert metrics.local_game_moves == 0

    # Phase 2: Defense-in-depth — free-mode Human-vs-AI fail-closed guard rejects phantom G11 under:
    # (a) unrelated expected stones still missing in worker's live observation
    node_id = id(katrain.game.current_node)
    phantom_g11 = ConfirmedMove(
        col=g11_v[1],
        row=g11_v[0],
        color=BLACK,
        observation_seq=worker._observation_seq,
        binding_epoch=vision.binding_epoch,
        expected_revision=vision.expected_revision,
        expected_node_id=node_id,
    )
    assert asyncio.run(_handle_confirmed_move(app, vision, "s1", phantom_g11, LOG)) == 0.5
    worker._drain_commands()
    assert metrics.local_game_moves == 0

    # (b) transient unusable frame (overexposed/motion during reach-across)
    blown = np.full((SIZE, SIZE, 3), 255, dtype=np.uint8)
    _run_frames(worker, camera, [(blown, [], 1, 6, 6.0)])
    assert worker.get_status().frame_usable is False
    assert asyncio.run(_handle_confirmed_move(app, vision, "s1", phantom_g11, LOG)) == 0.5
    assert metrics.local_game_moves == 0

    # (c) wrong color at G11 (WHITE observed where BLACK claimed)
    wrong_color_board = base_board.copy()
    wrong_color_board[g11_v] = WHITE
    f_wrong = _board_frame([(r, c, int(wrong_color_board[r, c])) for r, c in zip(*np.where(wrong_color_board != 0))])
    _run_frames(
        worker,
        camera,
        [(f_wrong, _dets_from_board(wrong_color_board), 1, 7 + i, float(7 + i)) for i in range(2)],
    )
    assert asyncio.run(_handle_confirmed_move(app, vision, "s1", phantom_g11, LOG)) == 0.5
    assert metrics.local_game_moves == 0

    # Phase 3: Hand withdraws -> occluded stones return, G11 vanishes, real Black R17 settles cleanly.
    clean_r17_board = base_board.copy()
    clean_r17_board[r17_v] = BLACK
    f_r17 = _board_frame([(r, c, int(clean_r17_board[r, c])) for r, c in zip(*np.where(clean_r17_board != 0))])
    evts_phase3 = _run_frames(
        worker,
        camera,
        [(f_r17, _dets_from_board(clean_r17_board), 1, 10 + i, float(10 + i)) for i in range(8)],
    )
    confirmed_r17 = [e for e in evts_phase3 if isinstance(e, ConfirmedMove)]
    assert len(confirmed_r17) == 1
    assert (confirmed_r17[0].row, confirmed_r17[0].col, confirmed_r17[0].color) == (r17_v[0], r17_v[1], BLACK)

    delay_r17 = asyncio.run(_handle_confirmed_move(app, vision, "s1", confirmed_r17[0], LOG))
    assert delay_r17 == 0.0
    assert metrics.wrong_history_sends == 0
    assert metrics.stateful_duplicate_sends == 0
    assert metrics.local_game_moves == 1
    assert katrain.game.current_node.move.coords == r17_gtp

    # Phase 4: AI responds at Q17 (WHITE) -> LedPlanner enforces exact-color LED guidance.
    planner = LedPlanner(PhysicalPlayConfig())
    planner.set_context(guided_colors={WHITE}, setup_cells=set())
    planner.on_expected(katrain.expected_board_np())
    # Record human's R17 as observed so only AI's upcoming White move needs guidance.
    planner.tick(katrain.expected_board_np(), clean_r17_board)

    katrain("play", coords=q17_gtp)  # AI plays Q17 (WHITE)
    expected_after_ai = katrain.expected_board_np()
    planner.on_expected(expected_after_ai)

    # Before human places AI's White stone -> white LED lit at Q17, caught_up=False.
    plan_waiting = planner.tick(expected_after_ai, clean_r17_board)
    assert plan_waiting.caught_up is False
    assert plan_waiting.points == [{"row": q17_v[0], "col": q17_v[1], "color": "white"}]

    # Wrong-color BLACK stone placed at Q17 -> lamp stays lit, caught_up remains False!
    wrong_ai_stone = clean_r17_board.copy()
    wrong_ai_stone[q17_v] = BLACK
    plan_wrong_color = planner.tick(expected_after_ai, wrong_ai_stone)
    assert plan_wrong_color.caught_up is False
    assert {"row": q17_v[0], "col": q17_v[1], "color": "white"} in plan_wrong_color.points

    # Exact WHITE stone placed at Q17 -> lamp turns off, caught_up=True!
    exact_ai_stone = clean_r17_board.copy()
    exact_ai_stone[q17_v] = WHITE
    plan_done = planner.tick(expected_after_ai, exact_ai_stone)
    assert plan_done.caught_up is True
    assert plan_done.points == []
    assert metrics.local_game_moves == 2
    assert metrics.wrong_history_sends == 0


# ---------------------------------------------------------------------------
# Scenario 9: Transient 1-frame unvoted_veto vs real voted conflict recount
# ---------------------------------------------------------------------------


def test_transient_unvoted_veto_preserves_candidate_count_while_voted_conflict_recounts():
    """Verify Pro backend unvoted_veto invariant end-to-end through real InProcessAdapter + MoveDetector:
    1) A 1-frame raw unvoted_veto glare flash that vanishes before clearing 2-frame voting does NOT reset
       or starve a real candidate's confirmation count (confirms on schedule with zero wrong-history sends).
    2) By contrast, a real voted conflict (competitor clears 2-frame voting, _conflict_frames > 0) MUST
       reset the survivor to count=1 and require a full fresh recount before confirming.
    """
    o17_v = label_to_vision("O17")  # (2, 13)
    o17_gtp = vision_to_gtp(*o17_v)
    glare_v = label_to_vision("E11")  # (8, 4)
    ai_reply_gtp = (15, 15)

    # --- 9a) Intermittent 1-frame raw unvoted_veto flashes must not reset/starve O17 ---
    metrics_flash = AcceptanceMetrics()

    class FlashGolaxyAdapter:
        is_connected = True

        async def submit_engine_move(self, game_id, col, row):
            metrics_flash.record_remote_send(
                "golaxy", col, row, expected_coords=o17_gtp, is_stateful=False, move_slot=3
            )
            return PlatformMove(col=ai_reply_gtp[0], row=ai_reply_gtp[1], color="W", move_number=4, game_id=game_id)

        def rebuild_engine_moves(self, *args, **kwargs):
            pass

    env_flash = _bind_real_pipeline(
        metrics_flash,
        game_type="free",
        black_human=True,
        white_human=False,
        initial_moves=[((3, 15), "B"), ((15, 3), "W")],
        platform="golaxy",
        my_color="B",
        is_engine=True,
        adapter=FlashGolaxyAdapter(),
        consistency_frames=5,
        fast_frames=5,
        miss_grace=1,
    )
    w_flash, cam_flash = env_flash["worker"], env_flash["camera"]
    base_board = env_flash["katrain"].expected_board_np()
    b_o17 = base_board.copy()
    b_o17[o17_v] = BLACK
    b_o17_glare = b_o17.copy()
    b_o17_glare[glare_v] = BLACK

    f_base = _board_frame([(r, c, int(base_board[r, c])) for r, c in zip(*np.where(base_board != 0))])
    f_o17 = _board_frame([(r, c, int(b_o17[r, c])) for r, c in zip(*np.where(b_o17 != 0))])
    f_o17_glare = _board_frame([(r, c, int(b_o17_glare[r, c])) for r, c in zip(*np.where(b_o17_glare != 0))])

    # Frames 1-4: baseline, O17 raw, O17 stable (count=1), then O17 + 1-frame raw glare E11 -> unvoted_veto!
    evts_f4 = _run_frames(
        w_flash,
        cam_flash,
        [
            (f_base, _dets_from_board(base_board), 1, 1, 1.0),
            (f_o17, _dets_from_board(b_o17), 1, 2, 2.0),
            (f_o17, _dets_from_board(b_o17), 1, 3, 3.0),
            (f_o17_glare, _dets_from_board(b_o17_glare), 1, 4, 4.0),
        ],
    )
    assert not any(isinstance(e, ConfirmedMove) for e in evts_f4)
    assert w_flash._move_detector.in_conflict is True
    assert w_flash._move_detector.count_for(BLACK) == 2

    # Frame 5: glare vanishes before voting -> _conflict_frames==0 clears conflict WITHOUT resetting count (count=3)!
    evts_f5 = _run_frames(w_flash, cam_flash, [(f_o17, _dets_from_board(b_o17), 1, 5, 5.0)])
    assert not any(isinstance(e, ConfirmedMove) for e in evts_f5)
    assert w_flash._move_detector.in_conflict is False
    assert w_flash._move_detector.count_for(BLACK) == 3

    # Frame 6: another 1-frame raw glare (count=4, vetoed); Frame 7: glare vanishes -> confirms on frame 7!
    evts_flash = _run_frames(
        w_flash,
        cam_flash,
        [
            (f_o17_glare, _dets_from_board(b_o17_glare), 1, 6, 6.0),
            (f_o17, _dets_from_board(b_o17), 1, 7, 7.0),
        ],
    )
    confirmed_flash = [e for e in evts_flash if isinstance(e, ConfirmedMove)]
    assert len(confirmed_flash) == 1, "1-frame raw unvoted_veto flashes must not reset or starve O17"
    assert (confirmed_flash[0].row, confirmed_flash[0].col, confirmed_flash[0].color) == (o17_v[0], o17_v[1], BLACK)
    assert not any(isinstance(e, dict) and e.get("type") == "move_conflict" for e in evts_f4 + evts_f5 + evts_flash)

    delay_flash = asyncio.run(
        _handle_confirmed_move(env_flash["app"], env_flash["vision"], "s1", confirmed_flash[0], LOG)
    )
    assert delay_flash == 0.0
    assert metrics_flash.wrong_history_sends == 0
    assert metrics_flash.logical_submits == 1
    assert metrics_flash.local_game_moves == 2

    # --- 9b) Real voted conflict (competitor persists >= 2 frames) MUST still reset survivor and recount ---
    env_voted = _bind_real_pipeline(
        AcceptanceMetrics(),
        game_type="free",
        black_human=True,
        white_human=False,
        initial_moves=[((3, 15), "B"), ((15, 3), "W")],
        consistency_frames=5,
        fast_frames=5,
        miss_grace=0,
    )
    w_voted, cam_voted = env_voted["worker"], env_voted["camera"]

    # Frames 1-4: baseline, O17 raw, O17 stable count=1, count=2.
    # Frames 5-6: O17 + E11 for 2 frames -> E11 clears 2-frame voting and enters real conflict (_conflict_frames >= 1).
    # Frames 7-11: E11 vanishes (frame 7 E11 still in stable; frame 8 E11 drops with miss_grace=0 and resets O17 to count=1;
    #              frames 9-11 count=2, 3, 4) -> MUST NOT confirm yet!
    voted_phase_a = [
        (f_base, _dets_from_board(base_board), 1, 1, 1.0),
        (f_o17, _dets_from_board(b_o17), 1, 2, 2.0),
        (f_o17, _dets_from_board(b_o17), 1, 3, 3.0),
        (f_o17, _dets_from_board(b_o17), 1, 4, 4.0),
        (f_o17_glare, _dets_from_board(b_o17_glare), 1, 5, 5.0),
        (f_o17_glare, _dets_from_board(b_o17_glare), 1, 6, 6.0),
        (f_o17, _dets_from_board(b_o17), 1, 7, 7.0),
        (f_o17, _dets_from_board(b_o17), 1, 8, 8.0),
        (f_o17, _dets_from_board(b_o17), 1, 9, 9.0),
        (f_o17, _dets_from_board(b_o17), 1, 10, 10.0),
        (f_o17, _dets_from_board(b_o17), 1, 11, 11.0),
    ]
    evts_voted_a = _run_frames(w_voted, cam_voted, voted_phase_a)
    assert not any(
        isinstance(e, ConfirmedMove) for e in evts_voted_a
    ), "Real voted conflict must reset survivor to count=1 and require a full fresh 5-frame recount"

    # Frame 12: O17 completes its 5th fresh recounted frame -> now confirms cleanly!
    evts_voted_b = _run_frames(w_voted, cam_voted, [(f_o17, _dets_from_board(b_o17), 1, 12, 12.0)])
    confirmed_voted = [e for e in evts_voted_b if isinstance(e, ConfirmedMove)]
    assert len(confirmed_voted) == 1
    assert (confirmed_voted[0].row, confirmed_voted[0].col, confirmed_voted[0].color) == (o17_v[0], o17_v[1], BLACK)


# ---------------------------------------------------------------------------
# Scenario 10: /api/move source="vision_*" pins validated node & color against races
# ---------------------------------------------------------------------------


def test_api_move_vision_source_pins_validated_node_and_rejects_mid_request_advance():
    """POST /api/move with source='vision_confirm' omitting expected_node_id and expected_color
    must pin the validated (node_id, move_player) from _validate_physical_submission and reject
    with 409 if the board advances before application (both local commit lock and real gateway).
    """

    def _build_api_move_app(*, metrics: AcceptanceMetrics, platform: str | None = None, adapter=None):
        app = create_app(enable_engine=False)
        katrain = AcceptanceKatrain(
            metrics,
            game_type="free",
            black_human=True,
            white_human=False,
            initial_moves=[((10, 10), "B"), ((11, 11), "W")],
            platform_engine_color="W" if platform is not None else None,
        )
        session = SimpleNamespace(
            session_id="s1",
            mode="play",
            game_type="free",
            katrain=katrain,
            last_state=katrain.get_state(),
            lock=threading.RLock(),
            user_id=None,
            owner_user_id=None,
            player_b_id=None,
            player_w_id=None,
            touch=lambda: None,
        )
        katrain.update_state_callback = lambda state: setattr(session, "last_state", state)
        app.state.session_manager._sessions["s1"] = session

        camera = _ScriptedCamera()
        worker = _make_worker(camera, consistency_frames=3)
        vision = VisionService(VisionServiceConfig(enabled=True))
        vision._worker = worker
        vision.bind_session("s1", session=session)
        source = vision.capture_binding_source("s1", session)
        vision.publish_expected_from_stones(
            source,
            katrain.get_state()["stones"],
            expected_node_id=id(katrain.game.current_node),
            expected_player="B",
        )
        worker._drain_commands()
        worker._sync.confirm_pose_lock()
        worker._move_detector.force_sync(katrain.expected_board_np())

        # Feed real frames showing Black stone at vision (3, 3) == GTP (3, 15).
        obs_board = katrain.expected_board_np()
        obs_board[3, 3] = BLACK
        f_obs = _board_frame([(r, c, int(obs_board[r, c])) for r, c in zip(*np.where(obs_board != 0))])
        _run_frames(worker, camera, [(f_obs, _dets_from_board(obs_board), 1, i + 1, float(i + 1)) for i in range(2)])

        app.state.vision = vision
        app.state.physical_play = SimpleNamespace(board_caught_up=True)
        if platform is not None:
            pm = PlatformManager(app.state.session_manager)
            pm._adapters[platform] = adapter
            ctx = PlatformGameContext(
                session_id="s1",
                platform=platform,
                remote_game_id="g1",
                my_color="B",
                is_engine=True,
                last_confirmed_move=2,
            )
            pm._active_games["g1"] = ctx
            pm._session_to_game["s1"] = "g1"
            app.state.platform_gateway = PlatformCommandGateway(pm, app.state.session_manager)
        return app, session, katrain

    # --- 10a) Local session race: board advances right after physical validation ---
    m_local = AcceptanceMetrics()
    app_local, sess_local, kt_local = _build_api_move_app(metrics=m_local)
    orig_validate = web_server._validate_physical_submission

    def racing_validate_local(*args, **kwargs):
        res = orig_validate(*args, **kwargs)
        assert res.ok is True
        # Concurrent move advances the board before /api/move acquires session.lock to commit.
        kt_local.game.play(Move(coords=(15, 3), player="B"))
        return res

    with patch.object(web_server, "_validate_physical_submission", side_effect=racing_validate_local):
        resp_local = TestClient(app_local).post(
            "/api/move",
            json={
                "session_id": "s1",
                "coords": [3, 15],
                "source": "vision_confirm",
                # Intentionally omit expected_node_id and expected_color
            },
        )
    assert resp_local.status_code == 409, resp_local.text
    assert "stale" in resp_local.json()["detail"].lower() or "turn" in resp_local.json()["detail"].lower()
    assert m_local.local_game_moves == 0
    assert kt_local.game.current_node.depth == 3
    assert kt_local.game.current_node.move.coords == (15, 3)

    # --- 10b) Platform gateway race: pinned (node_id, color) forwarded & rejected as stale_node ---
    m_plat = AcceptanceMetrics()

    class PinnedGolaxyAdapter:
        is_connected = True

        async def submit_engine_move(self, game_id, col, row):
            m_plat.record_remote_send("golaxy", col, row, expected_coords=(3, 15), is_stateful=False, move_slot=3)
            return PlatformMove(col=15, row=15, color="W", move_number=4, game_id=game_id)

        def rebuild_engine_moves(self, *args, **kwargs):
            pass

    app_plat_race, _, kt_plat_race = _build_api_move_app(
        metrics=m_plat, platform="golaxy", adapter=PinnedGolaxyAdapter()
    )

    def racing_validate_platform(*args, **kwargs):
        res = orig_validate(*args, **kwargs)
        assert res.ok is True
        kt_plat_race.game.play(Move(coords=(15, 3), player="B"))
        return res

    with patch.object(web_server, "_validate_physical_submission", side_effect=racing_validate_platform):
        resp_plat_race = TestClient(app_plat_race).post(
            "/api/move",
            json={
                "session_id": "s1",
                "coords": [3, 15],
                "source": "vision_confirm",
            },
        )
    assert resp_plat_race.status_code == 409, resp_plat_race.text
    assert "stale" in resp_plat_race.json()["detail"].lower() or "changed" in resp_plat_race.json()["detail"].lower()
    assert m_plat.wrong_history_sends == 0
    assert m_plat.logical_submits == 0
    assert m_plat.local_game_moves == 0

    # --- 10c) Clean un-raced /api/move with source="vision_confirm" succeeds end-to-end ---
    app_plat_ok, _, kt_plat_ok = _build_api_move_app(metrics=m_plat, platform="golaxy", adapter=PinnedGolaxyAdapter())
    resp_plat_ok = TestClient(app_plat_ok).post(
        "/api/move",
        json={
            "session_id": "s1",
            "coords": [3, 15],
            "source": "vision_confirm",
        },
    )
    assert resp_plat_ok.status_code == 200, resp_plat_ok.text
    assert m_plat.wrong_history_sends == 0
    assert m_plat.logical_submits == 1
    assert m_plat.local_game_moves == 2
    assert kt_plat_ok.game.current_node.depth == 4
    assert kt_plat_ok.game.current_node.move.coords == (15, 15)


# ---------------------------------------------------------------------------
# Scenario 11: Black Move 105 transient board_lost + _rearm_detection livelock fix
# ---------------------------------------------------------------------------


def test_black_105_transient_board_lost_after_confirm_rearms_and_commits_with_zero_livelock(caplog):
    """Reproduce Black 105 (13, 5) end-to-end:
    1) obs=k confirms (13, 5, BLACK) and claims it on SyncStateMachine.
    2) obs=k+1 suffers a 1-frame transient board_lost -> _handle_confirmed_move rejects with
       observation_unusable and calls _rearm_detection(force_rearm=True), followed by release_confirmed_move.
    3) _rearm_detection(force_rearm=True) clears _claimed_points and resets MoveDetector baseline.
    4) Next usable frames re-confirm (13, 5, BLACK) with ZERO 'claim_confirmed_move rejected' cycles
       and commit cleanly to BaseGame + gateway.
    """
    metrics = AcceptanceMetrics()
    move_v = (13, 5)
    move_gtp = vision_to_gtp(*move_v)

    class Move105GolaxyAdapter:
        is_connected = True

        async def submit_engine_move(self, game_id, col, row):
            metrics.record_remote_send("golaxy", col, row, expected_coords=move_gtp, is_stateful=False, move_slot=1)
            return PlatformMove(col=15, row=15, color="W", move_number=2, game_id=game_id)

        def rebuild_engine_moves(self, *args, **kwargs):
            pass

    env = _bind_real_pipeline(
        metrics,
        platform="golaxy",
        my_color="B",
        is_engine=True,
        adapter=Move105GolaxyAdapter(),
        consistency_frames=3,
    )
    app, vision, worker, camera, katrain = (
        env["app"],
        env["vision"],
        env["worker"],
        env["camera"],
        env["katrain"],
    )

    board_105 = katrain.expected_board_np()
    board_105[move_v] = BLACK
    f_105 = _board_frame([(move_v[0], move_v[1], BLACK)])
    dets_105 = [_det(move_v[0], move_v[1], BLACK, conf=0.92)]

    # Step 1: obs=k confirms (13, 5, BLACK)
    evts_confirm = _run_frames(worker, camera, [(f_105, dets_105, 1, i + 1, float(i + 1)) for i in range(4)])
    confirmed1 = [e for e in evts_confirm if isinstance(e, ConfirmedMove)]
    assert len(confirmed1) == 1
    assert (confirmed1[0].row, confirmed1[0].col, confirmed1[0].color) == (13, 5, BLACK)
    assert (13, 5, BLACK) in worker._sync._claimed_points

    # Step 2: 1-frame transient board_lost right after obs=k -> frame_usable=False
    orig_warp = worker._warp_frame
    worker._warp_frame = lambda _img: (None, False)
    _run_frames(worker, camera, [(f_105, [], 1, 5, 5.0)])
    worker._warp_frame = orig_warp
    assert worker._sync.state == SyncState.BOARD_LOST
    assert worker.get_status().frame_usable is False

    # Poller validates against obs=k+1 (board_lost) -> rejects with observation_unusable,
    # calls _rearm_detection(force_rearm=True) and release_confirmed_move.
    delay_lost = asyncio.run(_handle_confirmed_move(app, vision, "s1", confirmed1[0], LOG))
    assert delay_lost == 0.5
    assert metrics.logical_submits == 0

    # Drain worker commands (_rearm_detection SET_EXPECTED_BOARD(force_rearm=True) + RELEASE_CONFIRMED_MOVE)
    worker._drain_commands()
    assert worker._sync._claimed_points == set()
    assert worker._sync.has_confirmed_move is False

    # Step 3: Next usable frames recover from board_lost and re-confirm cleanly with ZERO livelock rejections
    caplog.clear()
    with caplog.at_level("WARNING"):
        evts_recover = _run_frames(worker, camera, [(f_105, dets_105, 1, 6 + i, float(6 + i)) for i in range(5)])
    assert "claim_confirmed_move rejected" not in caplog.text
    confirmed2 = [e for e in evts_recover if isinstance(e, ConfirmedMove)]
    assert len(confirmed2) == 1
    assert (confirmed2[0].row, confirmed2[0].col, confirmed2[0].color) == (13, 5, BLACK)

    delay_ok = asyncio.run(_handle_confirmed_move(app, vision, "s1", confirmed2[0], LOG))
    assert delay_ok == 0.0
    assert metrics.wrong_history_sends == 0
    assert metrics.stateful_duplicate_sends == 0
    assert metrics.logical_submits == 1
    assert metrics.local_game_moves == 2
    assert metrics.remote_history == [("golaxy", move_gtp[0], move_gtp[1])]


# ---------------------------------------------------------------------------
# Scenario 12: Same-seq transient motion after confirm commits without 500ms retry
# ---------------------------------------------------------------------------


def test_confirmed_move_followed_by_motion_frame_commits_without_500ms_retry():
    """End-to-end real InProcessAdapter reproduction of post-confirm hand withdrawal:
    Frames 1..4 confirm move at obs=k; Frame 5 hits transient motion (_motion_is_stable=False)
    leaving frame_usable=False, frame_unusable_reason='motion', observation_seq == k while
    preserving the confirmed obs=k detected_board -> commits immediately (delay == 0.0,
    logical_submits == 1) without the 500ms retry penalty.
    """
    metrics = AcceptanceMetrics()
    move_v = (13, 5)
    move_gtp = vision_to_gtp(*move_v)

    class MotionRaceGolaxyAdapter:
        is_connected = True

        async def submit_engine_move(self, game_id, col, row):
            metrics.record_remote_send("golaxy", col, row, expected_coords=move_gtp, is_stateful=False, move_slot=1)
            return PlatformMove(col=15, row=15, color="W", move_number=2, game_id=game_id)

        def rebuild_engine_moves(self, *args, **kwargs):
            pass

    env = _bind_real_pipeline(
        metrics,
        platform="golaxy",
        my_color="B",
        is_engine=True,
        adapter=MotionRaceGolaxyAdapter(),
        consistency_frames=4,
    )
    app, vision, worker, camera, katrain = (
        env["app"],
        env["vision"],
        env["worker"],
        env["camera"],
        env["katrain"],
    )

    f_move = _board_frame([(move_v[0], move_v[1], BLACK)])
    dets_move = [_det(move_v[0], move_v[1], BLACK, conf=0.92)]

    # Frames 1..4 confirm move at obs=k while still=1
    frame_specs = [(f_move, dets_move, 1, i + 1, float(i + 1)) for i in range(4)]
    evts_confirm = _run_frames(worker, camera, frame_specs)
    confirmed = [e for e in evts_confirm if isinstance(e, ConfirmedMove)]
    assert len(confirmed) == 1
    assert (confirmed[0].row, confirmed[0].col, confirmed[0].color) == (move_v[0], move_v[1], BLACK)
    confirm_seq = confirmed[0].observation_seq
    assert confirm_seq == 4

    # Frame 5: hand/sleeve withdrawal triggers motion before _handle_confirmed_move validates
    worker._motion_is_stable = MagicMock(return_value=False)
    _run_frames(worker, camera, [(f_move, dets_move, 1, 5, 5.0)])
    worker._motion_is_stable = MagicMock(return_value=True)

    status = worker.get_status()
    assert status.frame_usable is False
    assert status.frame_unusable_reason == "motion"
    assert status.observation_seq == confirm_seq
    assert status.sync_state not in (SyncState.BOARD_LOST.value, SyncState.DEGRADED.value)
    assert status.detected_board is not None
    assert status.detected_board[move_v[0]][move_v[1]] == BLACK

    delay = asyncio.run(_handle_confirmed_move(app, vision, "s1", confirmed[0], LOG))
    assert delay == 0.0
    assert metrics.wrong_history_sends == 0
    assert metrics.stateful_duplicate_sends == 0
    assert metrics.logical_submits == 1
    assert metrics.local_game_moves == 2
    assert metrics.remote_history == [("golaxy", move_gtp[0], move_gtp[1])]


# ---------------------------------------------------------------------------
# Scenario 13: 20ms poller racing InProcessAdapter before _maybe_send_preview
# ---------------------------------------------------------------------------


def test_inprocess_poller_mid_frame_before_preview_commits_without_500ms_retry():
    """Real InProcessAdapter + 20ms poller race:
    If the poller dequeues ConfirmedMove (obs=k) while _maybe_send_preview / end-of-frame
    processing is still running after a prior motion frame (obs=k-1), worker.get_status()
    must already reflect obs=k (frame_usable=True, detected_board[row][col]==color) so
    the move commits immediately (delay == 0.0) without a false 500ms re-arm penalty.
    """
    metrics = AcceptanceMetrics()
    move_v = (13, 5)
    move_gtp = vision_to_gtp(*move_v)

    class MidFrameRaceGolaxyAdapter:
        is_connected = True

        async def submit_engine_move(self, game_id, col, row):
            metrics.record_remote_send("golaxy", col, row, expected_coords=move_gtp, is_stateful=False, move_slot=1)
            return PlatformMove(col=15, row=15, color="W", move_number=2, game_id=game_id)

        def rebuild_engine_moves(self, *args, **kwargs):
            pass

    env = _bind_real_pipeline(
        metrics,
        platform="golaxy",
        my_color="B",
        is_engine=True,
        adapter=MidFrameRaceGolaxyAdapter(),
        consistency_frames=2,
        fast_frames=2,
    )
    app, vision, worker, camera = env["app"], env["vision"], env["worker"], env["camera"]

    f_empty = _board_frame()
    f_move = _board_frame([(move_v[0], move_v[1], BLACK)])
    dets_move = [_det(move_v[0], move_v[1], BLACK, conf=0.92)]

    # Frames 1..3 settle voting and reach 1st sighting at obs=3
    evts_pre = _run_frames(
        worker,
        camera,
        [
            (f_empty, [], 1, 1, 1.0),
            (f_move, dets_move, 1, 2, 2.0),
            (f_move, dets_move, 1, 3, 3.0),
        ],
    )
    assert [e for e in evts_pre if isinstance(e, ConfirmedMove)] == []

    # Transient motion frame leaves status at frame_usable=False, reason='motion', obs=3
    worker._motion_is_stable = MagicMock(return_value=False)
    _run_frames(worker, camera, [(f_move, dets_move, 1, 4, 4.0)])
    worker._motion_is_stable = MagicMock(return_value=True)
    assert worker.get_status().frame_usable is False
    assert worker.get_status().frame_unusable_reason == "motion"
    assert worker.get_status().observation_seq == 3

    # Intercept _maybe_send_preview on the confirming frame (obs=4) to simulate
    # the 20ms poller running before end-of-frame _publish_status executes.
    mid_frame_results = []

    def _poller_during_preview(_warped, _detections=None):
        move_data = vision.get_confirmed_move()
        if move_data is not None:
            mid_status = worker.get_status()
            delay = asyncio.run(_handle_confirmed_move(app, vision, "s1", move_data, LOG))
            mid_frame_results.append((move_data, mid_status, delay))

    worker._maybe_send_preview = _poller_during_preview

    _run_frames(worker, camera, [(f_move, dets_move, 1, 5, 5.0)])

    assert len(mid_frame_results) == 1
    confirmed_move, mid_status, delay = mid_frame_results[0]
    assert confirmed_move.observation_seq == 4
    assert delay == 0.0
    assert mid_status is not None
    assert mid_status.observation_seq == confirmed_move.observation_seq
    assert mid_status.frame_usable is True
    assert mid_status.frame_unusable_reason == ""
    assert mid_status.detected_board is not None
    assert mid_status.detected_board[move_v[0]][move_v[1]] == BLACK
    assert metrics.wrong_history_sends == 0
    assert metrics.stateful_duplicate_sends == 0
    assert metrics.logical_submits == 1
    assert metrics.local_game_moves == 2
    assert metrics.remote_history == [("golaxy", move_gtp[0], move_gtp[1])]
