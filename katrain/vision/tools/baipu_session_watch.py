#!/usr/bin/env python3
"""Watch the RK kiosk's physical replay page from a Mac."""

import argparse
from collections import deque, namedtuple
from datetime import datetime, timezone
import io
import json
import os
from pathlib import Path
import re
import shlex
import signal
import subprocess
import time
from threading import Thread
from tempfile import TemporaryDirectory
from urllib.parse import urlsplit


def find_game(tabs, port):
    games = set()
    for tab in tabs:
        if tab.get("type") != "page":
            continue
        url = urlsplit(tab.get("url", ""))
        if url.netloc not in {f"127.0.0.1:{port}", f"localhost:{port}"} or url.scheme != "http":
            continue
        match = re.fullmatch(r"/kiosk/baipu/session/kifu_([1-9][0-9]*)/?", url.path)
        if match:
            games.add(int(match[1]))
    return games.pop() if len(games) == 1 else None


def prepare_game(output, game_id, album):
    sgf = album.get("sgf_content")
    if album.get("id") != game_id or not isinstance(sgf, str) or not sgf.lstrip().startswith("(;"):
        raise ValueError(f"棋谱接口未返回 kifu_{game_id} 的有效 SGF")
    root = output / f"kifu_{game_id}"
    root.mkdir(parents=True, exist_ok=True)
    destination = root / "game.sgf"
    with_sgf = sgf.encode("utf-8")
    try:
        with destination.open("xb") as file:
            file.write(with_sgf)
    except FileExistsError:
        if destination.read_bytes() != with_sgf:
            raise ValueError(f"已有棋谱与盒端不同，保留原文件 {destination}")
    return root


def remote(device, command):
    return subprocess.check_output(["ssh", "-oBatchMode=yes", "-oConnectTimeout=3", "--", device, command], timeout=8)


def fetch_json(device, port, route):
    url = f"http://127.0.0.1:{port}{route}"
    return json.loads(remote(device, f"curl -fsS --max-time 4 {shlex.quote(url)}"))


def emit(event, **details):
    print(json.dumps({"event": event, **details}, ensure_ascii=False), flush=True)


def stop_child(child):
    if child is None or child.poll() is not None:
        return
    child.terminate()
    try:
        child.wait(timeout=5)
    except subprocess.TimeoutExpired:
        child.kill()
        child.wait()


def capture_directory(game_root):
    manifest = game_root / "manifest.json"
    if not manifest.exists() or not json.loads(manifest.read_text())["frames"]:
        return game_root
    take = game_root / ("take_" + datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ"))
    take.mkdir()
    (take / "game.sgf").write_bytes((game_root / "game.sgf").read_bytes())
    return take


def run(args):
    active = None
    calibrated = None
    last_error = None
    game_root = None
    take = None
    child = None
    retry_at = 0
    consecutive_errors = 0
    emit("watching", pid=os.getpid(), device=args.device, output=str(args.output))
    try:
        while True:
            try:
                tabs = fetch_json(args.device, args.debug_port, "/json/list")
                game = find_game(tabs, args.port)
                if game != active:
                    stop_child(child)
                    child = None
                    take = None
                    retry_at = 0
                    if active is not None:
                        emit("baipu_exited", kifu_id=active)
                    active = None
                    calibrated = None
                    if game is not None:
                        detail = fetch_json(args.device, args.port, f"/api/v1/kifu/albums/{game}")
                        album = detail.get("data", detail)
                        game_root = prepare_game(args.output, game, album)
                        active = game
                        emit(
                            "baipu_entered",
                            kifu_id=game,
                            directory=str(game_root),
                            black=album.get("player_black"),
                            white=album.get("player_white"),
                            tournament=album.get("event"),
                        )
                if active is not None:
                    geometry = fetch_json(args.device, args.port, "/api/v1/geometry/status")
                    ready = geometry.get("phase") == "ready" and geometry.get("session_calibrated") is True
                    if ready != calibrated:
                        emit(
                            "baipu_ready" if ready else "baipu_waiting_for_calibration",
                            kifu_id=active,
                            phase=geometry.get("phase"),
                            revision=geometry.get("geometry_revision"),
                        )
                        calibrated = ready
                    if not ready:
                        stop_child(child)
                        child = None
                        take = None
                    elif not args.once and not args.watch_only:
                        if child is not None and child.poll() is not None:
                            retry_at = time.monotonic() + 3 if child.returncode else float("inf")
                            child = None
                        if child is None and time.monotonic() >= retry_at:
                            if take is None:
                                resume = args.resume_dir.expanduser().resolve() if args.resume_dir else None
                                root = game_root.resolve()
                                if resume is not None and resume.is_dir() and (resume == root or resume.parent == root):
                                    take = resume
                                else:
                                    take = capture_directory(game_root)
                                args.resume_dir = None
                            child = subprocess.Popen(
                                [
                                    args.capture_python,
                                    "-u",
                                    __file__,
                                    "--device",
                                    args.device,
                                    "--port",
                                    str(args.port),
                                    "--capture-dir",
                                    str(take),
                                    "--game-id",
                                    str(active),
                                    "--revision",
                                    str(geometry["geometry_revision"]),
                                ],
                                env={**os.environ, "PYTHONPATH": str(args.repo)},
                            )
                elif args.once:
                    emit("idle")
                if game is None or not calibrated:
                    retry_at = 0
                last_error = None
                consecutive_errors = 0
            except (OSError, subprocess.SubprocessError, ValueError) as error:
                consecutive_errors += 1
                if consecutive_errors >= 3:
                    stop_child(child)
                    child = None
                message = str(error)
                if message != last_error:
                    emit("watch_error", message=message)
                    last_error = message
                if args.once:
                    return 1
            if args.once:
                return 0
            time.sleep(1)
    finally:
        stop_child(child)


Frame = namedtuple("Frame", "time jpeg gray")

GUIDANCE_SYNC_TIMEOUT_SECONDS = 6.0
MANUAL_GUIDANCE_SETTLE_SECONDS = 0.5
MANUAL_GUIDANCE_MAX_WAIT_SECONDS = 1.8
MANUAL_FINAL_CLEAR_SECONDS = 2.0
MANUAL_SKIP_MAX_LOOKAHEAD = 30
MANUAL_SKIP_MIN_DISAMBIGUATION_GAP = 15


def fullres_dark_board(image, full_roi, board_points):
    """Full-resolution dark-board check over 19x19 intersections (resists 4x4 noise, catches weak daylight LEDs)."""
    import cv2
    import numpy as np

    b, g, r = cv2.split(image.astype(np.int16))
    lamps = ((r > 148) & (r - g > 44) & (r - b > 43)) | ((g > 115) & (g - r > 18) & (g - b > 16))
    masked = (lamps & (full_roi > 0)).astype(np.uint8)
    total_lit = int(np.count_nonzero(masked))
    if total_lit >= 200:
        return False
    if total_lit < 12:
        return True
    patch_counts = cv2.boxFilter(
        masked, ddepth=cv2.CV_16U, ksize=(25, 25), normalize=False, borderType=cv2.BORDER_CONSTANT
    )
    pts = np.rint(board_points).astype(int).reshape(-1, 2)
    h, w = masked.shape[:2]
    xs = np.clip(pts[:, 0], 0, w - 1)
    ys = np.clip(pts[:, 1], 0, h - 1)
    return int(patch_counts[ys, xs].max()) < 12


def guidance_ready_for_capture(
    expected_coord,
    guidance_snapshot,
    last_capture_shown_revision: int,
    wait_elapsed_s: float,
    timeout_s: float = GUIDANCE_SYNC_TIMEOUT_SECONDS,
) -> bool:
    """Return True once /api/v1/led/guidance confirms hardware SHOW ACK beyond last capture (or 6s safety ceiling)."""
    if wait_elapsed_s >= timeout_s:
        return True
    if not guidance_snapshot:
        return False
    shown_rev = int(guidance_snapshot.get("shown_revision") or 0)
    if shown_rev <= last_capture_shown_revision:
        return False
    points = guidance_snapshot.get("points") or []
    if expected_coord is None:
        return len(points) == 0
    target = tuple(expected_coord)
    return any((p.get("row"), p.get("col")) == target for p in points)


def step_guidance_signature(step):
    """Return (row, col, led_color) for a placement step, or None if not a stone placement."""
    if not isinstance(step, dict):
        return None
    row, col, color = step.get("row"), step.get("col"), step.get("color")
    if row is None or col is None or color not in ("B", "W"):
        return None
    return (int(row), int(col), "black" if color == "B" else "white")


def extract_single_guidance_signature(guidance_snapshot):
    """Return (row, col, color) iff LED guidance is a single black/white placement lamp."""
    if not isinstance(guidance_snapshot, dict):
        return None
    points = guidance_snapshot.get("points") or []
    if len(points) != 1:
        return None
    point = points[0]
    if not isinstance(point, dict):
        return None
    row, col, color = point.get("row"), point.get("col"), point.get("color")
    if row is None or col is None or color not in ("black", "white"):
        return None
    return (int(row), int(col), str(color))


def match_guidance_state(
    steps,
    completed,
    guided,
    guidance_snapshot,
    last_capture_shown_revision: int,
    clear_elapsed_s: float = 0.0,
):
    """Match manual-confirmation /api/v1/led/guidance progression when detected-board misses stones."""
    if not guidance_snapshot or completed is None:
        return None
    shown_rev = int(guidance_snapshot.get("shown_revision") or 0)
    if shown_rev <= last_capture_shown_revision:
        return None
    if guided is None:
        points = guidance_snapshot.get("points") or []
        if len(points) == 0 and clear_elapsed_s >= MANUAL_FINAL_CLEAR_SECONDS:
            return (completed, None)
        return None
    sig = extract_single_guidance_signature(guidance_snapshot)
    if sig is None:
        return None
    if step_guidance_signature(steps[guided]) == sig:
        return (completed, guided)
    placement_indices = [
        index
        for index, step in enumerate(steps)
        if step.get("row") is not None and step.get("requires_placement", True)
    ]
    candidates = [
        (prev_i, next_i)
        for prev_i, next_i in zip(placement_indices, placement_indices[1:])
        if prev_i >= completed and next_i > guided and step_guidance_signature(steps[next_i]) == sig
    ]
    if len(candidates) == 1:
        return candidates[0]
    if len(candidates) > 1:
        landed0, following0 = candidates[0]
        _, following1 = candidates[1]
        if (following0 - completed) <= MANUAL_SKIP_MAX_LOOKAHEAD and (
            following1 - following0
        ) >= MANUAL_SKIP_MIN_DISAMBIGUATION_GAP:
            return (landed0, following0)
    return None


def board_roi_still(prev_gray, curr_gray, roi_mask, diff_threshold: int = 22, max_changed_area: int = 200) -> bool:
    """Return True when the board ROI shows no large motion/hand blob between consecutive downscaled frames."""
    import cv2
    import numpy as np

    if prev_gray is None or curr_gray is None:
        return False
    delta = curr_gray - prev_gray
    delta = delta - int(np.median(delta[roi_mask]))
    changed = ((np.abs(delta) > diff_threshold) & roi_mask).astype(np.uint8)
    changed = cv2.morphologyEx(changed, cv2.MORPH_OPEN, np.ones((3, 3), np.uint8))
    changed = cv2.morphologyEx(changed, cv2.MORPH_CLOSE, np.ones((5, 5), np.uint8))
    areas = cv2.connectedComponentsWithStats(changed)[2][1:, -1]
    area = int(areas.max()) if len(areas) else 0
    return area < max_changed_area


def receive_time(seconds):
    return datetime.fromtimestamp(seconds, timezone.utc)


def filename(number, seconds, kind):
    stamp = receive_time(seconds)
    ms = stamp.microsecond // 1000
    return f"frame_{number:03}_{stamp:%Y%m%dT%H%M%S}{ms:03}Z_{kind}.jpg"


def jpeg_stream(process):
    buffer = bytearray()
    for chunk in iter(lambda: process.stdout.read1(65536), b""):
        buffer.extend(chunk)
        while True:
            start = buffer.find(b"\xff\xd8")
            if start == -1:
                del buffer[:-1]
                break
            end = buffer.find(b"\xff\xd9", start + 2)
            if end == -1:
                del buffer[:start]
                break
            yield bytes(buffer[start : end + 2])
            del buffer[: end + 2]


HAND_POSE_SOURCE = "import Foundation\nimport Vision\n\nlet files = Array(CommandLine.arguments.dropFirst())\nvar result: [[[Double]]] = []\nfor file in files {\n    let request = VNDetectHumanHandPoseRequest()\n    request.maximumHandCount = 2\n    let handler = VNImageRequestHandler(url: URL(fileURLWithPath: file), options: [:])\n    do {\n        try handler.perform([request])\n        let hands = try (request.results ?? []).flatMap { observation in\n            [try observation.recognizedPoints(.all).values.compactMap { point -> [Double]? in\n                guard point.confidence >= 0.35 else { return nil }\n                return [Double(point.x), Double(1 - point.y), Double(point.confidence)]\n            }]\n        }\n        result.append(hands.flatMap { $0 })\n    } catch {\n        result.append([])\n    }\n}\nlet data = try JSONSerialization.data(withJSONObject: result)\nFileHandle.standardOutput.write(data)\n"


def hand_pose_points(candidates):
    sibling = Path(__file__).with_name("baipu-hand-pose-v1")
    executable = sibling if sibling.is_file() else (Path.home() / ".katrain/tools/baipu-hand-pose-v1")
    with TemporaryDirectory(prefix="baipu-hand-check-") as workspace:
        root = Path(workspace)
        if not executable.is_file():
            executable.parent.mkdir(parents=True, exist_ok=True)
            source = root / "hand_pose.swift"
            source.write_text(HAND_POSE_SOURCE)
            built = root / "hand_pose"
            subprocess.run(["xcrun", "swiftc", "-O", str(source), "-o", str(built)], check=True, timeout=90)
            os.replace(built, executable)
        paths = []
        for index, candidate in enumerate(candidates):
            path = root / f"{index}.jpg"
            path.write_bytes(candidate.jpeg)
            paths.append(path)
        return json.loads(subprocess.check_output([str(executable), *map(str, paths)], timeout=12))


def capture(args):
    import cv2
    import numpy as np
    from katrain.core.baipu import (
        build_steps_from_sgf,
        expected_board_from_steps,
        next_placement_index,
        validate_capture_archive,
    )
    from katrain.core.baipu_identity import sgf_sha256

    root = args.capture_dir
    sgf = (root / "game.sgf").read_text()
    replay = build_steps_from_sgf(sgf)
    steps = replay["steps"]
    base = f"http://127.0.0.1:{args.port}"
    ssh = ["ssh", "-oBatchMode=yes", "-oConnectTimeout=3", "--", args.device]
    layout = fetch_json(args.device, args.port, "/api/v1/geometry/layout")
    if layout["revision"] != args.revision or layout["phase"] != "ready":
        raise ValueError("标定已变化")
    size = (layout["frame"]["width"], layout["frame"]["height"])
    points = np.array(layout["points"]).reshape(19, 19, 2)
    geometry = root / "geometry.npz"
    if not geometry.exists():
        state = "/var/lib/smartbox/hardware/vision"
        pointer = json.loads(remote(args.device, f"cat {state}/current.json"))
        generation = pointer["generation"]
        if not re.fullmatch(r"[0-9a-f]{32}", generation):
            raise ValueError("标定代号不合法")
        prefix = f"{state}/generations/{generation}/geometry_lock"
        lock_data = remote(args.device, f"cat {prefix}.npz")
        sidecar = remote(args.device, f"cat {prefix}.json")
        with np.load(io.BytesIO(lock_data), allow_pickle=False) as lock:
            if not np.allclose(lock["points"].reshape(points.shape), points, atol=0.1):
                raise ValueError("存档标定与当前点位不一致")
        geometry.write_bytes(lock_data)
        (root / "geometry.json").write_bytes(sidecar)
    with np.load(geometry, allow_pickle=False) as lock:
        if not np.allclose(lock["points"].reshape(points.shape), points, atol=0.1):
            raise ValueError("已有标定与当前点位不一致")
        scale = np.array([480 / size[0], 270 / size[1]])
        corners = np.rint(lock["corners"] * scale).astype(np.int32)
        full_corners = np.rint(lock["corners"]).astype(np.int32)
    roi = np.zeros((270, 480), np.uint8)
    cv2.fillConvexPoly(roi, corners, 1)
    roi_mask = roi.astype(bool)
    full_roi = np.zeros((size[1], size[0]), np.uint8)
    cv2.fillConvexPoly(full_roi, full_corners, 1)

    manifest = root / "manifest.json"
    archive = (
        json.loads(manifest.read_text())
        if manifest.exists()
        else {
            "game_id": f"kifu_{args.game_id}",
            "session_timestamp": receive_time(time.time()).isoformat(),
            "board_size": replay["board_size"],
            "sgf_path": "game.sgf",
            "geometry_path": "geometry.npz",
            "total_moves": len(steps),
            "total_steps": len(steps),
            "replay_version": replay["replay_version"],
            "sgf_sha256": sgf_sha256(sgf),
            "frames": [],
        }
    )
    validate_capture_archive(archive, sgf, steps, replay["board_size"], sgf)
    readings = deque(maxlen=1)
    guidance_readings = deque(maxlen=1)
    frames = deque(maxlen=160)
    remote_poll = r"""
import json, os, sys, time, urllib.request
base = sys.argv[1]
def fetch(route):
    with urllib.request.urlopen(base + route,timeout=2) as result:
        return json.load(result)
while os.getppid() != 1:
    payload = None
    try:
        geometry=fetch("/api/v1/geometry/status")
        board=fetch("/api/v1/vision/detected-board").get("board")
        payload = json.dumps([geometry.get("phase"),geometry.get("geometry_revision"),board])
    except (OSError, ValueError):
        pass
    if payload is not None:
        try:
            print(payload,flush=True)
        except BrokenPipeError:
            break
    time.sleep(0.45)
"""
    guidance_poll = r"""
import json, os, sys, time, urllib.request
base = sys.argv[1]
while os.getppid() != 1:
    payload = None
    try:
        with urllib.request.urlopen(base + "/api/v1/led/guidance", timeout=1.0) as result:
            payload = json.dumps(json.load(result))
    except (OSError, ValueError):
        pass
    if payload is not None:
        try:
            print(payload, flush=True)
        except BrokenPipeError:
            break
    time.sleep(0.15)
"""

    def read_board(process):
        for line in process.stdout:
            readings.append((time.monotonic(), json.loads(line)))

    def read_guidance(process):
        for line in process.stdout:
            guidance_readings.append((time.monotonic(), json.loads(line)))

    def led_visible(image, step):
        x, y = np.rint(points[step["row"], step["col"]]).astype(int)
        b, g, r = cv2.split(image[max(0, y - 26) : y + 27, max(0, x - 26) : x + 27].astype(np.int16))
        if step["color"] == "B":
            return bool(
                np.count_nonzero((r > 145) & (r - g > 45) & (r - b > 40)) >= 100
                or np.count_nonzero((r > 115) & (r - g > 22) & (r - b > 20)) >= 15
            )
        return bool(
            np.count_nonzero((g > 125) & (g - r > 26) & (g - b > 24)) >= 25
            or np.count_nonzero((g > 105) & (g - r > 15) & (g - b > 14)) >= 12
        )

    def select_hand(clean, earliest, *excluded_steps):
        region = roi.copy()
        for step in excluded_steps:
            if step:
                xy = points[step["row"], step["col"]] * scale
                cv2.circle(region, tuple(np.rint(xy).astype(int)), 13, 0, -1)
        mask = region.astype(bool)
        by_moment = {}
        for earlier in frames:
            if not max(earliest, clean.time - 20) < earlier.time < clean.time - 0.25:
                continue
            delta = earlier.gray - clean.gray
            delta -= int(np.median(delta[mask]))
            changed = ((np.abs(delta) > 22) & mask).astype(np.uint8)
            changed = cv2.morphologyEx(changed, cv2.MORPH_OPEN, np.ones((3, 3), np.uint8))
            changed = cv2.morphologyEx(changed, cv2.MORPH_CLOSE, np.ones((5, 5), np.uint8))
            areas = cv2.connectedComponentsWithStats(changed)[2][1:, -1]
            area = int(areas.max()) if len(areas) else 0
            moment = int(earlier.time * 2)
            if 200 <= area < 13000 and area > by_moment.get(moment, (0, None))[0]:
                by_moment[moment] = area, earlier
        candidates = [entry[1] for entry in sorted(by_moment.values(), key=lambda entry: entry[0], reverse=True)[:12]]
        if not candidates:
            return None
        try:
            points_by_frame = hand_pose_points(candidates)
        except (OSError, subprocess.SubprocessError, ValueError) as error:
            emit("hand_check_unavailable", message=str(error))
            return None
        for candidate, joints in zip(candidates, points_by_frame):
            if len(joints) < 3:
                continue
            inside = sum(cv2.pointPolygonTest(corners, (x * 480, y * 270), False) >= 0 for x, y, _ in joints)
            if inside >= 2:
                return candidate
        return None

    def write_frame(frame, number, kind):
        name = filename(number, frame.time, kind)
        with (root / name).open("xb") as file:
            file.write(frame.jpeg)
        return name

    def save_clean(frame, applied, guided, kind):
        number = guided + 1 if guided is not None else applied + 1
        name = write_frame(frame, number, kind)
        led = steps[guided] if guided is not None else None
        archive["frames"].append(
            {
                "file": name,
                "received_at": receive_time(frame.time).isoformat(timespec="milliseconds"),
                "frame_kind": {"empty": "initial_no_led", "final": "final_no_led"}.get(
                    kind, "initial_led" if applied < 0 else "after_move"
                ),
                "applied_move_index": applied,
                "board_through_index": applied,
                "board_hash": steps[applied]["board_hash"] if applied >= 0 else None,
                "next_guided_move_index": guided,
                "led_point": (
                    {"row": led["row"], "col": led["col"], "color": "black" if led["color"] == "B" else "white"}
                    if led
                    else None
                ),
                "qa_status": "ok",
            }
        )
        validate_capture_archive(archive, sgf, steps, replay["board_size"], sgf)
        draft = manifest.with_suffix(".tmp")
        draft.write_text(json.dumps(archive, ensure_ascii=False, indent=2) + "\n")
        os.replace(draft, manifest)
        return name

    def board_after(index):
        return [
            [{None: 0, "B": 1, "W": 2}[cell] for cell in row]
            for row in expected_board_from_steps(steps, index, replay["board_size"])
        ]

    def lamp_kind(index):
        return "red" if steps[index]["color"] == "B" else "green"

    def dark_board(image):
        return fullres_dark_board(image, full_roi, points)

    initial = next_placement_index(steps, -1)
    if initial is None:
        raise ValueError("棋谱没有落子")
    last = archive["frames"][-1] if archive["frames"] else None
    begun = bool(last and last["next_guided_move_index"] is not None)
    applied = last["applied_move_index"] if last else -1
    if last and last["frame_kind"] == "final_no_led":
        return
    last_receipt = datetime.fromisoformat(last["received_at"]).timestamp() if last else 0
    expected_empty = board_after(-1)
    completed = next_placement_index(steps, applied)
    expected = board_after(completed) if completed is not None else None
    guided = next_placement_index(steps, completed) if completed is not None else None
    future_by_position = {}
    for index in range(applied + 1, len(steps)):
        step = steps[index]
        if step.get("row") is not None and step.get("requires_placement", True):
            key = tuple(map(tuple, board_after(index)))
            future_by_position.setdefault(key, []).append((index, next_placement_index(steps, index)))

    INIT_LED_FALLBACK_SECONDS = 1.5
    MOVE_LED_FALLBACK_SECONDS = 1.2

    def match_board_state(board):
        if not board:
            return None
        if board == expected:
            return (completed, guided)
        possible = future_by_position.get(tuple(map(tuple, board)), [])
        candidates = [(index, following) for index, following in possible if index > completed]
        return candidates[0] if len(candidates) == 1 else None

    empty_frame = None
    steady = None
    settle_key = None
    settle_since = 0.0
    still_count = 0
    guidance_wait_key = None
    guidance_wait_since = 0.0
    final_clear_since = None
    last_capture_shown_revision = -1
    board_process = None
    guidance_process = None
    camera_process = None
    try:
        board_process = subprocess.Popen(
            ssh + [f"python3 -u - {shlex.quote(base)}"], stdin=subprocess.PIPE, stdout=subprocess.PIPE
        )
        board_process.stdin.write(remote_poll.encode())
        board_process.stdin.close()
        Thread(target=read_board, args=(board_process,), daemon=True).start()
        guidance_process = subprocess.Popen(
            ssh + [f"python3 -u - {shlex.quote(base)}"], stdin=subprocess.PIPE, stdout=subprocess.PIPE
        )
        guidance_process.stdin.write(guidance_poll.encode())
        guidance_process.stdin.close()
        Thread(target=read_guidance, args=(guidance_process,), daemon=True).start()
        camera_process = subprocess.Popen(
            ssh
            + [f"curl -fsSN --speed-time 8 --speed-limit 128 {shlex.quote(base+'/api/v1/geometry/stream?scale=1')}"],
            stdout=subprocess.PIPE,
        )
        emit("capture_started", kifu_id=args.game_id, directory=str(root))
        while True:
            for content in jpeg_stream(camera_process):
                image = cv2.imdecode(np.frombuffer(content, dtype=np.uint8), cv2.IMREAD_COLOR)
                if image is None or image.shape[:2] != size[::-1] or not readings:
                    continue
                seen, (phase, revision, board) = readings[-1]
                if phase != "ready" or revision != args.revision:
                    emit("capture_waiting_for_calibration", kifu_id=args.game_id)
                    return
                if time.monotonic() - seen > 3:
                    steady = None
                    settle_key = None
                    still_count = 0
                    guidance_wait_key = None
                    final_clear_since = None
                    continue
                gray = cv2.resize(cv2.cvtColor(image, cv2.COLOR_BGR2GRAY), (480, 270), interpolation=cv2.INTER_AREA)
                frame = Frame(time.time(), content, gray.astype(np.int16))
                frames.append(frame)
                guidance_snap = guidance_readings[-1][1] if guidance_readings else None
                init_guidance_ok = (
                    board is None
                    and extract_single_guidance_signature(guidance_snap) == step_guidance_signature(steps[initial])
                    and int((guidance_snap or {}).get("shown_revision") or 0) > last_capture_shown_revision
                )
                if not begun and (board == expected_empty or init_guidance_ok):
                    if dark_board(image):
                        empty_frame = frame
                    if guidance_wait_key != ("init",):
                        guidance_wait_key = ("init",)
                        guidance_wait_since = frame.time
                    init_coord = (steps[initial]["row"], steps[initial]["col"])
                    if not guidance_ready_for_capture(
                        init_coord,
                        guidance_snap,
                        last_capture_shown_revision,
                        frame.time - guidance_wait_since,
                    ):
                        settle_key = None
                        steady = None
                        still_count = 0
                        continue
                    led_ok = led_visible(image, steps[initial])
                    if settle_key != ("init",):
                        settle_key = ("init",)
                        settle_since = frame.time
                        still_count = 0
                    fallback_ready = (frame.time - settle_since) >= INIT_LED_FALLBACK_SECONDS
                    if (led_ok and steady == ("init",)) or fallback_ready:
                        if empty_frame and not archive["frames"]:
                            if select_hand(frame, empty_frame.time - 0.01, steps[initial]) is None:
                                save_clean(empty_frame, -1, None, "empty")
                        name = save_clean(frame, -1, initial, lamp_kind(initial))
                        if guidance_snap and "shown_revision" in guidance_snap:
                            last_capture_shown_revision = int(guidance_snap["shown_revision"])
                        emit("capture_initial", kifu_id=args.game_id, file=name, led_fallback=(not led_ok))
                        last_receipt = frame.time
                        begun = True
                        steady = None
                        settle_key = None
                        still_count = 0
                        guidance_wait_key = None
                        final_clear_since = None
                        continue
                    steady = ("init",) if led_ok else None
                    continue
                board_match = match_board_state(board)
                trigger = "vision_board" if board_match is not None else None
                if board_match is None:
                    if (
                        begun
                        and guided is None
                        and guidance_snap
                        and int(guidance_snap.get("shown_revision") or 0) > last_capture_shown_revision
                        and not (guidance_snap.get("points") or [])
                    ):
                        final_clear_since = final_clear_since or frame.time
                    else:
                        final_clear_since = None
                    clear_elapsed = (frame.time - final_clear_since) if final_clear_since is not None else 0.0
                    board_match = match_guidance_state(
                        steps,
                        completed,
                        guided,
                        guidance_snap,
                        last_capture_shown_revision,
                        clear_elapsed_s=clear_elapsed,
                    )
                    if board_match is not None:
                        trigger = "manual_guidance"
                else:
                    final_clear_since = None
                if board_match is None:
                    steady = None
                    settle_key = None
                    still_count = 0
                    guidance_wait_key = None
                    continue
                landed, following = board_match
                if guidance_wait_key != board_match:
                    guidance_wait_key = board_match
                    guidance_wait_since = frame.time
                target_coord = (steps[following]["row"], steps[following]["col"]) if following is not None else None
                if not guidance_ready_for_capture(
                    target_coord,
                    guidance_snap,
                    last_capture_shown_revision,
                    frame.time - guidance_wait_since,
                ):
                    settle_key = None
                    steady = None
                    still_count = 0
                    continue
                if settle_key != board_match:
                    settle_key = board_match
                    settle_since = frame.time
                    still_count = 0
                lamp_ok = led_visible(image, steps[following]) if following is not None else dark_board(image)
                if trigger == "manual_guidance":
                    prev_gray = frames[-2].gray if len(frames) >= 2 else None
                    still_count = (still_count + 1) if board_roi_still(prev_gray, frame.gray, roi_mask) else 0
                    elapsed = frame.time - settle_since
                    manual_ready = (still_count >= 2 and (lamp_ok or elapsed >= MANUAL_GUIDANCE_SETTLE_SECONDS)) or (
                        elapsed >= MANUAL_GUIDANCE_MAX_WAIT_SECONDS
                    )
                    if not manual_ready:
                        continue
                else:
                    fallback_ready = (frame.time - settle_since) >= MOVE_LED_FALLBACK_SECONDS
                    if not ((lamp_ok and steady == board_match) or fallback_ready):
                        steady = board_match if lamp_ok else None
                        continue
                hand_name = None
                if landed == completed:
                    hand = select_hand(
                        frame, last_receipt, steps[landed], steps[following] if following is not None else None
                    )
                    if hand:
                        hand_name = write_frame(hand, landed + 1, "hand")
                else:
                    archive.setdefault("capture_gaps", []).append(
                        {
                            "first_missing_move": completed + 1,
                            "last_missing_move": landed,
                            "resumed_after_move": landed + 1,
                        }
                    )
                clean = save_clean(frame, landed, following, lamp_kind(following) if following is not None else "final")
                if guidance_snap and "shown_revision" in guidance_snap:
                    last_capture_shown_revision = int(guidance_snap["shown_revision"])
                begun = True
                if landed != completed:
                    emit(
                        "capture_resumed",
                        kifu_id=args.game_id,
                        first_missing_move=completed + 1,
                        last_missing_move=landed,
                        resumed_after_move=landed + 1,
                        clean=clean,
                        led_fallback=(not lamp_ok),
                        trigger=trigger,
                    )
                else:
                    emit(
                        "capture_pair",
                        kifu_id=args.game_id,
                        move=landed + 1,
                        hand=hand_name,
                        clean=clean,
                        led_fallback=(not lamp_ok),
                        trigger=trigger,
                    )
                if following is None:
                    return
                last_receipt = frame.time
                applied = landed
                completed = following
                expected = board_after(completed)
                guided = next_placement_index(steps, completed)
                steady = None
                settle_key = None
                still_count = 0
                guidance_wait_key = None
                final_clear_since = None
            if camera_process.wait() != 28 or board_process.poll() is not None:
                raise OSError("相机或盘面数据流中断")
            camera_process = subprocess.Popen(
                ssh
                + [
                    f"curl -fsSN --speed-time 8 --speed-limit 128 {shlex.quote(base+'/api/v1/geometry/stream?scale=1')}"
                ],
                stdout=subprocess.PIPE,
            )
            steady = None
            settle_key = None
            still_count = 0
            guidance_wait_key = None
            final_clear_since = None
    finally:
        stop_child(camera_process)
        stop_child(board_process)
        stop_child(guidance_process)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--device", default="rk3562-local")
    parser.add_argument("--port", type=int, default=8081)
    parser.add_argument("--debug-port", type=int, default=9222)
    parser.add_argument("--output", type=Path, default=Path.home() / "Desktop/知青盒摆谱采集")
    parser.add_argument("--once", action="store_true")
    parser.add_argument("--watch-only", action="store_true")
    parser.add_argument("--resume-dir", type=Path)
    parser.add_argument("--repo", type=Path, default=Path.home() / "Repositories/katrain-kiosk-go-vision")
    parser.add_argument(
        "--capture-python", default=str(Path.home() / "Repositories/katrain-kiosk-go-vision/.venv/bin/python")
    )
    parser.add_argument("--capture-dir", type=Path, help=argparse.SUPPRESS)
    parser.add_argument("--game-id", type=int, help=argparse.SUPPRESS)
    parser.add_argument("--revision", type=int, help=argparse.SUPPRESS)

    def terminate(_signum, _frame):
        raise KeyboardInterrupt

    signal.signal(signal.SIGTERM, terminate)
    options = parser.parse_args()
    try:
        if not options.once and not options.watch_only and not options.capture_dir:
            if not Path(options.capture_python).is_file() or not options.repo.is_dir():
                raise ValueError("请通过 --repo 和 --capture-python 指定仓库和 Python 环境")
        if options.capture_dir:
            capture(options)
        else:
            raise SystemExit(run(options))
    except KeyboardInterrupt:
        emit("stopped", pid=os.getpid())
    except (OSError, subprocess.SubprocessError, ValueError) as error:
        emit("capture_error", message=str(error))
        raise SystemExit(1)
