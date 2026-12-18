from time import sleep
from typing import Callable, List, Optional, Tuple

from tracker.camera import VideoAdapter
from tracker.utils.coordinates import BoundingBox, Point
from tracker.utils.logger import logger

from .active_laser_detector import ActiveDetectionResult, ActiveLaserDetector
from .area_controller import AreaController
from .filter_controller import CameraFilterController
from .interfaces import Notifier
from .laser_controller import LaserController
from .laser_pattern_tracker import (
    LaserPatternTracker,
    TrackerParams,
    auto_tune_cutoff,
    compute_intensity_map,
    extract_pattern,
)

DELAY_SEC = 1 / 30
SETTLE_SEC = 0.3
MIN_PEAK = 25.0
MIN_DIFF = 20.0
GATE_PAD = 60
CONFIRM_NEEDED = 10
MAX_LOST_FRAMES = 12


class CalibrationController:
    def __init__(self,
                 laser: LaserController,
                 area: AreaController,
                 video_adapter: VideoAdapter,
                 notifier: Optional[Notifier] = None,
                 downscale_factor: float = 0.5,
                 target_fps: int = 60,
                 spot_provider: Optional[Callable[[], Optional[Point]]] = None,
                 on_corner: Optional[Callable[[int, Point], None]] = None,
                 filter_controller: Optional[CameraFilterController] = None):
        self.laser = laser
        self.area = area
        self.video_adapter = video_adapter
        self.notifier = notifier
        self.downscale_factor = downscale_factor
        self.target_fps = target_fps
        self.spot_provider = spot_provider
        self.on_corner = on_corner
        self.filter_controller = filter_controller
        self._cancel = False
        self.last_active_detection: Optional[ActiveDetectionResult] = None

    def cancel(self):
        self._cancel = True

    def _build_tracker(self, use_bg_sub: bool = False) -> Tuple[LaserPatternTracker, TrackerParams]:
        init_frame = self.video_adapter.get_copy_video_frame()
        cutoff = 0 if use_bg_sub else auto_tune_cutoff(compute_intensity_map(init_frame))
        params = TrackerParams(
            cutoff=cutoff,
            use_bg_sub=use_bg_sub,
            min_diff=MIN_DIFF,
            min_peak=MIN_PEAK,
            gate_pad=GATE_PAD,
        )
        tracker = LaserPatternTracker(
            max_lost_frames=MAX_LOST_FRAMES,
            confirm_needed=CONFIRM_NEEDED,
        )
        return tracker, params

    def find_laser_spot_roi(self) -> Optional[BoundingBox]:
        detector = ActiveLaserDetector(
            laser=self.laser,
            video_adapter=self.video_adapter,
            settle_sec=SETTLE_SEC,
            poll_delay_sec=DELAY_SEC,
            min_diff=MIN_DIFF,
            cancel_check=lambda: self._cancel,
        )
        result = detector.detect()
        self.last_active_detection = result
        if result is None:
            return None
        return result.roi

    def calibrate(self,
                  seed_roi: Optional[BoundingBox] = None,
                  on_progress: Optional[Callable[[int], None]] = None) -> bool:
        self._cancel = False
        if not self.laser.is_initialized:
            self._notify_error('Лазер не подключён, калибровка невозможна')
            return False

        def progress(value):
            if on_progress:
                on_progress(value)

        if self.spot_provider is not None:
            return self._calibrate_with_known_spot(progress)

        filter_removed = False
        if self.filter_controller is not None and self.filter_controller.is_initialized:
            if not self.filter_controller.remove_filter():
                self._notify_error('Не удалось снять фильтр видимого спектра перед калибровкой')
                return False
            filter_removed = True
            sleep(SETTLE_SEC)

        try:
            self.last_active_detection = None
            if seed_roi is None:
                progress(5)
                seed_roi = self.find_laser_spot_roi()
                if seed_roi is None:
                    self._notify_error('Не удалось автоматически определить позицию лазера')
                    return False

            active_res = self.last_active_detection
            use_active_corners = (
                active_res is not None
                and active_res.bg_median is not None
                and active_res.affine_matrix is not None
            )

            tracker, params = self._build_tracker(use_bg_sub=False)
            if not use_active_corners:
                tracker.seed_from_bbox(seed_roi.x1, seed_roi.y1, seed_roi.x2, seed_roi.y2)

            def step_frame():
                frame = self.video_adapter.get_copy_video_frame()
                det, _, _, _ = tracker.step(compute_intensity_map(frame), params)
                return det

            screen_points: List[Point] = []
            for index, border in enumerate(self.laser.laser_borders):
                if self._cancel:
                    return False
                if not self._wait_controller_ready():
                    return False
                self.laser.set_new_position(border)
                while not self.laser.controller_is_ready():
                    if self._cancel:
                        return False
                    if not use_active_corners:
                        step_frame()
                    sleep(DELAY_SEC)
                sleep(SETTLE_SEC)

                det = None
                if use_active_corners:
                    mat = active_res.affine_matrix
                    px = float(mat[0, 0] * border.x + mat[0, 1] * border.y + mat[0, 2])
                    py = float(mat[1, 0] * border.x + mat[1, 1] * border.y + mat[1, 2])
                    frame = self.video_adapter.get_copy_video_frame()
                    imap = compute_intensity_map(frame)
                    diff = (imap - active_res.bg_median).clip(0.0, 255.0)
                    h_img, w_img = diff.shape[:2]
                    pad = max(120, int(0.25 * max(w_img, h_img)))
                    roi_bbox = (
                        max(0, int(px - pad)),
                        max(0, int(py - pad)),
                        min(w_img, int(px + pad)),
                        min(h_img, int(py + pad)),
                    )
                    det, _, _ = extract_pattern(diff, min_thresh=MIN_DIFF, roi_bbox=roi_bbox)
                    if det is None:
                        det, _, _ = extract_pattern(diff, min_thresh=MIN_DIFF)
                else:
                    for _ in range(CONFIRM_NEEDED + 3):
                        if self._cancel:
                            return False
                        det = step_frame()
                        if det is not None:
                            break
                        sleep(DELAY_SEC)

                if det is None:
                    self._notify_error(f'Потеряно пятно лазера в углу {index + 1}')
                    return False

                screen_points.append(Point(int(round(det.cx)), int(round(det.cy))))
                if self.on_corner:
                    self.on_corner(index, screen_points[-1])
                progress(5 + int((index + 1) / len(self.laser.laser_borders) * 90))

            if self._cancel:
                return False

            self.area.set_area(screen_points, self.laser.laser_borders)
            logger.debug(f'coordinate system calibrated with {[p.to_tuple() for p in screen_points]}')
            self.notify('Калибровка координатной системы успешно завершена')
            progress(100)
            return True
        finally:
            self.laser.center_laser()
            if filter_removed and self.filter_controller is not None:
                if not self.filter_controller.set_filter():
                    self._notify_error('Не удалось установить фильтр видимого спектра после калибровки')

    def _calibrate_with_known_spot(self, progress: Callable[[int], None]) -> bool:
        screen_points: List[Point] = []
        for index, border in enumerate(self.laser.laser_borders):
            if self._cancel:
                return False
            if not self._wait_controller_ready():
                return False
            self.laser.set_new_position(border)
            if not self._wait_controller_ready():
                return False
            sleep(SETTLE_SEC)
            point = self.spot_provider()
            if point is None:
                self._notify_error('Не удалось определить позицию виртуального лазера')
                return False
            screen_points.append(Point(int(point.x), int(point.y)))
            if self.on_corner:
                self.on_corner(index, screen_points[-1])
            progress(5 + int((index + 1) / len(self.laser.laser_borders) * 90))

        if self._cancel:
            return False

        self.area.set_area(screen_points, self.laser.laser_borders)
        logger.debug(f'coordinate system calibrated (mock) with {[p.to_tuple() for p in screen_points]}')
        self.notify('Калибровка координатной системы успешно завершена')
        progress(100)
        self.laser.center_laser()
        return True

    def _wait_controller_ready(self) -> bool:
        while not self.laser.controller_is_ready():
            if self._cancel:
                return False
            sleep(DELAY_SEC)
        return True

    def _notify_error(self, message: str):
        logger.error(message)
        if self.notifier:
            self.notifier.show_error(message)

    def notify(self, message: str):
        if self.notifier:
            self.notifier.notify(message)
