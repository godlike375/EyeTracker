from dataclasses import dataclass
from typing import List, Optional, Tuple

import cv2
import numpy as np

PEAK_RATIO = 0.975
FALLBACK_PEAK_RATIO = 0.90
MIN_CONTOUR_AREA = 3
MIN_LOCK_AREA = 4
MAX_FRAME_AREA_RATIO = 0.80
MIN_FILL_DENSITY = 0.45
SWITCH_BRIGHTER_RATIO = 1.025
SWITCH_BRIGHTER_DELTA = 4.0
LOST_SWITCH_FRAMES = 6
BG_MASK_PAD_PX = 12
BG_MASK_PAD_RATIO = 0.25
MIN_MOVING_SPEED = 1.5


@dataclass
class TrackerParams:
    """Параметры детекции и сопровождения яркого лазерного узора."""

    cutoff: int = 0
    use_bg_sub: bool = False
    min_diff: float = 20.0
    min_peak: float = 25.0
    bg_alpha: float = 0.15
    gate_pad: int = 60

    @property
    def search_thresh(self) -> float:
        return max(self.min_diff, self.min_peak) if self.use_bg_sub else self.min_peak


@dataclass
class PatternDetection:
    """Результат выделения лазерного узора на кадре."""

    cx: float
    cy: float
    hull: np.ndarray
    bbox: Tuple[int, int, int, int]
    peak: float
    area: int


def compute_intensity_map(frame: np.ndarray) -> np.ndarray:
    """Смесь яркости (BGR2GRAY) и max(R, G, B): сохраняет цветной лазер, но гасит тёплые отсветы."""
    gray = cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY).astype(np.float32)
    max_rgb = np.max(frame, axis=2).astype(np.float32)
    return 0.8 * gray + 0.2 * max_rgb


def auto_tune_cutoff(score_map: np.ndarray) -> int:
    """Подбирает программный порог яркости по 99-му перцентилю; при равномерном фоне возвращает 0."""
    bg_p99 = float(np.percentile(score_map, 99))
    peak = float(np.max(score_map))
    if peak - bg_p99 < 20.0:
        return 0
    return max(0, min(250, int(bg_p99)))


def _contour_stats(cnt: np.ndarray, blurred: np.ndarray) -> Tuple[Tuple[int, int, int, int], np.ndarray, float]:
    """Возвращает (bbox, локальную маску контура, среднюю яркость внутри)."""
    x, y, w, h = cv2.boundingRect(cnt)
    cnt_mask = np.zeros((h, w), dtype=np.uint8)
    cv2.drawContours(cnt_mask, [cnt], -1, 255, thickness=-1, offset=(-x, -y))
    mean_val = float(cv2.mean(blurred[y:y + h, x:x + w], mask=cnt_mask)[0])
    return (x, y, w, h), cnt_mask, mean_val


def _hull_center(hull_local: np.ndarray, off_x: int, off_y: int) -> Tuple[float, float]:
    m = cv2.moments(hull_local)
    if m["m00"] > 1e-5:
        return off_x + m["m10"] / m["m00"], off_y + m["m01"] / m["m00"]
    bx, by, bw, bh = cv2.boundingRect(hull_local)
    return off_x + bx + bw * 0.5, off_y + by + bh * 0.5


def _extract_candidates(
    map_input: np.ndarray,
    min_thresh: float,
    roi_bbox: Optional[Tuple[int, int, int, int]] = None,
):
    """Извлекает валидные яркие контуры (по числу пикселей, без эрозии тонких линий) и карту отклика."""
    if roi_bbox is not None:
        rx1, ry1, rx2, ry2 = roi_bbox
        sub = map_input[ry1:ry2, rx1:rx2]
        off_x, off_y = rx1, ry1
    else:
        sub = map_input
        off_x, off_y = 0, 0

    full_resp = np.zeros_like(map_input)
    if sub.size == 0:
        return [], None, None, 0.0, full_resp, off_x, off_y

    blurred = cv2.GaussianBlur(sub, (5, 5), 0)
    _, max_val, _, _ = cv2.minMaxLoc(blurred)
    full_resp[off_y:off_y + blurred.shape[0], off_x:off_x + blurred.shape[1]] = blurred

    if max_val < min_thresh:
        return [], blurred, None, max_val, full_resp, off_x, off_y

    max_allowed_area = MAX_FRAME_AREA_RATIO * (map_input.shape[0] * map_input.shape[1])

    def collect_valid(ratio: float):
        thresh = max(min_thresh * 0.85, max_val * ratio)
        mask = (blurred >= thresh).astype(np.uint8) * 255
        contours, _ = cv2.findContours(mask, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
        items = []
        for cnt in contours:
            (x, y, w, h), cnt_mask, mean_val = _contour_stats(cnt, blurred)
            mask_area = cv2.countNonZero(cnt_mask)
            bright_px = cv2.countNonZero(cv2.bitwise_and(mask[y:y + h, x:x + w], cnt_mask))
            if not (MIN_CONTOUR_AREA <= bright_px <= max_allowed_area):
                continue
            if bright_px / max(1.0, float(mask_area)) < MIN_FILL_DENSITY:
                continue
            _, peak, _, _ = cv2.minMaxLoc(blurred[y:y + h, x:x + w], mask=cnt_mask)
            energy = float(peak) * np.sqrt(float(bright_px))
            items.append((cnt, (x, y, w, h), mean_val, float(peak), energy))
        return items, mask

    valid, mask = collect_valid(PEAK_RATIO)
    if not valid:
        valid, mask = collect_valid(FALLBACK_PEAK_RATIO)

    return valid, blurred, mask, max_val, full_resp, off_x, off_y


def _build_detection(
    linked: list,
    blurred: np.ndarray,
    mask: np.ndarray,
    off_x: int,
    off_y: int,
    max_val: float,
) -> Optional[PatternDetection]:
    if not linked:
        return None

    hull_local = cv2.convexHull(np.vstack(linked))
    hx, hy = _hull_center(hull_local, off_x, off_y)

    clean_mask = np.zeros_like(mask)
    cv2.drawContours(clean_mask, linked, -1, 255, thickness=-1)
    weights = blurred * (clean_mask > 0)
    m = cv2.moments(weights)
    if m["m00"] <= 1e-5:
        return None

    mx = off_x + m["m10"] / m["m00"]
    my = off_y + m["m01"] / m["m00"]

    _, cluster_peak, _, _ = cv2.minMaxLoc(blurred, mask=clean_mask)
    hull = hull_local + np.array([[[off_x, off_y]]], dtype=hull_local.dtype)
    bbox = cv2.boundingRect(hull)
    area = int(cv2.countNonZero(clean_mask))
    return PatternDetection(0.5 * (mx + hx), 0.5 * (my + hy), hull, bbox, float(cluster_peak), area)


def extract_pattern(
    map_input: np.ndarray,
    min_thresh: float,
    roi_bbox: Optional[Tuple[int, int, int, int]] = None,
) -> Tuple[Optional[PatternDetection], float, np.ndarray]:
    """Находит яркий узор (в т.ч. из нескольких несмежных областей любой формы)."""
    valid, blurred, mask, max_val, full_resp, off_x, off_y = _extract_candidates(
        map_input, min_thresh, roi_bbox
    )
    if not valid:
        return None, max_val, full_resp

    _, (mx0, my0, mw0, mh0), main_mean, _, _ = max(valid, key=lambda item: item[4])
    main_cx, main_cy = mx0 + mw0 * 0.5, my0 + mh0 * 0.5
    max_link_dist = max(60.0, max(mw0, mh0) * 2.0)

    linked = [
        cnt for cnt, (x, y, w, h), mean_val, _, _ in valid
        if np.hypot((x + w * 0.5) - main_cx, (y + h * 0.5) - main_cy) <= max_link_dist
        and mean_val >= main_mean * PEAK_RATIO
    ]
    return _build_detection(linked, blurred, mask, off_x, off_y, max_val), max_val, full_resp


class LaserPatternTracker:
    """Конечный автомат SEARCH -> TRACK с кластеризацией сонаправленных контуров и переключением на более яркий объект."""

    def __init__(self, max_lost_frames: int = 12, confirm_needed: int = 10):
        self.max_lost_frames = max_lost_frames
        self.confirm_needed = confirm_needed
        self.bg_map: Optional[np.ndarray] = None
        self.reset_track()

    def reset_track(self):
        self.locked = False
        self.track_pos: Optional[Tuple[float, float]] = None
        self.track_vel = (0.0, 0.0)
        self.pattern_radius = 40
        self.lost_frames = 0
        self.pending_pos: Optional[Tuple[float, float]] = None
        self.confirm_count = 0
        self.better_pos: Optional[Tuple[float, float]] = None
        self.better_count = 0
        self.prev_contours: List[Tuple[float, float, float, float, float, int]] = []

    def reset_background(self):
        self.bg_map = None

    def reset_all(self):
        self.reset_background()
        self.reset_track()

    def seed_from_bbox(self, left: float, top: float, right: float, bottom: float):
        """Инициализирует трек в состоянии TRACK по известному ROI."""
        self.reset_track()
        self.locked = True
        self.track_pos = ((left + right) * 0.5, (top + bottom) * 0.5)
        self.pattern_radius = max(20, int(0.6 * max(right - left, bottom - top)))

    def _lock_on(self, det: PatternDetection):
        _, _, bw, bh = det.bbox
        self.track_pos = (det.cx, det.cy)
        self.pattern_radius = max(20, int(0.6 * max(bw, bh)))
        self.lost_frames = 0

    def _prepare_map(self, raw_map: np.ndarray, params: TrackerParams) -> np.ndarray:
        if params.use_bg_sub:
            out = np.clip(raw_map - self.bg_map, 0.0, 255.0)
        else:
            out = raw_map.copy()
        if params.cutoff > 0:
            out[raw_map < params.cutoff] = 0.0
        return out

    def _match_prev_contour(self, gx: float, gy: float, peak: float) -> Tuple[float, float, int]:
        best_prev = None
        best_dist = 50.0
        peak_tol = max(15.0, 0.1 * peak)
        for px, py, ppeak, pvx, pvy, pcoh in self.prev_contours:
            dist = np.hypot(gx - px, gy - py)
            if dist < best_dist and abs(peak - ppeak) <= max(peak_tol, 0.1 * ppeak):
                best_dist = dist
                best_prev = (px, py, pvx, pvy, pcoh)

        if best_prev is None:
            return 0.0, 0.0, 0
        px, py, pvx, pvy, pcoh = best_prev
        return 0.5 * pvx + 0.5 * (gx - px), 0.5 * pvy + 0.5 * (gy - py), pcoh

    @staticmethod
    def _moves_together(vel: Tuple[float, float], main_vel: Tuple[float, float]) -> bool:
        mspeed = float(np.hypot(*main_vel))
        speed = float(np.hypot(*vel))
        if mspeed < 1.5 or speed < 1.0:
            return False
        cos_sim = (vel[0] * main_vel[0] + vel[1] * main_vel[1]) / (speed * mspeed)
        return cos_sim >= 0.7 and (0.4 <= speed / mspeed <= 2.5)

    def _extract_with_motion_clusters(
        self,
        proc_map: np.ndarray,
        min_thresh: float,
        roi_bbox: Optional[Tuple[int, int, int, int]] = None,
        update_motion: bool = True,
    ) -> Tuple[Optional[PatternDetection], float, np.ndarray]:
        valid, blurred, mask, max_val, full_resp, off_x, off_y = _extract_candidates(
            proc_map, min_thresh, roi_bbox
        )
        if not valid:
            if update_motion:
                self.prev_contours = []
            return None, max_val, full_resp

        tracked_now = []
        for cnt, (x, y, w, h), mean_val, peak, energy in valid:
            gx, gy = off_x + x + w * 0.5, off_y + y + h * 0.5
            vx, vy, pcoh = self._match_prev_contour(gx, gy, peak)
            tracked_now.append((cnt, (x, y, w, h), mean_val, peak, gx, gy, vx, vy, pcoh, energy))

        moving = [e for e in tracked_now if np.hypot(e[6], e[7]) >= MIN_MOVING_SPEED]
        main_entry = max(moving or tracked_now, key=lambda e: e[9])
        _, (mx0, my0, mw0, mh0), main_mean, main_peak, _, _, mvx, mvy, _, _ = main_entry
        main_cx, main_cy = mx0 + mw0 * 0.5, my0 + mh0 * 0.5
        max_link_dist = max(60.0, max(mw0, mh0) * 2.0)
        main_vel = (mvx, mvy)

        linked = []
        new_prev = []
        for cnt, (x, y, w, h), mean_val, peak, gx, gy, vx, vy, pcoh, _ in tracked_now:
            near_main = np.hypot((x + w * 0.5) - main_cx, (y + h * 0.5) - main_cy) <= max_link_dist
            same_peak = peak >= main_peak * PEAK_RATIO
            same_dir = same_peak and self._moves_together((vx, vy), main_vel)
            coh = (pcoh + 1) if same_dir else max(0, pcoh - 1)
            new_prev.append((gx, gy, peak, vx, vy, coh))

            if (near_main and mean_val >= main_mean * PEAK_RATIO) or (same_peak and coh >= 3):
                linked.append(cnt)

        if update_motion:
            self.prev_contours = new_prev

        det = _build_detection(linked, blurred, mask, off_x, off_y, max_val)
        return det, max_val, full_resp

    def step(
        self,
        raw_map: np.ndarray,
        params: TrackerParams,
    ) -> Tuple[Optional[PatternDetection], float, np.ndarray, Optional[Tuple[int, int, int]]]:
        if self.bg_map is None or self.bg_map.shape != raw_map.shape:
            self.bg_map = raw_map.copy()

        h_img, w_img = raw_map.shape[:2]
        proc_map = self._prepare_map(raw_map, params)
        gate_circle = None

        if not self.locked:
            det, max_val, response = self._extract_with_motion_clusters(
                proc_map, min_thresh=params.search_thresh, update_motion=True
            )
            self._update_search(det, params)
        else:
            pred_x = self.track_pos[0] + self.track_vel[0]
            pred_y = self.track_pos[1] + self.track_vel[1]
            gate_r = self.pattern_radius + params.gate_pad
            roi = (
                max(0, int(pred_x - gate_r)),
                max(0, int(pred_y - gate_r)),
                min(w_img, int(pred_x + gate_r)),
                min(h_img, int(pred_y + gate_r)),
            )
            gate_circle = (int(round(pred_x)), int(round(pred_y)), gate_r)
            det, max_val, response = self._extract_with_motion_clusters(
                proc_map, min_thresh=params.min_peak, roi_bbox=roi, update_motion=True
            )

            global_det, _, _ = self._extract_with_motion_clusters(
                proc_map, min_thresh=params.search_thresh, update_motion=False
            )
            switched = self._maybe_switch_to_brighter(det, global_det, params)
            if switched is not None:
                det = switched
            else:
                self._update_track(det, pred_x, pred_y)

        self._update_background(raw_map, det, params.bg_alpha)
        return det, max_val, response, gate_circle

    def _maybe_switch_to_brighter(
        self,
        cur_det: Optional[PatternDetection],
        global_det: Optional[PatternDetection],
        params: TrackerParams,
    ) -> Optional[PatternDetection]:
        if global_det is None or global_det.area < MIN_LOCK_AREA:
            self.better_pos = None
            self.better_count = 0
            return None

        is_better = (cur_det is None and self.lost_frames >= LOST_SWITCH_FRAMES) or (
            cur_det is not None
            and np.hypot(global_det.cx - cur_det.cx, global_det.cy - cur_det.cy) > self.pattern_radius + 10
            and (
                global_det.peak >= cur_det.peak * SWITCH_BRIGHTER_RATIO
                or global_det.peak > cur_det.peak + SWITCH_BRIGHTER_DELTA
            )
        )
        if not is_better:
            self.better_pos = None
            self.better_count = 0
            return None

        _, _, bw, bh = global_det.bbox
        if self.better_pos is not None and np.hypot(
            global_det.cx - self.better_pos[0], global_det.cy - self.better_pos[1]
        ) <= params.gate_pad + max(bw, bh):
            self.better_count += 1
        else:
            self.better_count = 1
        self.better_pos = (global_det.cx, global_det.cy)

        if self.better_count >= self.confirm_needed:
            self.track_vel = (0.0, 0.0)
            self._lock_on(global_det)
            self.better_pos = None
            self.better_count = 0
            return global_det
        return None

    def _update_search(self, det: Optional[PatternDetection], params: TrackerParams):
        if det is None:
            self.confirm_count = 0
            self.pending_pos = None
            return

        _, _, bw, bh = det.bbox
        if self.pending_pos is not None:
            step_dist = np.hypot(det.cx - self.pending_pos[0], det.cy - self.pending_pos[1])
            moved_enough = (not params.use_bg_sub) or step_dist >= 2.0
            if moved_enough and step_dist <= params.gate_pad + max(bw, bh):
                self.confirm_count += 1
            elif params.use_bg_sub and step_dist < 2.0:
                self.confirm_count = max(1, self.confirm_count)
            else:
                self.confirm_count = 1
        else:
            self.confirm_count = 1

        self.pending_pos = (det.cx, det.cy)
        if self.confirm_count >= self.confirm_needed and det.area >= MIN_LOCK_AREA:
            self.locked = True
            self.track_vel = (0.0, 0.0)
            self._lock_on(det)

    def _update_track(self, det: Optional[PatternDetection], pred_x: float, pred_y: float):
        if det is not None:
            self.track_vel = (
                0.5 * self.track_vel[0] + 0.5 * (det.cx - self.track_pos[0]),
                0.5 * self.track_vel[1] + 0.5 * (det.cy - self.track_pos[1]),
            )
            self._lock_on(det)
            return

        self.lost_frames += 1
        self.track_pos = (pred_x, pred_y)
        self.track_vel = (self.track_vel[0] * 0.7, self.track_vel[1] * 0.7)
        if self.lost_frames >= self.max_lost_frames:
            self.reset_track()

    def _update_background(self, raw_map: np.ndarray, det: Optional[PatternDetection], bg_alpha: float):
        bg_mask = None
        if det is not None or (self.locked and self.track_pos is not None):
            bg_mask = np.full(raw_map.shape, 255, dtype=np.uint8)
            if det is not None:
                _, _, bw, bh = det.bbox
                spot_size = max(bw, bh)
            else:
                spot_size = self.pattern_radius * 2
            pad_thickness = max(BG_MASK_PAD_PX, int(round(spot_size * BG_MASK_PAD_RATIO)))
            if det is not None:
                cv2.drawContours(bg_mask, [det.hull], -1, 0, thickness=-1)
                cv2.drawContours(bg_mask, [det.hull], -1, 0, thickness=pad_thickness)
            if self.locked and self.track_pos is not None:
                cx, cy = int(round(self.track_pos[0])), int(round(self.track_pos[1]))
                rad = max(12, int(self.pattern_radius) + pad_thickness // 2)
                cv2.circle(bg_mask, (cx, cy), rad, 0, thickness=-1)
        cv2.accumulateWeighted(raw_map, self.bg_map, bg_alpha, mask=bg_mask)
