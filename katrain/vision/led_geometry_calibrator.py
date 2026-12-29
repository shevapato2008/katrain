"""LED-anchor geometry calibration in seated-human board coordinates."""

from __future__ import annotations

import itertools
import logging
import time
from dataclasses import dataclass
from threading import Event
from typing import Callable

import cv2
import numpy as np

from katrain.vision import stone_classifier
from katrain.vision.geometry_lock import GeometryLock

logger = logging.getLogger(__name__)

# 标定入口的曝光闸。判据来自 spec §2.2 的实测:
#   01:32 暗处成功那次盘面中位 ≈150、逐锚点 peak 94-198;
#   白天 bright=254(60% 像素 ≥250)时 13 颗里 12 颗定位到噪声。
# 这两个数不是审美偏好,是「亮减暗差分还剩不剩信号」的边界。
EXPOSURE_MEDIAN_MAX = 245.0  # 高于此:盘面接近削顶,lit-dark 差分趋近 0
EXPOSURE_MEDIAN_MIN = 35.0  # RK3562 2026-10-13 median=23 时网格不可见，不能误报遮挡
EXPOSURE_CLIP_FRAC_MAX = 0.35  # >=250 的像素占比上限
# 探针帧数。单帧会被一帧噪声、或者曝光逐帧离散生效时的那一帧中间态骗到
# (camera.py 在 reader 线程两次 read 之间写 V4L2,中间态最多一帧)。
EXPOSURE_PROBE_FRAMES = 3

# 检测阶段容缺的下限 —— 必须与 fit_geometry_from_anchors 的 min_inliers 同源:
# 拟合阶段本来就允许 13 个锚点里有 4 个外点(RANSAC min_inliers=9),检测阶段
# 少定位到几颗不该比拟合阶段更严。两处不同值会让这份余量白留。
MIN_LOCATED_ANCHORS = 9

# lit-dark 差分的信号下限。**按搜索域取值** —— 同一个数在两个域里意思完全不同:
#   ROI 搜索(半径 47-64px ⇒ 面积 6.9k-12.9k px):域内 argmax 噪声中位实测 7.7-12.6,
#     15 是噪声的 1.2-1.9 倍,同时放得过真机 2026-09-02 实测最弱的那颗锚点
#     (18,0) 满亮度 peak=18.2 —— 它在 ROI 里跟噪声分得很开,却被原来的 20 判成 low_signal。
#   全画幅回退(1920x1080 ≈ 2.07M px):整幅 argmax 噪声中位实测 16.5-19.5,20 已经
#     贴着噪声底(只高 1.03-1.20 倍)。**这一半不动**:再往上抬会把"ROI 被投毒之后
#     靠全画幅捞回来"的锚点一起毙掉,而没有实测数据支持某个具体的更高值。
PEAK_MIN_ROI = 15.0

# 每颗锚点点亮后先等 settle_ms 拍一帧,再每隔 HOLD_STEP_MS 补拍 HOLD_EXTRA_FRAMES 帧(灯一共亮约 1 s),
# 逐像素取最小再与暗帧做差:**只有每一帧都亮的地方才算 LED**。2026-09-21 RK3562:角点三轮被棋盘外
# 一闪而过的变化抢走(当次锁反算 row 1.47 / col -3.63;人不在旁边时 12/12 全对),单帧检测挡不住;
# Fan 定的做法是「一个点多亮一会儿」,不是「同一点闪两次」。
HOLD_EXTRA_FRAMES = 3
HOLD_STEP_MS = 300.0
PEAK_MIN_FULL = 20.0
MAX_LED_BLOB_AREA_FRAC = 0.0015

# 「本轮 ROI 预筛整个没生效」的报警线。某个**角**被眩光抢到别处时(正是本分支要修的
# 现象),那颗错的相机点照样能过 first_nondegenerate_quad 的面积判据 —— 判据只看
# canonical 坐标,看不见相机点是不是各自 canonical 点的真实像。corner_h 于是是错的,
# 九星 ROI 落到毫无关系的位置。行为上兜得住(全部 low_signal ⇒ roi_fallback 退回全画幅
# = 改动前行为),所以不改控制流,只让它别再静悄悄地发生。
# 阈值依据:正常有锁场景 roi_fallback 是 0 条;缺一个共线角(Ruling-9 已修)实测也是
# 0 条;四角真被抢会让其后**全部**九星退回,实测量级 8-9 条。7 落在这两个量级之间。
ROI_FALLBACK_WARN_MIN = 7

CALIBRATION_ANCHORS = (
    (0, 0),
    (0, 18),
    (18, 18),
    (18, 0),
    (3, 3),
    (3, 9),
    (3, 15),
    (9, 3),
    (9, 9),
    (9, 15),
    (15, 3),
    (15, 9),
    (15, 15),
)

FIVE_POINT_ANCHORS = ((0, 0), (0, 18), (18, 18), (18, 0), (9, 9))


class CalibrationInterrupted(RuntimeError):
    """The current unconfirmed flash must be discarded and repeated."""


class LightingInterrupted(RuntimeError):
    def __init__(self, reason: str):
        self.reason = reason
        super().__init__(reason)


class BaselineNotEmpty(RuntimeError):
    """A held-out empty-board frame disagrees with the baseline burst."""


class _UntrustedFrame(RuntimeError):
    """A five-point capture did not return a new, settled camera frame."""


class _CalibrationCancelled(RuntimeError):
    """Stop five-point capture without retrying the current sample."""


class _LedCaptureFailed(RuntimeError):
    """A strict lighting command failed to return a usable SHOW acknowledgement."""


@dataclass(frozen=True)
class LedCentroidResult:
    ok: bool
    centroid: tuple[float, float] | None = None
    peak: float = 0.0
    area: int = 0
    margin: float = 0.0
    reason: str | None = None
    # Integrated brightness of the dominant blob (sum of its lit-minus-dark delta). The runtime LED
    # brightness loop (worker_inprocess.measure_led_glow) steers guidance brightness on it.
    score: float = 0.0


@dataclass(frozen=True)
class GeometryFitResult:
    ok: bool
    M: np.ndarray | None = None
    Minv: np.ndarray | None = None
    inlier_mask: np.ndarray | None = None
    inlier_count: int = 0
    rms_residual: float | None = None
    max_residual: float | None = None
    reason: str | None = None


@dataclass(frozen=True)
class CalibrationResult:
    ok: bool
    lock: GeometryLock | None = None
    reason: str | None = None
    fit: GeometryFitResult | None = None
    attempts: tuple[dict, ...] = ()
    # 曝光闸的整帧统计。**不进 attempts** —— attempts 的每一条都是一次真的闪灯尝试
    # (必带 row/col/color),消费方按它的长度当真值判断。闸是在门口拒绝的,一颗灯都
    # 没闪过,混进去会让界面把「闸拒绝了」渲染成「找了 13 个位置一个都没找到」。
    exposure_stats: dict | None = None


def check_frame_exposure(frame: np.ndarray) -> tuple[bool, str | None, dict]:
    """标定入口的曝光闸:过曝时 lit-dark 差分恒为 0,检测器只会在噪声里游走。

    量的是**原始整帧**而不是 warp 后的盘面 —— 标定阶段还没有几何可用,
    auto_exposure.meter_brightness 那条路在这里走不通。"""
    gray = cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY) if frame.ndim == 3 else frame
    small = gray[::4, ::4]
    stats = {
        "median": float(np.median(small)),
        "clip_frac": float((small >= 250).mean()),
        "shadow_frac": float((small <= 10).mean()),
    }
    if stats["median"] >= EXPOSURE_MEDIAN_MAX or stats["clip_frac"] >= EXPOSURE_CLIP_FRAC_MAX:
        return False, "frame_overexposed", stats
    if stats["median"] <= EXPOSURE_MEDIAN_MIN:
        return False, "frame_underexposed", stats
    return True, None, stats


def probe_frame_exposure(
    capture,
    *,
    after_ts: float | None = None,
    cancel_event: Event | None = None,
    on_sample: Callable[[int, float], None] | None = None,
) -> tuple[bool, str | None, dict] | None:
    """连取 EXPOSURE_PROBE_FRAMES 帧,按整帧 median 取**中位数那一帧**的判决。

    判决跟着多数派走 —— 不是「有一帧行就行」,也不是「有一帧不行就毙」。
    这里**不**等 AE 稳定、**不**重试:「等」是标定入口那次曝光收敛
    (GeometryCalibrationService._converge_exposure)的职责,两处都做会等两遍。
    CameraManager 超时会退回缓存帧，因此三帧必须有递增 seq/ts，且晚于探针开始
    (或调用者提供的控制请求时刻)。不足三张新帧返回 None，上游报 no_frames。
    最多三次取帧，每次沿用相机自身有界 timeout，不再添加等待或重试。"""
    samples = []
    cutoff = time.monotonic() if after_ts is None else after_ts
    last_seq = -1
    for _ in range(EXPOSURE_PROBE_FRAMES):
        if cancel_event is not None and cancel_event.is_set():
            return None
        frame, seq, ts = capture.grab_fresh(after_ts=cutoff, settle_ms=0.0)
        if cancel_event is not None and cancel_event.is_set():
            return None
        if (
            frame is None
            or not isinstance(seq, (int, np.integer))
            or seq <= last_seq
            or not isinstance(ts, (int, float, np.number))
            or not np.isfinite(ts)
            or ts <= cutoff
        ):
            continue
        samples.append(check_frame_exposure(frame))
        last_seq, cutoff = seq, ts
        if on_sample is not None:
            on_sample(seq, ts)
    if len(samples) != EXPOSURE_PROBE_FRAMES:
        return None
    samples.sort(key=lambda sample: sample[2]["median"])
    return samples[len(samples) // 2]


def detect_led_centroid(
    dark: np.ndarray, lit: np.ndarray, *, channel: int, roi: tuple[float, float, float] | None = None
) -> LedCentroidResult:
    """Find the dominant positive light blob in a lit-minus-dark frame.

    ``roi`` = (cx, cy, radius_px)。给了就只在这个圆内找 —— 原来那个 peak>=20 的闸是照
    73x73 的小窗口定的,用在整幅 1920x1080 上等于「找画面里最亮的噪声团」(spec §2.2)。
    信号下限随搜索域走:ROI 用 PEAK_MIN_ROI,全画幅用 PEAK_MIN_FULL(见常量注释)。"""
    if dark.shape != lit.shape or dark.ndim != 3:
        return LedCentroidResult(ok=False, reason="shape_mismatch")
    delta = lit[..., channel].astype(np.float32) - dark[..., channel].astype(np.float32)
    delta = cv2.GaussianBlur(delta, (5, 5), 0)
    if roi is not None:
        cx, cy, radius = roi
        keep = np.zeros(delta.shape, np.uint8)
        cv2.circle(keep, (int(round(cx)), int(round(cy))), max(1, int(round(radius))), 1, -1)
        delta = np.where(keep.astype(bool), delta, 0.0)
    peak = float(delta.max(initial=0.0))
    if peak < (PEAK_MIN_FULL if roi is None else PEAK_MIN_ROI):
        return LedCentroidResult(ok=False, peak=peak, reason="low_signal")

    threshold = max(12.0, peak * 0.45)
    mask = (delta >= threshold).astype(np.uint8)
    count, labels, stats, _centroids = cv2.connectedComponentsWithStats(mask, connectivity=8)
    blobs = []
    for label in range(1, count):
        area = int(stats[label, cv2.CC_STAT_AREA])
        if area < 3:
            continue
        weights = np.maximum(delta[labels == label], 0.0)
        score = float(weights.sum())
        blobs.append((score, label, area))
    if not blobs:
        return LedCentroidResult(ok=False, peak=peak, reason="no_blob")
    blobs.sort(reverse=True)
    score, label, area = blobs[0]
    if area > max(1600, int(delta.size * MAX_LED_BLOB_AREA_FRAC)):
        return LedCentroidResult(ok=False, peak=peak, area=area, reason="blob_too_large", score=score)
    second_score = blobs[1][0] if len(blobs) > 1 else 0.0
    margin = score / max(second_score, 1.0)
    if len(blobs) > 1 and margin < 1.3:
        return LedCentroidResult(ok=False, peak=peak, area=area, margin=margin, reason="ambiguous_blobs", score=score)

    ys, xs = np.where(labels == label)
    weights = np.maximum(delta[ys, xs], 0.0)
    total = float(weights.sum())
    centroid = (float(np.dot(xs, weights) / total), float(np.dot(ys, weights) / total))
    return LedCentroidResult(ok=True, centroid=centroid, peak=peak, area=area, margin=margin, score=score)


def fit_five_point_geometry(anchors, *, frame_shape: tuple[int, int], out_size: int = 950) -> GeometryFitResult:
    """Fit exactly four camera corners, then check the held-out center independently."""
    if [coord for coord, _ in anchors] != list(FIVE_POINT_ANCHORS):
        return GeometryFitResult(ok=False, reason="five_points_required")
    camera = np.asarray([point for _coord, point in anchors], np.float32)
    corners = camera[:4]
    h, w = frame_shape[:2]
    if not cv2.isContourConvex(corners) or cv2.contourArea(corners) < 0.12 * w * h:
        return GeometryFitResult(ok=False, reason="corner_geometry_invalid")
    size = float(out_size - 1)
    canonical = np.array([[0, 0], [size, 0], [size, size], [0, size]], np.float32)
    M = cv2.getPerspectiveTransform(corners, canonical)
    if not np.isfinite(M).all():
        return GeometryFitResult(ok=False, reason="homography_failed")
    center = cv2.perspectiveTransform(camera[4:5].reshape(1, 1, 2), M)[0, 0]
    center_error = float(np.linalg.norm(center - size / 2))
    if center_error > size / 18 * 0.25:
        return GeometryFitResult(ok=False, reason="center_mismatch", max_residual=center_error)
    Minv = np.linalg.inv(M)
    return GeometryFitResult(
        ok=True,
        M=M,
        Minv=Minv,
        inlier_mask=np.ones(5, np.uint8),
        inlier_count=5,
        rms_residual=center_error / np.sqrt(5),
        max_residual=center_error,
    )


def fit_geometry_from_anchors(
    anchors: list[tuple[tuple[int, int], np.ndarray | tuple[float, float]]],
    *,
    out_size: int = 950,
    min_inliers: int = MIN_LOCATED_ANCHORS,  # 同源:检测阶段容缺不能比这条 RANSAC 门槛更严
    max_rms_cells: float = 0.12,
    max_residual_cells: float = 0.25,
) -> GeometryFitResult:
    """Fit camera-to-canonical homography from known human-coordinate anchors."""
    if len(anchors) < 4:
        return GeometryFitResult(ok=False, reason="not_enough_points")
    spacing = (out_size - 1) / 18.0
    camera_points = np.asarray([point for _coord, point in anchors], np.float32)
    canonical_points = np.asarray([[col * spacing, row * spacing] for (row, col), _point in anchors], np.float32)
    threshold = max(2.0, spacing * max_residual_cells)
    M, mask = cv2.findHomography(
        camera_points,
        canonical_points,
        cv2.RANSAC,
        ransacReprojThreshold=threshold,
    )
    if M is None or mask is None:
        return GeometryFitResult(ok=False, reason="homography_failed")
    inliers = mask.reshape(-1).astype(bool)
    # OpenCV 定的 mask 是「最佳 4 点样本模型」下的判决,之后只在这批内点上精修 M,
    # 被拒的点**不再对精修后的 M 复核**。rk3562(OpenCV 4.11)上它每次都拒掉离镜头最近的
    # (18,0) 角 —— 那颗 LED 离真交点 0.9px,在精修 M 下残差 11.6px、门槛 13.2px ⇒ 每次标定都「12/13」。
    # 按精修后的模型重新分内点并重拟合,直到内点集不再变。
    for attempt in range(4):
        if int(inliers.sum()) < 4:
            break
        refit, _ = cv2.findHomography(camera_points[inliers], canonical_points[inliers], 0)
        if refit is None:
            break
        M = refit
        projected = cv2.perspectiveTransform(camera_points.reshape(-1, 1, 2), M).reshape(-1, 2)
        within = np.linalg.norm(projected - canonical_points, axis=1) <= threshold
        if np.array_equal(within, inliers) or attempt == 3:
            break  # 最后一轮不改 inliers:保证 M 就是在这批内点上拟出来的
        inliers = within
    inlier_count = int(inliers.sum())
    if inlier_count < min_inliers:
        return GeometryFitResult(
            ok=False, M=M, inlier_mask=inliers, inlier_count=inlier_count, reason="not_enough_inliers"
        )

    projected = cv2.perspectiveTransform(camera_points.reshape(-1, 1, 2), M).reshape(-1, 2)
    residuals = np.linalg.norm(projected - canonical_points, axis=1)[inliers]
    rms = float(np.sqrt(np.mean(np.square(residuals))))
    maximum = float(residuals.max(initial=0.0))
    if rms > spacing * max_rms_cells or maximum > spacing * max_residual_cells:
        return GeometryFitResult(
            ok=False,
            M=M,
            inlier_mask=inliers,
            inlier_count=inlier_count,
            rms_residual=rms,
            max_residual=maximum,
            reason="residual_too_large",
        )
    try:
        Minv = np.linalg.inv(M)
    except np.linalg.LinAlgError:
        return GeometryFitResult(ok=False, M=M, inlier_mask=inliers, inlier_count=inlier_count, reason="singular")
    return GeometryFitResult(
        ok=True,
        M=M,
        Minv=Minv,
        inlier_mask=inliers,
        inlier_count=inlier_count,
        rms_residual=rms,
        max_residual=maximum,
    )


ROI_CELLS = 1.5  # ROI 半径 = 1.5 个格距。棋盘不会在一次标定里移动超过这个量级。
ROI_RADIUS_MIN_PX = 24.0


def predict_anchor_roi(homography: np.ndarray, row: int, col: int) -> tuple[float, float, float]:
    """用四角拟出的临时单应预测某锚点的像素位置,半径按**该处局部**格距算 ——
    透视下近端格子比远端大,用全局常数会在一端过紧、另一端过松。"""
    here = cv2.perspectiveTransform(np.array([[[float(col), float(row)]]], np.float32), homography)[0][0]
    diag = cv2.perspectiveTransform(np.array([[[float(col) + 1.0, float(row) + 1.0]]], np.float32), homography)[0][0]
    local_cell = float(np.hypot(diag[0] - here[0], diag[1] - here[1])) / float(np.sqrt(2.0))
    return float(here[0]), float(here[1]), max(ROI_RADIUS_MIN_PX, ROI_CELLS * local_cell)


# 四角单应只能用**非退化**的 4 点子集来拟。getPerspectiveTransform 要的是
# 任意三点不共线(不是任意四点):容缺之后 detected[:4] 可能是「3 个角 + (3,3)」,
# 而 (0,0)、(3,3)、(18,18) 正在主对角线上。这种配置下单应不唯一,函数不报错也不出
# NaN,返回一个有限但任意的解 —— 实测把后续 ROI 预测带偏中位 132px、最大 725px。
MIN_QUAD_TRI_AREA = 20.0  # canonical 格单位^2。满盘半幅三角形 = 162,取 ~12%,同时挡住共线与细长四边形


def _triangle_area(a, b, c) -> float:
    return abs((b[0] - a[0]) * (c[1] - a[1]) - (b[1] - a[1]) * (c[0] - a[0])) / 2.0


def first_nondegenerate_quad(detected):
    """按定位顺序找第一个「任意三点围成的三角形面积都 >= MIN_QUAD_TRI_AREA」的 4 子集。
    找不到就返回 None —— 调用方必须继续走全画幅,而不是拿一个退化单应去预测 ROI。"""
    for quad in itertools.combinations(detected, 4):
        pts = [(float(col), float(row)) for (row, col), _point in quad]
        if all(_triangle_area(*tri) >= MIN_QUAD_TRI_AREA for tri in itertools.combinations(pts, 3)):
            return list(quad)
    return None


class LedGeometryCalibrator:
    """Orchestrate strict LED flashes and fresh-frame geometry capture."""

    # (通道, 颜色名) —— 几何标定的软件契约只允许绿色。
    COLOR_CHANNELS = ((1, "green"),)
    # **标定一律满亮度,一颗锚点只闪一次。** Fan 2026-09-24 的分法:标定要的是网格线准,
    # 用满亮度;护白子(别把白棋照透)那套可调亮度只在开局之后生效,而它走的是
    # `LedService.set_points`(乘 guidance_scale),标定走 `set_rgb_points`(不乘),两条路本就分开。
    #
    # 原先是 (96, 255):先试 96,只有 low_signal 才升 255。取消的依据是实测——
    #   · 09-24 下午亮场景,13 颗锚点 6 颗在 96 档测不到,全靠 roi_fallback 捞;
    #     而报警线 ROI_FALLBACK_WARN_MIN=7 让这一轮压线没报警,标定质量静静退化。
    #   · 用户侧可见的症状是「13 个点从长亮变成亮 2 下」——那就是这条阶梯。
    # 留下 96 的理由曾是「暗处拉满会削顶把质心拉偏」(87d848a7)。那句话当时**没有实测**:
    # 质心是按 delta 加权的,削顶后的亮斑是平顶且对称,质心不动;真正会偏的是halo 不对称,
    # 属于二阶效应。拿「一半锚点在白天测不到」去换一个没测过的二阶担心,不划算。
    FLASH_LEVELS = (255,)

    @staticmethod
    def _rgb_for(channel: int, level: int) -> tuple[int, int, int]:
        """channel 用的是 BGR 序(detect_led_centroid 的 channel 参数),set_rgb_points 要 RGB。"""
        rgb = [0, 0, 0]
        rgb[{0: 2, 1: 1, 2: 0}[channel]] = level
        return tuple(rgb)

    def __init__(
        self,
        *,
        led,
        capture,
        out_size: int = 950,
        settle_ms: float = 150.0,
        cancel_event: Event | None = None,
        progress: Callable[[str, int, int], None] | None = None,
        anchor_observer: Callable[[int, int, tuple[float, float], str], None] | None = None,
    ):
        self.led = led
        self.capture = capture
        self.out_size = out_size
        self.settle_ms = settle_ms
        self.cancel_event = cancel_event or Event()
        self.progress = progress or (lambda _phase, _current, _total: None)
        self.anchor_observer = anchor_observer or (lambda _row, _col, _point, _color: None)

    def calibrate(self) -> CalibrationResult:
        detected = []
        attempts = []
        try:
            probed = probe_frame_exposure(self.capture, cancel_event=self.cancel_event)
            if self.cancel_event.is_set():
                return CalibrationResult(ok=False, reason="cancelled")
            if probed is None:
                return CalibrationResult(ok=False, reason="no_frames")
            ok, reason, stats = probed
            logger.info(
                "geometry exposure gate: ok=%s reason=%s median=%.0f clip=%.3f",
                ok,
                reason,
                stats["median"],
                stats["clip_frac"],
            )
            if not ok:
                return CalibrationResult(ok=False, reason=reason, exposure_stats=stats)

            total = len(CALIBRATION_ANCHORS)
            corner_h = None
            for index, (row, col) in enumerate(CALIBRATION_ANCHORS, start=1):
                if self.cancel_event.is_set():
                    return CalibrationResult(ok=False, reason="cancelled", attempts=tuple(attempts))
                phase = "flashing_corners" if index <= 4 else "verifying"
                self.progress(phase, index - 1, total)
                roi = predict_anchor_roi(corner_h, row, col) if corner_h is not None else None
                centroid = self._locate_anchor(row, col, attempts, roi=roi)
                if centroid is None:
                    continue  # 容缺:拟合阶段本来就允许 4 个外点(MIN_LOCATED_ANCHORS)
                detected.append(((row, col), centroid))
                # index==4 时 detected 未必已有 4 个(前面可能已经容缺跳过)。用
                # >=4(不是 ==4)是因为第一个满足条件的 4 子集不一定在 detected 恰好
                # 4 个时出现 —— first_nondegenerate_quad 可能在 4 个里全共线/退化,
                # 要等第 5、第 6 颗补进来才有非退化的 4 子集可挑(见下方常量注释)。
                if corner_h is None and len(detected) >= 4:
                    quad = first_nondegenerate_quad(detected)
                    if quad is not None:
                        src = np.array([[float(c), float(r)] for (r, c), _point in quad], np.float32)
                        dst = np.array([point for _anchor, point in quad], np.float32)
                        corner_h = cv2.getPerspectiveTransform(src, dst)

            if self.cancel_event.is_set():
                # 循环顶部那条检查在最后一颗锚点上按了取消时够不着(continue 直接跳出
                # 循环,不会再回到顶部)。这里补一次,让 cancelled 优先于 too_few_anchors
                # ——也优先于收尾阶段(grab_burst + 8 次 warpPerspective + held-out 自检)。
                return CalibrationResult(ok=False, reason="cancelled", attempts=tuple(attempts))

            # 只报警、不改判决:这一轮 T5 的收益静静蒸发了,唯一的痕迹是这些
            # roi_fallback,而这个键没有任何消费方(见 ROI_FALLBACK_WARN_MIN)。
            fallbacks = sum(1 for attempt in attempts if attempt.get("roi_fallback"))
            if fallbacks >= ROI_FALLBACK_WARN_MIN:
                logger.warning(
                    "geometry: corner prior may be untrustworthy — %d anchors fell back to "
                    "full-frame; this run's ROI prefilter did not take effect",
                    fallbacks,
                )

            if len(detected) < MIN_LOCATED_ANCHORS:
                return CalibrationResult(ok=False, reason="too_few_anchors", attempts=tuple(attempts))

            fit = fit_geometry_from_anchors(detected, out_size=self.out_size)
            if not fit.ok:
                return CalibrationResult(ok=False, reason=fit.reason, fit=fit, attempts=tuple(attempts))

            self.progress("building_baseline", total, total)
            cleared = self.led.clear(strict=True)
            if not cleared.get("ok"):
                return CalibrationResult(ok=False, reason="led_clear_failed", fit=fit, attempts=tuple(attempts))
            frames = self.capture.grab_burst(n=8)
            if len(frames) != 8:
                return CalibrationResult(ok=False, reason="baseline_frames_missing", fit=fit, attempts=tuple(attempts))
            lock = self._build_lock(fit, frames, detected, attempts)
            return CalibrationResult(ok=True, lock=lock, fit=fit, attempts=tuple(attempts))
        finally:
            try:
                self.led.clear(strict=True)
            except Exception:
                pass

    def _locate_anchor(self, row: int, col: int, attempts: list[dict], roi: tuple[float, float, float] | None = None):
        # 复用最近一次成功抓到的 (dark, lit) 帧对做 ROI 回退,不必为回退再多闪一次灯(D2③)。
        last_capture: tuple[np.ndarray, np.ndarray, int, str, int] | None = None
        for channel, color_name in self.COLOR_CHANNELS:
            for level in self.FLASH_LEVELS:
                if self.cancel_event.is_set():
                    return None
                cleared = self.led.clear(strict=True)
                if not cleared.get("ok"):
                    attempts.append(
                        {"row": row, "col": col, "color": color_name, "level": level, "reason": "clear_failed"}
                    )
                    logger.warning(
                        "geometry anchor (%d,%d) %s@%d: reason=clear_failed",
                        row,
                        col,
                        color_name,
                        level,
                    )
                    break
                dark, _seq, _ts = self._grab_fresh(after_ts=cleared.get("shown_at"), settle_ms=self.settle_ms)
                if dark is not None:
                    self._guard_frame(dark, dark=True)
                self._check_cancel()
                shown = self.led.set_rgb_points(
                    [{"row": row, "col": col, "rgb": self._rgb_for(channel, level)}], strict=True
                )
                if not shown.get("ok"):
                    attempts.append(
                        {"row": row, "col": col, "color": color_name, "level": level, "reason": "show_failed"}
                    )
                    logger.warning(
                        "geometry anchor (%d,%d) %s@%d: reason=show_failed",
                        row,
                        col,
                        color_name,
                        level,
                    )
                    break
                lit, _seq, lit_ts = self._grab_fresh(after_ts=shown.get("shown_at"), settle_ms=self.settle_ms)
                if lit is not None:
                    self._guard_frame(lit, dark=False)
                lit = self._hold_min(lit, lit_ts)
                self._check_cancel()
                if dark is None or lit is None:
                    attempts.append({"row": row, "col": col, "color": color_name, "level": level, "reason": "no_frame"})
                    logger.warning(
                        "geometry anchor (%d,%d) %s@%d: reason=no_frame",
                        row,
                        col,
                        color_name,
                        level,
                    )
                    break
                last_capture = (dark, lit, channel, color_name, level)
                result = detect_led_centroid(dark, lit, channel=channel, roi=roi)
                self._check_cancel()
                attempts.append(
                    {
                        "row": row,
                        "col": col,
                        "color": color_name,
                        "level": level,
                        "ok": result.ok,
                        "peak": result.peak,
                        "area": result.area,
                        "margin": result.margin,
                        "reason": result.reason,
                        "score": result.score,
                    }
                )
                logger.info(
                    "geometry anchor (%d,%d) %s@%d: ok=%s peak=%.1f area=%s margin=%s reason=%s",
                    row,
                    col,
                    color_name,
                    level,
                    result.ok,
                    result.peak,
                    result.area,
                    result.margin,
                    result.reason,
                )
                if result.ok:
                    point = (float(result.centroid[0]), float(result.centroid[1]))
                    self._check_cancel()
                    self.anchor_observer(row, col, point, color_name)
                    return result.centroid
                if result.reason != "low_signal":
                    # 亮度阶梯现在只有一档(见 FLASH_LEVELS),这条 break 不再有下一档可跳过。
                    # 保留是因为它是「什么情况才值得换一档重试」的判据本身:
                    # ambiguous_blobs 之类的失败升亮度只会让噪声一起变亮。
                    break
        if roi is not None and last_capture is not None:
            # ROI 全画幅先验可能被投毒(某个角测偏 ⇒ 单应算偏),把可被 RANSAC 吸收的
            # 离群锚点变成整条标定 hard-fail。带 ROI 的尝试全败后,退回全画幅用最近一次
            # 已经拍到的帧再试一次 —— 不需要再多闪一次灯。
            dark, lit, channel, color_name, level = last_capture
            result = detect_led_centroid(dark, lit, channel=channel, roi=None)
            attempts.append(
                {
                    "row": row,
                    "col": col,
                    "color": color_name,
                    "level": level,
                    "ok": result.ok,
                    "peak": result.peak,
                    "area": result.area,
                    "margin": result.margin,
                    "reason": result.reason,
                    "roi_fallback": True,
                    "score": result.score,
                }
            )
            logger.info(
                "geometry anchor (%d,%d) %s@%d: roi_fallback ok=%s peak=%.1f area=%s margin=%s reason=%s",
                row,
                col,
                color_name,
                level,
                result.ok,
                result.peak,
                result.area,
                result.margin,
                result.reason,
            )
            if result.ok:
                point = (float(result.centroid[0]), float(result.centroid[1]))
                self.anchor_observer(row, col, point, color_name)
                return result.centroid
        return None

    def _guard_frame(self, frame: np.ndarray, *, dark: bool) -> None:
        """The legacy thirteen-point path has no live guard."""

    def _check_cancel(self) -> None:
        """The legacy path retains its existing cancellation boundaries."""

    def _grab_fresh(self, *, after_ts=None, settle_ms=150.0):
        return self.capture.grab_fresh(after_ts=after_ts, settle_ms=settle_ms)

    def _hold_min(self, lit, lit_ts):
        """灯亮着的时候再连拍 HOLD_EXTRA_FRAMES 帧,逐像素取最小 —— 只有每一帧都亮的地方留下来。"""
        if lit is None:
            return None
        frames, ts = [lit], lit_ts
        for _ in range(getattr(self, "hold_extra_frames", HOLD_EXTRA_FRAMES)):
            frame, _seq, ts = self._grab_fresh(after_ts=ts, settle_ms=HOLD_STEP_MS)
            if frame is None:
                break
            self._guard_frame(frame, dark=False)
            self._check_cancel()
            frames.append(frame)
        self._check_cancel()
        held = np.minimum.reduce(frames)
        self._check_cancel()
        return held

    def _build_lock(self, fit, frames, detected, attempts):
        M = np.asarray(fit.M, np.float64)
        Minv = np.asarray(fit.Minv, np.float64)
        size = self.out_size
        xs = np.linspace(0, size - 1, 19).astype(np.float32)
        ys = np.linspace(0, size - 1, 19).astype(np.float32)
        gx, gy = np.meshgrid(xs, ys)
        canonical_grid = np.stack([gx, gy], axis=-1).astype(np.float32)
        points = cv2.perspectiveTransform(canonical_grid.reshape(-1, 1, 2), Minv).reshape(19, 19, 2)
        canonical_corners = np.array([[[0, 0]], [[size - 1, 0]], [[size - 1, size - 1]], [[0, size - 1]]], np.float32)
        corners = cv2.perspectiveTransform(canonical_corners, Minv).reshape(4, 2)
        warps = [cv2.warpPerspective(frame, M, (size, size)) for frame in frames]
        # Sample the 361-point grid ONCE per warp and reuse it for both the held-out
        # check and the final baseline. The naive path samples 16x for 8 frames (7 +
        # 1 + 8, re-sampling the first 7 twice); sampling is the SBC finalization
        # hotspot, so halving the calls halves ~7.5s on RK3562.
        grids = [stone_classifier.sample_grid(warp, xs, ys) for warp in warps]
        held_out_baseline = stone_classifier.build_baseline_from_samples(grids[:7])
        state = stone_classifier.classify_from_sample(grids[7], held_out_baseline)
        empty_black = int((state == stone_classifier.BLACK).sum())
        empty_white = int((state == stone_classifier.WHITE).sum())
        if empty_black or empty_white:
            raise BaselineNotEmpty(f"empty baseline held-out check failed: black={empty_black}, white={empty_white}")
        baseline = stone_classifier.build_baseline_from_samples(grids)
        confidence = (fit.inlier_count / len(getattr(self, "anchors", CALIBRATION_ANCHORS))) * max(
            0.0, 1.0 - (fit.rms_residual or 0.0) / max((size - 1) / 18.0, 1.0)
        )
        return GeometryLock(
            corners=corners.astype(np.float32),
            points=points.astype(np.float32),
            xs=xs,
            ys=ys,
            M=M,
            Minv=Minv,
            out_size=size,
            baseline=baseline.astype(np.float32),
            confidence=float(confidence),
            nmatch=int(fit.inlier_count),
            empty_black=empty_black,
            empty_white=empty_white,
            diag={
                "source": (
                    "led_five_point" if getattr(self, "anchors", None) == FIVE_POINT_ANCHORS else "led_anchor_ransac"
                ),
                "orientation": "seated_human",
                "anchors": [
                    {"row": row, "col": col, "camera": [float(point[0]), float(point[1])]}
                    for (row, col), point in detected
                ],
                "inlier_mask": fit.inlier_mask.astype(int).tolist(),
                "rms_residual": fit.rms_residual,
                "max_residual": fit.max_residual,
                "attempts": attempts,
            },
            source_height=int(frames[-1].shape[0]),
            source_width=int(frames[-1].shape[1]),
        )


class FivePointLedGeometryCalibrator(LedGeometryCalibrator):
    """Production path: four corners plus an independent center check via 5-LED batch only."""

    FLASH_LEVELS = (255, 128, 64)
    MAX_BATCH_INTERRUPTIONS = 6

    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        self.anchors = FIVE_POINT_ANCHORS
        self.hold_extra_frames = 4  # roughly 1.2 s for the 5-LED batch flash
        self.before_capture = lambda _phase, _current, _total: None
        self.frame_guard = lambda _frame, _dark: None
        self.anchor_roi = lambda _row, _col: None
        self.on_lighting = lambda _reason: None
        self.confirm_batch_reference = lambda _before, _after: None
        self.reset_batch_reference = lambda: None

    def _locate_anchor(self, row: int, col: int, attempts: list[dict], roi: tuple[float, float, float] | None = None):
        raise NotImplementedError("FivePointLedGeometryCalibrator only supports 5-LED batch calibration")

    def configure_live(self, *, before_capture, frame_guard, anchor_roi, on_lighting):
        self.before_capture = before_capture
        self.frame_guard = frame_guard
        self.anchor_roi = anchor_roi
        self.on_lighting = on_lighting

    def configure_batch(self, *, confirm_reference, reset_reference):
        self.confirm_batch_reference = confirm_reference
        self.reset_batch_reference = reset_reference

    def _guard_frame(self, frame: np.ndarray, *, dark: bool) -> None:
        self.frame_guard(frame, dark)

    def _check_cancel(self) -> None:
        if self.cancel_event.is_set():
            raise _CalibrationCancelled()

    def _grab_fresh(self, *, after_ts=None, settle_ms=150.0):
        self._check_cancel()
        cutoff = max(time.monotonic() if after_ts is None else after_ts, self._last_frame_ts)
        frame, seq, ts = self.capture.grab_fresh(after_ts=cutoff, settle_ms=settle_ms)
        self._check_cancel()
        if (
            frame is None
            or (self._frame_shape is not None and frame.shape != self._frame_shape)
            or not isinstance(seq, (int, np.integer))
            or isinstance(seq, (bool, np.bool_))
            or seq <= self._last_frame_seq
            or not isinstance(ts, (int, float, np.integer, np.floating))
            or not np.isfinite(ts)
            or ts <= cutoff + settle_ms / 1000.0
        ):
            raise _UntrustedFrame()
        self._last_frame_seq, self._last_frame_ts = seq, ts
        self._frame_shape = frame.shape
        return frame, seq, ts

    def _batch_rois(self):
        rois = []
        for row, col in self.anchors:
            roi = self.anchor_roi(row, col)
            if roi is None or not np.isfinite(roi).all() or roi[2] <= 0:
                return None
            # The detector rasterizes these circles. Check the same integer
            # centers and radii so two ROIs cannot claim the same bright pixel.
            x, y, radius = (round(value) for value in roi)
            if self._frame_shape is not None:
                height, width = self._frame_shape[:2]
                if not (0 <= x < width and 0 <= y < height):
                    return None
            rois.append((x, y, max(1, radius)))
        if any(np.hypot(ax - bx, ay - by) <= ar + br for (ax, ay, ar), (bx, by, br) in itertools.combinations(rois, 2)):
            return None
        return rois

    @staticmethod
    def _ack_time(response, failure):
        shown_at = response.get("shown_at")
        if (
            not response.get("ok")
            or not isinstance(shown_at, (int, float, np.integer, np.floating))
            or isinstance(shown_at, (bool, np.bool_))
            or not np.isfinite(shown_at)
        ):
            raise _LedCaptureFailed(failure)
        return shown_at

    def _clear_batch(self):
        return self._ack_time(self.led.clear(strict=True), "led_clear_failed")

    def _locate_batch(
        self,
        attempts: list[dict],
        *,
        channel: int | None = None,
        color: str | None = None,
        level: int | None = None,
    ) -> tuple[str, list[tuple[tuple[int, int], tuple[float, float]]], GeometryFitResult | None, list[dict]]:
        started_at = time.monotonic()
        total = len(self.anchors)
        self.before_capture("flashing_corners", 0, total)
        self._check_cancel()
        dark, _, _ = self._grab_fresh(after_ts=self._clear_batch(), settle_ms=self.settle_ms)
        self._guard_frame(dark, dark=True)
        self._check_cancel()
        rois = self._batch_rois()
        if rois is None:
            logger.info("geometry five-point batch unavailable: distinct grid ROIs not ready")
            return "no_rois", [], None, []

        if channel is None or color is None:
            channel, color = self.COLOR_CHANNELS[0]
        if level is None:
            level = self.FLASH_LEVELS[0]
        rgb = self._rgb_for(channel, level)
        shown = self.led.set_rgb_points(
            [{"row": row, "col": col, "rgb": rgb} for row, col in self.anchors],
            strict=True,
        )
        lit, _, ts = self._grab_fresh(
            after_ts=self._ack_time(shown, "led_show_failed"),
            settle_ms=self.settle_ms,
        )
        self._guard_frame(lit, dark=False)
        held = self._hold_min(lit, ts)
        cleared_at = self._clear_batch()
        self._check_cancel()

        self.progress("verifying", 0, total)
        detected = []
        batch_attempts = []
        for (row, col), roi in zip(self.anchors, rois):
            result = detect_led_centroid(dark, held, channel=channel, roi=roi)
            self._check_cancel()
            entry = {
                "row": row,
                "col": col,
                "color": color,
                "level": level,
                "batch": True,
                "ok": result.ok,
                "peak": result.peak,
                "area": result.area,
                "margin": result.margin,
                "reason": result.reason,
                "score": result.score,
            }
            attempts.append(entry)
            batch_attempts.append(entry)
            if result.ok:
                detected.append(((row, col), result.centroid))
        fit = fit_five_point_geometry(detected, frame_shape=self._frame_shape, out_size=self.out_size)
        self._check_cancel()
        if not fit.ok:
            issues = [entry["reason"] for entry in batch_attempts if not entry["ok"]]
            logger.info("geometry five-point batch rejected (%s@%d: %s, %s)", color, level, fit.reason, issues)
            return "fit_rejected", detected, fit, batch_attempts

        # Compare dark frames across the SHOW. The clean sample becomes the
        # drift reference before the observer publishes the confirmed points.
        clean, _, _ = self._grab_fresh(after_ts=cleared_at, settle_ms=self.settle_ms)
        self.confirm_batch_reference(dark, clean)
        self._guard_frame(clean, dark=True)
        self._check_cancel()
        for (row, col), point in detected:
            self.anchor_observer(row, col, point, color)
        logger.info(
            "geometry five-point batch located in %.2fs (%s@%d), center residual %.2fpx",
            time.monotonic() - started_at,
            color,
            level,
            fit.max_residual,
        )
        return "ok", detected, fit, batch_attempts

    def _run_batch_locate(
        self, attempts: list[dict]
    ) -> tuple[list[tuple[tuple[int, int], tuple[float, float]]] | None, GeometryFitResult | None, str | None]:
        interruption_count = 0
        last_fit: GeometryFitResult | None = None
        last_reason: str | None = None

        for channel, color in self.COLOR_CHANNELS:
            levels = list(self.FLASH_LEVELS)
            level_index = 0
            low_signal_retried_max = False
            while level_index < len(levels):
                self._check_cancel()
                level = levels[level_index]
                try:
                    status, detected, fit, batch_attempts = self._locate_batch(
                        attempts, channel=channel, color=color, level=level
                    )
                except (CalibrationInterrupted, LightingInterrupted) as exc:
                    self._check_cancel()
                    self._clear_batch()
                    self._check_cancel()
                    if isinstance(exc, LightingInterrupted):
                        self.on_lighting(exc.reason)
                        self._check_cancel()
                    self.reset_batch_reference()
                    interruption_count += 1
                    last_reason = exc.reason if isinstance(exc, LightingInterrupted) else (str(exc) or "interrupted")
                    if interruption_count >= self.MAX_BATCH_INTERRUPTIONS:
                        logger.warning(
                            "geometry five-point batch exhausted %d interruptions (%s)",
                            interruption_count,
                            last_reason,
                        )
                        return None, last_fit, last_reason
                    logger.info(
                        "geometry five-point batch interrupted (%s); retrying %s@%d (%d/%d)",
                        last_reason,
                        color,
                        level,
                        interruption_count,
                        self.MAX_BATCH_INTERRUPTIONS,
                    )
                    continue

                if status == "ok":
                    return detected, fit, None

                self.reset_batch_reference()
                if status == "no_rois":
                    return None, last_fit, "grid_rois_unavailable"

                last_fit = fit
                last_reason = fit.reason if fit is not None and fit.reason else "batch_calibration_failed"
                issues = [entry["reason"] for entry in batch_attempts if not entry.get("ok")]
                if issues and all(reason in {"low_signal", "no_blob"} for reason in issues):
                    # Stepping down brightness cannot improve a weak/missing signal; allow
                    # one transient retry at the brightest level before moving on.
                    if level_index == 0 and not low_signal_retried_max:
                        low_signal_retried_max = True
                        logger.info(
                            "geometry five-point batch weak signal (%s@%d); retrying once at %d",
                            color,
                            level,
                            level,
                        )
                        continue
                    break
                level_index += 1

        return None, last_fit, last_reason or "batch_calibration_failed"

    def calibrate(self) -> CalibrationResult:
        attempts = []
        total = len(self.anchors)
        self._last_frame_seq, self._last_frame_ts = -1, float("-inf")
        self._frame_shape = None
        try:
            self._check_cancel()

            def _record_probe_sample(seq, ts):
                self._last_frame_seq, self._last_frame_ts = seq, ts

            probed = probe_frame_exposure(self.capture, cancel_event=self.cancel_event, on_sample=_record_probe_sample)
            if self.cancel_event.is_set():
                return CalibrationResult(ok=False, reason="cancelled")
            if probed is None:
                return CalibrationResult(ok=False, reason="no_frames")
            ok, reason, stats = probed
            logger.info(
                "geometry five-point exposure gate: ok=%s reason=%s median=%.0f clip=%.3f",
                ok,
                reason,
                stats["median"],
                stats["clip_frac"],
            )
            if not ok:
                return CalibrationResult(ok=False, reason=reason, exposure_stats=stats)

            detected, fit, failure_reason = self._run_batch_locate(attempts)
            if detected is None or fit is None or not fit.ok:
                return CalibrationResult(
                    ok=False,
                    reason=failure_reason
                    or (fit.reason if fit is not None and fit.reason else "batch_calibration_failed"),
                    fit=fit,
                    attempts=tuple(attempts),
                )

            baseline_failures = 0
            while not self.cancel_event.is_set():
                self.before_capture("building_baseline", total, total)
                if self.cancel_event.is_set():
                    break
                try:
                    cleared = self.led.clear(strict=True)
                    if not cleared.get("ok"):
                        return CalibrationResult(ok=False, reason="led_clear_failed", fit=fit, attempts=tuple(attempts))
                    # Check every sample before asking the camera for another;
                    # interruptions discard this whole set but retain the five anchors.
                    frames = []
                    for burst_attempt in range(3):
                        frames = []
                        try:
                            for _ in range(8):
                                self._check_cancel()
                                frame, _seq, _ts = self._grab_fresh(after_ts=cleared.get("shown_at"), settle_ms=100.0)
                                self._guard_frame(frame, dark=True)
                                self._check_cancel()
                                frames.append(frame)
                        except _UntrustedFrame:
                            logger.warning(
                                "geometry baseline set %d/3 returned %d/8 trusted frames",
                                burst_attempt + 1,
                                len(frames),
                            )
                            continue
                        if len(frames) == 8:
                            break
                    self._check_cancel()
                    if len(frames) != 8:
                        return CalibrationResult(
                            ok=False, reason="baseline_frames_missing", fit=fit, attempts=tuple(attempts)
                        )
                    self._check_cancel()
                    lock = self._build_lock(fit, frames, detected, attempts)
                    self._check_cancel()
                    return CalibrationResult(ok=True, lock=lock, fit=fit, attempts=tuple(attempts))
                except BaselineNotEmpty as exc:
                    self._check_cancel()
                    baseline_failures += 1
                    if baseline_failures >= 3:
                        raise
                    logger.warning(
                        "geometry baseline unstable (%d/3): %s; retrying without reflashing", baseline_failures, exc
                    )
                except LightingInterrupted as exc:
                    self.on_lighting(exc.reason)
                except CalibrationInterrupted:
                    continue
            return CalibrationResult(ok=False, reason="cancelled", attempts=tuple(attempts))
        except _CalibrationCancelled:
            return CalibrationResult(ok=False, reason="cancelled", attempts=tuple(attempts))
        except _UntrustedFrame:
            return CalibrationResult(ok=False, reason="no_frames", attempts=tuple(attempts))
        except _LedCaptureFailed as exc:
            return CalibrationResult(ok=False, reason=str(exc), attempts=tuple(attempts))
        finally:
            try:
                self.led.clear(strict=True)
            except Exception:
                pass
