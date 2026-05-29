"""Reframe a 16:9 (or other landscape) clip to vertical 9:16 (1080x1920).

Strategy:
1. Sample frames every ~0.4s.
2. Run MediaPipe face detection on each sample.
3. Smooth the dominant face's X-center over time (EMA).
4. Build an ffmpeg crop expression that interpolates between keyframes.
5. After cropping to 9:16, scale to 1080x1920.

If no face is detected, fall back to a centered crop.
"""

from __future__ import annotations

from pathlib import Path

import cv2
import numpy as np

from .config import DATA_DIR
from .utils import get_logger, run_ffmpeg, short_hash

log = get_logger(__name__)

TARGET_W, TARGET_H = 1080, 1920


def _track_face_centers(video_path: Path, sample_every: float = 0.4) -> tuple[list[float], list[float], int, int]:
    """Return (timestamps, x_centers_normalized_0_to_1, src_w, src_h)."""
    import mediapipe as mp  # imported lazily; mediapipe is heavy

    cap = cv2.VideoCapture(str(video_path))
    fps = cap.get(cv2.CAP_PROP_FPS) or 30.0
    total_frames = int(cap.get(cv2.CAP_PROP_FRAME_COUNT))
    src_w = int(cap.get(cv2.CAP_PROP_FRAME_WIDTH))
    src_h = int(cap.get(cv2.CAP_PROP_FRAME_HEIGHT))
    sample_step = max(1, int(fps * sample_every))

    timestamps: list[float] = []
    x_centers: list[float] = []

    last_x = 0.5  # default to center
    detector = mp.solutions.face_detection.FaceDetection(model_selection=1, min_detection_confidence=0.5)

    frame_idx = 0
    while True:
        ret = cap.grab()
        if not ret:
            break
        if frame_idx % sample_step == 0:
            ok, frame = cap.retrieve()
            if ok:
                rgb = cv2.cvtColor(frame, cv2.COLOR_BGR2RGB)
                results = detector.process(rgb)
                if results.detections:
                    # Pick the largest face
                    best = max(
                        results.detections,
                        key=lambda d: d.location_data.relative_bounding_box.width
                        * d.location_data.relative_bounding_box.height,
                    )
                    bb = best.location_data.relative_bounding_box
                    last_x = bb.xmin + bb.width / 2.0
                # else: keep last_x (sticky tracking)
                timestamps.append(frame_idx / fps)
                x_centers.append(float(np.clip(last_x, 0.0, 1.0)))
        frame_idx += 1
        if total_frames and frame_idx >= total_frames:
            break

    cap.release()
    detector.close()
    return timestamps, x_centers, src_w, src_h


def _smooth(values: list[float], alpha: float) -> list[float]:
    """Exponential moving average. alpha is the *retention* (0..1, higher = smoother)."""
    if not values:
        return values
    out = [values[0]]
    for v in values[1:]:
        out.append(alpha * out[-1] + (1.0 - alpha) * v)
    return out


def _build_crop_expr(timestamps: list[float], x_centers: list[float], src_w: int, src_h: int) -> tuple[str, str]:
    """Build an ffmpeg crop expression.

    We produce a piecewise-linear function for the crop X over time using nested if().
    The crop window is `crop_w` wide centered on the tracked X.

    Returns (filter_expr, scale_expr).
    """
    crop_h = src_h
    # 9:16 from 16:9 source: width = src_h * 9/16
    crop_w = int(src_h * 9 / 16)
    if crop_w > src_w:
        # Source is already narrower than 9:16; pad horizontally.
        crop_w = src_w

    if not timestamps:
        # Static center crop.
        x_expr = f"(in_w-{crop_w})/2"
    else:
        # Convert normalized x_center → pixel x, clamped so the crop window stays inside.
        max_x = src_w - crop_w
        # Build a piecewise *linear* expression for the crop X position.
        # Using step-function jumps every 0.4s (the previous behaviour) makes
        # the camera look like it's running at 2.5fps even though the underlying
        # video is 24+fps. Linear interpolation between keyframes restores a
        # smooth pan that matches the source frame rate.
        #
        # Final expr shape (built from the inside out):
        #   if(lt(t,T0), X0,                          # before first keyframe → hold
        #     if(lt(t,T1), X0+(X1-X0)*(t-T0)/(T1-T0),# segment 0..1 lerp
        #       if(lt(t,T2), X1+(X2-X1)*(t-T1)/(T2-T1),
        #         ...
        #           Xn)))                             # after last keyframe → hold
        parts = []
        for t, xc in zip(timestamps, x_centers):
            x_pixel = int(np.clip(xc * src_w - crop_w / 2, 0, max_x))
            parts.append((t, x_pixel))
        # Cap keyframes — too many makes the expression huge and slow to
        # evaluate per frame. With piecewise-linear interpolation, ~30
        # keyframes is plenty smooth for a 30-60s clip.
        if len(parts) > 30:
            stride = max(1, len(parts) // 30)
            parts = parts[::stride]

        if len(parts) == 1:
            x_expr = str(parts[0][1])
        else:
            # Start with the value held after the last keyframe.
            expr = str(parts[-1][1])
            # Wrap segments in reverse so earlier-time checks end up outermost.
            for i in range(len(parts) - 2, -1, -1):
                t0, x0 = parts[i]
                t1, x1 = parts[i + 1]
                dt = t1 - t0
                if dt < 1e-3:
                    seg = str(x0)
                else:
                    # lerp(x0, x1, (t-t0)/dt) within [t0, t1]
                    seg = f"({x0}+({x1 - x0})*(t-{t0:.2f})/{dt:.3f})"
                expr = f"if(lt(t,{t1:.2f}),{seg},{expr})"
            # Hold X0 before the first keyframe (lerp would extrapolate wrong).
            # Skip the guard if the first keyframe is at t=0 — t is never < 0
            # in ffmpeg, so the branch would be unreachable.
            t0, x0 = parts[0]
            if t0 > 1e-3:
                expr = f"if(lt(t,{t0:.2f}),{x0},{expr})"
            x_expr = expr

    # ffmpeg uses commas to separate filters in a filtergraph, so any
    # commas *inside* an expression argument (like `if(lt(t,0.4),0,...)`)
    # must be escaped with a backslash, otherwise ffmpeg tries to parse
    # `0.4)` as the next filter name.
    x_expr_escaped = x_expr.replace(",", "\\,")

    # ffmpeg filter: crop, then scale to 1080x1920, pad if needed.
    crop = f"crop={crop_w}:{crop_h}:{x_expr_escaped}:0"
    scale = f"scale={TARGET_W}:{TARGET_H}:force_original_aspect_ratio=decrease,pad={TARGET_W}:{TARGET_H}:(ow-iw)/2:(oh-ih)/2:black,setsar=1"
    return crop, scale


# ---------------------------------------------------------------------------
# Hook zoom-in (subtle push-in for the first ~1.5s).
#
# Implemented as a time-varying upscale followed by a centered crop back to
# 1080x1920. Single-quoting protects the commas inside `max()`/`min()` so
# they aren't parsed as filter separators.
# ---------------------------------------------------------------------------
HOOK_ZOOM_DURATION = 1.5
HOOK_ZOOM_AMOUNT = 0.06  # 6% push-in at t=0, eased to 0% at t=HOOK_ZOOM_DURATION

# Single quotes around the size expressions are sufficient to protect the
# commas inside max(); adding a backslash would be passed through literally
# and break the expression evaluator.
# `bicubic` is visually identical to `lanczos` for a 6% upscale and ~30% faster.
HOOK_ZOOM_FILTER = (
    # zoom factor: starts at (1+amount), eases linearly to 1.0 over HOOK_ZOOM_DURATION.
    f"scale=w='{TARGET_W}*(1+{HOOK_ZOOM_AMOUNT}*max(0,1-t/{HOOK_ZOOM_DURATION}))'"
    f":h='{TARGET_H}*(1+{HOOK_ZOOM_AMOUNT}*max(0,1-t/{HOOK_ZOOM_DURATION}))'"
    ":eval=frame:flags=bicubic,"
    f"crop={TARGET_W}:{TARGET_H}"
)


def reframe_to_vertical(clip_path: Path, smoothing: float = 0.85) -> Path:
    """Convert a landscape clip to a vertical 1080x1920 clip with face tracking."""
    out_dir = DATA_DIR / "processed"
    out_dir.mkdir(parents=True, exist_ok=True)
    h = short_hash(f"{clip_path}:reframe:{smoothing}")
    out = out_dir / f"{clip_path.stem}__vert_{h}.mp4"
    if out.exists():
        return out

    log.info(f"📐 Reframing {clip_path.name} to 9:16 (face-tracked + hook zoom-in)…")
    timestamps, x_centers, src_w, src_h = _track_face_centers(clip_path)
    smoothed = _smooth(x_centers, alpha=smoothing)
    crop_filter, scale_filter = _build_crop_expr(timestamps, smoothed, src_w, src_h)

    vf = f"{crop_filter},{scale_filter},{HOOK_ZOOM_FILTER}"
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
