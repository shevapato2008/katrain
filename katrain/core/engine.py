import sys
import http.client
import requests
from requests.adapters import HTTPAdapter
import urllib3.exceptions
import logging
import copy
import json
import os
import platform
import queue
import shlex
import subprocess
import threading
import time
import traceback
from types import MappingProxyType
from typing import Callable, Dict, List, Optional

from katrain.core.constants import (
    OUTPUT_DEBUG,
    OUTPUT_ERROR,
    OUTPUT_EXTRA_DEBUG,
    OUTPUT_INFO,
    OUTPUT_KATAGO_STDERR,
    DATA_FOLDER,
    KATAGO_EXCEPTION,
    PONDERING_REPORT_DT,
)
from katrain.core.game_node import GameNode
from katrain.core.lang import i18n
from katrain.core.sgf_parser import Move
from katrain.core.utils import find_package_resource, json_truncate_arrays


class HttpCapabilityError(ValueError):
    pass


def _is_stale_connection_error(exc: BaseException) -> bool:
    """Return True only when an idle pooled HTTP socket closed before a response arrived."""
    stack = [exc]
    seen = set()
    stale = False
    stale_types = (
        http.client.RemoteDisconnected,
        urllib3.exceptions.ProtocolError,
        ConnectionResetError,
        BrokenPipeError,
    )
    while stack:
        cur = stack.pop()
        if id(cur) in seen:
            continue
        seen.add(id(cur))
        if isinstance(cur, (requests.exceptions.Timeout, ConnectionRefusedError, requests.exceptions.HTTPError)):
            return False
        if isinstance(cur, stale_types):
            stale = True
        if cur.__cause__ is not None:
            stack.append(cur.__cause__)
        if cur.__context__ is not None:
            stack.append(cur.__context__)
        reason = getattr(cur, "reason", None)
        if isinstance(reason, BaseException):
            stack.append(reason)
        for arg in getattr(cur, "args", ()):
            if isinstance(arg, BaseException):
                stack.append(arg)
    return stale


def _is_capability_schema_one(value):
    return type(value) is int and value == 1


def _freeze_capabilities(value):
    if isinstance(value, dict):
        return MappingProxyType({key: _freeze_capabilities(item) for key, item in value.items()})
    if isinstance(value, list):
        return tuple(_freeze_capabilities(item) for item in value)
    return value


def _normalized_capabilities(data):
    if not isinstance(data, dict) or not _is_capability_schema_one(data.get("capability_schema")):
        return _freeze_capabilities({})
    return _freeze_capabilities(copy.deepcopy(data))


def _nonempty_string(value):
    return isinstance(value, str) and bool(value.strip())


def _validate_certified_capabilities(data):
    if not isinstance(data, dict) or not _is_capability_schema_one(data.get("capability_schema")):
        raise HttpCapabilityError("Unsupported HTTP engine capability schema")
    if not _nonempty_string(data.get("katago_version")):
        raise HttpCapabilityError("HTTP engine capability is missing katago_version")
    default_model = data.get("default_model")
    models = data.get("models")
    if not _nonempty_string(default_model):
        raise HttpCapabilityError("HTTP engine capability is missing default_model")
    if not isinstance(models, dict) or not models:
        raise HttpCapabilityError("HTTP engine capability has no models")
    if default_model not in models:
        raise HttpCapabilityError("HTTP engine default_model is not present in models")
    for alias, model in models.items():
        if not _nonempty_string(alias) or not isinstance(model, dict):
            raise HttpCapabilityError("HTTP engine capability has an invalid model alias")
        if type(model.get("running")) is not bool:
            raise HttpCapabilityError(f"HTTP engine model {alias!r} has invalid running state")
        if type(model.get("has_human_model")) is not bool:
            raise HttpCapabilityError(f"HTTP engine model {alias!r} has invalid human-model state")
        if not _nonempty_string(model.get("model_path")) or not _nonempty_string(model.get("model_sha256")):
            raise HttpCapabilityError(f"HTTP engine model {alias!r} has malformed identity")
        if model.get("model_sha256_verified") is not True:
            raise HttpCapabilityError(f"HTTP engine model {alias!r} identity is not verified")
        if model.get("has_human_model") is True and not _has_verified_human_model(model):
            raise HttpCapabilityError(f"HTTP engine model {alias!r} has malformed human model identity")


def _has_verified_human_model(model):
    return bool(
        model.get("has_human_model") is True
        and _nonempty_string(model.get("human_model_path"))
        and _nonempty_string(model.get("human_model_sha256"))
        and model.get("human_model_sha256_verified") is True
    )


class BaseEngine:  # some common elements between analysis and contribute engine
    PONDER_KEY = "_kt_continuous"
    supports_per_query_model = False

    #: 别名 -> KataGo 认得的规则名。
    #:
    #: ⚠️ **查不到的会静默回退到 japanese**(见 `get_rules` 最后一行)—— 而「回退」在这里
    #: 不是降级,是换了一种记分法:面积计分的局会按数目法算,胜负直接不一样,而且屏上
    #: 看不出任何异常。所以**前端能送出来的每一个规则值都必须在这张表里**,
    #: `tests/test_rules_wire.py` 逐个核它。
    #:
    #: `button` = KataGo 的 `aga-button` 预设(AREA + 情况超级劫 + hasButton + WHB N-1,
    #: 默认贴目 7.0)。「AI 赛规则」就是它:先停一手的一方多得半目,把数子法那半目的
    #: 奇偶差抹平(`KataGo/docs/rules.html`)。KataGo **不支持数目法配 button**。
    RULESETS_ABBR = [
        ("jp", "japanese"),
        ("cn", "chinese"),
        ("ko", "korean"),
        ("aga", "aga"),
        ("button", "aga-button"),
        ("tt", "tromp-taylor"),
        ("nz", "new zealand"),
        ("stone_scoring", "stone_scoring"),
    ]
    RULESETS = {fromkey: name for abbr, name in RULESETS_ABBR for fromkey in [abbr, name]}

    def __init__(self, katrain, config):
        self.katrain = katrain
        self.config = config
        self.base_priority = 0
        self.override_settings = {}
        self.game_id = None
        self.user_id = None

    def set_game_id(self, game_id):
        self.game_id = game_id

    def set_user_id(self, user_id):
        self.user_id = user_id

    @staticmethod
    def get_rules(ruleset):
        if ruleset.strip().startswith("{"):
            try:
                ruleset = json.loads(ruleset)
            except json.JSONDecodeError:
                pass
        if isinstance(ruleset, dict):
            return ruleset
        return KataGoEngine.RULESETS.get(str(ruleset).lower(), "japanese")

    def advance_showing_game(self):
        pass  # avoid transitional error

    def ladder_extra_settings(self, native_settings, main_model):
        if main_model is not None:
            raise ValueError("This engine does not support per-query model selection")
        return copy.deepcopy(native_settings)

    def require_ladder_capability(self, main_model, human_required):
        if main_model is not None:
            raise ValueError("This engine does not support per-query model selection")
        if human_required and not getattr(self, "has_human_model", False):
            raise ValueError("This engine does not have the required human model")
        return None

    def status(self):
        return ""  # avoid transitional error

    def get_engine_path(self, exe):
        if not exe:
            if sys.platform.startswith("win"):
                exe = "katrain/KataGo/katago.exe"
            elif sys.platform.startswith("linux"):
                exe = "katrain/KataGo/katago"
            else:
                exe = find_package_resource("katrain/KataGo/katago-osx")  # github actions built
                if not os.path.isfile(exe) or "arm64" in platform.version().lower():
                    exe = "katago"  # e.g. MacOS after brewing
        if exe.startswith("katrain"):
            exe = find_package_resource(exe)
        exepath, exename = os.path.split(exe)

        if exepath and not os.path.isfile(exe):
            self.on_error(i18n._("Kata exe not found").format(exe=exe), "KATAGO-EXE")
            return None
        elif not exepath:
            paths = os.getenv("PATH", ".").split(os.pathsep) + ["/opt/homebrew/bin/"]
            exe_with_paths = [os.path.join(path, exe) for path in paths if os.path.isfile(os.path.join(path, exe))]
            if not exe_with_paths:
                self.on_error(i18n._("Kata exe not found in path").format(exe=exe), "KATAGO-EXE")
                return None
            exe = exe_with_paths[0]
        return exe

    def on_error(self, message, code, allow_popup):
        print("ERROR", message, code)

    def build_analysis_query(
        self,
        analysis_node: GameNode,
        visits: int = None,
        analyze_fast: bool = False,
        time_limit=True,
        find_alternatives: bool = False,
        region_of_interest: Optional[List] = None,
        priority: int = 0,
        ponder=False,  # infinite visits, cancellable
        ownership: Optional[bool] = None,
        next_move: Optional[GameNode] = None,
        extra_settings: Optional[Dict] = None,
        include_policy=True,
        report_every: Optional[float] = None,
    ):
        if extra_settings is not None and "model" in extra_settings and not self.supports_per_query_model:
            raise ValueError("Native KataGo does not support per-query model selection")
        nodes = analysis_node.nodes_from_root
        moves = [m for node in nodes for m in node.moves]
        initial_stones = [m for node in nodes for m in node.placements]
        clear_placements = [m for node in nodes for m in node.clear_placements]
        if clear_placements:  # TODO: support these
            self.katrain.log(f"Not analyzing node {analysis_node} as there are AE commands in the path", OUTPUT_DEBUG)
            return None, visits

        if next_move:
            moves.append(next_move)
        if ownership is None:
            ownership = self.config["_enable_ownership"] and not next_move

        if visits is None:
            visits = self.config["max_visits"]
            if analyze_fast and self.config.get("fast_visits"):
                visits = self.config["fast_visits"]

        size_x, size_y = analysis_node.board_size

        if find_alternatives:
            avoid = [
                {
                    "moves": list(analysis_node.analysis["moves"].keys()),
                    "player": analysis_node.next_player,
                    "untilDepth": 1,
                }
            ]
        elif region_of_interest:
            xmin, xmax, ymin, ymax = region_of_interest
            avoid = [
                {
                    "moves": [
                        Move((x, y)).gtp()
                        for x in range(0, size_x)
                        for y in range(0, size_y)
                        if x < xmin or x > xmax or y < ymin or y > ymax
                    ],
                    "player": player,
                    "untilDepth": 1,  # tried a large number here, or 2, but this seems more natural
                }
                for player in "BW"
            ]
        else:
            avoid = []

        settings = copy.copy(self.override_settings)
        settings["wideRootNoise"] = self.config["wide_root_noise"]
        if time_limit:
            settings["maxTime"] = self.config["max_time"]

        query = {
            "rules": self.get_rules(analysis_node.ruleset),
            "priority": self.base_priority + priority,
            "analyzeTurns": [len(moves)],
            "maxVisits": visits,
            "komi": analysis_node.komi,
            "boardXSize": size_x,
            "boardYSize": size_y,
            "includeOwnership": ownership and not next_move,
            "includeMovesOwnership": ownership and not next_move,
            "includePolicy": include_policy,
            "initialStones": [[m.player, m.gtp()] for m in initial_stones],
            "initialPlayer": analysis_node.initial_player,
            "moves": [[m.player, m.gtp()] for m in moves],
            "overrideSettings": {**settings, **(extra_settings or {})},
            self.PONDER_KEY: ponder,
        }
        if self.game_id:
            query["gameId"] = self.game_id
        if self.user_id:
            query["userId"] = self.user_id
        if report_every is not None:
            query["reportDuringSearchEvery"] = report_every
        if avoid:
            query["avoidMoves"] = avoid
        return query, visits


class KataGoEngine(BaseEngine):
    """Starts and communicates with the KataGO analysis engine"""

    def __init__(self, katrain, config):
        super().__init__(katrain, config)

        self.allow_recovery = self.config.get("allow_recovery", True)  # if false, don't give popups
        self.queries = {}  # outstanding query id -> start time and callback
        self.ponder_query = None
        self.query_counter = 0
        self.katago_process = None
        self.base_priority = 0
        self.override_settings = {"reportAnalysisWinratesAs": "BLACK"}  # force these settings
        self.analysis_thread = None
        self.stderr_thread = None
        self.write_stdin_thread = None
        self.shell = False
        self.write_queue = queue.Queue()
        self.thread_lock = threading.Lock()
        self.has_human_model = False
        if config.get("altcommand", ""):
            self.command = config["altcommand"]
            self.shell = True
        else:
            model = find_package_resource(config["model"])
            cfg = find_package_resource(config["config"])
            exe = self.get_engine_path(config.get("katago", "").strip())

            if not exe:
                return

            # Add human model to command if provided
            if config.get("humanlike_model", ""):
                human_model_path = find_package_resource(config.get("humanlike_model", ""))
                if os.path.isfile(human_model_path):
                    self.command = shlex.split(
                        f'"{exe}" analysis -model "{model}" -human-model "{human_model_path}" -config "{cfg}" -override-config "homeDataDir={os.path.expanduser(DATA_FOLDER)}"'
                    )
                    self.has_human_model = True
                else:
                    self.katrain.log(f"Human model not found at {human_model_path}", -1)
                    # Fall back to regular command without human model
                    self.command = shlex.split(
                        f'"{exe}" analysis -model "{model}" -config "{cfg}" -override-config "homeDataDir={os.path.expanduser(DATA_FOLDER)}"'
                    )
            else:
                # Regular command without human model
                self.command = shlex.split(
                    f'"{exe}" analysis -model "{model}" -config "{cfg}" -override-config "homeDataDir={os.path.expanduser(DATA_FOLDER)}"'
                )
        self.start()

    def on_error(self, message, code=None, allow_popup=True):
        self.katrain.log(message, OUTPUT_ERROR)
        if self.allow_recovery and allow_popup:
            self.katrain("engine_recovery_popup", message, code)

    def start(self):
        with self.thread_lock:
            self.write_queue = queue.Queue()
            try:
                self.katrain.log(f"Starting local KataGo engine with command: {' '.join(self.command)}", OUTPUT_INFO)
                startupinfo = None
                if hasattr(subprocess, "STARTUPINFO"):
                    startupinfo = subprocess.STARTUPINFO()
                    startupinfo.dwFlags |= subprocess.STARTF_USESHOWWINDOW  # stop command box popups on win/pyinstaller
                self.katago_process = subprocess.Popen(
                    self.command,
                    startupinfo=startupinfo,
                    stdin=subprocess.PIPE,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    shell=self.shell,
                )
                self.katrain.log(f"KataGo process started with PID: {self.katago_process.pid}", OUTPUT_INFO)
            except (FileNotFoundError, PermissionError, OSError) as e:
                self.on_error(i18n._("Starting Kata failed").format(command=self.command, error=e), code="c")
                return  # don't start
            self.analysis_thread = threading.Thread(target=self._analysis_read_thread, daemon=True)
            self.stderr_thread = threading.Thread(target=self._read_stderr_thread, daemon=True)
            self.write_stdin_thread = threading.Thread(target=self._write_stdin_thread, daemon=True)
            self.analysis_thread.start()
            self.stderr_thread.start()
            self.write_stdin_thread.start()

    def on_new_game(self):
        self.base_priority += 1
        if not self.is_idle():
            with self.thread_lock:
                self.write_queue = queue.Queue()
                self.terminate_queries(only_for_node=None, lock=False)
                self.ponder_query = None
                self.queries = {}

    def terminate_queries(self, only_for_node=None, lock=True):
        if lock:
            with self.thread_lock:
                return self.terminate_queries(only_for_node=only_for_node, lock=False)
        for query_id, (_, _, _, _, node) in list(self.queries.items()):
            if only_for_node is None or only_for_node is node:
                self.terminate_query(query_id)

    def stop_pondering(self):
        pq = self.ponder_query
        if pq:
            self.terminate_query(pq["id"], ignore_further_results=False)
        self.ponder_query = None

    def terminate_query(self, query_id, ignore_further_results=True):
        self.katrain.log(f"Terminating query {query_id}", OUTPUT_DEBUG)

        if query_id is not None:
            self.send_query({"action": "terminate", "terminateId": query_id}, None, None)
            if ignore_further_results:
                self.queries.pop(query_id, None)

    def restart(self):
        self.queries = {}
        self.shutdown(finish=False)
        self.start()

    def check_alive(self, os_error="", exception_if_dead=False, maybe_open_recovery=False):
        ok = self.katago_process and self.katago_process.poll() is None
        if not ok and exception_if_dead:
            if self.katago_process:
                code = self.katago_process and self.katago_process.poll()
                if code == 3221225781:
                    died_msg = i18n._("Engine missing DLL")
                else:
                    died_msg = i18n._("Engine died unexpectedly").format(error=f"{os_error} status {code}")
                if code != 1:  # deliberate exit
                    self.on_error(died_msg, code, allow_popup=maybe_open_recovery)
                self.katago_process = None  # return from threads
            else:
                self.katrain.log(i18n._("Engine died unexpectedly").format(error=os_error), OUTPUT_DEBUG)
        return ok

    def wait_to_finish(self):
        while self.queries and self.katago_process and self.katago_process.poll() is None:
            time.sleep(0.1)

    # 关停时每个线程 / 子进程各等这么久。两个都是**上界**，不是期望值 ——
    # 正常情况下 terminate() 之后毫秒级就结束了。有上界是因为没上界的那一版
    # 会把调用方永远挂住（见下面的注释）。
    SHUTDOWN_JOIN_TIMEOUT = 5.0
    SHUTDOWN_REAP_TIMEOUT = 5.0

    def shutdown(self, finish=False):
        """关停引擎：终止子进程、回收它、等读写线程退出。

        2026-08-22 修的两件事（都是在本机抓到现行之后才确认的，不是读代码猜的）：

        1. **`t.join()` 没有超时。** 这个方法被 `SessionManager._cleanup_locked()`
           在**持有 `_lock` 的情况下**调用，而那条清理跑在 asyncio 事件循环上。
           于是 KataGo 只要有一个线程不退，事件循环就永远卡在这里，
           整个 web 服务对所有请求无响应 —— 进程还在、端口还听着、什么都不回。
           用 `sample <pid>` 采到的栈：主线程（uvloop 事件循环）停在
           `lock_PyThread_acquire_lock`，25 个线程里 18 个的栈上都有同一把锁，
           没有一个停在阻塞 `read()` 上。那是一条锁队列，不是「慢」。
           （持锁那一半在 `session.py` 一起改掉了；这里补的是超时上界。）

        2. **`terminate()` 之后从不 `wait()`。** SIGTERM 只是发个信号，
           不回收就留下僵尸子进程 —— 同一次抓现行里确实看到一个。

        超时之后只记日志、不抛：关停路径上再抛一个异常，只会让调用方连
        「已经尽力关掉了」这一步都走不完。线程是 daemon，进程退出时不会被它们挡住。
        """
        process = self.katago_process
        if finish and process:
            self.wait_to_finish()
        if process:
            self.katago_process = None
            self.katrain.log("Terminating KataGo process", OUTPUT_DEBUG)
            process.terminate()
            try:
                process.wait(timeout=self.SHUTDOWN_REAP_TIMEOUT)
            except subprocess.TimeoutExpired:
                self.katrain.log(
                    f"KataGo process ignored SIGTERM for {self.SHUTDOWN_REAP_TIMEOUT}s, killing it", OUTPUT_ERROR
                )
                process.kill()
                try:
                    process.wait(timeout=self.SHUTDOWN_REAP_TIMEOUT)
                except subprocess.TimeoutExpired:
                    self.katrain.log("KataGo process could not be reaped; it will be left as a zombie", OUTPUT_ERROR)
            self.katrain.log("Terminated KataGo process", OUTPUT_DEBUG)
        if finish is not None:  # don't care if exiting app
            for t in [self.write_stdin_thread, self.analysis_thread, self.stderr_thread]:
                if t:
                    t.join(timeout=self.SHUTDOWN_JOIN_TIMEOUT)
                    if t.is_alive():
                        self.katrain.log(
                            f"KataGo {t.name} did not exit within {self.SHUTDOWN_JOIN_TIMEOUT}s; "
                            f"giving up on it (daemon thread, will not block exit)",
                            OUTPUT_ERROR,
                        )

    def is_idle(self):
        return not self.queries and self.write_queue.empty()

    def queries_remaining(self):
        return len(self.queries) + int(not self.write_queue.empty())

    def _read_stderr_thread(self):
        while self.katago_process is not None:
            try:
                line = self.katago_process.stderr.readline()
                if line:
                    if b"Uncaught exception" in line or b"what()" in line:  # linux=what
                        msg = f"KataGo Engine Failed: {line.decode(errors='ignore')[9:].strip()}"
                        self.on_error(msg, KATAGO_EXCEPTION)
                        return
                    try:
                        self.katrain.log(line.decode(errors="ignore").strip(), OUTPUT_KATAGO_STDERR)
                    except Exception as e:
                        print("ERROR in processing KataGo stderr:", line, "Exception", e)
                elif not self.check_alive(exception_if_dead=True):
                    return
            except Exception as e:
                self.katrain.log(f"Exception in reading stderr: {e}", OUTPUT_DEBUG)
                return

    def _analysis_read_thread(self):
        while self.katago_process is not None:
            try:
                line = self.katago_process.stdout.readline().strip()
                if self.katago_process and not line:
                    if not self.check_alive(exception_if_dead=True, maybe_open_recovery=True):
                        return
            except OSError as e:
                self.check_alive(os_error=str(e), exception_if_dead=True, maybe_open_recovery=True)
                return

            if b"Uncaught exception" in line:
                msg = f"KataGo Engine Failed: {line.decode(errors='ignore')}"
                self.on_error(msg, KATAGO_EXCEPTION)
                return
            if not line:
                continue
            try:
                analysis = json.loads(line)
                if "id" not in analysis:
                    self.katrain.log(f"Error without ID {analysis} received from KataGo", OUTPUT_ERROR)
                    continue
                query_id = analysis["id"]
                if query_id not in self.queries:
                    if analysis.get("action") != "terminate":
                        self.katrain.log(
                            f"Query result {query_id} discarded -- recent new game or node reset?", OUTPUT_DEBUG
                        )
                    continue
                callback, error_callback, start_time, next_move, _ = self.queries[query_id]
                if "error" in analysis:
                    del self.queries[query_id]
                    if error_callback:
                        error_callback(analysis)
                    elif not (next_move and "Illegal move" in analysis["error"]):  # sweep
                        self.katrain.log(f"{analysis} received from KataGo", OUTPUT_ERROR)
                elif "warning" in analysis:
                    self.katrain.log(f"{analysis} received from KataGo", OUTPUT_DEBUG)
                elif "terminateId" in analysis:
                    self.katrain.log(f"{analysis} received from KataGo", OUTPUT_DEBUG)
                else:
                    partial_result = analysis.get("isDuringSearch", False)
                    if not partial_result:
                        del self.queries[query_id]
                    time_taken = time.time() - start_time
                    results_exist = (
                        not analysis.get("noResults", False) and "moveInfos" in analysis and "rootInfo" in analysis
                    )
                    self.katrain.log(
                        f"[{time_taken:.1f}][{query_id}][{'....' if partial_result else 'done'}] KataGo analysis received: {len(analysis.get('moveInfos',[]))} candidate moves, {analysis.get('rootInfo', {}).get('visits', 'n/a') if results_exist else 'n/a'} visits",
                        OUTPUT_DEBUG,
                    )
                    self.katrain.log(json_truncate_arrays(analysis), OUTPUT_EXTRA_DEBUG)
                    try:
                        if callback and results_exist:
                            callback(analysis, partial_result)
                    except Exception as e:
                        self.katrain.log(f"Error in engine callback for query {query_id}: {e}", OUTPUT_ERROR)
                        traceback.print_exc()
                if getattr(self.katrain, "update_state", None):  # easier mocking etc
                    self.katrain.update_state()
            except Exception as e:
                self.katrain.log(f"Unexpected exception {e} while processing KataGo output {line}", OUTPUT_ERROR)
                traceback.print_exc()

    def _write_stdin_thread(self):  # flush only in a thread since it returns only when the other program reads
        while self.katago_process is not None:
            try:
                query, callback, error_callback, next_move, node = self.write_queue.get(block=True, timeout=0.1)
            except queue.Empty:
                continue
            with self.thread_lock:
                if "id" not in query:
                    self.query_counter += 1
                    query["id"] = f"QUERY:{str(self.query_counter)}"

                ponder = query.pop(self.PONDER_KEY, False)
                if ponder:  # handle pondering in here to be in lock and such
                    pq = self.ponder_query or {}
                    # basically we handle pondering by just asking for these queries a lot and ignoring duplicates
                    # when a different ponder query comes in, e.g. due to selecting a roi or different node, switch
                    differences = {
                        k: (pq.get(k), query.get(k))
                        for k in (query.keys() | pq.keys()) - {"id", "maxVisits", "reportDuringSearchEvery"}
                        if pq.get(k) != query.get(k)
                    }
                    if differences:
                        self.stop_pondering()
                        query["maxVisits"] = 10_000_000
                        query["reportDuringSearchEvery"] = PONDERING_REPORT_DT
                        self.ponder_query = query
                    else:
                        continue

                terminate = query.get("action") == "terminate"
                if not terminate:
                    self.queries[query["id"]] = (callback, error_callback, time.time(), next_move, node)
                tag = "ponder " if ponder else ("terminate " if terminate else "")
                self.katrain.log(f"Sending {tag}query {query['id']}: {json.dumps(query)}", OUTPUT_DEBUG)
                try:
                    self.katago_process.stdin.write((json.dumps(query) + "\n").encode())
                    self.katago_process.stdin.flush()
                except OSError as e:
                    self.katrain.log(f"Exception in writing to katago: {e}", OUTPUT_DEBUG)
                    return  # some other thread will take care of this

    def send_query(self, query, callback, error_callback, next_move=None, node=None):
        self.write_queue.put((query, callback, error_callback, next_move, node))

    def request_analysis(
        self,
        analysis_node: GameNode,
        callback: Callable,
        error_callback: Optional[Callable] = None,
        visits: int = None,
        analyze_fast: bool = False,
        time_limit=True,
        find_alternatives: bool = False,
        region_of_interest: Optional[List] = None,
        priority: int = 0,
        ponder=False,  # infinite visits, cancellable
        ownership: Optional[bool] = None,
        next_move: Optional[GameNode] = None,
        extra_settings: Optional[Dict] = None,
        include_policy=True,
        report_every: Optional[float] = None,
    ):
        query, visits = self.build_analysis_query(
            analysis_node=analysis_node,
            visits=visits,
            analyze_fast=analyze_fast,
            time_limit=time_limit,
            find_alternatives=find_alternatives,
            region_of_interest=region_of_interest,
            priority=priority,
            ponder=ponder,
            ownership=ownership,
            next_move=next_move,
            extra_settings=extra_settings,
            include_policy=include_policy,
            report_every=report_every,
        )
        if not query:
            return
        self.send_query(query, callback, error_callback, next_move, analysis_node)
        analysis_node.analysis_visits_requested = max(analysis_node.analysis_visits_requested, visits)


class HttpEngineStatus:
    def __init__(self, engine):
        self.engine = engine

    def poll(self):
        return None if self.engine.available else 1


class KataGoHttpEngine(BaseEngine):
    """Communicates with a KataGo HTTP analysis service."""

    supports_per_query_model = True

    def __init__(self, katrain, config, capabilities=None):
        super().__init__(katrain, config)
        self.allow_recovery = self.config.get("allow_recovery", False)
        self.queries = {}  # outstanding query id -> start time and callback
        self.ponder_query = None
        self.query_counter = 0
        self.base_priority = 0
        self.override_settings = {"reportAnalysisWinratesAs": "BLACK"}  # force these settings
        self.write_queue = queue.Queue()
        self.thread_lock = threading.Lock()
        self._stop_event = threading.Event()
        self._available = True
        self.capabilities = _normalized_capabilities(capabilities)
        self.capability_schema = self.capabilities.get("capability_schema")
        self.has_human_model = self.config.get("http_has_human_model", False)
        if self.capability_schema == 1:
            default_model = self.capabilities.get("default_model")
            default_record = self.capabilities.get("models", {}).get(default_model, {})
            self.has_human_model = _has_verified_human_model(default_record)

        base_url = self.config.get("http_url") or self.config.get("api_url") or "http://127.0.0.1:8000"
        self.base_url = base_url.rstrip("/")
        self.analyze_path = self.config.get("http_analyze_path", "/analyze")
        self.health_path = self.config.get("http_health_path", "/health")
        self.http_timeout = self.config.get("http_timeout", self.config.get("max_time", 8.0) + 30.0)
        self._headers = {"Content-Type": "application/json"}
        self._session = None
        self._generation = 0
        logging.getLogger("urllib3").setLevel(logging.WARNING)
        self.katago_process = HttpEngineStatus(self)
        self.worker_thread = None
        self.start()

    def require_ladder_capability(self, main_model, human_required):
        if self.capability_schema != 1:
            raise ValueError("HTTP engine does not advertise certified ladder capabilities")
        if main_model is not None and not _nonempty_string(main_model):
            raise ValueError("HTTP ladder model alias must be nonempty")
        alias = main_model if main_model is not None else self.capabilities.get("default_model")
        models = self.capabilities.get("models", {})
        if alias not in models:
            raise ValueError(f"HTTP ladder model {alias!r} is not advertised")
        model = models[alias]
        if type(model.get("running")) is not bool:
            raise ValueError(f"HTTP ladder model {alias!r} has invalid running state")
        if type(model.get("has_human_model")) is not bool:
            raise ValueError(f"HTTP ladder model {alias!r} has invalid human-model state")
        if model.get("running") is not True:
            raise ValueError(f"HTTP ladder model {alias!r} is not running")
        if not _nonempty_string(model.get("model_path")) or not _nonempty_string(model.get("model_sha256")):
            raise ValueError(f"HTTP ladder model {alias!r} has malformed identity")
        if model.get("model_sha256_verified") is not True:
            raise ValueError(f"HTTP ladder model {alias!r} identity is not verified")
        if human_required and not _has_verified_human_model(model):
            raise ValueError(f"HTTP ladder model {alias!r} has no verified human model")
        return {
            "selected_model": alias,
            "model_path": model["model_path"],
            "model_sha256": model["model_sha256"],
            "human_model_path": model.get("human_model_path"),
            "human_model_sha256": model.get("human_model_sha256"),
            "katago_version": self.capabilities["katago_version"],
        }

    def ladder_extra_settings(self, native_settings, main_model):
        settings = copy.deepcopy(native_settings)
        if main_model is None:
            return settings
        self.require_ladder_capability(main_model, human_required=False)
        settings["model"] = main_model
        return settings

    @property
    def available(self):
        return self._available

    def check_alive(self, os_error="", exception_if_dead=False, maybe_open_recovery=False):
        ok = self._available and self.worker_thread and self.worker_thread.is_alive()
        if not ok and exception_if_dead:
            msg = i18n._("Engine died unexpectedly").format(error=os_error or "HTTP engine unavailable")
            self.on_error(msg, code="KATAGO-HTTP", allow_popup=maybe_open_recovery)
        return ok

    def on_error(self, message, code=None, allow_popup=False):
        self.katrain.log(message, OUTPUT_ERROR)
        if self.allow_recovery and allow_popup:
            self.katrain("engine_recovery_popup", message, code)

    def start(self):
        self._stop_event.clear()
        self._generation += 1
        self._session = self._build_session()
        self.worker_thread = threading.Thread(target=self._request_loop, daemon=True)
        self.worker_thread.start()

    def _build_session(self):
        session = requests.Session()
        # Keep-alive: reuse the TCP connection to the KataGo server across queries on
        # this engine instead of opening a new socket per query.
        #
        # pool_maxsize is the IDLE-connection cache size, NOT a concurrency limiter:
        # with pool_block=False (the default), extra concurrent requests still open
        # extra sockets and simply discard them when done. KaTrain runs one engine
        # instance per game against a single localhost target, so concurrency here is
        # low and an idle cache of 10 is ample.
        #
        # max_retries=0: never silently retry; a failed POST surfaces immediately
        # (this disables urllib3's retry loop — it does NOT impose a total-time cap;
        # the per-request cap is the (connect, read) timeout tuple in _post_json).
        #
        # Thread-safety: we never mutate session headers/cookies after construction,
        # and /analyze is expected not to set cookies, so the shared Session is safe
        # across the per-query request threads.
        adapter = HTTPAdapter(pool_connections=4, pool_maxsize=10, max_retries=0)
        session.mount("http://", adapter)
        session.mount("https://", adapter)
        return session

    def restart(self):
        self.shutdown(finish=False)
        self.start()

    def on_new_game(self):
        self.base_priority += 1
        if not self.is_idle():
            with self.thread_lock:
                self.write_queue = queue.Queue()
                self.terminate_queries(only_for_node=None, lock=False)
                self.ponder_query = None
                self.queries = {}

    def terminate_queries(self, only_for_node=None, lock=True):
        if lock:
            with self.thread_lock:
                return self.terminate_queries(only_for_node=only_for_node, lock=False)
        for query_id, (_, _, _, _, node) in list(self.queries.items()):
            if only_for_node is None or only_for_node is node:
                self.terminate_query(query_id)

    def stop_pondering(self):
        pq = self.ponder_query
        if pq:
            self.terminate_query(pq["id"], ignore_further_results=False)
        self.ponder_query = None

    def terminate_query(self, query_id, ignore_further_results=True):
        self.katrain.log(f"Terminating query {query_id}", OUTPUT_DEBUG)
        if query_id is not None:
            if ignore_further_results:
                self.queries.pop(query_id, None)

    def shutdown(self, finish=False):
        self._stop_event.set()
        if self.worker_thread:
            self.worker_thread.join()
            self.worker_thread = None
        session = self._session
        self._session = None
        if session is not None:
            try:
                session.close()
            except Exception:
                pass

    def is_idle(self):
        return not self.queries and self.write_queue.empty()

    def queries_remaining(self):
        return len(self.queries) + int(not self.write_queue.empty())

    def _request_loop(self):
        while not self._stop_event.is_set():
            try:
                item = self.write_queue.get(block=True, timeout=0.1)
            except queue.Empty:
                continue

            # Process in a separate thread to avoid head-of-line blocking
            threading.Thread(target=self._handle_request, args=(item,), daemon=True).start()

    def _handle_request(self, item):
        query, callback, error_callback, next_move, node = item
        generation = self._generation  # so a stale request post-restart can't flip _available

        with self.thread_lock:
            if "id" not in query:
                self.query_counter += 1
                query["id"] = f"HTTP:{str(self.query_counter)}"
            query_id = query["id"]
            ponder = query.pop(self.PONDER_KEY, False)
            if ponder:
                self.ponder_query = {"id": query_id}
            self.queries[query_id] = (callback, error_callback, time.time(), next_move, node)

        self.katrain.log(
            f"Sending KataGo HTTP analysis query {query_id} to {self.base_url}{self.analyze_path} with payload: {json.dumps(json_truncate_arrays(query))}",
            OUTPUT_INFO,
        )
        try:
            analysis = self._post_json(query)
            if analysis is None:
                raise RuntimeError("Empty response from HTTP engine")
            if generation == self._generation:
                self._available = True
        except Exception as e:
            if generation == self._generation:
                self._available = False
            with self.thread_lock:
                entry = self.queries.pop(query_id, None)
            error_msg = f"HTTP analysis request failed: {e}"
            if entry:
                _, error_callback, _, _, _ = entry
                if error_callback:
                    error_callback({"error": error_msg, "id": query_id})
                else:
                    self.on_error(i18n._("Engine died unexpectedly").format(error=error_msg), code="KATAGO-HTTP")
            else:
                self.on_error(i18n._("Engine died unexpectedly").format(error=error_msg), code="KATAGO-HTTP")
            return

        if isinstance(analysis, list):
            self.katrain.log(f"KataGo HTTP returned warnings: {analysis}", OUTPUT_INFO)
            analysis = {"id": query_id, "noResults": True, "warnings": analysis}
        analysis.setdefault("id", query_id)
        with self.thread_lock:
            entry = self.queries.get(query_id)
            if not entry:
                return
            callback, error_callback, start_time, next_move, _ = entry
        if "error" in analysis:
            with self.thread_lock:
                self.queries.pop(query_id, None)
            if error_callback:
                error_callback(analysis)
            else:
                self.katrain.log(f"{analysis} received from KataGo HTTP", OUTPUT_ERROR)
        else:
            partial_result = analysis.get("isDuringSearch", False)
            if not partial_result:
                with self.thread_lock:
                    self.queries.pop(query_id, None)
            time_taken = time.time() - start_time
            results_exist = not analysis.get("noResults", False) and "moveInfos" in analysis and "rootInfo" in analysis
            log_level = OUTPUT_DEBUG if partial_result else OUTPUT_INFO
            self.katrain.log(
                f"[{time_taken:.1f}s][{query_id}][{'....' if partial_result else 'done'}] KataGo HTTP analysis received: {len(analysis.get('moveInfos',[]))} candidate moves, {analysis.get('rootInfo', {}).get('visits', 'n/a') if results_exist else 'n/a'} visits",
                log_level,
            )
            self.katrain.log(json_truncate_arrays(analysis), OUTPUT_EXTRA_DEBUG)
            try:
                if callback and results_exist:
                    callback(analysis, partial_result)
            except Exception as e:
                self.katrain.log(f"Error in engine callback for query {query_id}: {e}", OUTPUT_ERROR)
                traceback.print_exc()
        if getattr(self.katrain, "update_state", None):  # easier mocking etc
            self.katrain.update_state()

    def _post_json(self, payload: Dict) -> Dict:
        url = f"{self.base_url}{self.analyze_path}"
        # Capture the session locally: shutdown()/restart() may null/close self._session
        # under us (we run on this query's own daemon thread, which shutdown does not
        # join). Holding a local ref keeps the object alive for the in-flight request.
        session = self._session
        if session is None:
            raise RuntimeError("HTTP engine session is closed")
        # Runs on this query's own daemon thread (_request_loop -> _handle_request),
        # so a blocking POST is safe and does not stall the worker or other queries.
        # requests raises ConnectionError (connect failure) or Timeout (inactivity);
        # _handle_request's `except` catches both and routes to error_callback/on_error.
        #
        # timeout is a (connect, read) INACTIVITY tuple, NOT a hard total deadline.
        # This deliberately differs from the old poll(http_timeout + 1.0) wall-clock
        # cap. KataGo returns a single, non-streaming JSON body, so a read-inactivity
        # cap is adequate; a true total deadline would require an extra cancellation
        # layer that plain blocking requests cannot provide.
        timeout = (min(3.05, self.http_timeout), self.http_timeout)
        response = None
        for attempt in range(2):
            headers = self._headers if attempt == 0 else {**(self._headers or {}), "Connection": "close"}
            try:
                response = session.post(url, json=payload, headers=headers, timeout=timeout)
                break
            except Exception as exc:
                if attempt == 0 and _is_stale_connection_error(exc):
                    self.katrain.log(
                        f"KataGo HTTP pooled connection closed before response ({exc}); retrying once on fresh connection",
                        OUTPUT_INFO,
                    )
                    continue
                raise
        if response.status_code >= 400:
            raise RuntimeError(f"HTTP {response.status_code}")
        return response.json()

    def send_query(self, query, callback, error_callback, next_move=None, node=None):
        self.write_queue.put((query, callback, error_callback, next_move, node))

    def request_analysis(
        self,
        analysis_node: GameNode,
        callback: Callable,
        error_callback: Optional[Callable] = None,
        visits: int = None,
        analyze_fast: bool = False,
        time_limit=True,
        find_alternatives: bool = False,
        region_of_interest: Optional[List] = None,
        priority: int = 0,
        ponder=False,  # infinite visits, cancellable
        ownership: Optional[bool] = None,
        next_move: Optional[GameNode] = None,
        extra_settings: Optional[Dict] = None,
        include_policy=True,
        report_every: Optional[float] = None,
    ):
        query, visits = self.build_analysis_query(
            analysis_node=analysis_node,
            visits=visits,
            analyze_fast=analyze_fast,
            time_limit=time_limit,
            find_alternatives=find_alternatives,
            region_of_interest=region_of_interest,
            priority=priority,
            ponder=ponder,
            ownership=ownership,
            next_move=next_move,
            extra_settings=extra_settings,
            include_policy=include_policy,
            report_every=report_every,
        )
        if not query:
            return
        self.send_query(query, callback, error_callback, next_move, analysis_node)
        analysis_node.analysis_visits_requested = max(analysis_node.analysis_visits_requested, visits)


def create_engine(katrain, config):
    backend = str(config.get("backend", "local")).lower()
    katrain.log(f"Engine backend requested: {backend}", OUTPUT_INFO)
    katrain.log(f"Engine config: {json_truncate_arrays(config)}", OUTPUT_DEBUG)

    if backend in ["http", "remote", "cloud"]:
        try:
            url = config.get("http_url") or config.get("api_url") or "http://127.0.0.1:8000"
            if not url.startswith("http"):
                url = "http://" + url
            health_path = config.get("http_health_path", "/health")
            target = f"{url.rstrip('/')}{health_path}"
            katrain.log(f"Checking HTTP engine status at {target}...", OUTPUT_INFO)
            response = requests.get(target, timeout=2.0)
            response.raise_for_status()
            katrain.log(f"HTTP engine found and healthy. Status code: {response.status_code}", OUTPUT_INFO)

            capabilities = None
            server_has_human_model = config.get("http_has_human_model", False)
            try:
                data = response.json()
            except Exception:
                data = None
            if isinstance(data, dict):
                if "capability_schema" in data:
                    _validate_certified_capabilities(data)
                    capabilities = data
                    default_record = data["models"][data["default_model"]]
                    server_has_human_model = _has_verified_human_model(default_record)
                else:
                    server_has_human_model = data.get("has_human_model", False) or server_has_human_model
                if server_has_human_model:
                    katrain.log("Server reports support for human-like models.", OUTPUT_INFO)

            engine = KataGoHttpEngine(katrain, config, capabilities=capabilities)
            if capabilities is None:
                engine.has_human_model = server_has_human_model
            return engine

        except HttpCapabilityError:
            raise
        except Exception as e:
            katrain.log(f"Could not connect to HTTP engine: {e}. Falling back to local engine.", OUTPUT_ERROR)
            local_config = dict(config)
            local_config["backend"] = "local"
            katrain.log("Starting local KataGo engine...", OUTPUT_INFO)
            return KataGoEngine(katrain, local_config)

    katrain.log("Starting local KataGo engine...", OUTPUT_INFO)
    return KataGoEngine(katrain, config)
