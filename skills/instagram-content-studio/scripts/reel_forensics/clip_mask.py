#!/usr/bin/env python3
"""Step 4 - the visible clip box per shot, 50%-alpha edges, feather and corner radius."""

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
    frame_paths,
    grey,
    imread,
    need_dir,
    read_json,
    smooth_1d,
    utf8,
    write_json,
)

THRESH_FRAC = 0.12
EDGE_WINDOW = 24


def nonblack_box(g: np.ndarray) -> Tuple[int, int, int, int]:
    h, w = g.shape
    cols = smooth_1d(g.mean(axis=0), 15)
    rows = smooth_1d(g.mean(axis=1), 15)
    tc = THRESH_FRAC * max(1e-6, float(np.percentile(cols, 95)))
    tr = THRESH_FRAC * max(1e-6, float(np.percentile(rows, 95)))
    xs = np.where(cols > tc)[0]
    ys = np.where(rows > tr)[0]
    if xs.size == 0 or ys.size == 0:
        return 0, 0, w, h
    return clamp_box((xs[0], ys[0], xs[-1] - xs[0] + 1, ys[-1] - ys[0] + 1), w, h)


def alpha_profile(g: np.ndarray, edge: str, box: Sequence[int]) -> Dict[str, float] | None:
    """10/50/90 crossing along a perpendicular profile across one edge."""
    x, y, w, h = box
    if edge in ("left", "right"):
        cy0, cy1 = y + h // 3, y + 2 * (h // 3)
        line = g[max(0, cy0):cy1, :].mean(axis=0)
        if edge == "left":
            lo, hi = max(0, x - EDGE_WINDOW), min(len(line), x + EDGE_WINDOW)
        else:
            lo, hi = max(0, x + w - EDGE_WINDOW), min(len(line), x + w + EDGE_WINDOW)
        prof = line[lo:hi]
        if edge == "right":
            prof = prof[::-1]
        pos = lo
    else:
        cx0, cx1 = x + w // 3, x + 2 * (w // 3)
        line = g[:, max(0, cx0):cx1].mean(axis=1)
        if edge == "top":
            lo, hi = max(0, y - EDGE_WINDOW), min(len(line), y + EDGE_WINDOW)
        else:
            lo, hi = max(0, y + h - EDGE_WINDOW), min(len(line), y + h + EDGE_WINDOW)
        prof = line[lo:hi]
        if edge == "bottom":
            prof = prof[::-1]
        pos = lo
    if prof.size < 8:
        return None
    prof = prof.astype(np.float32)
    inside = float(np.median(prof[: max(3, prof.size // 4)]))
    outside = float(np.median(prof[-max(3, prof.size // 4):]))
    if abs(inside - outside) < 8:
        return None
    a = np.clip((prof - outside) / (inside - outside), -0.5, 1.5)

    def cross(level: float) -> float | None:
        idx = np.where(a >= level)[0]
        return float(idx[0]) if idx.size else None

    c10, c50, c90 = cross(0.10), cross(0.50), cross(0.90)
    if c50 is None:
        return None
    width = (c90 - c10) if (c10 is not None and c90 is not None and c90 > c10) else 1.0
    return {
        "edge": edge,
        "offset_px": round(pos + c50, 2),
        "feather_px": round(float(width), 2),
        "sigma_px": round(float(width) / 2.56, 2),
        "contrast": round(inside - outside, 1),
    }


def corner_radius(mask: np.ndarray) -> float:
    """Grid-search the radius whose rounded-rect inset matches the measured corner."""
    ys, xs = np.nonzero(mask)
    if xs.size < 100:
        return 0.0
    x0, x1, y0, y1 = xs.min(), xs.max(), ys.min(), ys.max()
    bw, bh = x1 - x0 + 1, y1 - y0 + 1
    limit = int(min(bw, bh) * 0.45)
    if limit < 4:
        return 0.0
    measured = []
    for dy in range(0, limit, 2):
        row = np.nonzero(mask[y0 + dy, x0:x1 + 1])[0]
        if row.size:
            measured.append((dy, int(row[0])))
    if len(measured) < 4:
        return 0.0
    best, best_err = 0.0, 1e9
    for r in range(0, limit + 1):
        err = 0.0
        for dy, inset in measured:
            pred = 0.0 if dy >= r else r - np.sqrt(max(0.0, r * r - (r - dy) ** 2))
            err += abs(pred - inset)
        if err < best_err:
            best, best_err = float(r), err
    return round(best, 1)


def analyse_shot(frames: List[Path], start: int, end: int) -> Dict[str, Any]:
    idxs = list(range(start, end + 1, max(1, (end - start) // 8 or 1)))[:10]
    boxes, profiles, radii = [], [], []
    box_series = []
    fg_mean = []
    for f in idxs:
        g = grey(imread(frames[f]))
        h, w = g.shape
        box = nonblack_box(g)
        boxes.append(box)
        box_series.append({"frame": int(f), "box": [int(v) for v in box]})
        fg_mean.append(float(g[box[1]:box[1] + box[3], box[0]:box[0] + box[2]].mean()))
        mask = (g > 14).astype(np.uint8)
        radii.append(corner_radius(mask))
        for edge in ("left", "top", "right", "bottom"):
            pr = alpha_profile(g, edge, box)
            if pr:
                profiles.append(pr)
    xs = [b[0] for b in boxes]
    ys = [b[1] for b in boxes]
    ws = [b[2] for b in boxes]
    hs = [b[3] for b in boxes]
    box = (int(np.median(xs)), int(np.median(ys)), int(np.median(ws)), int(np.median(hs)))

    def agg(edge: str, key: str) -> float:
        vals = [p[key] for p in profiles if p["edge"] == edge]
        return round(float(np.median(vals)), 2) if vals else 0.0

    h, w = frames and imread(frames[min(start, len(frames) - 1)]).shape[:2]
    feather = float(np.median([p["feather_px"] for p in profiles])) if profiles else 0.0
    sigma = float(np.median([p["sigma_px"] for p in profiles])) if profiles else 0.0
    bright = float(np.median(fg_mean)) if fg_mean else 0.0
    whole_bright = float(np.median([grey(imread(frames[f])).mean() for f in idxs])) if idxs else bright
    no_footage = whole_bright < 18.0
    if no_footage:
        box = (0, 0, w, h)
        box_series = [{"frame": int(idxs[0]), "box": [0, 0, w, h]},
                      {"frame": int(idxs[-1]), "box": [0, 0, w, h]}]
    return {
        "no_footage": bool(no_footage),
        "start": start,
        "end": end,
        "box_50": list(box),
        "box_visible": [int(min(xs)), int(min(ys)), int(max(x + ww for x, ww in zip(xs, ws)) - min(xs)),
                        int(max(y + hh for y, hh in zip(ys, hs)) - min(ys))],
        "edge_offsets": {e: agg(e, "offset_px") for e in ("left", "top", "right", "bottom")},
        "feather_px": round(feather, 2),
        "feather_sigma_px": round(sigma, 2),
        "corner_radius_px": float(np.median(radii)) if radii else 0.0,
        "aspect": round(box[2] / box[3], 3) if box[3] else 0.0,
        "canvas_pct": round(100.0 * box[2] * box[3] / float(w * h), 2),
        "mean_brightness": round(bright, 1),
        "bright_shot": bool(bright > 150),
        "box_jitter_px": round(float(np.std(xs) + np.std(ys)), 2),
        "box_spread_px": round(float(max(xs + ws) - min(xs)), 2),
        "box_series": box_series,
        "profile_samples": len(profiles),
    }


def main() -> int:
    utf8()
    ap = argparse.ArgumentParser(description="Measure the visible clip mask per shot.")
    ap.add_argument("--workdir", required=True)
    args = ap.parse_args()
    work = need_dir(args.workdir)
    frames = frame_paths(work / "frames")
    probe = read_json(work / "probe.json")
    if not frames or not probe:
        raise SystemExit("[forensics] run probe_segment.py first")

    shots = [analyse_shot(frames, s["start"], s["end"]) for s in probe["shots"]]
    usable = [s["box_50"] for s in shots if not s.get("no_footage")]
    jitter = (float(np.std([b[0] for b in usable]) + np.std([b[1] for b in usable]))
              if len(usable) > 1 else 0.0)
    payload = {
        "shots": shots,
        "static_across_shots": bool(jitter <= 2.0),
        "cross_shot_jitter_px": round(jitter, 2),
        "params": {"threshold_frac": THRESH_FRAC, "edge_window_px": EDGE_WINDOW},
        "notes": [
            "box_50 is the 50%-alpha edge, not the visible bounding box.",
            "feather_sigma_px = 10-90 feather width / 2.56 (gaussian approximation).",
            "Bright shots rely on edge profiles rather than the non-black box.",
        ],
    }
    write_json(work / "clip_mask.json", payload)
    print(f"[forensics] clip mask: {len(shots)} shots, static={payload['static_across_shots']} "
          f"(jitter {payload['cross_shot_jitter_px']}px)")
    for s in shots:
        print(f"  shot {s['start']}-{s['end']}: box {s['box_50']}  feather {s['feather_px']}px "
              f"(sigma {s['feather_sigma_px']})  radius {s['corner_radius_px']}px  "
              f"{s['aspect']}:1  {s['canvas_pct']}% canvas")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
