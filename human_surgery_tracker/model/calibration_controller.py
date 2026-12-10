from time import sleep
from typing import Callable, List, Optional, Tuple

from tracker.camera import VideoAdapter
from tracker.utils.coordinates import BoundingBox, Point
from tracker.utils.logger import logger

from .area_controller import AreaController
from .filter_controller import CameraFilterController
from .interfaces import Notifier
from .laser_controller import LaserController
from .laser_pattern_tracker import (
    LaserPatternTracker,
    TrackerParams,
    auto_tune_cutoff,
    compute_intensity_map,
)

DELAY_SEC = 1 / 30
SETTLE_SEC = 0.3
MIN_PEAK = 25.0
MIN_DIFF = 20.0
GATE_PAD = 60
CONFIRM_NEEDED = 2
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

    def cancel(self):
        self._cancel = True

    def _build_tracker(self) -> Tuple[LaserPatternTracker, TrackerParams]:
        init_frame = self.video_adapter.get_copy_video_frame()
        cutoff = auto_tune_cutoff(compute_intensity_map(init_frame))
        params = TrackerParams(
            cutoff=cutoff,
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
        current = self.laser.current_position
        farthest = max(self.laser.laser_borders, key=lambda p: p.calc_distance(current))
        self.laser.set_new_position(farthest)

        tracker, params = self._build_tracker()
        last_bbox = None

        while not self.laser.controller_is_ready():
            if self._cancel:
                return None
            frame = self.video_adapter.get_copy_video_frame()
            det, _, _, _ = tracker.step(compute_intensity_map(frame), params)
            if det is not None:
                bx, by, bw, bh = det.bbox
                last_bbox = BoundingBox(int(bx), int(by), int(bx + bw), int(by + bh))
                if tracker.locked:
                    return last_bbox
            sleep(DELAY_SEC)

        return last_bbox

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
            if seed_roi is None:
                progress(5)
                seed_roi = self.find_laser_spot_roi()
                if seed_roi is None:
                    self._notify_error('Не удалось автоматически определить позицию лазера')
                    return False

            tracker, params = self._build_tracker()
            tracker.seed_from_bbox(seed_roi.left, seed_roi.top, seed_roi.right, seed_roi.bottom)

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
                    step_frame()
                    sleep(DELAY_SEC)
                sleep(SETTLE_SEC)

                det = None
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
