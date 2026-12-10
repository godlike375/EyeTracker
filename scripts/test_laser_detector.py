from pathlib import Path
import sys
from typing import Optional, Tuple

import cv2
import numpy as np

ROOT_DIR = Path(__file__).resolve().parents[1]
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from human_surgery_tracker.model.laser_pattern_tracker import (  # noqa: E402
    MIN_CONTOUR_AREA,
    LaserPatternTracker,
    PatternDetection,
    TrackerParams,
    auto_tune_cutoff,
    compute_intensity_map,
)

CAMERA_ID = 1
WINDOW_NAME = "Laser Tracker"
DEBUG_WINDOW = "Laser Score Map"


def open_camera(cam_id: int) -> cv2.VideoCapture:
    cap = cv2.VideoCapture(cam_id, cv2.CAP_DSHOW)
    if cap.isOpened():
        print("Opened with CAP_DSHOW")
        return cap
    cap.release()
    cap = cv2.VideoCapture(cam_id)
    print("Opened with default backend")
    return cap


def read_settled_frame(cap: cv2.VideoCapture, count: int = 3) -> Optional[np.ndarray]:
    """Читает `count` кадров подряд, чтобы камера успела применить настройки."""
    frame = None
    for _ in range(count):
        ok, f = cap.read()
        if ok:
            frame = f
    return frame


def auto_tune_exposure(cap: cv2.VideoCapture) -> Tuple[bool, float]:
    """Подбирает аппаратную экспозицию с защитой от недоэкспонирования и отката на шаг назад."""
    init_auto = cap.get(cv2.CAP_PROP_AUTO_EXPOSURE)
    cap.set(cv2.CAP_PROP_AUTO_EXPOSURE, 0.25)

    def restore_auto() -> Tuple[bool, float]:
        cap.set(cv2.CAP_PROP_AUTO_EXPOSURE, init_auto)
        return False, cap.get(cv2.CAP_PROP_EXPOSURE)

    baseline = read_settled_frame(cap)
    if baseline is None:
        return restore_auto()
    base_p90 = float(np.percentile(compute_intensity_map(baseline), 90))

    best_exp: Optional[float] = None
    best_contrast = -1e9
    prev_area: Optional[int] = None
    ref_area: Optional[int] = None

    for exp_val in range(-2, -13, -1):
        cap.set(cv2.CAP_PROP_EXPOSURE, float(exp_val))
        frame = read_settled_frame(cap)
        if frame is None:
            continue

        intensity = compute_intensity_map(frame)
        bg_p95 = float(np.percentile(intensity, 95))
        peak = float(np.max(intensity))
        core_thresh = min(225.0, max(150.0, bg_p95 + 30.0))
        core_px = int(np.count_nonzero(intensity >= core_thresh))
        contrast = peak - bg_p95
        print(f"[AutoExp] exp={exp_val}: bg_p95={bg_p95:.1f}, peak={peak:.1f}, core_px={core_px}")

        if peak < 160.0 or contrast < 30.0 or core_px < MIN_CONTOUR_AREA:
            if best_exp is not None:
                print(f"[AutoExp] Spot lost at exp={exp_val}, rolling back to exp={best_exp}")
                break
            continue

        if prev_area is not None and core_px < prev_area * 0.45:
            print(f"[AutoExp] Sharp area drop ({prev_area} -> {core_px}), rolling back to exp={best_exp}")
            break

        if ref_area is not None and core_px < ref_area * 0.70:
            print(f"[AutoExp] Area below 70% of ref ({core_px}/{ref_area}), rolling back to exp={best_exp}")
            break

        if contrast > best_contrast or bg_p95 <= 40.0:
            best_contrast = max(best_contrast, contrast)
            best_exp = float(exp_val)

        prev_area = core_px
        if ref_area is None and bg_p95 <= 90.0:
            ref_area = core_px

        if bg_p95 <= 40.0:
            break

    if best_exp is None:
        print("[AutoExp] No valid exposure found, keeping auto exposure")
        return restore_auto()
    cap.set(cv2.CAP_PROP_EXPOSURE, best_exp)
    frame = read_settled_frame(cap)
    if frame is not None:
        new_p90 = float(np.percentile(compute_intensity_map(frame), 90))
        if abs(new_p90 - base_p90) < 3.0 and new_p90 > 30.0:
            print("[AutoExp] Camera ignored exposure control, keeping auto exposure")
            return restore_auto()

    print(f"[AutoExp] Selected exposure: {best_exp}")
    return True, best_exp


TRACKBARS = [
    ("AutoExp(0/1)", 1, 1),
    ("Exp(-13..0)", 6, 13),
    ("SwCutoff(0-250)", 0, 250),
    ("BgSub(0/1)", 0, 1),
    ("MinDiff", 20, 150),
    ("MinPeak", 25, 200),
    ("BgSpeed(%)", 15, 50),
    ("GatePad", 60, 250),
]


def create_trackbars(init_cutoff: int):
    cv2.namedWindow(WINDOW_NAME, cv2.WINDOW_NORMAL)
    for name, default, max_val in TRACKBARS:
        val = init_cutoff if name == "SwCutoff(0-250)" else default
        cv2.createTrackbar(name, WINDOW_NAME, val, max_val, lambda _: None)


def read_trackbars() -> Tuple[int, int, TrackerParams]:
    vals = {name: cv2.getTrackbarPos(name, WINDOW_NAME) for name, _, _ in TRACKBARS}
    params = TrackerParams(
        cutoff=vals["SwCutoff(0-250)"],
        use_bg_sub=vals["BgSub(0/1)"] == 1,
        min_diff=float(vals["MinDiff"]),
        min_peak=float(vals["MinPeak"]),
        bg_alpha=max(0.02, vals["BgSpeed(%)"] / 100.0),
        gate_pad=max(20, vals["GatePad"]),
    )
    return vals["AutoExp(0/1)"], vals["Exp(-13..0)"], params


def draw_overlay(
    vis: np.ndarray,
    tracker: LaserPatternTracker,
    det: Optional[PatternDetection],
    max_val: float,
    gate_circle: Optional[Tuple[int, int, int]],
    params: TrackerParams,
    cur_exp: float,
):
    if gate_circle is not None:
        gx, gy, gr = gate_circle
        cv2.circle(vis, (gx, gy), gr, (255, 180, 0), 1)

    if det is not None:
        ix, iy = int(round(det.cx)), int(round(det.cy))
        cv2.drawContours(vis, [det.hull], -1, (0, 255, 255), 2)
        cv2.circle(vis, (ix, iy), 8, (0, 255, 0), 2)
        cv2.drawMarker(vis, (ix, iy), (0, 0, 255), cv2.MARKER_CROSS, 18, 2)
        tag = "TRACK" if tracker.locked else "LOCKING"
        status = f"{tag} ({det.cx:.1f}, {det.cy:.1f}) | peak={det.peak:.1f} | area={det.area}"
        color = (0, 255, 0)
    elif tracker.locked:
        status = f"TRACKING (lost {tracker.lost_frames}/{tracker.max_lost_frames})"
        color = (0, 200, 255)
    else:
        status = f"SEARCH | max_diff={max_val:.1f} (need>={params.search_thresh:.0f})"
        color = (0, 165, 255)

    cv2.putText(vis, status, (10, 28), cv2.FONT_HERSHEY_SIMPLEX, 0.65, color, 2)
    cv2.putText(
        vis,
        f"Exp={cur_exp:.1f} SwCutoff={params.cutoff} | [e] auto-combo | [d] debug | [r] reset bg | [c] reset track",
        (10, 54),
        cv2.FONT_HERSHEY_SIMPLEX,
        0.55,
        (220, 220, 220),
        1,
    )


def main():
    cap = open_camera(CAMERA_ID)
    if not cap.isOpened():
        print(f"Cannot open camera {CAMERA_ID}")
        return

    init_auto = cap.get(cv2.CAP_PROP_AUTO_EXPOSURE)
    init_exp = cap.get(cv2.CAP_PROP_EXPOSURE)
    print(f"Initial: AUTO_EXPOSURE={init_auto}, EXPOSURE={init_exp}")

    init_frame = read_settled_frame(cap)
    init_cutoff = auto_tune_cutoff(compute_intensity_map(init_frame)) if init_frame is not None else 0
    create_trackbars(init_cutoff)

    tracker = LaserPatternTracker()
    prev_auto_tb = -1
    prev_exp_tb = -1
    show_debug = False

    try:
        while True:
            if cv2.getWindowProperty(WINDOW_NAME, cv2.WND_PROP_VISIBLE) < 1:
                break

            ok, frame = cap.read()
            if not ok:
                print("Failed to read frame")
                break

            auto_tb, exp_tb, params = read_trackbars()
            if auto_tb != prev_auto_tb:
                prev_auto_tb = auto_tb
                cap.set(cv2.CAP_PROP_AUTO_EXPOSURE, 0.75 if auto_tb == 1 else 0.25)
                tracker.reset_all()
            if auto_tb == 0 and exp_tb != prev_exp_tb:
                prev_exp_tb = exp_tb
                cap.set(cv2.CAP_PROP_EXPOSURE, float(-exp_tb))
                tracker.reset_all()

            raw_map = compute_intensity_map(frame)
            det, max_val, response, gate_circle = tracker.step(raw_map, params)

            vis = frame.copy()
            if params.cutoff > 0:
                vis[raw_map < params.cutoff] = 0
            draw_overlay(vis, tracker, det, max_val, gate_circle, params, cap.get(cv2.CAP_PROP_EXPOSURE))
            cv2.imshow(WINDOW_NAME, vis)

            if show_debug:
                resp_u8 = np.clip(response, 0, 255).astype(np.uint8)
                cv2.imshow(DEBUG_WINDOW, cv2.applyColorMap(resp_u8, cv2.COLORMAP_INFERNO))

            key = cv2.waitKey(1) & 0xFF
            if key in (ord('q'), ord('Q'), 27):
                break
            elif key in (ord('d'), ord('D')):
                show_debug = not show_debug
                if not show_debug:
                    cv2.destroyWindow(DEBUG_WINDOW)
            elif key in (ord('r'), ord('R')):
                tracker.reset_background()
                print("Background reset")
            elif key in (ord('c'), ord('C')):
                tracker.reset_track()
                print("Track reset -> SEARCH")
            elif key in (ord('e'), ord('E')):
                worked, best_exp = auto_tune_exposure(cap)
                if worked:
                    prev_auto_tb = 0
                    prev_exp_tb = int(max(0, min(13, -best_exp)))
                    cv2.setTrackbarPos("AutoExp(0/1)", WINDOW_NAME, 0)
                    cv2.setTrackbarPos("Exp(-13..0)", WINDOW_NAME, prev_exp_tb)
                else:
                    prev_auto_tb = 1
                    cv2.setTrackbarPos("AutoExp(0/1)", WINDOW_NAME, 1)

                latest_frame = read_settled_frame(cap, count=2)
                latest_map = compute_intensity_map(latest_frame) if latest_frame is not None else raw_map
                cv2.setTrackbarPos("SwCutoff(0-250)", WINDOW_NAME, auto_tune_cutoff(latest_map))
                tracker.reset_all()
    finally:
        cap.set(cv2.CAP_PROP_AUTO_EXPOSURE, init_auto)
        cap.set(cv2.CAP_PROP_EXPOSURE, init_exp)
        cap.release()
        cv2.destroyAllWindows()


if __name__ == "__main__":
    main()
