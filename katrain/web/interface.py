import logging
import time
import threading
import copy
from contextlib import contextmanager
from typing import Callable, NamedTuple, Optional

from katrain.web.kivy_compat import ensure_kivy

ensure_kivy()

from katrain.core.base_katrain import KaTrainBase
from katrain.core.constants import (
    AI_LADDER,
    MODE_ANALYZE,
    MODE_PLAY,
    OUTPUT_DEBUG,
    OUTPUT_ERROR,
    OUTPUT_INFO,
    STATUS_ERROR,
    PLAYING_NORMAL,
    PRIORITY_DEFAULT,
    PRIORITY_GAME_ANALYSIS,
    ADDITIONAL_MOVE_ORDER,
)
from katrain.core.engine import create_engine
from katrain.core.game import Game
from katrain.core.lang import i18n
from katrain.gui.theme import Theme
from katrain.web.core.game_end_rules import is_awaiting_count, scaled_count_min_moves
from katrain.web.models import EndgameConflict, GameEnd

# Configure standard logging
logging.basicConfig(level=logging.INFO)
logger = logging.getLogger("katrain_web")

#: 阶梯落子失败有两种,在玩家眼里长得一模一样:**暂时的**(引擎刚重启、一次查询丢了)和
#: **永久的**(这套部署的引擎根本服务不了这一档)。从前两种都走同一条单向闩 ——
#: `last_ladder_error` 置位后 `_do_update_state` 再也不重新触发 AI,引擎哪怕下一秒好了,
#: 这一局也永远不动一子。
#:
#: 这里是每次重试之前要等的秒数。**它有尽头**,因为闩本身不是多余的:
#: `_do_ai_move_and_broadcast` 的 finally 会调 `update_state()`,而那正好又回到重新触发
#: 那一段 —— 没有闩就是无限重生循环(见 tests/web_ui/test_ladder_injection.py 里那三条)。
#: 有了截止时刻,「不许立刻重来」和「永远不许重来」才分得开。
#: 排完这四次还不好(约 110 秒),那就是部署问题,再重试只是拿同一行 ERROR 刷日志。
LADDER_STALL_RETRY_SCHEDULE = (5.0, 15.0, 30.0, 60.0)


class NullEngine:
    def __init__(self):
        self.config = {"max_visits": 10, "fast_visits": 5}

    def require_ladder_capability(self, main_model, human_required):
        raise ValueError("No engine is available for ladder play")

    def ladder_extra_settings(self, native_settings, main_model):
        raise ValueError("No engine is available for ladder play")

    def on_new_game(self):
        return None

    def request_analysis(self, *_args, **_kwargs):
        return None

    def terminate_queries(self, *_args, **_kwargs):
        return None

    def stop_pondering(self):
        return None

    def shutdown(self, finish=False):
        return None


class _CommittedAIMove(NamedTuple):
    game: Game
    node: object
    sound_name: Optional[str]


class MockMoveTree:
    def __init__(self):
        self.insert_node = None

    def redraw(self):
        pass

    def redraw_tree_trigger(self):
        pass


class MockControls:
    def __init__(self, katrain):
        self.katrain = katrain
        self.move_tree = MockMoveTree()

    def set_status(self, message, level=OUTPUT_INFO, **_kwargs):
        self.katrain.log(message, level)


class WebGame(Game):
    #: r1:这一局在哪一手、以什么结果结束(`GameEnd`),不随游标变。只有两处写它,都在对局提交锁里:
    #: `WebKaTrain._commit_end_state` 与 `record_two_pass_end`。新开局 / 载入 SGF / `game/setup` 都会新建 WebGame,
    #: 事实自然清掉;载入棋谱再翻到双停终点不经过这两处,所以不会被当成「在这里下完的一局」。
    terminal: Optional[GameEnd] = None

    def ended_at(self, node) -> bool:
        """`node` 所在的局面线是否已经结束过:终局那一手就是 `node` 或它的祖先。

        翻回终局之前另开分支**不算** —— galaxy / ZenMode「悔棋后接着下」照旧可用(评审 r1 M2)。
        kiosk 要的「这一局结束了」认 `get_state()["terminal_result"]`,不认这里。"""
        terminal = self.terminal
        cursor = node
        while terminal is not None and cursor is not None:
            if cursor is terminal.node:
                return True
            cursor = cursor.parent
        return False

    def record_two_pass_end(self, node):
        """双停第二手落下时记终局事实;结果先是「终局」(`end_result`),分数由收尾补(Task 5)。

        **只由本地对局路径调**:`WebKaTrain._do_play(guard=True)` 与 `core/ai.py` 的 AI 提交段。`play` 本身不记 ——
        研究会话与跨平台网关的落子不带 guard,OGS 双停后进点目阶段还能恢复对局,记了就会把它冻住(评审 r1 m9)。"""
        with self.katrain.ai_ladder_commit_lock:
            if (
                node is self.current_node
                and node.is_pass
                and node.parent is not None
                and node.parent.is_pass
                and self.katrain.play_analyze_mode == MODE_PLAY
                and not node.end_state
                and not self.ended_at(node)
            ):
                self.terminal = GameEnd(self, node, self.end_result)
                if getattr(self.katrain, "pvp_lobby_human_session", False) is True:
                    self.katrain.pvp_lobby_awaiting_count = True

    def set_current_node(self, node):
        # r1:挪游标进对局提交锁。AI 在锁里核完「当前手仍是开算那一手」之后、`Game.play` 读 `current_node`
        # 之前,一次导航若能插进来,着法会落到别的节点上(S2)。`ai_ladder_commit_lock` 在
        # `WebKaTrain.__init__` 调 `super().__init__` 之前就赋值了(`:144`),构造期间调到这里锁也已经在。
        with self.katrain.ai_ladder_commit_lock:
            # Update timer for the *previous* node/player before switching
            if self.katrain and hasattr(self.katrain, "update_timer"):
                self.katrain.update_timer()

            prev_node = getattr(self, "current_node", None)
            blocked = self.insert_mode
            if not blocked:
                super().set_current_node(node)
                if (
                    self.current_node is not prev_node
                    and self.katrain
                    and getattr(self.katrain, "game", None) is self
                ):
                    self.katrain._record_board_mutation_locked()

            # Reset timer baseline for the *new* node/player
            if self.katrain and hasattr(self.katrain, "last_timer_update"):
                self.katrain.last_timer_update = time.time()
        # Game.set_current_node emits this refusal synchronously; keep it outside the commit lock.
        if blocked:
            self.katrain.controls.set_status(i18n._("finish inserting before navigating"), STATUS_ERROR)

    def analyze_all_nodes(self, *args, **kwargs):
        from katrain.web.core.paid_analysis import legacy_analysis_allowed

        if legacy_analysis_allowed(runtime=self.katrain):
            return super().analyze_all_nodes(*args, **kwargs)

    def undo(self, n_times=1, stop_on_mistake=None):
        with self.katrain.ai_ladder_commit_lock:
            prev_node = self.current_node
            was_insert = self.insert_mode
            super().undo(n_times=n_times, stop_on_mistake=stop_on_mistake)
            if (
                was_insert
                and self.current_node is not prev_node
                and self.katrain
                and getattr(self.katrain, "game", None) is self
            ):
                self.katrain._record_board_mutation_locked()

    def redo(self, n_times=1, stop_on_mistake=None):
        with self.katrain.ai_ladder_commit_lock:
            super().redo(n_times=n_times, stop_on_mistake=stop_on_mistake)

    def play(self, move, ignore_ko=False, analyze=True):
        # r1:整段进对局提交锁(RLock 可重入:`_do_play` 与 AI 提交段调到这里时已经拿着它)。
        with self.katrain.ai_ladder_commit_lock:
            # Update timer for the *previous* node/player before switching
            if self.katrain and hasattr(self.katrain, "update_timer"):
                self.katrain.update_timer()

            # R1: board-mode play suppresses the per-node auto eval (genmove still runs).
            if analyze and self.katrain and getattr(self.katrain, "should_suppress_auto_eval", None):
                if self.katrain.should_suppress_auto_eval():
                    analyze = False

            node = super().play(move, ignore_ko=ignore_ko, analyze=analyze)

            # Reset timer baseline for the *new* node/player
            if self.katrain and hasattr(self.katrain, "last_timer_update"):
                self.katrain.last_timer_update = time.time()

            if self.katrain and getattr(self.katrain, "game", None) is self:
                self.katrain._record_board_mutation_locked()

            return node


def resolve_ladder_rung(n):
    """Resolve a certified, available product level for per-game injection."""
    if n is None:
        return None
    from katrain.core.ladder import resolve_available_rung

    resolve_available_rung(n)
    return {"rung": n}


class WebKaTrain(KaTrainBase):
    """
    A headless version of KaTrain for the Web UI.
    """

    def __init__(self, force_package_config=False, debug_level=None, enable_engine=True, user_id=None, **kwargs):
        # Initialize attributes used in log() before super().__init__
        self.message_callback: Optional[Callable] = None
        self.enable_engine = enable_engine
        self.user_id = user_id
        self.account_user_id = None
        self.account_public_profiles = {}
        self.native_account_player_ids = {}
        self._account_name_game_eligible = False
        self._rank_owner_session_eligible = False
        self._rank_owner_game_eligible = False
        self.ai_lock = threading.Lock()
        self.ai_ladder_commit_lock = threading.RLock()
        self.state_seq = 0
        self.last_origin_client_id: Optional[str] = None
        self._origin_client_tls = threading.local()
        self._ai_move_pending = False
        self._broadcast_lock = threading.Lock()
        self._last_broadcast_time = 0.0
        self._pending_broadcast = False
        self._pending_post_broadcast = []

        # Initialize base without invoking Kivy-specifics that might break headless if possible.
        # KaTrainBase __init__ is relatively safe, mostly config and logging.
        super().__init__(force_package_config, debug_level, **kwargs)

        # Apply engine profile overrides based on KATRAIN_MODE
        self._apply_engine_profile()

        # Keep construction headless: importing KivyMD's MDApp creates a desktop window.
        self.engine = None
        self.update_state_callback: Optional[Callable] = None
        # N22:AI 后台线程写出新的终局事实(AI 跟停 / AI 认输)时调一次,参数是那个 `GameEnd`;SessionManager 装上。
        self.game_ended_callback: Optional[Callable[[GameEnd], None]] = None
        self.controls = MockControls(self)
        self.play_analyze_mode = MODE_PLAY
        # R1: kiosk (board mode) suppresses per-node auto eval during MODE_PLAY so the
        # single-threaded local engine only serves genmove. See should_suppress_auto_eval().
        from katrain.web.core.config import settings as _settings

        self.suppress_auto_eval = _settings.KATRAIN_MODE == "board"
        # 这个会话交付不交付分析结果（胜率/目差/候选点/领地/policy/逐手 score_loss）。
        # 无人认领的会话（未登录 `POST /api/session` 建出来的）为 False —— 见
        # `get_state` 末尾那段注释。`SessionManager.create_session` 按 user_id 设它。
        self.deliver_analysis = True
        # R3/R5: rated games forbid ALL analysis (anti-cheat). game_type defaults to
        # "free"; rated/ranked games disable every analysis action at the dispatch
        # chokepoint (see __call__) and via analysis_allowed.
        self.game_type = "free"
        # G1/G2 (kiosk-golaxy-physical-play): single source of truth marking which
        # color (B/W) is the remote engine opponent in an active platform engine-play
        # game (Golaxy 人机). None for research/local/non-engine games. Set by
        # PlatformManager.start_engine_game via the edit_game action; read by the LED
        # orchestrator and the frontend off get_state(). Hangs off the interface (not
        # a Player) so it is immune to player-side mutation and survives later
        # edit_game calls that don't mention it.
        self.platform_engine_color = None
        self.platform_player_ranks = {}
        # Task 4: per-game ladder rung, injected (non-persisted) via POST /api/new-game
        # ladder_rung=N. None until a caller explicitly sets it via _do_new_game; reset to
        # None by every _do_new_game call that doesn't pass one (see resolve_ladder_rung).
        # `_do_ai_move` fails closed (no move) if an ai:ladder player finds this None.
        self.ladder_rung = None
        self.frozen_ladder_recipe = None
        # Set when a LadderUnavailable failure suppresses a move; cleared on the next
        # successful AI move or new game. Surfaced via get_state() for the frontend.
        self.last_ladder_error = False
        # 配套的重试状态,见 LADDER_STALL_RETRY_SCHEDULE。`_ladder_retry_at` 是「在这一刻
        # 之前不许重新触发」;为 0 表示排期已用尽,这一局就此闩死。
        self._ladder_retry_timer = None
        self._ladder_retry_attempt = 0
        self._ladder_retry_at = 0.0
        self.ai_ladder_remote_ended = False
        # R6: optional second engine for analysis/review (remote strong engine on kiosk).
        # None until start(); analysis_engine() falls back to self.engine.
        self.analysis_engine_instance = None
        self.pondering = False
        self.timer_paused = True
        self.local_geometry_paused = False
        self.local_geometry_pause_epoch = 0
        self.local_confirmation_in_progress = False
        self.local_confirmation_state = {"status": "idle", "reason": None, "points": []}
        # A18:这一局的时限是不是**开局设置**写的(`/api/game/setup`、升降级 `/start` 都经 update_config("timer/…"))。
        # 没写过的局(星阵人机、大厅房间)继承 config.json 默认时限且不暂停,前端不许把它当计时局。
        self.timer_configured = False
        # Fan 2026-09-20:「我要看到电子棋盘再开始计时」。
        # 一局被创建的时刻和它**可以下第一手**的时刻不是同一刻:RK3562 实测那一局
        # 10:36:10 建局、10:37:19 视觉才绑上 —— 中间 69 秒全记在人类头上,而那段时间里
        # 用户还在标定屏、碰都碰不到棋盘。`timer_paused` 不能拿来干这件事:它是用户可见的
        # 「暂停」,会在状态里报出去、还有开关端点。所以另立一个只进不出的起步闩。
        self.clock_started = False
        self.last_timer_update = time.time()
        self.main_time_used_by_player = {"B": 0, "W": 0}
        self.show_children = False
        self.show_dots = False
        self.show_hints = False
        self.show_policy = False
        self.show_ownership = False
        self.show_move_numbers = False
        self.show_coordinates = True
        self.zen_mode = False
        self.preview_pv = []
        self.active_game_timer = copy.deepcopy(self.config("timer"))
        # Existing box configs predate the web countdown and have no `sound`
        # key. Keep their historical audible default instead of exposing
        # `undefined` to clients that correctly require an explicit boolean.
        self.active_game_timer.setdefault("sound", True)

        # Initialize language from config
        from katrain.web.core.config import settings

        lang = self.config("general/lang") or self.config("general/language") or settings.DEFAULT_LANG

        # Force update default language if config is 'en' but system default is set to something else (e.g. 'cn')
        # This fixes the issue where existing user configs with 'en' prevent the new default from applying
        if lang == "en" and settings.DEFAULT_LANG != "en":
            self.log(f"Updating default language from 'en' to '{settings.DEFAULT_LANG}'", OUTPUT_INFO)
            lang = settings.DEFAULT_LANG

        # Actually switch the global i18n context to this instance's language
        i18n.switch_lang(lang)

    def _apply_engine_profile(self):
        """Merge engine_profiles overrides for the current KATRAIN_MODE."""
        try:
            from katrain.web.core.config import settings

            mode = settings.KATRAIN_MODE
        except ImportError:
            return
        profiles = self._config.get("engine_profiles", {})
        profile = profiles.get(mode)
        if profile and isinstance(profile, dict):
            self._config.get("engine", {}).update(profile)
            self.log(f"Applied engine profile '{mode}': {profile}", OUTPUT_INFO)

    def should_suppress_auto_eval(self):
        """R1: in board (kiosk) mode, suppress automatic per-node eval while playing.

        Only MODE_PLAY on a board terminal is suppressed — review/research (MODE_ANALYZE)
        and server (galaxy) mode keep their analysis behaviour. Explicit, user-triggered
        analysis (paid analysis, on-demand nav) goes through separate paths and is unaffected.
        """
        from katrain.web.core.paid_analysis import legacy_analysis_allowed

        return not legacy_analysis_allowed(runtime=self) or (
            getattr(self, "suppress_auto_eval", False) and self.play_analyze_mode == MODE_PLAY
        )

    #: Every value that may appear in `user_games.game_type`, and what it means.
    #: This tuple is the whole vocabulary -- there is no other place that decides
    #: what a game "counts as".
    #:
    #:   free              自由对弈 (AI or human). Analysis allowed, nothing scored.
    #:   ai_ladder_ranked  升降级对弈 against the 41-tier ladder. Server-issued by
    #:                     POST /api/ladder/start-game. THE ONLY type that moves a rank.
    #:   rated             人人排位 (matchmaking). Anti-cheat only: since the ladder
    #:                     became the single rank, human-vs-human results move nothing.
    #:   ranked            kiosk AI 排位 (the legacy 拟人 flow). Anti-cheat only; it
    #:                     never fed a rank, and still does not. Kept because rows
    #:                     already exist with this value and the kiosk report card
    #:                     labels off it.
    #:   pvp_local         同板双人 on one kiosk.
    #:   pvp_online        远端平台在线对弈，平台裁定胜负，局中不得分析。
    GAME_TYPES = ("free", "ai_ladder_ranked", "rated", "ranked", "pvp_local", "pvp_online")

    #: Games where analysis during play would be cheating, so every analysis action
    #: is refused at the dispatch chokepoint and /api/undo returns 403.
    SCORING_GAME_TYPES = ("rated", "ranked", "ai_ladder_ranked", "pvp_online")

    #: Games whose result moves the player's rank. Exactly one, by design: the user's
    #: rank is defined as "what your 升降级对弈 games against the AI say it is", so
    #: adding a second entry here would silently create a second rank system again.
    RANK_MOVING_GAME_TYPES = ("ai_ladder_ranked",)

    @property
    def analysis_allowed(self):
        """R3/R5: games that move a rank forbid ALL analysis (anti-cheat). Free games allow it."""
        return getattr(self, "game_type", "free") not in self.SCORING_GAME_TYPES

    def count_min_moves(self) -> int:
        """配置以 19 路为基准，小棋盘按交叉点数缩放数子门槛。"""
        configured = self.config("game/count_min_moves", 100)
        if not self.game:
            return configured
        return scaled_count_min_moves(configured, self.game.board_size[0])

    #: 数子 / 双停终局时服务端自己补一次形势分析,最多等这么久(秒)。
    ENSURE_SCORE_TIMEOUT_S = 15.0

    def ensure_current_score(self, timeout_s: Optional[float] = None, node=None) -> Optional[float]:
        """`node`(缺省为当前手)的目差(`scoreLead`,正数黑领先);没有就补一次快速分析并**同步等它算完**。

        盒上逐手分析是关的(`should_suppress_auto_eval`),当前手常常没有分数;从前数子全靠前端「图表」开关每手补一次,
        游客、关了开关、分析没回来就点,一律 400(A12)。这里让判胜负不再依赖前端开关。

        · `node`:数子 / 双停收尾在 await **之前**捕获的那一手(r1 C2 / C4)。等分析的这几秒里人可能悔棋 / 导航,
          补的必须是开始数子的那一手,不是游标此刻那一手。
        · 只给允许分析的局补(`analysis_allowed`):升降级局原样返回已有值(通常是 None)——
          升降级终局怎么判目等 Fan 拍板(PRD §4 A12-R)。
        · 不走 `__call__` 的 ANALYSIS_ACTIONS 闸:这不是交付给玩家看的分析,是判胜负用的内部量;上一条就是它的闸。
        · 阻塞调用,**不许在事件循环线程里直接调**,也**不许持对局提交锁调** —— 服务端用 `asyncio.to_thread`。
        """
        timeout_s = self.ENSURE_SCORE_TIMEOUT_S if timeout_s is None else timeout_s
        if not self.game:
            return None
        node = self.game.current_node if node is None else node
        if node.analysis_complete and node.score is not None:
            return node.score
        if not self.analysis_allowed:
            return node.score
        try:
            engine = self.analysis_engine()
        except Exception:
            engine = self.engine
        if engine is None or isinstance(engine, NullEngine):
            return node.score
        if not node.analysis_exists:
            node.analyze(engine, analyze_fast=True)
        deadline = time.monotonic() + timeout_s
        while not node.analysis_complete and time.monotonic() < deadline:
            time.sleep(0.1)
        return node.score

    def analysis_engine(self):
        """R6: engine used for analysis/review. The remote strong engine when configured
        (kiosk), otherwise the play engine. Always returns a usable engine."""
        return getattr(self, "analysis_engine_instance", None) or self.engine

    def _init_analysis_engine(self):
        """Create a second engine for analysis (领地/图表/支招) if a remote URL is configured.

        The URL comes from engine/remote_url (config.json) or, failing that, the
        CLOUD_KATAGO_URL env (settings) — so setting CLOUD_KATAGO_URL alone routes analysis
        to the strong cloud GPU while play/genmove stays on the local engine (Wave B #4). No
        billing/gating here — routing is purely by URL presence + health.

        Health-gated: create_engine silently falls back to a LOCAL engine when the remote is
        unreachable (engine.py — flips backend to 'local', returns a KataGoEngine). We keep
        the result ONLY if it is actually the HTTP (remote) engine; otherwise we discard it so
        analysis_engine() returns the working local PLAY engine, never a second/dead subprocess
        on the SBC."""
        from katrain.core.engine import KataGoHttpEngine
        from katrain.web.core.config import settings

        self.analysis_engine_instance = None
        remote_url = self.config("engine/remote_url") or settings.CLOUD_KATAGO_URL
        if not remote_url:
            return
        try:
            engine_cfg = dict(self.config("engine") or {})
            remote_cfg = {
                **engine_cfg,
                "backend": "http",
                "http_url": remote_url,
                "http_analyze_path": self.config("engine/remote_analyze_path")
                or engine_cfg.get("http_analyze_path", "/analyze"),
                "http_health_path": self.config("engine/remote_health_path")
                or engine_cfg.get("http_health_path", "/health"),
                "http_has_human_model": self.config(
                    "engine/remote_has_human_model", engine_cfg.get("http_has_human_model", False)
                ),
            }
            engine = create_engine(self, remote_cfg)
            if isinstance(engine, KataGoHttpEngine):
                self.analysis_engine_instance = engine
                self.log(f"Analysis engine configured: {remote_url}", OUTPUT_INFO)
            else:
                # Health check failed and create_engine fell back to a local engine — discard
                # it (shut down any subprocess) so analysis_engine() uses the local PLAY engine.
                try:
                    engine.shutdown(finish=False)
                except Exception:
                    pass
                self.log(
                    f"Cloud analysis engine unreachable ({remote_url}); analysis uses local play engine",
                    OUTPUT_ERROR,
                )
        except Exception as exc:
            self.log(f"Remote analysis engine unavailable ({exc}); using local for analysis", OUTPUT_ERROR)
            self.analysis_engine_instance = None

    def start(self, game_type="free", skip_initial_analysis=False):
        """Initializes the engine and starts a new game."""
        if self.engine:
            return

        # Load trainer config
        # In KaTrainGui, this is self.board_gui.trainer_config = self.config("trainer")
        # We might need to store this locally or pass it to whatever needs it.
        # For now, we assume the engine uses self.config directly where needed,
        # or we might need to mock board_gui if it's deeply integrated.
        # Checking KataGoEngine: it takes (katrain, config).
        # It calls katrain.log, katrain("engine_recovery_popup"), etc.

        if self.enable_engine:
            try:
                self.engine = create_engine(self, self.config("engine"))
            except Exception as exc:
                self.log(f"Engine startup failed, falling back to NullEngine: {exc}", OUTPUT_ERROR)
                self.engine = NullEngine()
        else:
            self.engine = NullEngine()

        # R6: optional remote analysis engine (no-op unless engine/remote_url is set)
        self._init_analysis_engine()

        # Start a new game
        self._do_new_game(game_type=game_type, skip_initial_analysis=skip_initial_analysis)

    def log(self, message, level=OUTPUT_INFO):
        """Redirect logs to Python logger."""
        if isinstance(message, dict):
            # Avoid dumping raw analysis JSON to the status bar
            if "moveInfos" in message or "rootInfo" in message:
                return
            message = str(message)
        else:
            message = str(message)

        if level == OUTPUT_ERROR:
            logger.error(message)
        elif level == OUTPUT_DEBUG:
            logger.debug(message)
        else:
            logger.info(message)

        # AI diagnostics contain policy, PV and evaluations. They remain server logs.
        from katrain.web.core.paid_analysis import legacy_analysis_allowed

        if self.message_callback and legacy_analysis_allowed(runtime=self):
            self.message_callback("log", {"message": message, "level": level})

    def _ladder_rank_display(self, p):
        """User-facing 段位 string for the local 棋力阶梯 AI, computed from the injected rung.
        None for every other player. calculated_rank stays None (JSON-safe); this rides its own field.

        The `p.ai` guard matters (codex round 1): /api/player supports partial updates where only
        `player_type` changes (models.py), and Player.update() preserves the omitted `player_subtype`.
        Flipping a ladder seat to human while the game's rung is still set would otherwise stamp a
        human with the ladder 段位. Require BOTH the AI player_type AND the ladder subtype."""
        if p.ai and p.player_subtype == AI_LADDER:
            rung_info = getattr(self, "ladder_rung", None)
            if rung_info:
                frozen = getattr(self, "frozen_ladder_recipe", None)
                if frozen is not None:
                    return frozen.rank_name
                from katrain.core.ladder import get_level

                return get_level(rung_info["rung"]).rank_name
        return None

    def _rank_owner(self):
        """Only identify the account's seat; its fresh grade is fetched separately."""
        account_id = self.account_user_id
        if (
            type(account_id) is not int
            or account_id <= 0
            or not self._rank_owner_session_eligible
            or not self._rank_owner_game_eligible
            or self.game_type not in ("free", "ranked", "ai_ladder_ranked")
            or any(
                getattr(self, marker, None) is not None
                for marker in ("platform_engine_color", "platform_my_color", "platform_phase")
            )
            or self.platform_player_ranks
        ):
            return None
        humans = [color for color, player in self.players_info.items() if player.human]
        ais = [color for color, player in self.players_info.items() if player.ai]
        if len(humans) == len(ais) == 1 and humans[0] != ais[0]:
            return {"user_id": account_id, "color": humans[0]}
        return None

    def _account_player_display(self):
        """Presentation metadata follows native seat IDs, never an SGF/platform nickname."""
        if (
            not self._account_name_game_eligible
            or self.game_type not in ("free", "ranked", "rated", "ai_ladder_ranked", "pvp_lobby")
            or any(
                getattr(self, marker, None) is not None
                for marker in ("platform_engine_color", "platform_my_color", "platform_phase")
            )
            or self.platform_player_ranks
        ):
            return {}
        seats = dict(self.native_account_player_ids)
        owner = self._rank_owner()
        if owner:
            seats[owner["color"]] = owner["user_id"]
        return {
            color: {"user_id": user_id, "public_username": self.account_public_profiles.get(user_id)}
            for color, user_id in seats.items()
            if type(user_id) is int and user_id > 0
        }

    @contextmanager
    def origin_client_scope(self, client_id: Optional[str]):
        prev = getattr(self._origin_client_tls, "client_id", None)
        self._origin_client_tls.client_id = client_id
        try:
            yield
        finally:
            self._origin_client_tls.client_id = prev

    def _record_board_mutation_locked(self) -> int:
        with self.ai_ladder_commit_lock:
            self.state_seq += 1
            self.last_origin_client_id = getattr(self._origin_client_tls, "client_id", None)
            return self.state_seq

    def get_state(self):
        """Returns a JSON-serializable representation of the current game state.

        末尾按 `deliver_analysis` 决定要不要把分析结果交出去。这里是**唯一的**交付口子：
        `/api/state`、每个改动状态的端点的返回体、以及 WS 的 `game_update` 广播
        （`SessionManager._on_state`）读的都是这一个函数的产物，所以闸建在这里就够，
        不必在十几个端点上各挡一次（那种挡法漏一处就等于没挡）。

        为什么无人认领的会话不交付：未登录就能拿到引擎的胜率与最佳点，等于给
        `/api/analysis/*`、`/api/v1/hint`（两者至今都要求登录）开了一扇不需要账号的后门；
        更重的是它绕过了升降级期间禁止分析那道反作弊闸 —— 一个正在下升降级对局的人，
        开一个不带凭据的窗口、把当前局面按手顺摆出来，就能看到引擎的最佳点。
        **分析照常在服务端跑**（AI 走子要用：PolicyStrategy 一族靠 `wait_for_analysis`
        等的就是节点上这份分析，关掉生成会让 AI 永远不落子），只是不交付给调用方。
        """
        with self.ai_ladder_commit_lock:
            return self._get_state_locked()

    def _get_state_locked(self):
        if not self.game:
            return {"error": "No game active"}

        self.update_timer()
        cn = self.game.current_node
        last_move = cn.move.coords if cn.move else None

        # Get history: full main line from root, with current node's position marked
        # 1. Walk from current node to root to get the path up
        path_to_root = []
        node = cn
        while node:
            path_to_root.append(node)
            node = node.parent
        path_to_root.reverse()

        # 2. Continue from current node down the main line (first child)
        continuation = []
        node = cn.children[0] if cn.children else None
        while node:
            continuation.append(node)
            node = node.children[0] if node.children else None

        # 3. Full main line = path_to_root + continuation
        nodes = path_to_root + continuation
        current_node_index = len(path_to_root) - 1

        history = []
        for node in nodes:
            # `move` / `player` 是**主线着法本身**,不是分析结果 —— 所以不受 analysis_exists 影响。
            # 加它们是因为前端此前拼不出棋谱:`history` 只有 node_id/score/winrate(没坐标),
            # 而 `stones` 虽有 move_number 却**不含被提掉的子** —— 拿它拼出来的棋谱会缺手。
            # 这个循环本来就在遍历主线的每个 GameNode,坐标就在手边。
            #   move   = GTP 坐标("Q16");虚手是 "pass"(Move.gtp() 的口径);根节点 None
            #   player = "B" / "W";根节点 None
            move = node.move
            history.append(
                {
                    "node_id": id(node),
                    "score": node.score if node.analysis_exists else None,
                    "winrate": node.winrate if node.analysis_exists else None,
                    "move": move.gtp() if move else None,
                    "player": move.player if move else None,
                }
            )

        # Format stones with evaluation and move numbers
        stones_with_eval = []
        # To get evaluation and move number for each stone, we map coordinates to nodes in path to current.
        coord_to_info = {}
        for idx, h_node in enumerate(path_to_root):
            if h_node.move and h_node.move.coords:
                coord_to_info[h_node.move.coords] = {"score_loss": h_node.points_lost, "move_number": idx}

        for move in self.game.stones:
            player, coords = move.player, move.coords
            info = coord_to_info.get(tuple(coords), {})
            score_loss = info.get("score_loss")
            move_number = info.get("move_number")
            stones_with_eval.append([player, list(coords) if coords else None, score_loss, move_number])

        # Format analysis data for the frontend
        analysis = None
        if cn.analysis and cn.analysis.get("root"):
            root = cn.analysis["root"]
            moves = []
            from katrain.core.sgf_parser import Move

            # Use candidate_moves which contains calculated pointsLost and accurate metrics
            for move_info in cn.candidate_moves:
                gtp = move_info["move"]
                try:
                    m = Move.from_gtp(gtp)
                    moves.append(
                        {
                            **move_info,
                            "move": gtp,
                            "coords": list(m.coords) if m.coords else None,
                            "scoreLoss": move_info.get("pointsLost", 0),
                            "winrate": move_info.get("winrate", 0),
                            "visits": move_info.get("visits", 0),
                            "psv": move_info.get("playSelectionValue", 0),
                        }
                    )
                except Exception:
                    pass
            # Filter out pure back-propagated entries (order=999, not in KataGo's original candidates)
            from katrain.core.constants import ADDITIONAL_MOVE_ORDER

            moves = [m for m in moves if m.get("order", ADDITIONAL_MOVE_ORDER) < ADDITIONAL_MOVE_ORDER]
            # Don't re-sort: candidate_moves already returns in KataGo's order (order, pointsLost)

            from katrain.core.utils import var_to_grid

            sz = self.game.board_size
            ownership_grid = None
            if cn.analysis.get("ownership"):
                ownership_grid = var_to_grid(cn.analysis["ownership"], sz)

            policy_grid = None
            if cn.analysis.get("policy"):
                policy_grid = var_to_grid(cn.analysis["policy"][:-1], sz)  # exclude pass

            analysis = {
                "winrate": root.get("winrate", 0.5),
                "score": root.get("scoreLead", 0),
                "visits": root.get("visits", 0),
                "moves": moves,
                "ownership": ownership_grid,
                "policy": policy_grid,
            }

        state = {
            "game_id": self.game.game_id,
            "seq": getattr(self, "state_seq", 0),
            "origin_client_id": getattr(self, "last_origin_client_id", None),
            "board_size": list(self.game.board_size),
            "komi": self.game.komi,
            "handicap": int(self.game.root.handicap or 0),
            "ruleset": cn.ruleset,
            "current_node_id": id(cn),
            "current_node_index": current_node_index,
            "history": history,
            "player_to_move": cn.next_player,
            "stones": stones_with_eval,
            "last_move": list(last_move) if last_move else None,
            "prisoner_count": self.game.prisoner_count,
            "note": cn.note,
            "commentary": cn.comment(
                details=self.play_analyze_mode == MODE_ANALYZE or not self.config("trainer/lock_ai"), interactive=True
            ),
            "analysis": analysis,
            "is_root": cn.is_root,
            "is_pass": cn.is_pass,
            "end_result": self.game.end_result,
            # r1 S1:「这一局结束过没有」—— 对局级的终局事实,翻手看棋不会让它变回 None(`end_result` 读的是游标)。
            # kiosk 据此冻结对局屏;galaxy 不读它。
            "terminal_result": self.game.terminal.result if self.game.terminal is not None else None,
            "children": [
                [c.move.player, list(c.move.coords) if c.move.coords else None] for c in cn.children if c.move
            ],
            "ghost_stones": [
                [c.move.player, list(c.move.coords) if c.move.coords else None] for c in cn.children if c.move
            ]
            + self.preview_pv,
            "players_info": {
                bw: {
                    "player_type": p.player_type,
                    "player_subtype": p.player_subtype,
                    "name": p.name,
                    **self._account_player_display().get(bw, {}),
                    "calculated_rank": p.calculated_rank,
                    "rank_display": self._ladder_rank_display(p),
                    "periods_used": p.periods_used,
                    "main_time_used": self.main_time_used_by_player.get(bw, 0),
                }
                for bw, p in self.players_info.items()
            },
            "play_analyze_mode": self.play_analyze_mode,
            "insert_mode": getattr(self.game, "insert_mode", False),
            "pondering": self.pondering,
            "language": i18n.lang,
            "available_languages": ["cn", "de", "en", "es", "fr", "jp", "ko", "ru", "tr", "tw", "ua"],
            "theme": self.config("trainer/theme"),
            "available_themes": list(Theme.EVAL_COLORS.keys()),
            "eval_colors": Theme.EVAL_COLORS[self.config("trainer/theme")],
            "trainer_settings": {
                **self.config("trainer"),
                "fast_visits": self.config("engine/fast_visits"),
                "max_visits": self.config("engine/max_visits"),
            },
            "timer": {
                "paused": self.timer_paused
                or self.local_geometry_paused
                or self.local_confirmation_in_progress
                or (self.game_type == "pvp_local" and not self.clock_started),
                "main_time_used": self.main_time_used_by_player.get(cn.next_player, 0),
                "current_node_time_used": cn.time_used,
                "next_player_periods_used": self.next_player_info.periods_used,
                "settings": self.active_game_timer,
                "configured": bool(getattr(self, "timer_configured", False)),
            },
            "ui_state": {
                "show_children": self.show_children,
                "show_dots": self.show_dots,
                "show_hints": self.show_hints,
                "show_policy": self.show_policy,
                "show_ownership": self.show_ownership,
                "show_move_numbers": self.show_move_numbers,
                "show_coordinates": self.show_coordinates,
                "zen_mode": self.zen_mode,
            },
            "engine": getattr(self, "last_engine", None),
            "count_min_moves": self.count_min_moves(),
            # 盒上模式双方各停一手、还没数子。为真时 `end_result` 照样非空（"终局"，或分析到了之后
            # 的 "B+3.0?" 估计串），前端要以这一位为准去数子，而不是把 end_result 当成终局结果。
            "awaiting_count": is_awaiting_count(self) or bool(getattr(self, "pvp_lobby_awaiting_count", False)),
            "local_confirmation": {
                "enabled": self.game_type == "pvp_local",
                **self.local_confirmation_state,
            },
            "degraded": bool(getattr(self, "pvp_lobby_degraded", False)),
            "game_type": getattr(self, "game_type", "free"),
            "platform_engine_color": getattr(self, "platform_engine_color", None),
            "platform_player_ranks": dict(self.platform_player_ranks),
            "rank_owner": self._rank_owner(),
            "platform_my_color": getattr(self, "platform_my_color", None),
            "platform_phase": getattr(
                getattr(self, "platform_phase", None), "value", getattr(self, "platform_phase", None)
            ),
            "analysis_allowed": self.analysis_allowed and not getattr(self, "pvp_bot_session", False),
            # 与 `analysis_allowed` 是两件事，别合并：
            #   analysis_allowed   = 这一局允不允许分析（升降级反作弊，服务端连算都不算）
            #   analysis_delivered = 算了，但交不交给你（无人认领的会话拿不到）
            # UI 靠它把三个分析键置灰并说明「登录后可用」，而不是留着一个点了没反应的键。
            # **前端不许自己按 isAuthenticated 推**：决定交不交付的是「这个会话有没有主人」，
            # 而一个登录用户照样可能打开一个无主会话（拿到了游客的链接）。
            "analysis_delivered": bool(getattr(self, "deliver_analysis", True)),
            "last_ladder_error": getattr(self, "last_ladder_error", False),
        }
        if getattr(self, "game_type", None) == "pvp_online":
            # Core Go rules call two consecutive passes "game end". OGS instead
            # enters stone removal and may return to play. Only a remote result
            # committed as a terminal fact is an online game's final result.
            remote_result = self.game.terminal.result if self.game.terminal is not None else None
            state["end_result"] = remote_result
            state["terminal_result"] = remote_result
            state["awaiting_count"] = False
        from katrain.web.core.billing_input import canonical_analysis_input
        from katrain.web.core.paid_analysis import current_position_sgf, legacy_analysis_allowed, strip_private_analysis

        # The opaque key and visible board come from this same AI-commit snapshot.
        # Unsupported/overlong positions still have a usable game state.
        try:
            state["expected_position_key"] = canonical_analysis_input(current_position_sgf(self), "position", "normal")[
                "fingerprint"
            ]
        except ValueError:
            state["expected_position_key"] = None

        if not legacy_analysis_allowed(runtime=self):
            return strip_private_analysis(state)
        if not getattr(self, "deliver_analysis", True):
            state["analysis"] = None
            state["commentary"] = ""
            state["history"] = [{**h, "score": None, "winrate": None} for h in state["history"]]
            # `stones` 每项是 [player, coords, score_loss, move_number]，第三格是逐手失分。
            state["stones"] = [
                [player, coords, None, move_number] for player, coords, _, move_number in state["stones"]
            ]
        return state

    def _do_new_game(
        self,
        move_tree=None,
        analyze_fast=False,
        sgf_filename=None,
        size=None,
        handicap=None,
        komi=None,
        rules=None,
        skip_initial_analysis=False,
        game_type=None,
        ladder_rung=None,
        frozen_ladder_recipe=None,
    ):
        # Task 4 concurrency invariant: the background AI thread (_do_ai_move) holds
        # ai_lock for the full duration of a move generation and reads self.game/
        # self.ladder_rung only via a local snapshot taken under that same lock. So the
        # game/rung/engine-color state swap below MUST also run under ai_lock -- otherwise
        # a REST-driven new game could replace self.game (or clear/replace self.ladder_rung)
        # while a generation is mid-flight, corrupting which game the move lands on or which
        # strength it was certified at. _do_new_game is only ever invoked from the request
        # thread (REST handlers / __call__ dispatch) or from start(), never from within the
        # AI thread itself, so acquiring ai_lock here cannot self-deadlock.
        # Serialize game replacement with bound-board snapshots and move commit guards.
        with self.ai_lock, self.ai_ladder_commit_lock:
            # R3/R5: remember whether this game permits analysis (rated/ranked => forbidden).
            # Same fail-closed lifecycle rule as ladder_rung below: a new game that does
            # not declare a type IS a free game. Without the reset, POST /api/new-game on
            # a session that just finished a 升降级对弈 game inherits ai_ladder_ranked, so
            # a casual game against a hand-picked weak AI would be stored as a rated one
            # and settled into the promotion ledger.
            self.game_type = game_type if game_type is not None else "free"
            self._account_name_game_eligible = move_tree is None and not sgf_filename
            self._rank_owner_game_eligible = (
                self._rank_owner_session_eligible and move_tree is None and not sgf_filename
            )
            self.local_confirmation_in_progress = False
            self.local_geometry_paused = False
            self.local_geometry_pause_epoch = 0
            self.local_confirmation_state = {"status": "idle", "reason": None, "points": []}
            # G1/G2: a brand new game is never engine-controlled until a platform explicitly
            # says otherwise (via edit_game's platform_engine_color kwarg). Without this reset,
            # a session that finishes an engine game and then starts a plain local game (same
            # WebKaTrain instance, e.g. POST /api/new-game) would retain the stale engine color,
            # making the LED orchestrator (Task 2) treat a purely local game as engine-controlled.
            self.platform_engine_color = None
            self.platform_my_color = None
            self.platform_phase = None
            self.platform_player_ranks = {}
            # Task 4: fail-closed lifecycle reset. A brand new game is never a ladder game
            # until the caller explicitly injects a rung (POST /api/new-game ladder_rung=...).
            # Any new-game / load_sgf call that omits it (including a plain reset) clears a
            # leftover rung from a previous game, so a stale ai:ladder player then fails
            # closed in _do_ai_move rather than silently continuing at the old strength.
            self.ladder_rung = resolve_ladder_rung(ladder_rung)
            if frozen_ladder_recipe is not None:
                if self.ladder_rung is None or frozen_ladder_recipe.rung != self.ladder_rung["rung"]:
                    raise ValueError("frozen ladder recipe does not match injected rung")
            self.frozen_ladder_recipe = frozen_ladder_recipe
            self.last_ladder_error = False
            self._reset_ladder_stall_retry()
            with self.ai_ladder_commit_lock:
                self.ai_ladder_remote_ended = False
            if self.engine:
                self.engine.on_new_game()

            self.active_game_timer = copy.deepcopy(self.config("timer"))
            self.active_game_timer.setdefault("sound", True)

            # Update global config for persistence of defaults
            if size:
                self.update_config("game/size", size)
            if handicap is not None:
                self.update_config("game/handicap", handicap)
            if komi is not None:
                self.update_config("game/komi", komi)
            if rules:
                self.update_config("game/rules", rules)

            game_properties = {}
            if size:
                game_properties["SZ"] = size
            if handicap is not None:  # Note: 0 is falsy, check if not None
                game_properties["HA"] = handicap
            if komi is not None:
                game_properties["KM"] = komi
            if rules:
                game_properties["RU"] = rules

            self.game = WebGame(
                self,
                self.engine,
                move_tree=move_tree,
                analyze_fast=analyze_fast or not move_tree,
                sgf_filename=sgf_filename,
                game_properties=game_properties,
                user_id=self.user_id,
                skip_initial_analysis=skip_initial_analysis
                or self.should_suppress_auto_eval()
                or not self.analysis_allowed,
            )

            # Ensure handicap stones are placed if handicap is set
            if handicap and handicap >= 2:
                self.game.root.place_handicap_stones(handicap)
                # place_handicap_stones only mutates the SGF "AB" property -- it never
                # touches game.board/chains, which back both LED setup guidance and move
                # legality. Recompute now rather than relying on a later set_current_node
                # (board mode suppresses the auto-analysis call that would otherwise do it).
                self.game._calculate_groups()

            # Reset timer state for new game
            self.timer_paused = self.config("timer/paused")
            self.clock_started = False  # 新的一局重新等「棋盘可用」;见 __init__ 那段说明
            self.last_timer_update = time.time()
            self.main_time_used_by_player = {"B": 0, "W": 0}

            # Save names before reset if they were set (e.g. by API call just before this)
            saved_names = {bw: p.name for bw, p in self.players_info.items()}
            self.reset_players()  # Resets periods_used
            for bw, name in saved_names.items():
                if name:
                    self.players_info[bw].name = name

            # Update player info based on game settings
            for bw, player_info in self.players_info.items():
                player_info.sgf_rank = self.game.root.get_property(bw + "R")
                player_info.calculated_rank = None
                self.update_player(bw, player_type=player_info.player_type, player_subtype=player_info.player_subtype)

            self._record_board_mutation_locked()

        # A source change must immediately replace cached last_state, especially
        # when loading someone else's SGF into an existing private play session.
        self.update_state(_force=True)

    def _do_edit_game(
        self, size=None, handicap=None, komi=None, rules=None, platform_engine_color=None, platform_player_ranks=None
    ):
        changed = False
        with self.ai_ladder_commit_lock:
            # G1/G2: set independently of the board-config `changed` gate below, and only
            # when explicitly provided, so a later plain edit_game call (e.g. a board-size
            # tweak) never clears a previously-set value (M6 persistence).
            if platform_engine_color is not None:
                self.platform_engine_color = platform_engine_color
            if platform_player_ranks is not None:
                self.platform_player_ranks = dict(platform_player_ranks)

            if size and list(self.game.board_size) != [size, size]:
                self.game.root.set_property("SZ", size)
                self.update_config("game/size", size)
                changed = True
            if handicap is not None and self.game.root.handicap != handicap:
                self.game.root.set_property("HA", handicap)
                self.game.root.place_handicap_stones(handicap)
                # See the matching comment in _do_new_game: place_handicap_stones is a
                # pure SGF-property mutation and never recomputes game.board/chains.
                self.game._calculate_groups()
                self.update_config("game/handicap", handicap)
                changed = True
            if komi is not None and self.game.root.komi != komi:
                self.game.root.set_property("KM", komi)
                self.update_config("game/komi", komi)
                changed = True
            if rules and self.game.root.ruleset != rules:
                self.game.root.set_property("RU", rules)
                self.update_config("game/rules", rules)
                changed = True

            if changed:
                self._record_board_mutation_locked()

        if changed:
            if self.engine:
                self.engine.on_new_game()
            if not self.should_suppress_auto_eval():
                self.game.analyze_all_nodes(analyze_fast=True)
            self.update_state()
        elif platform_player_ranks is not None:
            self.update_state()

    @staticmethod
    def _run_post_broadcast(callbacks, state):
        for callback in callbacks:
            try:
                callback(state)
            except Exception:
                logger.exception("Error in post-broadcast callback")

    def _broadcast_current_state(self, post_broadcast):
        callback = self.update_state_callback
        if callback is None:
            return
        # Snapshot and synchronous cache/enqueue publication share the commit
        # boundary. Otherwise an older snapshot can publish after a newer move.
        # The callback schedules socket work; it must not wait for session.lock.
        with self.ai_ladder_commit_lock:
            state = self.get_state()
            callback(state)
        self._run_post_broadcast(post_broadcast, state)

    def update_state(self, **_kwargs):
        """Called when the game state changes.

        ``_post_broadcast`` is a private one-shot hook. It receives the exact state
        delivered by the immediate or trailing broadcast, after the state callback.
        """
        post_broadcast = _kwargs.pop("_post_broadcast", None)
        force = _kwargs.pop("_force", False)
        now = time.time()

        # --- Diagnostic: log call frequency every 5s ---
        if not hasattr(self, "_update_state_count"):
            self._update_state_count = 0
            self._update_state_last_log = now
        self._update_state_count += 1
        if now - self._update_state_last_log >= 5.0:
            logger.debug(
                f"update_state called {self._update_state_count} times in last {now - self._update_state_last_log:.1f}s"
            )
            self._update_state_count = 0
            self._update_state_last_log = now

        # --- Throttled broadcast: max ~4/s (250ms interval) ---
        if not hasattr(self, "_last_broadcast_time"):
            self._last_broadcast_time = 0.0
            self._pending_broadcast = False
            self._pending_post_broadcast = []
            self._broadcast_lock = threading.Lock()

        if self.update_state_callback:
            broadcast_now = None
            schedule_delayed = False
            with self._broadcast_lock:
                if not force and now - self._last_broadcast_time < 0.25:
                    if post_broadcast is not None:
                        self._pending_post_broadcast.append(post_broadcast)
                    # Too soon – schedule a trailing broadcast so the final state is always sent
                    if not self._pending_broadcast:
                        self._pending_broadcast = True
                        schedule_delayed = True
                else:
                    self._last_broadcast_time = now
                    broadcast_now = [post_broadcast] if post_broadcast is not None else []

            if schedule_delayed:

                def _delayed_broadcast():
                    time.sleep(0.25)
                    with self._broadcast_lock:
                        self._pending_broadcast = False
                        callbacks = self._pending_post_broadcast
                        self._pending_post_broadcast = []
                        self._last_broadcast_time = time.time()
                    try:
                        self._broadcast_current_state(callbacks)
                    except Exception:
                        logger.exception("Error in delayed state broadcast")

                threading.Thread(target=_delayed_broadcast, daemon=True).start()
            elif broadcast_now is not None:
                self._broadcast_current_state(broadcast_now)

        # Handle logic that might change the state (like AI moving)
        self._do_update_state()

    def _do_update_state(self):
        if not self.game or not self.game.current_node:
            return
        cn = self.game.current_node
        if self.play_analyze_mode == MODE_PLAY:
            next_player = self.players_info[cn.next_player]
            teaching_undo = (
                self.config("trainer/teaching") and self.last_player_info.human and not self.should_suppress_auto_eval()
            )

            if (
                teaching_undo
                and cn.analysis_complete
                and cn.parent
                and cn.parent.analysis_complete
                and not cn.children
                and not self.game.end_result
            ):
                self.game.analyze_undo(cn)
                cn = self.game.current_node  # Re-fetch if undo happened

            if (
                next_player.ai
                and not cn.children
                and not self.game.end_result
                # r1:局面线已经结束过就不起算 —— 否则「AI 提交被拒 → finally 里 update_state → 再起算」会空转。
                and not self.game.ended_at(cn)
                and not (teaching_undo and cn.auto_undo is None)
                and not self._ladder_stall_blocks_retrigger()
            ):
                if not self._ai_move_pending:
                    self._ai_move_pending = True
                    threading.Thread(target=self._do_ai_move_and_broadcast, args=(cn,), daemon=True).start()

        from katrain.web.core.paid_analysis import legacy_analysis_allowed

        if (
            self.game.end_result
            and not getattr(self, "_game_end_reported", False)
            and legacy_analysis_allowed(runtime=self)
        ):
            self._game_end_reported = True
            sum_stats, histogram, player_ptloss = self._do_game_report()
            self.message_callback(
                "game_report",
                {
                    "sum_stats": sum_stats,
                    "histogram": histogram,
                    "player_ptloss": player_ptloss,
                    "thresholds": self.config("trainer/eval_thresholds"),
                    "end_result": self.game.end_result,
                },
            )
        elif not self.game.end_result:
            self._game_end_reported = False

        if self.engine:
            if getattr(self, "pondering", False) and not self.should_suppress_auto_eval() and self.analysis_allowed:
                self.game.analyze_extra("ponder")
            else:
                self.engine.stop_pondering()

    def start_clock(self) -> bool:
        """「棋盘可用了,可以开始计时」。幂等:只有第一次返回 True。

        调用者是**能看见棋盘就绪**的那一层,不是建局那一层:
          - 屏幕落子的局:对局页的 WS 接上(棋盘已经画出来了);
          - 实体盘的局:视觉绑定成功(在那之前一颗子也放不进去)。
        哪个信号后到就由哪个真正启动 —— 本方法幂等,先到的那次是空操作。
        """
        with self.ai_ladder_commit_lock:
            if self.clock_started:
                return False
            self.clock_started = True
            self.last_timer_update = time.time()
            return True

    def set_local_geometry_paused(
        self, paused: bool, *, expected_game_id, expected_node_id=None, expected_epoch=None
    ) -> bool:
        """Set the geometry reason only for the still-current local game."""
        with self.ai_ladder_commit_lock:
            if self.game_type != "pvp_local" or not self.game or self.game.game_id != expected_game_id:
                return False
            if expected_node_id is not None and id(self.game.current_node) != expected_node_id:
                return False
            if expected_epoch is not None and self.local_geometry_pause_epoch != expected_epoch:
                return False
            if paused:
                self.local_geometry_pause_epoch += 1
            if self.local_geometry_paused == paused:
                return True
            self.update_timer()  # settle play before pausing; discard the paused interval before resuming
            self.local_geometry_paused = paused
            self.update_state()
            return True

    def update_timer(self):
        # r1:整段进对局提交锁。`get_state` 会被广播线程、引擎回调线程、请求线程并发调用;两次结算读到同一个
        # `last_timer_update` 会把同一段 dt 记两遍 —— 超时由服务端时钟核实(Task 6)以后,这就是「提前判负」。
        # RLock:`play` / `set_current_node` / `_do_play` 里再调它可以重入。
        with self.ai_ladder_commit_lock:
            now = time.time()
            dt = now - self.last_timer_update
            self.last_timer_update = now

            # `last_timer_update` 上面已经推到 now,所以直接 return 就等于把这段 dt 丢掉 ——
            # 与 timer_paused 同一个机制,起步时不会补记一大段。
            if not self.clock_started:
                # 兜底:盘上已经有一手了,钟无论如何必须在走。
                # 需要它的是「用户在盒子上选了屏幕落子」那种局 —— 它永远不会有视觉绑定,
                # 没这一条钟就永远不起步,于是整局不计时、超时也永远不判。
                if self.game and self.game.current_node is not None and not self.game.current_node.is_root:
                    self.clock_started = True
                else:
                    return
            if (
                self.timer_paused
                or self.local_geometry_paused
                or self.local_confirmation_in_progress
                or self.play_analyze_mode != MODE_PLAY
                or not self.game
            ):
                return

            cn = self.game.current_node
            if cn.children:  # Only count time for the active leaf node
                return

            main_time = self.active_game_timer.get("main_time", 0) * 60
            byo_len = max(1, self.active_game_timer.get("byo_length", 30))
            byo_num = max(1, self.active_game_timer.get("byo_periods", 5))

            current_player = self.next_player_info.player
            main_time_used = self.main_time_used_by_player.get(current_player, 0)
            main_time_left = main_time - main_time_used

            if main_time_left > 0:
                used_main = min(dt, main_time_left)
                self.main_time_used_by_player[current_player] = main_time_used + used_main
                dt -= used_main

            if dt > 0:
                cn.time_used += dt
                while cn.time_used > byo_len and self.next_player_info.periods_used < byo_num:
                    cn.time_used -= byo_len
                    self.next_player_info.periods_used += 1

    def __call__(self, message, *args, **kwargs):
        """
        Mimics the message loop dispatch mechanism of KaTrainGui.
        Since we are in a web server (threaded/async), we might execute directly
        or offload to a background task. For simplicity, we execute directly for now,
        but thread safety is a concern if multiple requests come in.
        """
        # R3/R5: anti-cheat chokepoint — rated/ranked games forbid ALL analysis. Every
        # analysis action funnels through here, so one guard covers all REST routes.
        from katrain.web.core.paid_analysis import require_legacy_analysis

        if message.replace("-", "_") in self.ANALYSIS_ACTIONS:
            require_legacy_analysis(runtime=self)
        if message.replace("-", "_") in self.ANALYSIS_ACTIONS and not self.analysis_allowed:
            self.log(f"Analysis action '{message}' blocked in {self.game_type} game", OUTPUT_INFO)
            self.controls.set_status(i18n._("analysis disabled in rated games"), OUTPUT_INFO)
            return

        # Map message strings to methods, e.g. "undo" -> self._do_undo
        method_name = f"_do_{message.replace('-', '_')}"
        if hasattr(self, method_name):
            getattr(self, method_name)(*args, **kwargs)
            if message != "update_state":
                self.update_state()
        else:
            self.log(f"Unknown action: {message}", OUTPUT_ERROR)

    # Actions that perform/expose analysis — blocked in rated/ranked games.
    ANALYSIS_ACTIONS = frozenset(
        {
            "game_analysis",
            "tsumego_frame",
            "selfplay",
            "selfplay_setup",
            "reset_analysis",
            "extract_analysis",
            "game_report",
            "analysis_progress",
            "select_box",
            "analyze_extra",
            "analyze_all",
            "analyze_current",
            "analysis_scan",
            "continuous_analysis",
            "toggle_continuous_analysis",
            "show_pv",
            "_do_show_pv",
            "find_mistake",
            "paid_analysis",
        }
    )

    # --- Helper methods ---
    def _find_node_by_id(self, node_id):
        if not self.game or not self.game.root:
            return None
        to_process = [self.game.root]
        while to_process:
            node = to_process.pop()
            if id(node) == node_id:
                return node
            to_process.extend(node.children)
        return None

    # --- Minimal implementations of _do_* methods needed for core functionality ---

    def _do_show_pv(self, pv_str):
        from katrain.core.sgf_parser import Move

        stones = []
        parts = pv_str.split()
        if not parts:
            return
        player = parts[0][0]  # First char is player B or W
        first_move_gtp = parts[0][1:]

        # Handle cases like "B D4 Q16" or "BD4 Q16"
        if first_move_gtp:
            moves_gtp = [first_move_gtp] + parts[1:]
        else:
            moves_gtp = parts[1:]

        for i, gtp in enumerate(moves_gtp):
            try:
                m = Move.from_gtp(gtp)
                if m.coords:
                    stones.append(["B" if (player == "B") == (i % 2 == 0) else "W", list(m.coords)])
            except Exception:
                pass
        self.preview_pv = stones
        self.update_state()

    def _do_clear_pv(self):
        self.preview_pv = []
        self.update_state()

    def _do_nav(self, node_id):
        node = self._find_node_by_id(node_id)
        if node:
            self.game.set_current_node(node)
            # On-demand analysis: if this node has no analysis yet, trigger deep analysis
            from katrain.web.core.paid_analysis import legacy_analysis_allowed

            if not node.analysis_exists and legacy_analysis_allowed(runtime=self):
                engine = self.game.engines[node.next_player]
                node.analyze(engine, priority=PRIORITY_DEFAULT, visits=500)
        else:
            self.log(f"Node not found: {node_id}", OUTPUT_ERROR)

    def _do_load_sgf(self, content, skip_initial_analysis=False):
        from katrain.core.game import KaTrainSGF

        try:
            move_tree = KaTrainSGF.parse_sgf(content)
            self._do_new_game(move_tree=move_tree, skip_initial_analysis=skip_initial_analysis)
        except Exception as e:
            self.log(f"Failed to load SGF: {e}", OUTPUT_ERROR)

    def _do_analysis_scan(self, visits=500, batch_size=10):
        """Background scan: analyze all unanalyzed nodes in batches to avoid overwhelming the engine."""
        import threading as _threading

        # Collect main-line nodes that need analysis
        nodes_to_analyze = []
        node = self.game.root
        while node:
            if not node.analysis_exists:
                nodes_to_analyze.append(node)
            node = node.children[0] if node.children else None

        if not nodes_to_analyze:
            return

        def _run_batched_scan():
            for i in range(0, len(nodes_to_analyze), batch_size):
                batch = nodes_to_analyze[i : i + batch_size]
                for n in batch:
                    engine = self.game.engines[n.next_player]
                    n.analyze(engine, priority=PRIORITY_GAME_ANALYSIS, visits=visits)
                # Wait for this batch to complete before sending next
                for _ in range(600):  # up to 60s per batch
                    if all(n.analysis_exists for n in batch):
                        break
                    import time

                    time.sleep(0.1)

        _threading.Thread(target=_run_batched_scan, daemon=True).start()

    def _do_analysis_progress(self):
        """Return analysis progress: how many nodes in the main line have been analyzed."""
        if not self.game:
            return {"analyzed": 0, "total": 0}
        # Count nodes along the main line (root to deepest child following first child)
        total = 0
        analyzed = 0
        node = self.game.root
        while node:
            total += 1
            if node.analysis_exists:
                analyzed += 1
            node = node.children[0] if node.children else None
        return {"analyzed": analyzed, "total": total}

    def _do_swap_players(self):
        self.players_info["B"], self.players_info["W"] = self.players_info["W"], self.players_info["B"]
        self.players_info["B"].player = "B"
        self.players_info["W"].player = "W"
        self.update_state()

    def _do_update_player(self, bw, player_type=None, player_subtype=None, name=None):
        if name is not None:
            self.players_info[bw].name = name
        self.update_player(bw, player_type=player_type, player_subtype=player_subtype)

    @staticmethod
    def _stone_sound_name(game, node):
        if node.is_pass:
            return None
        if game.last_capture:
            return "capturing"

        import random

        return f"stone{random.randint(1, 5)}"

    def play_stone_sound(self, sound_name: str, *, after_node_id: int | None = None):
        if self.message_callback:
            payload = {"sound": sound_name}
            if after_node_id is not None:
                payload["after_node_id"] = after_node_id
            self.message_callback("sound", payload)

    def _do_ai_move_and_broadcast(self, cn):
        """Background thread: generate AI move then broadcast state update."""
        game = self.game
        before = getattr(game, "terminal", None)
        committed_node = None
        sound_name = None
        try:
            committed = self._do_ai_move(cn)
            if committed is not None:
                with self.ai_ladder_commit_lock:
                    if committed.game is game and self.game is game and game.current_node is committed.node:
                        committed_node = committed.node
                        sound_name = committed.sound_name
        except Exception as e:
            self.log(f"Error in AI move generation: {e}", OUTPUT_ERROR)
        finally:
            self._ai_move_pending = False
            # r1 C4:终局事实要在 update_state() **之前**取 —— 广播之后人可能立刻点「上一手」,
            # 而收尾要的是「哪一局、在哪一手结束」,不是游标此刻在哪。
            end = getattr(game, "terminal", None) if game is not None else None
            # Use update_state() instead of bare callback — this both broadcasts
            # AND re-runs _do_update_state(), which re-triggers AI if the game
            # tree changed (e.g., user undid + replayed while this thread ran).
            post_broadcast = None
            if committed_node is not None and sound_name is not None:
                expected_game_id = game.game_id
                expected_node_id = id(committed_node)

                def _play_committed_sound(state):
                    if state.get("game_id") == expected_game_id and state.get("current_node_id") == expected_node_id:
                        try:
                            self.play_stone_sound(sound_name, after_node_id=expected_node_id)
                        except Exception as e:
                            logger.exception("Error in AI move sound: %s", e)

                post_broadcast = _play_committed_sound
            self.update_state(_post_broadcast=post_broadcast)
            # N22:这条线程跑完时这一局的终局事实与开始时不是同一个 —— 告诉会话去收尾(补分、落账、进结算)。
            # 用「不是同一个」而不是「开始时没有」:悔棋另开分支后的第二次终局也要叫(局面线语义,评审 r1 M2)。
            # 若终局是人在生成期间发请求写的,这里也会叫一次,与请求自己的收尾在 `end_game_lock` 下串行,
            # `_recorded` 让第二次落账成为空操作 —— 有意接受的重复调用,不另立判别位。
            callback = getattr(self, "game_ended_callback", None)
            if callback is not None and end is not None and end is not before and self.game is game:
                try:
                    callback(end)
                except Exception as e:
                    self.log(f"Error in game-ended callback: {e}", OUTPUT_ERROR)

    def _do_ai_move(self, node=None):
        with self.ai_lock:
            # Only generate AI move if the next player is actually an AI
            if not self.next_player_info.ai:
                return
            if node is None or self.game.current_node == node:
                # Snapshot under ai_lock: a concurrent _do_new_game (same lock) cannot swap
                # self.game/self.ladder_rung out from under an in-flight generation, but we
                # still take explicit locals and pass THEM to generate_ai_move so this thread
                # never re-reads self.game mid-generation even if that invariant ever drifts.
                game = self.game
                mode = self.next_player_info.strategy
                settings = self.config(f"ai/{mode}")
                if mode == AI_LADDER:
                    rung = getattr(self, "ladder_rung", None)
                    if not rung:
                        # Fail closed: an ai:ladder player with no injected rung must NOT
                        # play an uncalibrated move (e.g. a stale/reset game). No move.
                        logger.error("[ladder] ai:ladder player has no injected rung; refusing to move (fail closed).")
                        self._surface_ladder_unavailable()
                        return
                    settings = {**(settings or {}), "rung": rung["rung"]}
                    frozen = getattr(self, "frozen_ladder_recipe", None)
                    if frozen is not None:
                        settings["frozen_rung"] = frozen
                if settings is not None:
                    from katrain.core.ai import generate_ai_move, LadderUnavailable

                    from katrain.web.core.paid_analysis import legacy_analysis_allowed

                    if (
                        mode != AI_LADDER
                        and not legacy_analysis_allowed(runtime=self)
                        and not game.current_node.analysis_exists
                    ):
                        # Policy strategies wait on a regular node result. Generate it
                        # only for an actual AI turn; get_state never publishes it.
                        game.current_node.analyze(game.engines[game.current_node.next_player], analyze_fast=True)
                    try:
                        result = generate_ai_move(game, mode, settings)  # local `game`, not self.game
                    except LadderUnavailable as e:
                        if getattr(self, "ai_ladder_remote_ended", False):
                            return
                        # Certified-strength failure. The exception embeds the rung index -> server-side
                        # stdlib logger ONLY (self.log broadcasts every level to the ZenMode TopBar; see
                        # interface.py:338-340). User surface is the generic last_ladder_error flag.
                        logger.error("[ladder] engine unavailable at certified strength; no move: %s", e)
                        self._surface_ladder_unavailable()
                        return
                    if result is None:
                        # AI resigned, state will be updated by the caller
                        return
                    self.last_ladder_error = False
                    self._reset_ladder_stall_retry()
                    _move, committed_node = result
                    with self.ai_ladder_commit_lock:
                        if game.current_node is not committed_node:
                            return
                        sound_name = self._stone_sound_name(game, committed_node)
                        return _CommittedAIMove(game, committed_node, sound_name)
                else:
                    self.log(f"AI Mode {mode} not found!", OUTPUT_ERROR)

    def _surface_ladder_unavailable(self):
        """Session flag so the frontend can render '棋力阶梯引擎暂不可用' after a
        LadderUnavailable failure. Cleared on the next successful AI move or new game."""
        self.last_ladder_error = True
        self._schedule_ladder_stall_retry()

    def _reset_ladder_stall_retry(self):
        """把重试状态清回原样。成功落子和新开局各调一次 —— 少了任何一处,上一局用掉的
        次数会算在下一局头上。"""
        timer = getattr(self, "_ladder_retry_timer", None)
        if timer is not None:
            timer.cancel()
        self._ladder_retry_timer = None
        self._ladder_retry_attempt = 0
        self._ladder_retry_at = 0.0

    def _schedule_ladder_stall_retry(self):
        """排下一次重试;排期用尽就让这一局闩死。

        必须自己拿定时器驱动,不能等别人来调 `update_state()`:`GET /api/state` 只读
        `session.last_state`(server.py 的 get_state),不会回到 `_do_update_state`,
        所以「等下一次轮询」等于不重试。
        """
        attempt = getattr(self, "_ladder_retry_attempt", 0)
        if attempt >= len(LADDER_STALL_RETRY_SCHEDULE):
            self._ladder_retry_at = 0.0  # 用尽:_ladder_stall_blocks_retrigger 从此恒为 True
            return
        delay = LADDER_STALL_RETRY_SCHEDULE[attempt]
        self._ladder_retry_attempt = attempt + 1
        self._ladder_retry_at = time.time() + delay
        timer = threading.Timer(delay, self.update_state)
        timer.daemon = True
        self._ladder_retry_timer = timer
        timer.start()

    def _ladder_stall_blocks_retrigger(self):
        """这一刻允不允许重新触发一次失败过的阶梯落子。

        判据是**截止时刻**,不是「失败过没有」。只看后者就是单向闩(引擎恢复了也不回来),
        完全不看就是无限重生循环 —— 两边都错,中间这条才对。
        """
        if not getattr(self, "last_ladder_error", False):
            return False
        deadline = getattr(self, "_ladder_retry_at", 0.0)
        return not deadline or time.time() < deadline

    def next_player_to_move(self) -> str | None:
        """The colour the LIVE game expects next ("B"/"W"), or None if there is no game yet.

        Same authority `_do_play`'s `expected_player` guard uses
        (`current_node.next_player`). Exposed so the cross-platform vision path can
        re-check the turn against the live game instead of `session.last_state`, which
        is a broadcast frame and can be stale by the time a confirmed move is committed.
        """
        game = self.game
        node = game.current_node if game is not None else None
        return node.next_player if node is not None else None

    def _do_play(self, coords, guard=False, expected_player=None, _reference_committed=None):
        """落一手。

        `guard=True` 是**本地对局路径**(`/api/move` 的非研究会话、视觉的两支):这一手所在的局面线已经结束过、
        升降级已在别的设备上结束、或者人机局轮到 AI,就拒绝;落下的是双停第二手时记终局事实。
        `expected_player` 是调用方以为轮到的那一方(视觉按棋子颜色传),与服务端不符就拒。
        研究会话与跨平台网关(`_local_play`、`_on_opponent_move`)不带 guard:打谱或照镜像落子,双停后还可能恢复对局。
        判别与落子在对局提交锁里一次做完 —— 否则 AI 线程可以在「查完」与「落下」之间提交(C3 / S4)。
        冲突抛 `EndgameConflict`;落子音在锁外发。"""
        from katrain.core.game import IllegalMoveException, Move
        from katrain.core.constants import STATUS_TEACHING

        played = False
        node = None
        sound_name = None
        status_message = error_message = None
        with self.ai_ladder_commit_lock:
            self.update_timer()
            game = self.game
            current_node = game and self.game.current_node
            if guard and current_node:
                if self.game_type == "pvp_local" and self.local_geometry_paused:
                    raise EndgameConflict("geometry_unavailable")
                if getattr(self, "ai_ladder_remote_ended", False):
                    raise EndgameConflict("remote_ended")
                if current_node.end_state or game.ended_at(current_node):
                    raise EndgameConflict("already_ended")
                if self.play_analyze_mode == MODE_PLAY and self.next_player_info.ai:
                    raise EndgameConflict("not_your_turn")
            if expected_player is not None and current_node and current_node.next_player != expected_player:
                raise EndgameConflict("stale_turn")
            if (
                current_node
                and not current_node.children
                and not self.next_player_info.ai
                and not self.timer_paused
                and self.play_analyze_mode == MODE_PLAY
                and self.active_game_timer.get("main_time", 0) * 60
                - self.main_time_used_by_player.get(self.next_player_info.player, 0)
                <= 0
                and current_node.time_used < self.active_game_timer.get("minimal_use", 0)
            ):
                status_message = i18n._("move too fast").format(num=self.active_game_timer.get("minimal_use", 0))
            else:
                try:
                    node = self.game.play(Move(coords, player=self.next_player_info.player))
                    played = True
                    sound_name = self._stone_sound_name(game, node)
                    if guard:
                        self.game.record_two_pass_end(node)
                    if _reference_committed is not None:
                        try:
                            from katrain.vision.sync import game_state_stones_to_board

                            board = game_state_stones_to_board(
                                [[stone.player, stone.coords] for stone in game.stones], game.board_size[0]
                            )
                            snapshot = tuple(tuple(int(cell) for cell in row) for row in board)
                            _reference_committed(game, current_node, node, snapshot)
                        except Exception:
                            logger.exception("Accepted-position reference collector failed")
                except IllegalMoveException as e:
                    # 坐标必须记 —— 2026-08-25 查「自由对弈无法落子」时，日志里 4 条
                    # `Illegal Move: Space occupied` 拿不出**点的是哪一路**，只能靠时间戳
                    # 间隔（5 秒、3 秒）反推「是人在反复点」。少这一个字段，定位多花了几小时。
                    error_message = f"Illegal Move at {coords}: {e}"
                finally:
                    self.last_timer_update = time.time()
        # Status and log callbacks may broadcast; emit them after releasing the commit lock.
        if status_message is not None:
            self.controls.set_status(status_message, STATUS_TEACHING)
        if error_message is not None:
            self.log(error_message, OUTPUT_ERROR)
        if played and sound_name is not None:
            self.play_stone_sound(sound_name, after_node_id=id(node))

    def _do_undo(self, n_times=1):
        if n_times == "smart":
            n_times = 1
            if self.play_analyze_mode == MODE_PLAY and self.last_player_info.ai and self.next_player_info.human:
                n_times = 2
        self.game.undo(n_times)

    def _do_redo(self, n_times=1):
        self.game.redo(n_times)

    def _do_rotate(self):
        # Rotation is primarily a UI concern, but we can store it or just trigger state update
        self.update_state()

    def _do_find_mistake(self, fn="redo"):
        threshold = self.config("trainer/eval_thresholds")[-4]
        getattr(self.game, fn)(9999, stop_on_mistake=threshold)

    def _do_switch_branch(self, direction):
        # In Kivy, this is in MoveTree
        cn = self.game.current_node
        if cn.parent:
            siblings = cn.parent.ordered_children
            idx = siblings.index(cn)
            new_idx = (idx + direction) % len(siblings)
            self.game.set_current_node(siblings[new_idx])

    def _do_tsumego_frame(self, ko=False, margin=None):
        from katrain.core.tsumego_frame import tsumego_frame_from_katrain_game

        if not self.game.stones:
            return
        black_to_play_p = self.next_player_info.player == "B"
        node, analysis_region = tsumego_frame_from_katrain_game(
            self.game, self.game.komi, black_to_play_p, ko_p=ko, margin=margin
        )
        self.game.set_current_node(node)
        self.play_analyze_mode = MODE_ANALYZE
        if analysis_region:
            flattened_region = [
                analysis_region[0][1],
                analysis_region[0][0],
                analysis_region[1][1],
                analysis_region[1][0],
            ]
            self.game.set_region_of_interest(flattened_region)
        node.analyze(self.game.engines[node.next_player])

    def _do_selfplay_setup(self, until_move, target_b_advantage=None):
        self.game.selfplay(int(until_move) if isinstance(until_move, float) else until_move, target_b_advantage)

    def _do_select_box(self, coords):
        # coords should be [xmin, xmax, ymin, ymax]
        self.game.set_region_of_interest(coords)

    def _do_delete_node(self, node_id=None):
        node = self._find_node_by_id(node_id) if node_id else self.game.current_node
        if node and node.parent:
            if node.shortcut_from:
                parent = node.shortcut_from
                via = [v for m, v in parent.shortcuts_to if m == node]
                node.remove_shortcut()
                if via:
                    parent.children.remove(via[0])
            else:
                parent = node.parent
                parent.children.remove(node)
            self.game.set_current_node(parent)

    def _do_prune_branch(self, node_id=None):
        node = self._find_node_by_id(node_id) if node_id else self.game.current_node
        if node and node.parent:
            curr = node
            while curr.parent is not None:
                curr.parent.children = [curr]
                curr = curr.parent
            self.game.set_current_node(node)

    def _do_make_main_branch(self, node_id=None):
        node = self._find_node_by_id(node_id) if node_id else self.game.current_node
        if node and node.parent:
            curr = node
            while curr.parent is not None:
                curr.parent.children.remove(curr)
                curr.parent.children.insert(0, curr)
                curr = curr.parent
            self.game.set_current_node(node)

    def _do_toggle_collapse(self, node_id=None):
        node = self._find_node_by_id(node_id) if node_id else self.game.current_node
        if node and node.parent:
            if node.shortcut_from:
                node.remove_shortcut()
            else:
                parent = node.parent
                while len(parent.children) == 1 and not parent.is_root and not parent.shortcut_from:
                    parent = parent.parent
                parent.add_shortcut(node)

    # Toggles that reveal analysis — forbidden in rated/ranked games.
    ANALYSIS_TOGGLES = frozenset({"eval", "hints", "ownership", "policy", "dots"})

    def _do_toggle_ui(self, setting):
        # R3/R5: block analysis-revealing toggles in rated games (anti-cheat).
        if setting in self.ANALYSIS_TOGGLES and not self.analysis_allowed:
            self.log(f"Toggle '{setting}' blocked in {self.game_type} game", OUTPUT_INFO)
            return
        # Map frontend keys to backend attributes
        mapping = {"eval": "dots", "coords": "coordinates", "numbers": "move_numbers"}
        key = mapping.get(setting, setting)
        attr = f"show_{key}"

        if setting == "zen_mode":
            attr = "zen_mode"

        if hasattr(self, attr):
            setattr(self, attr, not getattr(self, attr))

    def _do_switch_lang(self, lang):
        i18n.switch_lang(lang)
        self.update_config("general/language", lang)

    def _do_switch_theme(self, theme):
        self.update_config("trainer/theme", theme)

    def _do_analyze_extra(self, mode, **kwargs):
        self.game.analyze_extra(mode, **kwargs)

    def _do_analyze_current(self):
        """On-demand analysis of the current node for the kiosk 领地/图表 toggles.

        Board mode suppresses per-move auto-eval (the single local engine is reserved for
        genmove), so the displayed position normally carries no analysis. When the user opens
        领地 (ownership) or 图表 (winrate/score), the frontend calls this. It requests a fast
        analysis (ownership is included via engine `_enable_ownership`) and — because the web
        interface has no GUI redraw loop — spawns a short-lived watcher that re-broadcasts the
        normalized get_state() as partial/final results arrive, so Board/ScoreGraph populate.
        Gated by analysis_allowed through the __call__ chokepoint (ANALYSIS_ACTIONS) → a no-op
        in rated/ranked games."""
        if not self.game or not self.engine:
            return
        cn = self.game.current_node
        if cn.analysis_exists:
            self.update_state()  # already analyzed → make sure the client has it
            return
        # 领地/图表 go to the CLOUD analysis engine when configured (accuracy), while 对局
        # (genmove, via game.engines[player]) stays on the local engine. analysis_engine()
        # falls back to the local play engine when no cloud URL is set → no behavior change.
        try:
            engine = self.analysis_engine()
        except Exception:
            engine = self.engine
        cn.analyze(engine, analyze_fast=True)

        def _broadcast_when_ready(node=cn):
            for _ in range(40):  # ~10s ceiling
                time.sleep(0.25)
                if node.analysis_exists:
                    self.update_state()
                if node.analysis_complete or not self.game or node is not self.game.current_node:
                    break

        threading.Thread(target=_broadcast_when_ready, daemon=True).start()

    def _do_insert_mode(self, mode="toggle"):
        self.game.set_insert_mode(mode)

    def _do_reset_analysis(self):
        self.game.reset_current_analysis()

    def _do_game_analysis(self, **kwargs):
        self.game.analyze_extra("game", **kwargs)

    def _do_extract_analysis(self):
        """Extract per-node analysis data from the main line for persistence."""
        if not self.game:
            return []
        results = []
        node = self.game.root
        move_number = 0
        prev_winrate = None
        prev_score = None
        while node:
            entry = {"move_number": move_number}
            if node.analysis_exists:
                entry["status"] = "complete"
                entry["winrate"] = node.winrate
                entry["score_lead"] = node.score
                entry["visits"] = node.analysis["root"].get("visits", 0)
                # Top candidate moves (up to 5)
                candidates = node.candidate_moves[:5] if node.candidate_moves else []
                candidates = [m for m in candidates if m.get("order", ADDITIONAL_MOVE_ORDER) < ADDITIONAL_MOVE_ORDER]
                entry["top_moves"] = [
                    {
                        "move": m.get("move"),
                        "winrate": m.get("winrate"),
                        "scoreLead": m.get("scoreLead"),
                        "visits": m.get("visits"),
                        "psv": m.get("playSelectionValue", 0),
                    }
                    for m in candidates
                ]
                # Ownership data
                entry["ownership"] = node.analysis["root"].get("ownership")
                # Move info
                if node.move:
                    entry["move"] = node.move.gtp()
                    entry["actual_player"] = node.move.player
                # Delta from previous node, from the MOVER's perspective.
                # node.winrate / node.score are always Black-perspective, so White's
                # delta has to be flipped -- without the flip every good White move
                # reads as a loss and every blunder as a gain.
                # (report_analyze.py does the same flip; this path used to omit it.)
                sign = 1 if (node.move and node.move.player == "B") else -1
                if prev_winrate is not None and node.winrate is not None:
                    entry["delta_winrate"] = sign * (node.winrate - prev_winrate)
                if prev_score is not None and node.score is not None:
                    entry["delta_score"] = sign * (node.score - prev_score)
                # Points lost (from player's perspective)
                pl = node.points_lost
                if pl is not None:
                    entry["is_mistake"] = pl > 1.0
                    entry["is_questionable"] = 0.5 < pl <= 1.0
                    entry["is_brilliant"] = pl < -0.5
                prev_winrate = node.winrate
                prev_score = node.score
            else:
                entry["status"] = "pending"
            results.append(entry)
            node = node.children[0] if node.children else None
            move_number += 1
        return results

    def _do_game_report(self, depth_filter=None):
        from katrain.core.ai import game_report

        thresholds = self.config("trainer/eval_thresholds")
        return game_report(self.game, thresholds, depth_filter=depth_filter)

    def _commit_end_state(self, result, *, node=None, fill_pending=False):
        """终局结果的**唯一**写入口(r1)—— 认输、超时、数子、双停补分、升降级认输、AI 认输都从这里写。

        在对局提交锁里一次做完「判 → 写」,先写者胜:
          · 普通写:`node` 缺省为当前手。它的局面线已经结束过、或节点上已有结果 → `already_ended`;
            它已不是当前手(等分析的这几秒里人悔了棋)→ `position_changed`。
          · 补分(`fill_pending=True`):只给「双停、还没有结果」的那一手写上数出来的分数 —— `node` 必须仍是这一局的
            终局手(否则 `position_changed`)且节点上还没有结果(否则 `already_ended`)。**不要求它是当前手**:
            补分期间人点了「上一手」,结果照样写在终局那一手上,游标留在人挪到的地方(C4)。
        局面线之外(翻回终局之前另开的分支)可以再结束一次,`game.terminal` 换成新分支的终局(评审 r1 M2)。
        升降级已在别的设备上结束 → `remote_ended`(与 `mark_ai_ladder_remote_terminal` 同一把锁,S11)。
        持锁时不 await、不做 IO、不调 `update_state`(见 Global Constraints「对局提交锁」)。"""
        with self.ai_ladder_commit_lock:
            if getattr(self, "ai_ladder_remote_ended", False):
                raise EndgameConflict("remote_ended")
            game = self.game
            target = game.current_node if node is None else node
            if fill_pending:
                terminal = game.terminal
                if terminal is None or terminal.node is not target:
                    raise EndgameConflict("position_changed")
                if target.end_state:
                    raise EndgameConflict("already_ended")
            else:
                if target.end_state or game.ended_at(target):
                    raise EndgameConflict("already_ended")
                if target is not game.current_node:
                    raise EndgameConflict("position_changed")
            target.end_state = result
            game.game_result = result  # 只写不读(grep 核过),与数子 / 升降级认输原写法一致
            # 棋谱根节点的 RE 也在这里写:get_sgf() 直接导出根节点,不经 update_root_properties。
            # 云端结算逐字核对「结算单 result == 棋谱 RE」,从前认输 / 超时的棋谱没有 RE,
            # 升降级成绩被 422 拒收、永不重试(RK3562 2026-09-20~22 三局)。
            game.root.set_property("RE", result)
            game.terminal = GameEnd(game, target, result)
            self._record_board_mutation_locked()
            return game.terminal

    def _do_resign(self, loser: Optional[str] = None):
        """认输。`loser` 是认输的那一方(`"B"`/`"W"`);不给时从这一局的座位推。

        从前写的是 `current_node.player + "+R"` —— 胜方 = **最后落子的一方**。人刚落子、AI 还在算时按认输,
        最后落子的正是人自己,于是这盘被记成人赢(N21)。判据改成「谁在认输」,不是「轮到谁」:
          · 恰好一方是 `player:human`(人机局):认输的一定是人;
          · 两方都是人(本地对局)或都不是(多人局的座位是裸 `human` 字面量):退回「轮到落子的一方」——
            多人局由 `/api/resign` 按请求者座位显式传 `loser`,不走这条回退。
        星阵(跨平台)局认输走平台网关,网关落回本地时同样经这里。
        推算与写入在同一次持锁里:这一局已经结束过就抛 `already_ended`,由 server 当成 200 空操作。
        """
        with self.ai_ladder_commit_lock:
            if loser not in ("B", "W"):
                humans = [bw for bw, info in self.players_info.items() if info.human]
                loser = humans[0] if len(humans) == 1 else self.game.current_node.next_player
            winner = "W" if loser == "B" else "B"
            return self._commit_end_state(f"{winner}+R")

    def clock_exhausted(self) -> bool:
        """轮到的一方用时是否已经耗尽 —— 服务端判超时的唯一依据(r1 C1)。

        与前端 `kiosk/components/game/goClock.ts` 的 `isTimedGame` / `readGoClock` 逐条同口径:
          · 暂停 / 不在对局模式 / 没有对局 / 非叶子 / 时限不是开局设置写的(`timer_configured`)→ False;
          · 主时间与读秒长度都为 0(不计时)→ False;
          · 主时间还没用完 → False;
          · 只有主时间(读秒长度或次数为 0)→ True —— **不许**借用 `update_timer` 的 `max(1, …)`;
          · 否则读秒次数用完 → True。
        核实不了一律 False(fail-closed):把一个核实不了的「到点」写成输棋,代价不可逆。先 `update_timer()` 结算到此刻。"""
        with self.ai_ladder_commit_lock:
            self.update_timer()
            if (
                self.timer_paused
                or self.local_geometry_paused
                or self.local_confirmation_in_progress
                or self.play_analyze_mode != MODE_PLAY
                or not self.game
                or self.game.current_node.children
                or not getattr(self, "timer_configured", False)
            ):
                return False
            main_total = self.active_game_timer.get("main_time", 0) * 60
            byo_length = self.active_game_timer.get("byo_length", 0)
            byo_periods = self.active_game_timer.get("byo_periods", 0)
            if main_total <= 0 and byo_length <= 0:
                return False
            if self.main_time_used_by_player.get(self.game.current_node.next_player, 0) < main_total:
                return False
            if byo_length <= 0 or byo_periods <= 0:
                return True
            return self.next_player_info.periods_used >= byo_periods

    def _do_timeout(self, expected_game_id=None, expected_node_id=None, color=None):
        """End game due to timeout - current player loses on time.

        不带绑定(galaxy 旧调用):语义照旧 —— 最后落子的一方胜,不核时钟;只多了「已经结束过就拒」。
        带绑定(kiosk,r1 C1):整段在对局提交锁里按顺序判 ——
          1. 这一手所在的局面线已经结束过 → `already_ended`;
          2. 局 id 不符、`id(current_node)` 不符、轮到的不是 `color`、或当前手不在叶子上 → `stale_turn`
             (服务端已经走过了请求方以为的那一手:人在最后一刻落子、AI 提交在途、翻到了前面);
          3. 服务端时钟没耗尽(`clock_exhausted`)→ `clock_not_expired`;
          4. 都通过 → `color` 一方超时负。
        已知残留:服务端只在叶子上走钟,翻到前面看棋的那段时间不计入任何一方(今天就有的语义,本轮不改);盒上服务重启后会话就没了。"""
        with self.ai_ladder_commit_lock:
            cn = self.game.current_node
            if expected_node_id is None:
                return self._commit_end_state(f"{cn.player}+T")
            if cn.end_state or self.game.ended_at(cn):
                raise EndgameConflict("already_ended")
            if (
                self.game.game_id != expected_game_id
                or id(cn) != expected_node_id
                or cn.next_player != color
                or cn.children
            ):
                raise EndgameConflict("stale_turn")
            if not self.clock_exhausted():
                raise EndgameConflict("clock_not_expired")
            winner = "W" if color == "B" else "B"
            return self._commit_end_state(f"{winner}+T")

    def _do_end_by_resignation(self, winner):
        """End with an explicit winner when a remote engine resigns."""
        return self._commit_end_state(f"{winner}+R")

    def _do_end_without_result(self):
        """End the current game without declaring a winner (SGF ``Void``).

        Golaxy currently maps both an AI pass and an AI resignation to the same
        special coordinate, so choosing a winner here would invent information.
        """
        return self._commit_end_state("Void")

    def _do_engine_recovery_popup(self, error_message, code):
        # Sync global i18n before logging translated strings
        current_lang = self.config("general/language") or self.config("general/lang") or "en"
        i18n.switch_lang(current_lang)
        self.log(f"Engine Error: {error_message} (Code: {code})", OUTPUT_ERROR)
        # In web context, push error notification to client

    def update_config(self, setting, value):
        parts = setting.split("/")
        if len(parts) > 1:
            conf = self._config
            for part in parts[:-1]:
                if part not in conf or not isinstance(conf[part], dict):
                    conf[part] = {}
                conf = conf[part]
            conf[parts[-1]] = value
            cat = parts[0]
        else:
            cat = None
            self._config[setting] = value

        # Handle language change
        if setting == "general/language":
            i18n.switch_lang(value)
            self.update_state()

        if setting.startswith("timer/"):
            self.timer_configured = True

        if setting == "timer/paused":
            self.timer_paused = value

        if setting.startswith("timer/") and hasattr(self, "active_game_timer"):
            key = setting.split("/")[1]
            if key in self.active_game_timer:
                self.active_game_timer[key] = value

        if setting.startswith("ai/"):
            self.update_calculated_ranks()
            self.update_state()

        # Logic from ConfigPopup.update_config to restart engine if needed
        ignore = {"max_visits", "fast_visits", "max_time", "enable_ownership", "wide_root_noise"}
        if "engine" in setting and not any(ig in setting for ig in ignore):
            self.log(f"Restarting Engine after {setting} settings change")
            if self.engine:
                try:
                    self.engine.shutdown(finish=False)
                except Exception:
                    pass
            self.engine = create_engine(self, self.config("engine"))
            if self.game:
                self.game.engines = {"B": self.engine, "W": self.engine}
                if not self.should_suppress_auto_eval():
                    self.game.analyze_all_nodes(analyze_fast=True)
            self.update_state()

        # Persist to ~/.katrain/config.json just like Kivy GUI
        self.save_config(cat)

    def shutdown(self):
        if self.engine:
            try:
                self.engine.shutdown(finish=False)
            except Exception:
                pass
            self.engine = None

    def get_sgf(self):
        if not self.game or not self.game.root:
            return ""
        from katrain.web.core.paid_analysis import legacy_analysis_allowed

        if not legacy_analysis_allowed(runtime=self):
            # GameNode also adds engine feedback when a node has a manual note,
            # even with all save toggles off. Serialize detached nodes with no
            # analysis so user comments and branches survive without that feedback.
            export_root = None
            pending = [(self.game.root, None)]
            while pending:
                source, parent = pending.pop()
                node = copy.copy(source)
                node.properties = copy.deepcopy(source.properties)
                node.properties.pop("KT", None)
                node.parent, node.children = parent, []
                node.shortcut_from, node.shortcuts_to = None, []
                node.analysis_from_sgf = None
                node.clear_analysis()
                if parent is None:
                    export_root = node
                else:
                    parent.children.append(node)
                pending.extend((child, node) for child in reversed(source.children))
            return export_root.sgf(
                save_comments_player={}, save_comments_class=None, save_analysis=False, save_marks=False
            )
        trainer_config = self.config("trainer", {})
        return self.game.root.sgf(
            save_comments_player={"B": True, "W": True},
            save_comments_class=trainer_config.get("save_feedback", False),
            eval_thresholds=trainer_config.get("eval_thresholds", [12, 6, 3, 1.5, 0.5, 0]),
            save_analysis=trainer_config.get("save_analysis", False),
            save_marks=trainer_config.get("save_marks", False),
        )
