from dataclasses import dataclass
from time import sleep
from typing import Callable, List, Optional, Tuple

import cv2
import numpy as np

from tracker.camera import VideoAdapter
from tracker.utils.coordinates import BoundingBox, Point
from tracker.utils.logger import logger

from .laser_controller import LaserController
from .laser_pattern_tracker import PatternDetection, compute_intensity_map, extract_pattern


@dataclass
class ActiveDetectionResult:
    """Результат активной детекции лазера с проверкой предсказания."""

    roi: BoundingBox
    spot: Point
    predicted: Point
    error_px: float
    affine_matrix: np.ndarray
    probe_points: List[Tuple[Point, Point]]
    bg_median: Optional[np.ndarray] = None


class ActiveLaserDetector:
    """Активный детектор лазера: двигает лазер, строит аффинную модель и проверяет предсказание.

    Алгоритм:
    1. Перемещает лазер в 3 неколлинеарные точки L0, L1, L2 и снимает стабилизированные кадры.
    2. Вычисляет медианный фон по этим 3 кадрам — статические блики и фон полностью подавляются.
    3. Выделяет пятно лазера S0, S1, S2 на разностных картах и строит аффинную модель L -> S.
    4. Перемещает лазер в 4-ю проверочную точку L3, предсказывает S3_pred и сверяет с реальным S3.
    """

    def __init__(
        self,
        laser: LaserController,
        video_adapter: VideoAdapter,
        settle_sec: float = 0.3,
        poll_delay_sec: float = 1 / 30,
        probe_ratio: float = 0.35,
        min_move_px: float = 15.0,
        min_diff: float = 20.0,
        max_error_px: float = 35.0,
        error_ratio: float = 0.12,
        avg_frames: int = 2,
        cancel_check: Optional[Callable[[], bool]] = None,
        on_feedback: Optional[Callable[[Point, Optional[Point], Optional[Point]], None]] = None,
    ):
        self.laser = laser
        self.video_adapter = video_adapter
        self.settle_sec = settle_sec
        self.poll_delay_sec = poll_delay_sec
        self.probe_ratio = probe_ratio
        self.min_move_px = min_move_px
        self.min_diff = min_diff
        self.max_error_px = max_error_px
        self.error_ratio = error_ratio
        self.avg_frames = max(1, int(avg_frames))
        self.cancel_check = cancel_check
        self.on_feedback = on_feedback

    def _is_cancelled(self) -> bool:
        return self.cancel_check is not None and self.cancel_check()

    def _wait_ready(self) -> bool:
        while not self.laser.controller_is_ready():
            if self._is_cancelled():
                return False
            sleep(self.poll_delay_sec)
        return True

    def _move_and_capture(self, target: Point) -> Optional[np.ndarray]:
        if not self._wait_ready():
            return None
        self.laser.set_new_position(target)
        if not self._wait_ready():
            return None
        if self.settle_sec > 0:
            sleep(self.settle_sec)
        if self._is_cancelled():
            return None

        acc = None
        for idx in range(self.avg_frames):
            if self._is_cancelled():
                return None
            frame = self.video_adapter.get_copy_video_frame()
            imap = compute_intensity_map(frame)
            acc = imap if acc is None else (acc + imap)
            if idx + 1 < self.avg_frames:
                sleep(self.poll_delay_sec)
        return acc / float(self.avg_frames)

    def _probe_positions(self) -> List[Point]:
        borders = getattr(self.laser, "laser_borders", None)
        if borders:
            max_range = max(max(abs(p.x), abs(p.y)) for p in borders)
        else:
            max_range = 6000
        d = max(1, int(round(max_range * self.probe_ratio)))
        return [
            Point(0, 0),
            Point(d, 0),
            Point(0, d),
            Point(-d, -d),
        ]

    @staticmethod
    def _validate_screen_triangle(pts: List[Point], min_move_px: float) -> Tuple[bool, float]:
        s0, s1, s2 = pts
        d01 = s0.calc_distance(s1)
        d02 = s0.calc_distance(s2)
        d12 = s1.calc_distance(s2)
        if min(d01, d02, d12) < min_move_px:
            return False, 0.0
        area2 = abs((s1.x - s0.x) * (s2.y - s0.y) - (s1.y - s0.y) * (s2.x - s0.x))
        if area2 < min_move_px * min_move_px * 0.5:
            return False, 0.0
        return True, 0.5 * (d01 + d02)

    @staticmethod
    def _fit_affine(laser_pts: List[Point], screen_pts: List[Point]) -> Optional[np.ndarray]:
        src = np.array([[p.x, p.y] for p in laser_pts], dtype=np.float32)
        dst = np.array([[p.x, p.y] for p in screen_pts], dtype=np.float32)
        mat = cv2.getAffineTransform(src, dst)
        det = float(np.linalg.det(mat[:, :2]))
        if not np.isfinite(det) or abs(det) < 1e-12:
            return None
        return mat

    @staticmethod
    def _predict(mat: np.ndarray, laser_pt: Point) -> Point:
        px = float(mat[0, 0] * laser_pt.x + mat[0, 1] * laser_pt.y + mat[0, 2])
        py = float(mat[1, 0] * laser_pt.x + mat[1, 1] * laser_pt.y + mat[1, 2])
        return Point(px, py)

    @staticmethod
    def _det_to_bbox(det: PatternDetection) -> BoundingBox:
        bx, by, bw, bh = det.bbox
        return BoundingBox(int(bx), int(by), int(bx + bw), int(by + bh))

    def detect(self) -> Optional[ActiveDetectionResult]:
        probes = self._probe_positions()
        maps: List[np.ndarray] = []

        for l_pt in probes[:3]:
            imap = self._move_and_capture(l_pt)
            if imap is None:
                return None
            maps.append(imap)

        bg_median = np.median(np.stack(maps, axis=0), axis=0).astype(np.float32)

        screen_pts: List[Point] = []
        for l_pt, imap in zip(probes[:3], maps):
            diff = np.clip(imap - bg_median, 0.0, 255.0)
            det, _, _ = extract_pattern(diff, min_thresh=self.min_diff)
            if det is None:
                logger.debug(f"ActiveLaserDetector: no spot detected at probe {l_pt.to_tuple()}")
                if self.on_feedback:
                    self.on_feedback(l_pt, None, None)
                return None
            s_pt = Point(det.cx, det.cy)
            screen_pts.append(s_pt)
            if self.on_feedback:
                self.on_feedback(l_pt, s_pt, None)

        ok, avg_step = self._validate_screen_triangle(screen_pts, self.min_move_px)
        if not ok:
            logger.debug(
                f"ActiveLaserDetector: degenerate screen triangle {[p.to_tuple() for p in screen_pts]}"
            )
            return None

        affine = self._fit_affine(probes[:3], screen_pts)
        if affine is None:
            logger.debug("ActiveLaserDetector: failed to fit affine transform")
            return None

        verify_laser = probes[3]
        predicted = self._predict(affine, verify_laser)

        verify_map = self._move_and_capture(verify_laser)
        if verify_map is None:
            return None

        verify_diff = np.clip(verify_map - bg_median, 0.0, 255.0)
        det3, _, _ = extract_pattern(verify_diff, min_thresh=self.min_diff)
        if det3 is None:
            logger.debug("ActiveLaserDetector: no spot detected at verification step")
            if self.on_feedback:
                self.on_feedback(verify_laser, None, predicted)
            return None

        observed = Point(det3.cx, det3.cy)
        error_px = float(np.hypot(observed.x - predicted.x, observed.y - predicted.y))
        tol = max(self.max_error_px, self.error_ratio * avg_step)

        if self.on_feedback:
            self.on_feedback(verify_laser, observed, predicted)

        logger.debug(
            f"ActiveLaserDetector: pred=({predicted.x:.1f}, {predicted.y:.1f}), "
            f"obs=({observed.x:.1f}, {observed.y:.1f}), err={error_px:.1f}px (tol={tol:.1f}px)"
        )

        if error_px > tol:
            logger.warning(
                f"ActiveLaserDetector: verification failed (err={error_px:.1f}px > tol={tol:.1f}px)"
            )
            return None

        probe_pairs = list(zip(probes, screen_pts + [observed]))
        return ActiveDetectionResult(
            roi=self._det_to_bbox(det3),
            spot=observed,
            predicted=predicted,
            error_px=error_px,
            affine_matrix=affine,
            probe_points=probe_pairs,
            bg_median=bg_median,
        )
