"""Reframe a 16:9 (or other landscape) clip to vertical 9:16 (1080x1920).

Strategy:
1. Sample frames every ~0.2s.
2. Run OpenCV DNN face detection on each sample (SSD-based, accurate).
3. Smooth the dominant face's X-center over time (EMA).
4. Apply a dead zone so tiny head movements don't shift the crop.
5. Build an ffmpeg crop expression using Catmull-Rom spline interpolation
   (C¹ continuous — no velocity jumps between keyframes).
6. After cropping to 9:16, scale to 1080x1920.

If no face is detected, fall back to a centered crop.
"""

from __future__ import annotations

import math
import urllib.request
from pathlib import Path
from typing import Any

import cv2
import numpy as np

from .config import DATA_DIR
from .utils import get_logger, run_ffmpeg, short_hash

log = get_logger(__name__)

TARGET_W, TARGET_H = 1080, 1920
MAX_KEYFRAMES = 60
SAMPLE_EVERY = 0.2
DEAD_ZONE = 0.04
CROP_EDGE_MARGIN = 0.10
CONFIDENCE_THRESHOLD = 0.5

MODEL_DIR = DATA_DIR / "models"
PROTOTXT = MODEL_DIR / "deploy.prototxt"
CAFFEMODEL = MODEL_DIR / "res10_300x300_ssd_iter_140000.caffemodel"


# ---------------------------------------------------------------------------
# 1. Face tracking (OpenCV DNN)
# ---------------------------------------------------------------------------

_face_net: Any = None

PROTOTXT_URL = (
    "https://raw.githubusercontent.com/opencv/opencv/master/"
    "samples/dnn/face_detector/deploy.prototxt"
)
CAFFEMODEL_URL = (
    "https://github.com/opencv/opencv_3rdparty/raw/"
    "dnn_samples_face_detector_20170830/"
    "res10_300x300_ssd_iter_140000.caffemodel"
)


def _download_model() -> None:
    MODEL_DIR.mkdir(parents=True, exist_ok=True)
    for url, path in [(PROTOTXT_URL, PROTOTXT), (CAFFEMODEL_URL, CAFFEMODEL)]:
        if path.exists():
            continue
        log.info(f"⬇️  Downloading face detection model: {path.name}")
        urllib.request.urlretrieve(url, path)
        log.info(f"   ✓ {path.name} ({path.stat().st_size / 1024:.0f} KB)")


def _get_face_net() -> Any:
    global _face_net
    if _face_net is None:
        if not PROTOTXT.exists() or not CAFFEMODEL.exists():
            _download_model()
        _face_net = cv2.dnn.readNetFromCaffe(str(PROTOTXT), str(CAFFEMODEL))
    return _face_net


def _detect_faces_dnn(frame: cv2.Mat, net: Any) -> list[tuple[float, float, float, float]]:
    """Run DNN face detection on a BGR frame.

    Returns list of (x_center_norm, y_center_norm, width_norm, height_norm)
    for each detected face above the confidence threshold.
    """
    h, w = frame.shape[:2]
    blob = cv2.dnn.blobFromImage(frame, 1.0, (300, 300), [104, 117, 123])
    net.setInput(blob)
    detections = net.forward()

    faces: list[tuple[float, float, float, float]] = []
    for i in range(detections.shape[2]):
        confidence = detections[0, 0, i, 2]
        if confidence < CONFIDENCE_THRESHOLD:
            continue
        box = detections[0, 0, i, 3:7]
        x1, y1, x2, y2 = box
        # Convert to relative (0..1)
        fx_norm = float((x1 + x2) / 2.0)
        fy_norm = float((y1 + y2) / 2.0)
        fw_norm = float(x2 - x1)
        fh_norm = float(y2 - y1)
        faces.append((fx_norm, fy_norm, fw_norm, fh_norm))
    return faces


def _track_face_centers(video_path: Path) -> tuple[list[float], list[float], int, int]:
    """Return (timestamps, x_centers_normalized_0_to_1, src_w, src_h).

    Uses OpenCV DNN SSD face detector (Caffe model).
    Falls back to centered crop if no faces found or model unavailable.
    """
    net = _get_face_net()

    cap = cv2.VideoCapture(str(video_path))
    fps = cap.get(cv2.CAP_PROP_FPS) or 30.0
    total_frames = int(cap.get(cv2.CAP_PROP_FRAME_COUNT))
    src_w = int(cap.get(cv2.CAP_PROP_FRAME_WIDTH))
    src_h = int(cap.get(cv2.CAP_PROP_FRAME_HEIGHT))
    sample_step = max(1, int(fps * SAMPLE_EVERY))

    timestamps: list[float] = []
    x_centers: list[float] = []
    last_x = 0.5

    frame_idx = 0
    while True:
        ret = cap.grab()
        if not ret:
            break
        if frame_idx % sample_step == 0:
            ok, frame = cap.retrieve()
            if ok and net is not None:
                faces = _detect_faces_dnn(frame, net)
                if faces:
                    best = max(faces, key=lambda f: f[2] * f[3])
                    last_x = best[0]
                timestamps.append(frame_idx / fps)
                x_centers.append(float(np.clip(last_x, 0.0, 1.0)))
        frame_idx += 1
        if total_frames and frame_idx >= total_frames:
            break

    cap.release()
    return timestamps, x_centers, src_w, src_h


# ---------------------------------------------------------------------------
# 2. Smooth + dead zone
# ---------------------------------------------------------------------------

def _smooth_ema(values: list[float], alpha: float) -> list[float]:
    if not values:
        return values
    out = [values[0]]
    for v in values[1:]:
        out.append(alpha * out[-1] + (1.0 - alpha) * v)
    return out


def _apply_dead_zone(x_centers: list[float], dead_zone: float = DEAD_ZONE) -> list[float]:
    if len(x_centers) <= 1:
        return x_centers
    out = [x_centers[0]]
    anchor = x_centers[0]
    for x in x_centers[1:]:
        delta = x - anchor
        if abs(delta) > dead_zone:
            anchor += (abs(delta) - dead_zone) * (1.0 if delta > 0 else -1.0)
        out.append(anchor)
    return out


def _apply_edge_cushion(x_centers: list[float], cushion: float = 0.08) -> list[float]:
    out = []
    for x in x_centers:
        if x < cushion:
            x = cushion * (x / cushion) ** 2
        elif x > 1.0 - cushion:
            x = 1.0 - cushion * ((1.0 - x) / cushion) ** 2
        out.append(x)
    return out


# ---------------------------------------------------------------------------
# 3. Crop expression builder (Catmull-Rom spline)
# ---------------------------------------------------------------------------

def _catmull_rom_coeffs(
    p0: float, p1: float, p2: float, p3: float,
) -> tuple[float, float, float, float]:
    a0 = p1
    a1 = 0.5 * (-p0 + p2)
    a2 = 0.5 * (2.0 * p0 - 5.0 * p1 + 4.0 * p2 - p3)
    a3 = 0.5 * (-p0 + 3.0 * p1 - 3.0 * p2 + p3)
    return a0, a1, a2, a3


def _build_linear_expr(parts: list[tuple[float, int]]) -> str:
    if len(parts) == 1:
        return str(parts[0][1])
    expr = str(parts[-1][1])
    for i in range(len(parts) - 2, -1, -1):
        t0, x0 = parts[i]
        t1, x1 = parts[i + 1]
        dt = t1 - t0
        if dt < 1e-3:
            seg = str(x0)
        else:
            seg = f"({x0}+({x1 - x0})*(t-{t0:.2f})/{dt:.3f})"
        expr = f"if(lt(t,{t1:.2f}),{seg},{expr})"
    t0, x0 = parts[0]
    if t0 > 1e-3:
        expr = f"if(lt(t,{t0:.2f}),{x0},{expr})"
    return expr


def _build_catmull_expr(parts: list[tuple[float, int]]) -> str:
    n = len(parts)
    expr = str(parts[-1][1])

    for i in range(n - 2, -1, -1):
        t0, x0 = parts[i]
        t1, x1 = parts[i + 1]
        dt = t1 - t0

        if dt < 1e-3:
            seg = str(x0)
        else:
            if i == 0:
                p0 = p1 = float(x0)
                p2 = float(x1)
                p3 = float(parts[i + 2][1]) if i + 2 < n else p2
            elif i == n - 2:
                p0 = float(parts[i - 1][1])
                p1 = float(x0)
                p2 = p3 = float(x1)
            else:
                p0 = float(parts[i - 1][1])
                p1 = float(x0)
                p2 = float(x1)
                p3 = float(parts[i + 2][1])

            a0, a1, a2, a3 = _catmull_rom_coeffs(p0, p1, p2, p3)
            tau = f"(t-{t0:.2f})/{dt:.3f}"
            seg = (
                f"((({a3:.4f}*{tau}+{a2:.4f})*{tau}+{a1:.4f})*{tau}+{a0:.0f})"
            )

        expr = f"if(lt(t,{t1:.2f}),{seg},{expr})"

    t0, x0 = parts[0]
    if t0 > 1e-3:
        expr = f"if(lt(t,{t0:.2f}),{x0},{expr})"
    return expr


def _decimate_keyframes(parts: list[tuple[float, int]], max_keyframes: int = MAX_KEYFRAMES) -> list[tuple[float, int]]:
    if len(parts) <= max_keyframes:
        return parts
    stride = max(1, len(parts) // max_keyframes)
    return parts[::stride]


def _build_crop_expr(
    timestamps: list[float], x_centers: list[float], src_w: int, src_h: int,
) -> tuple[str, str]:
    crop_h = src_h
    crop_w = int(src_h * 9 / 16)
    if crop_w > src_w:
        crop_w = src_w

    if not timestamps:
        x_expr = f"(in_w-{crop_w})/2"
    else:
        max_x = src_w - crop_w
        parts: list[tuple[float, int]] = []
        for t, xc in zip(timestamps, x_centers):
            face_px = xc * src_w
            margin_px = int(crop_w * CROP_EDGE_MARGIN)
            min_left = max(0, int(face_px - (crop_w - margin_px)))
            max_left = min(max_x, int(face_px - margin_px))
            center_left = int(face_px - crop_w / 2)
            x_pixel = int(np.clip(center_left, min_left, max_left))
            parts.append((t, x_pixel))

        parts = _decimate_keyframes(parts)

        if len(parts) <= 2:
            x_expr = _build_linear_expr(parts)
        else:
            x_expr = _build_catmull_expr(parts)

    x_expr_escaped = x_expr.replace(",", "\\,")

    crop = f"crop={crop_w}:{crop_h}:{x_expr_escaped}:0"
    scale = (
        f"scale={TARGET_W}:{TARGET_H}:force_original_aspect_ratio=decrease,"
        f"pad={TARGET_W}:{TARGET_H}:(ow-iw)/2:(oh-ih)/2:black,setsar=1"
    )
    return crop, scale


# ---------------------------------------------------------------------------
# Hook zoom-in (subtle push-in for the first ~1.5s)
# ---------------------------------------------------------------------------
HOOK_ZOOM_DURATION = 1.5
HOOK_ZOOM_AMOUNT = 0.06

HOOK_ZOOM_FILTER = (
    f"scale=w='{TARGET_W}*(1+{HOOK_ZOOM_AMOUNT}*max(0,1-t/{HOOK_ZOOM_DURATION}))'"
    f":h='{TARGET_H}*(1+{HOOK_ZOOM_AMOUNT}*max(0,1-t/{HOOK_ZOOM_DURATION}))'"
    ":eval=frame:flags=bicubic,"
    f"crop={TARGET_W}:{TARGET_H}"
)


# ---------------------------------------------------------------------------
# 4. Public API
# ---------------------------------------------------------------------------

def compute_reframe_filter(clip_path: Path, smoothing: float = 0.3) -> str:
    timestamps, x_centers, src_w, src_h = _track_face_centers(clip_path)
    smoothed = _smooth_ema(x_centers, alpha=smoothing)
    smoothed = _apply_dead_zone(smoothed)
    smoothed = _apply_edge_cushion(smoothed)
    crop_filter, scale_filter = _build_crop_expr(timestamps, smoothed, src_w, src_h)
    return f"{crop_filter},{scale_filter},{HOOK_ZOOM_FILTER}"


def reframe_to_vertical(clip_path: Path, smoothing: float = 0.3) -> Path:
    out_dir = DATA_DIR / "processed"
    out_dir.mkdir(parents=True, exist_ok=True)
    h = short_hash(f"{clip_path}:reframe:{smoothing}")
    out = out_dir / f"{clip_path.stem}__vert_{h}.mp4"
    if out.exists():
        return out

    log.info(f"Reframing {clip_path.name} to 9:16 (face-tracked + hook zoom-in)…")
    vf = compute_reframe_filter(clip_path, smoothing)
    run_ffmpeg([
        "-i", str(clip_path),
        "-vf", vf,
        "-c:v", "libx264", "-preset", "medium", "-crf", "18",
        "-c:a", "copy",
        "-movflags", "+faststart",
        str(out),
    ])
    log.info(f"✓ Vertical clip saved: {out.name}")
    return out
