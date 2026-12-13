#!/usr/bin/env python3
"""Step 2 - pop-in layer map on a black background + frame-diff motion events."""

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
    box_iou,
    clamp_box,
    frame_paths,
    grey,
    imread,
    need_dir,
    read_json,
    reading_order,
    utf8,
    write_json,
)

NONBLACK_LEVEL = 14


def first_nonblack_map(frames: List[Path]) -> Tuple[np.ndarray, Tuple[int, int]]:
    first = imread(frames[0])
    h, w = first.shape[:2]
    onset = np.full((h, w), -1, dtype=np.int32)
    for i, path in enumerate(frames):
        g = grey(imread(path))
        if g.shape != (h, w):
            g = cv2.resize(g, (w, h))
        new = (g > NONBLACK_LEVEL) & (onset < 0)
        onset[new] = i
        if not new.any() and i > 0 and (onset >= 0).all():
            break
    return onset, (w, h)


def split_merged(mask: np.ndarray, box: Sequence[int], min_gap: int = 3) -> List[Sequence[int]]:
    """Split a wide component at a vertical valley (two tiles that touched)."""
    x, y, w, h = box
    if w < h * 1.25:
        return [box]
    cols = mask[y:y + h, x:x + w].sum(axis=0).astype(np.float32)
    if cols.size < 12:
        return [box]
    k = max(3, int(cols.size * 0.05) | 1)
    smooth = np.convolve(cols, np.ones(k) / k, mode="same")
    mid = slice(int(cols.size * 0.25), int(cols.size * 0.75))
    valley = int(np.argmin(smooth[mid])) + int(cols.size * 0.25)
    if smooth[valley] <= smooth.mean() * 0.55 and min_gap < valley < cols.size - min_gap:
        left = (x, y, valley - min_gap, h)
        right = (x + valley + min_gap, y, w - valley - min_gap, h)
        return [b for b in (left, right) if b[2] > 8]
    return [box]


def collect_tiles(onset: np.ndarray, w: int, h: int, text_boxes: List[Sequence[float]]) -> List[Dict[str, Any]]:
    tiles: List[Dict[str, Any]] = []
    vals, counts = np.unique(onset[onset >= 0], return_counts=True)
    for value, count in zip(vals.tolist(), counts.tolist()):
        if value <= 0 or count < 400:
            continue
        mask = (onset == value).astype(np.uint8) * 255
        mask = cv2.medianBlur(mask, 5)
        mask = cv2.morphologyEx(mask, cv2.MORPH_CLOSE, np.ones((9, 9), np.uint8))
        mask = cv2.morphologyEx(mask, cv2.MORPH_OPEN, np.ones((7, 7), np.uint8))
        n, _, stats, _ = cv2.connectedComponentsWithStats(mask, connectivity=8)
        for i in range(1, n):
            x, y, bw, bh, area = [int(v) for v in stats[i]]
            if area < 400:
                continue
            for box in split_merged(mask, (x, y, bw, bh)):
                bx, by, bw2, bh2 = clamp_box(box, w, h)
                if bw2 * bh2 >= 0.5 * w * h:
                    continue  # the footage itself turning on, not a pop-in layer
                if bh2 < h * 0.03 or bw2 / max(bh2, 1) > 6.5:
                    continue  # thin text-like strip, handled by text_words.py
                if any(box_iou((bx, by, bw2, bh2), tb) > 0.6 for tb in text_boxes):
                    continue
                tiles.append({
                    "pop_frame": int(value),
                    "box": [bx, by, bw2, bh2],
                    "area": int(bw2 * bh2),
                    "edge": edge_flags(bx, by, bw2, bh2, w, h),
                })
    return reading_order(tiles)


def edge_flags(x: int, y: int, w: int, h: int, W: int, H: int) -> List[str]:
    flags = []
    if x <= 1:
        flags.append("left")
    if y <= 1:
        flags.append("top")
    if x + w >= W - 1:
        flags.append("right")
    if y + h >= H - 1:
        flags.append("bottom")
    return flags


def normalise_tilt(rect: Tuple[Tuple[float, float], Tuple[float, float], float]) -> Tuple[int, int, float, Tuple[int, int]]:
    (cx, cy), (rw, rh), angle = rect
    if rw < rh:
        rw, rh, angle = rh, rw, angle + 90.0
    tilt = ((angle + 45.0) % 90.0) - 45.0
    return int(round(rw)), int(round(rh)), round(float(tilt), 2), (int(round(cx)), int(round(cy)))


def diff_events(frames: List[Path], w: int, h: int, text_boxes: List[Sequence[float]],
                threshold: int = 28) -> List[Dict[str, Any]]:
    events: List[Dict[str, Any]] = []
    prev = None
    for i, path in enumerate(frames):
        g = grey(imread(path))
        g = cv2.GaussianBlur(g, (3, 3), 0)
        if prev is None:
            prev = g
            continue
        d = cv2.absdiff(g, prev)
        mask = (d > threshold).astype(np.uint8) * 255
        mask = cv2.morphologyEx(mask, cv2.MORPH_CLOSE, np.ones((5, 5), np.uint8))
        mask = cv2.morphologyEx(mask, cv2.MORPH_OPEN, np.ones((5, 5), np.uint8))
        n, _, stats, _ = cv2.connectedComponentsWithStats(mask, connectivity=8)
        for j in range(1, n):
            x, y, bw, bh, area = [int(v) for v in stats[j]]
            if area < 300:
                continue
            bx, by, bw, bh = clamp_box((x, y, bw, bh), w, h)
            if any(box_iou((bx, by, bw, bh), tb) > 0.75 for tb in text_boxes):
                continue
            comp = (mask[by:by + bh, bx:bx + bw] > 0).astype(np.uint8)
            pts = cv2.findNonZero(comp)
            if pts is None or len(pts) < 20:
                continue
            rect = cv2.minAreaRect((pts + np.array([[bx, by]])).astype(np.int32))
            rw, rh, tilt, (cx, cy) = normalise_tilt(rect)
            if rw < 10 or rh < 10:
                continue
            events.append({
                "frame": i,
                "centre": [cx, cy],
                "size": [rw, rh],
                "tilt_deg": tilt,
                "area": int(area),
            })
        prev = g
    return events


def reconstruct_edges(tiles: List[Dict[str, Any]], w: int, h: int) -> None:
    known: List[Tuple[int, int]] = [(t["box"][2], t["box"][3]) for t in tiles if not t["edge"]]
    for t in tiles:
        if not t["edge"]:
            t["uncertainty_px"] = 0
            t["centre_estimate"] = [t["box"][0] + t["box"][2] // 2, t["box"][1] + t["box"][3] // 2]
            continue
        size = (t["box"][2], t["box"][3])
        match = None
        for (kw, kh) in known:
            if abs(kw - size[0]) <= max(6, kw * 0.08) and abs(kh - size[1]) <= max(6, kh * 0.08):
                match = (kw, kh)
                break
        tw, th = match or size
        x, y, bw, bh = t["box"]
        cx = tw // 2 if "left" in t["edge"] else (w - tw // 2 if "right" in t["edge"] else x + bw // 2)
        cy = th // 2 if "top" in t["edge"] else (h - th // 2 if "bottom" in t["edge"] else y + bh // 2)
        t["centre_estimate"] = [int(cx), int(cy)]
        t["estimated_full_size"] = [int(tw), int(th)]
        t["uncertainty_px"] = 10
        t["note"] = "touches frame edge; centre reconstructed from the visible side (assumes the layer continues off-frame)"


def main() -> int:
    utf8()
    ap = argparse.ArgumentParser(description="Map pop-in tiles and frame-diff motion events.")
    ap.add_argument("--workdir", required=True)
    args = ap.parse_args()
    work = need_dir(args.workdir)
    frames = frame_paths(work / "frames")
    if not frames:
        raise SystemExit("[forensics] no frames found; run probe_segment.py first")

    words = read_json(work / "text_words.json", {}) or {}
    text_boxes = [w["ink_box"] for w in words.get("words", []) if w.get("ink_box")]

    first_frame = imread(frames[0])
    first_nonblack_ratio = float((grey(first_frame) > NONBLACK_LEVEL).mean())
    black_intro = first_nonblack_ratio < 0.10

    if black_intro:
        onset, (w, h) = first_nonblack_map(frames)
        tiles = collect_tiles(onset, w, h, text_boxes)
        reconstruct_edges(tiles, w, h)
    else:
        w, h = first_frame.shape[1], first_frame.shape[0]
        tiles = []
    events = diff_events(frames, w, h, text_boxes)

    payload = {
        "frame_size": [w, h],
        "nonblack_threshold": NONBLACK_LEVEL,
        "tiles": tiles,
        "tile_count": len(tiles),
        "black_intro": bool(black_intro),
        "first_frame_nonblack_ratio": round(first_nonblack_ratio, 4),
        "diff_events": events,
        "diff_event_count": len(events),
        "notes": [
            "The pop-in map needs a black background at frame 0; it is skipped on bright starts.",
            "pop_frame is the 0-based first frame where the region is non-black (gray > 14).",
            "tilt is normalised into (-45, 45] degrees; positive = clockwise.",
            "boxes touching a frame edge carry uncertainty_px=10 and a reconstructed centre.",
        ],
    }
    write_json(work / "appear_map.json", payload)
    print(f"[forensics] pop-in tiles: {len(tiles)}; diff events: {len(events)}")
    for t in tiles[:12]:
        print(f"  pop f{t['pop_frame']:>4}  box {t['box']}  edge={t['edge'] or 'none'}  "
              f"unc=±{t.get('uncertainty_px', 0)}px")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
