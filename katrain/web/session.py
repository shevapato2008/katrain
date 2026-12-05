import logging
import threading
import time
import uuid
import asyncio
from dataclasses import dataclass, field
from typing import Awaitable, Callable, Dict, Optional, Set, List

from starlette.websockets import WebSocket

from katrain.web.core.ai_ladder_ranked import AI_LADDER_GAME_TYPE
from katrain.web.core.box_sso import strict_box_sso_enabled
from katrain.web.core.pvp_spectator_presence import PvpSpectatorPresence
from katrain.web.interface import WebKaTrain
from katrain.web.models import GameEnd

#: 关掉一个会话的 socket 有**两种**含义,而客户端只能靠 close code + reason 分辨它们:
#:
#:   · 盒子把这一局**忘了**(闲置回收 / 名额挤掉)—— 浏览器手里那一局已经没有对应物了,
#:     它必须停下来说「这一局没了」。
#:   · 服务端**有意收尾**(认输离开 / 登出判负 / 删除会话 / 开局失败回滚)—— 该说的话
#:     在关闭之前已经沿着同一条 socket 说过了(`game_end` 广播),关闭本身不带新消息。
#:
#: 两者混用一个暗号的代价是实测出来的:HvH 里一方「离开并认输」,服务端先广播
#: `game_end{reason:'forfeit'}` 再 `remove_session`,赢的那一方在收到「你赢了」之后几毫秒
#: 被同一条 socket 用 `session_gone` 关掉 —— galaxy 的 `GameRoomPage` 用整页错误顶掉了
#: 胜利画面,kiosk 弹出的「可能是盒子重启过…」三条原因**全是假的**。
#: ⇒ `session_gone` 只属于「忘了」那两条路(`cleanup_expired` 与 `create_session` 的两个
#: 名额分支);一切经 `remove_session` 的收尾一律正常关闭。
SOCKET_CLOSE_SESSION_GONE = (1008, "session_gone")
SOCKET_CLOSE_SESSION_CLOSED = (1000, "session_closed")


@dataclass
class WebSession:
    session_id: str
    katrain: WebKaTrain
    user_id: Optional[int] = None  # Primary user (usually for AI play)
    owner_user_id: Optional[int] = (
        None  # Transient management owner (guest OR real); independent of user_id persistence key
    )
    player_b_id: Optional[int] = None  # For HvH
    player_w_id: Optional[int] = None  # For HvH
    mode: str = "play"  # "play" or "research"
    lock: threading.Lock = field(default_factory=threading.Lock)
    record_game_lock: asyncio.Lock = field(default_factory=asyncio.Lock, repr=False)
    # N22:终局收尾(先补分、再落账)的会话级串行锁。人发出的双停第二手和 AI 线程触发的收尾可能同时到,
    # 不串行的话先落账的那一方会把「终局」写进账,补出来的分数就再也进不去了(`_recorded` 已置)。
    end_game_lock: asyncio.Lock = field(default_factory=asyncio.Lock, repr=False)
    broadcast_send_lock: asyncio.Lock = field(default_factory=asyncio.Lock, repr=False)
    sockets: Set[WebSocket] = field(default_factory=set)
    spectator_presence: PvpSpectatorPresence = field(default_factory=PvpSpectatorPresence, repr=False)
    last_access: float = field(default_factory=time.time)
    last_state: Optional[Dict] = None
    pending_count_request: Optional[int] = None  # User ID that initiated count request
    pending_count_timestamp: Optional[float] = None  # Timestamp of count request
    game_ended: bool = False

    def touch(self):
        self.last_access = time.time()


class SessionManager:
    def __init__(self, session_timeout=3600, max_sessions=100, enable_engine=True):
        self.session_timeout = session_timeout
        self.max_sessions = max_sessions
        self.enable_engine = enable_engine
        self._sessions: Dict[str, WebSession] = {}
        self._lock = threading.Lock()
        self._loop = None
        self._loop_thread_id = None
        #: N22:对局在**请求之外**结束(AI 后台线程下出双停第二手 / AI 认输)时调用的收尾函数,由 server.py 装上。
        #: 人发出的请求自己也调同一个函数;两边靠 `WebSession.end_game_lock` 与 `_record_ai_game` 的幂等只收尾一次。
        self.on_game_ended: Optional[Callable[[WebSession, GameEnd], Awaitable[None]]] = None
        self.on_session_removed: Optional[Callable[[WebSession], None]] = None
        self.on_session_state: Optional[Callable[[str], None]] = None
        self.public_account_resolver: Optional[Callable[[int], Optional[Dict]]] = None

    def attach_loop(self, loop):
        self._loop = loop
        self._loop_thread_id = threading.get_ident()

    def create_session(
        self,
        katago_uuid: Optional[str] = None,
        user_id: Optional[int] = None,
        initial_game_type: str = "free",
        skip_initial_analysis: bool = False,
        _rank_owner_eligible: bool = True,
    ) -> WebSession:
        # Resolve display data before entering any runtime/manager lock.
        public_profiles = self._public_profiles((user_id,)) if _rank_owner_eligible else {}
        evicted: List[WebSession] = []
        with self._lock:
            if len(self._sessions) >= self.max_sessions:
                # 摘出来的会话在锁外关（见 `_cleanup_locked`）。名额检查仍然成立 ——
                # `_cleanup_locked` 已经把它们从 `_sessions` 里 pop 掉了，
                # 关引擎快不快不影响这个计数。
                evicted = self._cleanup_locked()
                if len(self._sessions) >= self.max_sessions:
                    self._shutdown_all(evicted, close=SOCKET_CLOSE_SESSION_GONE)
                    raise RuntimeError("Session limit reached")
            session_id = uuid.uuid4().hex
            # Use provided UUID for KataGo requests if available, otherwise session_id
            engine_user_id = katago_uuid or session_id
            katrain = WebKaTrain(force_package_config=False, enable_engine=self.enable_engine, user_id=engine_user_id)
            # Engine UUID and authenticated account identity are unrelated. Set
            # eligibility before start() can publish its very first state.
            katrain.account_user_id = user_id
            katrain.account_public_profiles = public_profiles
            katrain.membership_guard_active = getattr(self, "membership_guard_active", False)
            katrain._rank_owner_session_eligible = _rank_owner_eligible and initial_game_type in (
                "free",
                "ranked",
                "ai_ladder_ranked",
            )
            # 无人认领的会话不交付分析结果（理由见 `WebKaTrain.get_state` 的 docstring）。
            # 注意不能用 `engine_user_id` 判 —— 它对匿名会话退化成 session_id，永远为真。
            # 在线平台对局由平台权威裁定，开局期间不得交付本机分析结果。
            katrain.deliver_analysis = user_id is not None and initial_game_type != "pvp_online"
            session = WebSession(session_id=session_id, katrain=katrain, user_id=user_id)
            self._sessions[session_id] = session

        self._shutdown_all(evicted, close=SOCKET_CLOSE_SESSION_GONE)

        try:
            session.katrain.update_state_callback = lambda state, sid=session_id: self._on_state(sid, state)
            session.katrain.message_callback = lambda msg_type, data, sid=session_id: self._on_message(
                sid, msg_type, data
            )
            session.katrain.game_ended_callback = lambda end, sid=session_id: self._on_game_ended(sid, end)
            katrain.start(game_type=initial_game_type, skip_initial_analysis=skip_initial_analysis)
            session.last_state = katrain.get_state()
        except Exception:
            self.remove_session(session_id)
            raise
        return session

    def _public_profiles(self, user_ids):
        profiles = {}
        for user_id in user_ids:
            if type(user_id) is not int or user_id <= 0:
                continue
            row = self.public_account_resolver(user_id) if self.public_account_resolver else None
            profiles[user_id] = row.get("public_username") if row and row.get("id") == user_id else None
        return profiles

    def create_research_session(self, user_id: int, katago_uuid: Optional[str] = None) -> WebSession:
        session = self.create_session(katago_uuid=katago_uuid, user_id=user_id, _rank_owner_eligible=False)
        session.mode = "research"
        session.user_id = user_id
        return session

    def create_multiplayer_session(
        self,
        player_b_id: int,
        player_w_id: int,
        b_name: str = None,
        w_name: str = None,
        skip_initial_analysis: bool = False,
        initial_game_type: str = "free",
    ) -> WebSession:
        public_profiles = self._public_profiles((player_b_id, player_w_id)) if initial_game_type != "pvp_online" else {}
        primary_user_id = player_b_id if player_b_id >= 0 else player_w_id if player_w_id >= 0 else None
        session = self.create_session(
            user_id=primary_user_id,
            initial_game_type=initial_game_type,
            skip_initial_analysis=skip_initial_analysis,
            _rank_owner_eligible=False,
        )
        try:
            session.katrain.account_public_profiles = public_profiles
            session.katrain.native_account_player_ids = (
                {"B": player_b_id, "W": player_w_id} if initial_game_type != "pvp_online" else {}
            )
            session.player_b_id = player_b_id
            session.player_w_id = player_w_id
            session.game_type = initial_game_type
            session.katrain.pvp_lobby_human_session = (
                initial_game_type == "free" and player_b_id > 0 and player_w_id > 0
            )
            # 普通多人局保留既有分析行为；平台在线局不得在这里重开分析交付。
            session.katrain.deliver_analysis = initial_game_type != "pvp_online"

            # Set player names in KaTrain
            if b_name:
                session.katrain("update_player", bw="B", player_type="human", name=b_name)
            if w_name:
                session.katrain("update_player", bw="W", player_type="human", name=w_name)
        except Exception:
            self.remove_session(session.session_id)
            raise

        return session

    def get_session(self, session_id: str) -> WebSession:
        with self._lock:
            session = self._sessions.get(session_id)
            if not session:
                raise KeyError(session_id)
            session.touch()
            return session

    def list_active_multiplayer_sessions(self) -> List[WebSession]:
        with self._lock:
            return [s for s in self._sessions.values() if s.player_b_id is not None]

    def ai_ladder_liveness_targets(self) -> List[tuple]:
        """`(user_id, game_id, reservation_key, origin_device_id)` per ranked game running here.

        The heartbeat has to be sent by whoever holds the reservation key, and the key never
        leaves this process -- `/start` mints it, hands it to the cloud, and keeps it on the
        session. So liveness is reported by the server that owns the session, not by the browser:
        a closed tab does not mean the game is gone, and the device the cloud is judging is the
        box, not the page.

        What is reported is "this game is still being played here", and the binding is
        `game_ended` -- the marker the engine sets the moment a result exists (`_on_state`).
        It is deliberately NOT the settlement state. The cloud rejects a settlement
        asynchronously, inside the sync worker, which marks its queue row `failed` and never
        touches this session: a box whose settlement was refused an hour ago would go on
        reporting a game nobody is playing, the reservation would stay `active` forever, and
        the takeover rule -- which only ever asks "has this box gone quiet" -- would never
        come true. The account is then locked out of ranked play on every device it owns.

        So the rule is the honest reading of the signal rather than a proxy for it: a heartbeat
        claims someone is at the board. Once the game is over, that claim is false, whatever
        the settlement is doing.
        """

        with self._lock:
            sessions = list(self._sessions.values())
        targets: Dict[tuple, tuple] = {}
        for session in sessions:
            if getattr(session, "game_type", None) != AI_LADDER_GAME_TYPE:
                continue
            if getattr(session, "game_ended", False):
                continue
            snapshot = getattr(session, "ai_ladder_snapshot", None)
            reservation_key = getattr(session, "ai_ladder_reservation_key", None)
            game_id = getattr(snapshot, "game_id", None)
            if session.user_id is None or not game_id or not reservation_key:
                continue
            # Keyed so two sessions on one game report once. The cloud counts heartbeats to tell
            # "this client keeps a timer alive" from "this client never will", and double-counting
            # would let one box cross that threshold at twice the rate it earned.
            targets[(session.user_id, game_id)] = (
                session.user_id,
                game_id,
                reservation_key,
                getattr(session, "ai_ladder_origin_device_id", None) or "cloud-local",
            )
        return list(targets.values())

    def remove_session(self, session_id: str):
        """有意收尾一个会话。**不是**回收 —— socket 走正常关闭。

        五个调用方全是「服务端有意结束某件事」:`DELETE /api/session/{id}`、
        `/api/multiplayer/leave` 的离开判负、登出判负,以及升降级开局失败时的两处回滚。
        它们要么在关闭之前已经把结论(`game_end`)沿同一条 socket 说过了,要么这局
        压根还没交给任何客户端。用 `session_gone` 关会把「你赢了」顶成「这一局没了」,
        见 `SOCKET_CLOSE_SESSION_GONE` 上面那段。
        """
        with self._lock:
            session = self._sessions.get(session_id)
        if session:
            # The same commit boundary as bot candidate moves: deletion and
            # reservation invalidation cannot race a generated move into play.
            with session.lock:
                with self._lock:
                    if self._sessions.get(session_id) is not session:
                        return
                    self._sessions.pop(session_id)
            self._shutdown_all([session], close=SOCKET_CLOSE_SESSION_CLOSED)

    def broadcast_to_session(self, session_id: str, payload: Dict):
        try:
            session = self.get_session(session_id)
            self._schedule_broadcast(session, payload)
        except KeyError:
            pass

    @staticmethod
    def spectator_count(session: WebSession) -> int:
        return session.spectator_presence.count((session.player_b_id, session.player_w_id), session.sockets)

    def broadcast_spectator_count(self, session: WebSession, force: bool = False) -> int:
        count = self.spectator_count(session)
        changed = session.spectator_presence.mark_published(count)
        if force or changed:
            self._schedule_broadcast(
                session, {"type": "spectator_count", "count": len(session.sockets), "spectator_count": count}
            )
        return count

    def touch_http_spectator(self, session: WebSession, user_id: int) -> int:
        with self._lock:
            registered = self._sessions.get(session.session_id) is session
        if not registered:
            return self.spectator_count(session)
        if user_id not in (session.player_b_id, session.player_w_id):
            session.spectator_presence.touch_http(user_id)
        count = self.broadcast_spectator_count(session)
        self._arm_spectator_expiry(session)
        return count

    def _arm_spectator_expiry(self, session: WebSession):
        session.spectator_presence.set_expiry_handle(None)
        delay = session.spectator_presence.expiry_delay()
        if delay is not None and self._loop is not None and self._loop.is_running():
            handle = self._loop.call_later(delay, self._expire_http_spectators, session)
            session.spectator_presence.set_expiry_handle(handle)

    def _expire_http_spectators(self, session: WebSession):
        # Do not use get_session: passive presence expiry must not keep a game alive.
        with self._lock:
            registered = self._sessions.get(session.session_id) is session
        if not registered:
            session.spectator_presence.clear()
            return
        self.broadcast_spectator_count(session)
        self._arm_spectator_expiry(session)

    def clear_spectator_presence(self):
        with self._lock:
            sessions = list(self._sessions.values())
        for session in sessions:
            session.spectator_presence.clear()

    def cleanup_expired(self):
        """回收过期会话。**同步方法，不要直接在事件循环上调用** —— 见 `_cleanup_locked`。"""
        with self._lock:
            evicted = self._cleanup_locked()
        for session in evicted:
            logging.getLogger("katrain_web").info(
                "session evicted after %.0fs idle: %s", time.time() - session.last_access, session.session_id
            )
        # 关引擎与关 socket 都在**锁外**做。理由见 `_cleanup_locked` 的注释。
        self._shutdown_all(evicted, close=SOCKET_CLOSE_SESSION_GONE)

    def _shutdown_all(self, sessions: List[WebSession], close=SOCKET_CLOSE_SESSION_CLOSED):
        """逐个关停，一个失败不影响其余 —— 关停路径上再抛异常只会漏掉后面那些。

        Socket close lives HERE, not in cleanup_expired, because this method is the one
        thing all three eviction paths share: cleanup_expired's periodic sweep, and
        create_session's two capacity branches — the in-lock refusal (still over the limit
        after a sweep, raises "Session limit reached") and the post-eviction one that runs
        after the lock is released — neither of which goes through cleanup_expired at all.

        `close` 是那两种含义里的哪一种(见 `SOCKET_CLOSE_SESSION_GONE`)。默认取**正常关闭**:
        三条回收路径都在本文件里、都显式传 `SOCKET_CLOSE_SESSION_GONE`,而将来从外面接进来的
        新调用方走的是 `remove_session`,默认给它「有意收尾」才是那一侧该有的语义。

        两条语句**各自**兜异常,不共用一个 try:合在一起的话,排一个关闭任务失败会连带
        跳过这一局的 `katrain.shutdown()` —— 2G 的 RK3562 上那意味着 KataGo 进程留着不走。
        """
        for session in sessions:
            session.spectator_presence.clear()
            if self.on_session_removed:
                try:
                    self.on_session_removed(session)
                except Exception:
                    logging.getLogger("katrain_web").exception("session removal hook failed for %s", session.session_id)
            try:
                self._schedule_socket_close(session, close)
            except Exception:
                # `_schedule_socket_close` 在 `is_running()` 与真正排任务之间有个窗口:
                # 事件循环这期间停了,`create_task` / `run_coroutine_threadsafe` 会抛
                # RuntimeError。服务退出时这个窗口是真的(`server.py` 先取消 cleanup_task
                # 再调 `cleanup_expired`)。它要是掀翻整个循环,后面每一局的引擎都关不掉了。
                logging.getLogger("katrain_web").warning(
                    "scheduling socket close for session %s failed", session.session_id, exc_info=True
                )
            try:
                session.katrain.shutdown()
            except Exception:
                logging.getLogger("katrain_web").warning(
                    "shutting down session %s failed", session.session_id, exc_info=True
                )

    def _cleanup_locked(self) -> List[WebSession]:
        """在锁内把过期会话**摘出去**并返回，**不在这里关引擎**。

        2026-08-22 之前这里是就地 `session.katrain.shutdown()`，而那个 shutdown 会
        `t.join()` 三个线程、当时还没有超时。合起来的后果是：清理线程持着 `_lock`
        阻塞在 join 上，于是**每一个要取会话的请求都排在它后面**（`get_session`、
        `create_session`、`remove_session` 全都要这把锁）。本机抓到过现行：
        `sample` 采下来 25 个线程里 18 个的栈上都有 `lock_PyThread_acquire_lock`，
        主线程（uvloop 事件循环）也在其中 —— 服务进程还在、端口还听着、
        对所有请求不回话。那不是「慢」，是一条锁队列。

        锁内只做字典操作（O(n) 纯内存），关引擎放到锁外 ——
        `remove_session` 从一开始就是这么写的，这里只是补上同样的写法。
        """
        now = time.time()
        expired = [sid for sid, s in self._sessions.items() if now - s.last_access > self.session_timeout]
        evicted: List[WebSession] = []
        for sid in expired:
            session = self._sessions.get(sid)
            if session and getattr(session, "bot_game", False):
                # Bot commit takes session.lock, then manager._lock. Never wait
                # for that lock here in the reverse order; retry next sweep.
                if not session.lock.acquire(blocking=False):
                    continue
                try:
                    evicted_session = self._sessions.pop(sid, None)
                finally:
                    session.lock.release()
                session = evicted_session
            else:
                session = self._sessions.pop(sid, None)
            if session:
                evicted.append(session)

        # Clean up expired count requests (60 second timeout)
        for session in self._sessions.values():
            if session.pending_count_request is not None and session.pending_count_timestamp is not None:
                if now - session.pending_count_timestamp > 60:
                    session.pending_count_request = None
                    session.pending_count_timestamp = None
                    # Broadcast timeout notification
                    self._schedule_broadcast(session, {"type": "count_timeout", "data": {}})

        return evicted

    def _on_state(self, session_id: str, state: Dict):
        try:
            session = self.get_session(session_id)
        except KeyError:
            return
        if state.get("end_result") and not state.get("awaiting_count"):
            session.game_ended = True
        session.last_state = state
        if self.on_session_state:
            self.on_session_state(session_id)
        state["sockets_count"] = len(session.sockets)
        if not strict_box_sso_enabled():
            state["spectator_count"] = self.spectator_count(session)
        self._schedule_broadcast(session, {"type": "game_update", "state": state})

    def _on_game_ended(self, session_id: str, end: GameEnd):
        """AI 后台线程写出新的终局事实时由 `WebKaTrain.game_ended_callback` 调(N22)。只有这一个触发点 ——
        `_on_state` 分不出「刚在这里下完」和「翻到了一份载入棋谱的双停终点」。
        `end` 是 AI 线程在广播**之前**捕获的终局事实,原样交给收尾;事件循环里不按游标重推(r1 C4)。"""
        try:
            session = self.get_session(session_id)
        except KeyError:
            return
        if getattr(session.katrain, "pvp_lobby_awaiting_count", False) is not True:
            session.game_ended = True
        self._schedule_game_ended(session, end)

    def _schedule_game_ended(self, session: WebSession, end: GameEnd):
        """把收尾交给事件循环。研究模式不收尾:那里下出的双停不是「下完了一局」。"""
        hook = self.on_game_ended
        if hook is None or session.mode == "research":
            return
        if not self._loop or not self._loop.is_running():
            return

        def _log_failure(fut):
            if fut.cancelled():
                return
            exc = fut.exception()
            if exc is not None:
                logging.getLogger("katrain_web").error("game-ended hook failed for %s: %s", session.session_id, exc)

        if threading.get_ident() == self._loop_thread_id:
            self._loop.create_task(hook(session, end)).add_done_callback(_log_failure)
        else:
            asyncio.run_coroutine_threadsafe(hook(session, end), self._loop).add_done_callback(_log_failure)

    def _on_message(self, session_id: str, msg_type: str, data: Dict):
        try:
            session = self.get_session(session_id)
        except KeyError:
            return
        self._schedule_broadcast(session, {"type": msg_type, "data": data})

    def _schedule_broadcast(self, session: WebSession, payload: Dict):
        if not self._loop or not self._loop.is_running():
            return

        def _log_failure(task):
            if task.cancelled():
                return
            exc = task.exception()
            if exc is not None:
                logging.getLogger("katrain_web").error("broadcast task failed for %s: %s", session.session_id, exc)

        def _start_broadcast():
            self._loop.create_task(self._broadcast_payload(session, payload)).add_done_callback(_log_failure)

        # Both callers enter the same FIFO. A direct on-loop create_task can
        # otherwise overtake an already queued background-thread publication.
        self._loop.call_soon_threadsafe(_start_broadcast)

    async def _broadcast_payload(self, session: WebSession, payload: Dict):
        # Keep each whole multi-socket publication ahead of the next one even
        # when a socket yields. No synchronous game/session lock spans this I/O.
        async with session.broadcast_send_lock:
            sockets = list(session.sockets)
            if not sockets:
                return

            async def _send_one(ws):
                try:
                    await asyncio.wait_for(ws.send_json(payload), timeout=1.0)
                    return None
                except Exception:
                    return ws

            results = await asyncio.gather(*(_send_one(ws) for ws in sockets))
            stale = [ws for ws in results if ws is not None]
            for ws in stale:
                session.sockets.discard(ws)
                session.spectator_presence.leave_socket(ws)
            if stale and not strict_box_sso_enabled():
                self.broadcast_spectator_count(session, force=True)

    def _schedule_socket_close(self, session: WebSession, close):
        """Close a session's game sockets, on the loop.

        A session the server has forgotten whose socket is still open is worse than a
        closed one: the browser cannot tell a dead game from a live one, so it keeps
        offering actions that can only fail. Measured on RK3562 2026-09-20.

        `close` 没有默认值,故意的:它说的是「忘了」还是「有意收尾」,而这两个的默认值不一样。
        唯一有默认值的是 `_shutdown_all`,那里默认给「有意收尾」;三条回收路径显式传另一个。

        The call made HERE is non-blocking — create_task / run_coroutine_threadsafe
        neither awaits nor blocks — but it is not always made outside self._lock: the
        socket-close WORK runs on the loop in every case (that part follows
        _schedule_broadcast's thread discipline), while the scheduling call itself is
        made *under* self._lock on create_session's in-lock capacity refusal (the branch
        that raises "Session limit reached"). Don't add anything blocking to this method — a
        `future.result()`, a metrics call, a synchronous log flush — or that branch
        reproduces the production lock queue `_cleanup_locked`'s docstring records.
        """
        if not session.sockets:
            return
        if not self._loop or not self._loop.is_running():
            return

        def _log_failure(fut):
            if fut.cancelled():
                return
            exc = fut.exception()
            if exc is not None:
                logging.getLogger("katrain_web").warning("closing sockets failed: %s", exc)

        if threading.get_ident() == self._loop_thread_id:
            self._loop.create_task(self._close_sockets(session, close)).add_done_callback(_log_failure)
        else:
            asyncio.run_coroutine_threadsafe(self._close_sockets(session, close), self._loop).add_done_callback(
                _log_failure
            )

    @staticmethod
    async def _close_sockets(session: WebSession, close):
        """`close` is the (code, reason) pair from the two named above: 1008 +
        "session_gone" is the contract the web client's recovery keys on, and it must be
        sent ONLY when the box forgot this session. Closed concurrently, each bounded by
        its own timeout, so one socket that never acks the close handshake — e.g. a kiosk
        that lost its network, exactly the scenario this exists for — cannot delay the
        rest of the room.
        """
        await asyncio.gather(*(SessionManager._close_one_socket(session, ws, close) for ws in list(session.sockets)))

    @staticmethod
    async def _close_one_socket(session: WebSession, ws, close, timeout: float = 2.0):
        """Iterate-a-snapshot-and-discard lives in the caller; this does one socket only,
        so a hang here (wait_for timeout) or a failure (already disconnected) never
        stops its siblings from being attempted or discarded."""
        code, reason = close
        try:
            await asyncio.wait_for(ws.close(code=code, reason=reason), timeout=timeout)
        except Exception:
            pass  # already disconnected, or never acked in time — nothing left to tell it
        # /ws's own finally: discards the same socket from its cleanup; Set.discard is idempotent.
        session.sockets.discard(ws)
        session.spectator_presence.leave_socket(ws)


@dataclass
class Match:
    match_id: str
    player1_id: int
    player2_id: int
    game_type: str
    player1_socket: WebSocket
    player2_socket: WebSocket


class Matchmaker:
    def __init__(self):
        self._queues: Dict[object, List[Dict]] = {}
        # User -> reservation token, replaced by session_id once room creation succeeds.
        self._active_users: Dict[int, str] = {}
        self._lock = threading.Lock()

    def add_to_queue(
        self, user_id: int, game_type: str, websocket: WebSocket, *, rung: int | None = None
    ) -> Optional[Match]:
        import logging

        logger = logging.getLogger("katrain_web")
        with self._lock:
            if game_type not in ("free", "rated"):
                logger.warning(f"Invalid game_type requested: {game_type}")
                return None
            if user_id in self._active_users:
                raise ValueError("user already has an active lobby game")
            # `rung=None` only supports older direct Matchmaker users. The public
            # lobby always supplies an authoritative placed rung.
            key = rung if rung is not None else game_type
            queue = self._queues.setdefault(key, [])
            for other_key, other_queue in self._queues.items():
                if other_key != key:
                    other_queue[:] = [entry for entry in other_queue if entry["user_id"] != user_id]

            # Check if user already in queue
            for entry in queue:
                if entry["user_id"] == user_id:
                    logger.info(f"User {user_id} already in {game_type} queue, updating socket.")
                    entry["websocket"] = websocket  # Update socket
                    return None

            # Check for existing match
            if queue:
                opponent = queue.pop(0)
                if opponent["user_id"] in self._active_users:
                    raise ValueError("queued user already has an active lobby game")
                match_id = uuid.uuid4().hex
                self._active_users[opponent["user_id"]] = match_id
                self._active_users[user_id] = match_id
                logger.info(f"Match found in {game_type} queue! User {user_id} matched with User {opponent['user_id']}")
                return Match(
                    match_id=match_id,
                    player1_id=opponent["user_id"],
                    player2_id=user_id,
                    game_type="free" if rung is not None else game_type,
                    player1_socket=opponent["websocket"],
                    player2_socket=websocket,
                )
            else:
                logger.info(f"Adding User {user_id} to {game_type} queue. Queue size now: {len(queue) + 1}")
                queue.append({"user_id": user_id, "websocket": websocket})
                return None

    def reserve_invitation(self, user_a: int, user_b: int) -> str | None:
        with self._lock:
            if user_a in self._active_users or user_b in self._active_users:
                return None
            token = uuid.uuid4().hex
            self._active_users[user_a] = token
            self._active_users[user_b] = token
            for queue in self._queues.values():
                queue[:] = [entry for entry in queue if entry["user_id"] not in (user_a, user_b)]
            return token

    def bind_session(self, token: str, session_id: str, *user_ids: int) -> bool:
        with self._lock:
            if not user_ids or any(self._active_users.get(user_id) != token for user_id in user_ids):
                return False
            for user_id in user_ids:
                self._active_users[user_id] = session_id
            return True

    def release_users(self, *user_ids: int, owner: str) -> None:
        with self._lock:
            for user_id in user_ids:
                if self._active_users.get(user_id) == owner:
                    del self._active_users[user_id]

    def reserve_queued_for_bot(self, user_id: int, rung: int, websocket: WebSocket) -> str | None:
        with self._lock:
            queue = self._queues.get(rung, [])
            if user_id in self._active_users:
                return None
            for index, entry in enumerate(queue):
                if entry["user_id"] == user_id and entry["websocket"] is websocket:
                    queue.pop(index)
                    token = uuid.uuid4().hex
                    self._active_users[user_id] = token
                    return token
            return None

    def has_waiters(self) -> bool:
        with self._lock:
            return any(queue for queue in self._queues.values())

    def remove_from_queue(self, user_id: int, websocket: WebSocket | None = None):
        with self._lock:
            for queue in self._queues.values():
                for i, entry in enumerate(queue):
                    if entry["user_id"] == user_id and (websocket is None or entry["websocket"] is websocket):
                        queue.pop(i)
                        return True
        return False


class LobbyManager:
    def __init__(self):
        self._online_users: Dict[int, Set[WebSocket]] = {}
        self._lock = threading.Lock()
        # (inviter_id, invitee_id) -> time.monotonic() 发出时刻。见 record_invite。
        self._pending_invites: Dict[tuple[int, int], float] = {}

    def add_user(self, user_id: int, websocket: WebSocket):
        with self._lock:
            if user_id not in self._online_users:
                self._online_users[user_id] = set()
            self._online_users[user_id].add(websocket)

    def remove_user(self, user_id: int, websocket: WebSocket):
        with self._lock:
            if user_id in self._online_users:
                self._online_users[user_id].discard(websocket)
                if not self._online_users[user_id]:
                    del self._online_users[user_id]

    def get_online_user_ids(self) -> List[int]:
        with self._lock:
            return list(self._online_users.keys())

    # ── 直邀的 pending 记录（2026-08-25，S1）─────────────────────────────────
    #
    # `accept_invite` 原来拿客户端给的**任意** target_id 直接 create_multiplayer_session，
    # 再把 match_found 推给对方的 socket —— 对方前端收到就导航进对局室
    # ⇒ **任何登录用户都能把任意在线用户拽进一局棋**，被拽的人一次点击都没有过。
    #
    # 只校验「不是自己 + 对方在线」是**装饰品**：攻击者本来传的就是在线用户。
    # 真正的判别位只能是「这个人到底邀请过我没有」，所以必须有一份记录。
    #
    # 放内存里就够，不进库：邀请只在**双方都连着 `/ws/lobby` 的那段时间**里有意义，
    # 进程一重启大厅本来也空了。TTL 是为了不让一次没人理的邀请永久挂着。
    INVITE_TTL_SECONDS = 120

    def record_invite(self, inviter_id: int, invitee_id: int) -> None:
        """记下 inviter → invitee 这一次邀请（同一对会被后一次覆盖，刷新 TTL）。"""
        now = time.monotonic()
        with self._lock:
            # 顺手清掉过期的，省得这个 dict 随进程寿命单调增长。
            self._pending_invites = {
                k: t for k, t in self._pending_invites.items() if now - t < self.INVITE_TTL_SECONDS
            }
            self._pending_invites[(inviter_id, invitee_id)] = now

    def consume_invite(self, inviter_id: int, invitee_id: int) -> bool:
        """有未过期的邀请就消费掉并返回 True。**一次性** —— 同一封邀请不能开两局。"""
        with self._lock:
            issued = self._pending_invites.pop((inviter_id, invitee_id), None)
        return issued is not None and time.monotonic() - issued < self.INVITE_TTL_SECONDS

    def discard_invites_for(self, user_id: int) -> None:
        """这个人下线了：他发出的和收到的邀请一并作废。"""
        with self._lock:
            self._pending_invites = {
                (a, b): t for (a, b), t in self._pending_invites.items() if a != user_id and b != user_id
            }

    async def broadcast(self, payload: Dict):
        with self._lock:
            all_sockets = [ws for sockets in self._online_users.values() for ws in sockets]

        for ws in all_sockets:
            try:
                await ws.send_json(payload)
            except Exception:
                pass
