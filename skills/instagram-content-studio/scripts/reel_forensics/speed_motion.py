#!/usr/bin/env python3
"""Step 5 - duplicate-frame speed, freezes/ramps, global motion and cut classification."""

from __future__ import annotations

import argparse
from pathlib import Path
from typing import Any, Dict, List, Sequence, Tuple

try:
    from ensure_deps import ensure
except ImportError:  # pragma: no cover
    from .ensure_deps import ensure

ensure(["opencv-python-headless", "numpy", "Pillow", "imageio-ffmpeg"])

import cv2
import numpy as np

from reelutil import (
    clamp_box,
    downsample_for_flow,
    frame_paths,
    grey,
    imread,
    need_dir,
    phase_shift,
    read_json,
    utf8,
    write_json,
)

DUP_EPS = 0.25


def text_zone_mask(shape: Tuple[int, int], words: List[Dict[str, Any]]) -> np.ndarray:
    h, w = shape
    mask = np.zeros((h, w), np.uint8)
    for wd in words:
        if not wd.get("ink_box"):
            continue
        x, y, bw, bh = wd["ink_box"]
        x, y, bw, bh = clamp_box((x - 4, y - 4, bw + 8, bh + 8), w, h)
        mask[y:y + bh, x:x + bw] = 1
    return mask


def dup_series(frames: List[Path], start: int, end: int, tz: np.ndarray) -> Tuple[List[float], List[float]]:
    diffs: List[float] = []
    bright: List[float] = []
    prev = grey(imread(frames[start]))
    keep = (tz == 0)
    for f in range(start, end + 1):
        g = grey(imread(frames[f]))
        bright.append(float(g.mean()))
        if f > start:
            d = float(np.abs(g.astype(np.float32) - prev.astype(np.float32))[keep].mean())
            diffs.append(d)
        prev = g
    return diffs, bright


def motion_curve(frames: List[Path], start: int, end: int, tz: np.ndarray) -> Dict[str, Any]:
    pts_prev = None
    g_prev = None
    zoom = 1.0
    tx = ty = rot = 0.0
    zoom_curve, pan_curve, rot_curve = [], [], []
    flow_mag: List[float] = []
    for f in range(start, end + 1):
        img, scale = downsample_for_flow(imread(frames[f]), 320)
        g = grey(img)
        if pts_prev is None or g_prev is None or len(pts_prev) < 6:
            pts_prev = cv2.goodFeaturesToTrack(g, maxCorners=200, qualityLevel=0.01, minDistance=8)
            g_prev = g
            zoom_curve.append(round(zoom, 4))
            pan_curve.append([round(tx, 2), round(ty, 2)])
            rot_curve.append(round(rot, 3))
            continue
        nxt, status, _ = cv2.calcOpticalFlowPyrLK(g_prev, g, pts_prev, None,
                                                  winSize=(21, 21), maxLevel=3)
        ok = (status.ravel() == 1) if status is not None else np.zeros(1, bool)
        if int(ok.sum()) >= 6:
            a = pts_prev[ok].reshape(-1, 2)
            b = nxt[ok].reshape(-1, 2)
            M, _ = cv2.estimateAffinePartial2D(a, b, method=cv2.RANSAC)
            if M is not None:
                sc = float(np.sqrt(M[0, 0] ** 2 + M[0, 1] ** 2))
                th = float(np.degrees(np.arctan2(M[0, 1], M[0, 0])))
                zoom *= sc
                tx += float(M[0, 2]) / scale
                ty += float(M[1, 2]) / scale
                rot += th
                flow_mag.append(float(np.mean(np.linalg.norm(b - a, axis=1))) / scale)
        pts_prev, g_prev = nxt, g
        zoom_curve.append(round(zoom, 4))
        pan_curve.append([round(tx, 2), round(ty, 2)])
        rot_curve.append(round(rot, 3))
    pan = np.array(pan_curve, dtype=np.float32)
    shake = 0.0
    if len(pan) > 5:
        k = min(9, len(pan) if len(pan) % 2 else len(pan) - 1)
        k = max(3, k | 1)
        ker = np.ones(k, np.float32) / k
        smooth_pan = np.stack([np.convolve(pan[:, 0], ker, "same"), np.convolve(pan[:, 1], ker, "same")], 1)
        shake = float(np.sqrt(((pan - smooth_pan) ** 2).sum(axis=1)).mean())
    return {
        "shot_start": start,
        "shot_end": end,
        "zoom_curve": zoom_curve[::2],
        "pan_curve": pan_curve[::2],
        "rotation_curve": rot_curve[::2],
        "summary": {
            "zoom_total": round(zoom, 4),
            "pan_total_px": [round(tx, 2), round(ty, 2)],
            "rotation_total_deg": round(rot, 3),
            "shake_rms_px": round(shake, 3),
            "mean_flow_px": round(float(np.mean(flow_mag)) if flow_mag else 0.0, 3),
        },
    }


def cut_type(frames: List[Path], c: int, fps: float) -> Dict[str, Any]:
    lo, hi = max(0, c - 4), min(len(frames) - 1, c + 3)
    greys = [grey(imread(frames[f])) for f in range(lo, hi + 1)]
    means = [float(g.mean()) for g in greys]
    med = float(np.median([m for m in means if m > 5])) if any(m > 5 for m in means) else float(np.median(means))
    details: Dict[str, Any] = {"brightness_curve": [round(m, 1) for m in means]}

    dark = [m < max(40.0, 0.45 * med) for m in means]
    light = [m > max(190.0, med + 45.0) for m in means]
    if 1 <= sum(dark) <= 3 and max(means) > 80:
        return {"frame": c, "type": "dip_to_black", "confidence": 0.7, "details": details}
    if 1 <= sum(light) <= 3 and min(means) < 180:
        return {"frame": c, "type": "dip_to_white", "confidence": 0.65, "details": details}

    ci = c - lo
    if 0 <= ci < len(means):
        neigh = [m for i, m in enumerate(means) if i != ci]
        if neigh and means[ci] > float(np.median(neigh)) + 55 and all(
            abs(m - float(np.median(neigh))) < 25 for i, m in enumerate(means) if i != ci
        ):
            return {"frame": c, "type": "flash", "confidence": 0.6, "details": details}

    A = greys[0].astype(np.float32)
    B = greys[-1].astype(np.float32)
    denom = float(np.mean(np.abs(A - B))) + 1e-6
    best_res, alphas = 1e9, []
    for i in range(1, len(greys) - 1):
        F = greys[i].astype(np.float32)
        num = float(np.sum((F - B) * (A - B)))
        den = float(np.sum((A - B) ** 2)) + 1e-6
        a = max(0.0, min(1.0, num / den))
        res = float(np.mean(np.abs(F - (a * A + (1 - a) * B))))
        alphas.append(round(a, 3))
        best_res = min(best_res, res / denom)
    details["blend_best_residual"] = round(best_res, 3)
    details["blend_alphas"] = alphas
    intermediate = [a for a in alphas if 0.15 <= a <= 0.85]
    span = (alphas[0] - alphas[-1]) if len(alphas) >= 2 else 0.0
    if len(intermediate) >= 3 and best_res < 0.22 and span >= 0.25 and all(np.diff(alphas) <= 0.06):
        return {"frame": c, "type": "crossfade", "confidence": round(1 - best_res, 2), "details": details}

    b, g, r = cv2.split(imread(frames[c]).astype(np.float32))
    dx, _ = phase_shift(r, b)
    details["channel_shift_px"] = round(dx, 2)
    if abs(dx) >= 2.0:
        return {"frame": c, "type": "glitch_channel_offset", "confidence": 0.6, "details": details}

    laps = [float(cv2.Laplacian(x, cv2.CV_32F).var()) for x in greys]
    shot_lap = float(np.median([laps[0], laps[-1]]))
    mid_lap = float(np.mean(laps[max(0, ci - 1):min(len(laps), ci + 2)]))
    details["laplacian_mid_over_shot"] = round(mid_lap / (shot_lap + 1e-6), 3)
    if shot_lap > 1 and mid_lap / shot_lap < 0.55:
        return {"frame": c, "type": "whip_or_blur", "confidence": 0.55, "details": details}

    return {"frame": c, "type": "hard_cut", "confidence": 0.8, "details": details}


def main() -> int:
    utf8()
    ap = argparse.ArgumentParser(description="Measure speed, freezes, motion and cut types.")
    ap.add_argument("--workdir", required=True)
    args = ap.parse_args()
    work = need_dir(args.workdir)
    frames = frame_paths(work / "frames")
    probe = read_json(work / "probe.json")
    words = (read_json(work / "text_words.json", {}) or {}).get("words", [])
    if not frames or not probe:
        raise SystemExit("[forensics] run probe_segment.py first")

    fps = float(probe["source"]["fps"])
    h, w = imread(frames[0]).shape[:2]
    tz = text_zone_mask((h, w), words)

    shots_out, motion_out = [], []
    for s in probe["shots"]:
        diffs, bright = dup_series(frames, s["start"], s["end"], tz)
        dup_ratio = float(np.mean([1.0 if d < DUP_EPS else 0.0 for d in diffs])) if diffs else 0.0
        unique_fps = fps * (1.0 - dup_ratio)
        speed = round(max(0.05, min(8.0, unique_fps / fps)), 3) if fps else 1.0
        still = dup_ratio >= 0.85
        speed_reliable = (s["end"] - s["start"] + 1) >= 8
        if still or not speed_reliable:
            speed = 1.0

        freezes = []
        run = 0
        run_start = None
        for i, d in enumerate(diffs):
            if d < DUP_EPS:
                run += 1
                run_start = s["start"] + i if run_start is None else run_start
            else:
                if run >= 6:
                    freezes.append({"start": run_start, "end": s["start"] + i, "frames": run + 1})
                run, run_start = 0, None
        if run >= 6:
            freezes.append({"start": run_start, "end": s["end"], "frames": run + 1})

        ramps = []
        if len(diffs) >= 16:
            win = 8
            local = [float(np.mean([1.0 if d < DUP_EPS else 0.0 for d in diffs[i:i + win]]))
                     for i in range(0, len(diffs) - win, win)]
            if local and (max(local) - min(local)) >= 0.3:
                ramps.append({
                    "direction": "accelerating" if local[-1] < local[0] else "decelerating",
                    "dup_ratio_start": round(local[0], 2),
                    "dup_ratio_end": round(local[-1], 2),
                })

        shots_out.append({
            "index": s["index"], "start": s["start"], "end": s["end"],
            "dup_ratio": round(dup_ratio, 3),
            "unique_fps": round(unique_fps, 2),
            "speed": speed,
            "still": bool(still),
            "speed_reliable": bool(speed_reliable),
            "freezes": freezes,
            "speed_ramps": ramps,
        })

        if s["end"] > s["start"]:
            motion_out.append(motion_curve(frames, s["start"], s["end"], tz))

    cuts = [cut_type(frames, c, fps) for c in probe["cuts"]["coarse_t0_25"] if 0 < c < len(frames)]

    payload = {
        "fps": fps,
        "shots": shots_out,
        "motion": motion_out,
        "cuts": cuts,
        "notes": [
            "speed = unique_fps / fps. Duplicate frames are mean-abs-diff < 0.25 outside text zones.",
            "Slow motion appears as duplicated frames, not blur.",
            "Motion is measured with goodFeaturesToTrack + LK + estimateAffinePartial2D at 320px width.",
            "Cut types are structural guesses; verify with the contact sheet.",
        ],
    }
    write_json(work / "speed_motion.json", payload)

    print(f"[forensics] shots: {len(shots_out)}; cuts classified: {len(cuts)}")
    for s in shots_out:
        extra = f" freezes={len(s['freezes'])}" if s["freezes"] else ""
        extra += " ramp" if s["speed_ramps"] else ""
        print(f"  shot {s['index']}: f{s['start']}-{s['end']} speed {s['speed']}x "
              f"(unique {s['unique_fps']} fps){extra}")
    for c in cuts:
        print(f"  cut f{c['frame']}: {c['type']} ({c['confidence']})")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
