import sys
import types
from pathlib import Path

import cv2
import numpy as np

try:
    import serial  # noqa: F401
except ImportError:
    serial_stub = types.ModuleType("serial")
    serial_stub.Serial = object
    serial_stub.SerialException = Exception
    tools_stub = types.ModuleType("serial.tools")
    list_ports_stub = types.ModuleType("serial.tools.list_ports")
    list_ports_stub.comports = lambda: []
    tools_stub.list_ports = list_ports_stub
    serial_stub.tools = tools_stub
    sys.modules["serial"] = serial_stub
    sys.modules["serial.tools"] = tools_stub
    sys.modules["serial.tools.list_ports"] = list_ports_stub

HST_DIR = Path(__file__).resolve().parents[1]
REPO_ROOT = HST_DIR.parent
for p in (str(REPO_ROOT), str(HST_DIR)):
    if p not in sys.path:
        sys.path.insert(0, p)

from model.active_laser_detector import ActiveLaserDetector
from model.area_controller import AreaController
from model.calibration_controller import CalibrationController
from model.laser_controller import LaserConfig
from model.virtual_laser_controller import VirtualLaserController
from tracker.utils.coordinates import Point


class SyntheticCameraAdapter:
    """Синтетический видеоадаптер: рендерит кадр с бликами и пятном лазера по текущей позиции."""

    def __init__(self, width=640, height=480, spot_fn=None, glares=None, noise_std=2.0):
        self.width = width
        self.height = height
        self.spot_fn = spot_fn
        self.glares = glares if glares is not None else [
            (120, 100, 14),
            (550, 420, 16),
            (320, 90, 10),
        ]
        self.noise_std = noise_std
        self._rng = np.random.default_rng(42)

    def get_copy_video_frame(self) -> np.ndarray:
        frame = np.full((self.height, self.width, 3), 28, dtype=np.uint8)
        # Небольшой градиент фона
        grad = np.linspace(0, 25, self.width, dtype=np.uint8)
        frame[:, :, 0] += grad[None, :]

        # Яркие статические блики (255), которые НЕ должны сбивать детектор
        for gx, gy, gr in self.glares:
            cv2.circle(frame, (int(gx), int(gy)), int(gr), (255, 255, 255), -1)

        # Пятно лазера
        if self.spot_fn is not None:
            pt = self.spot_fn()
            if pt is not None:
                sx, sy = int(round(pt[0])), int(round(pt[1]))
                cv2.circle(frame, (sx, sy), 7, (0, 220, 0), -1)
                cv2.circle(frame, (sx, sy), 3, (180, 255, 180), -1)

        if self.noise_std > 0:
            noise = self._rng.normal(0.0, self.noise_std, frame.shape)
            frame = np.clip(frame.astype(np.float32) + noise, 0, 255).astype(np.uint8)
        return frame


def _make_virtual_laser():
    cfg = LaserConfig(stable_position_duration=0.01, max_laser_range=6000, poll_fps=200)
    laser = VirtualLaserController(config=cfg, move_duration=0.02, fps=200)
    laser.start()
    return laser


def _project_homography(laser_pt: Point, homography: np.ndarray):
    vec = homography @ np.array([laser_pt.x, laser_pt.y, 1.0], dtype=np.float64)
    return float(vec[0] / vec[2]), float(vec[1] / vec[2])


def test_active_detector_finds_laser_with_glares_and_rotation():
    laser = _make_virtual_laser()
    try:
        # Нелинейное (проективное) преобразование + поворот + сдвиг
        src = np.array([[-6000, -6000], [6000, -6000], [6000, 6000], [-6000, 6000]], dtype=np.float32)
        dst = np.array([[180, 120], [500, 145], [470, 390], [150, 360]], dtype=np.float32)
        H = cv2.getPerspectiveTransform(src, dst)

        adapter = SyntheticCameraAdapter(
            spot_fn=lambda: _project_homography(laser.current_position, H),
        )
        detector = ActiveLaserDetector(
            laser=laser,
            video_adapter=adapter,
            settle_sec=0.03,
            poll_delay_sec=0.005,
            avg_frames=2,
        )
        res = detector.detect()
        assert res is not None, "ActiveLaserDetector должен найти лазер на фоне ярких бликов"
        true_x, true_y = _project_homography(laser.current_position, H)
        assert np.hypot(res.spot.x - true_x, res.spot.y - true_y) < 4.0
        assert res.error_px < 12.0
    finally:
        laser.stop()


def test_active_detector_rejects_static_glares_when_no_laser():
    laser = _make_virtual_laser()
    try:
        adapter = SyntheticCameraAdapter(spot_fn=None)
        detector = ActiveLaserDetector(
            laser=laser,
            video_adapter=adapter,
            settle_sec=0.02,
            poll_delay_sec=0.005,
            avg_frames=1,
        )
        res = detector.detect()
        assert res is None, "Без лазера детектор не должен принимать статические блики за лазер"
    finally:
        laser.stop()


def test_active_detector_rejects_uncorrelated_moving_distractor():
    laser = _make_virtual_laser()
    try:
        # Ложное пятно прыгает в случайные несвязанные точки при каждом изменении команды
        fake_positions = {
            (0, 0): (200, 200),
            (2100, 0): (420, 200),
            (0, 2100): (200, 380),
            (-2100, -2100): (490, 410),  # противоречит аффинному предсказанию (~(-20, 20) / в другом углу)
        }

        def fake_spot():
            pos = laser.current_position
            return fake_positions.get((int(round(pos.x)), int(round(pos.y))), (200, 200))

        adapter = SyntheticCameraAdapter(spot_fn=fake_spot)
        detector = ActiveLaserDetector(
            laser=laser,
            video_adapter=adapter,
            settle_sec=0.02,
            poll_delay_sec=0.005,
            avg_frames=1,
        )
        res = detector.detect()
        assert res is None, "Несовпадение предсказания в 4-й точке должно отклонять ложный объект"
    finally:
        laser.stop()


def test_calibration_controller_end_to_end_with_active_detection():
    laser = _make_virtual_laser()
    try:
        src = np.array([[-6000, -6000], [6000, -6000], [6000, 6000], [-6000, 6000]], dtype=np.float32)
        dst = np.array([[140, 110], [500, 110], [500, 380], [140, 380]], dtype=np.float32)
        H = cv2.getPerspectiveTransform(src, dst)

        adapter = SyntheticCameraAdapter(
            spot_fn=lambda: _project_homography(laser.current_position, H),
        )
        area = AreaController(min_xy=-6000, max_xy=6000)
        calib = CalibrationController(
            laser=laser,
            area=area,
            video_adapter=adapter,
            spot_provider=None,  # принудительно используем камеру + ActiveLaserDetector
        )
        ok = calib.calibrate()
        assert ok is True
        assert area.is_set is True

        # Проверяем, что калибровка восстановила углы
        for border in laser.laser_borders:
            sx, sy = _project_homography(border, H)
            mapped = area.calc_laser_coords(Point(sx, sy))
            assert abs(mapped.x - border.x) < 250
            assert abs(mapped.y - border.y) < 250
    finally:
        laser.stop()
