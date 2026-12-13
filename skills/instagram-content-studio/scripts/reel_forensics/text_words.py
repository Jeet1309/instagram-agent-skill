#!/usr/bin/env python3
"""Step 3 - word boxes, per-word onsets, colours, fitted font sizes and animation type."""

from __future__ import annotations

import argparse
from pathlib import Path
from typing import Any, Dict, List, Sequence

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
    imread,
    need_dir,
    read_json,
    utf8,
    write_json,
)

WHITE_MIN_CHANNEL = 225
ACCENT_MIN_SAT = 120
ACCENT_MIN_VAL = 90
GROUP_MIN_PIXELS = 120
GROUP_MIN_FRAMES = 3
NEW_PIXEL_RATIO = 0.45
SUSTAIN_RATIO = 0.50
SUSTAIN_WINDOW = 4


def white_mask(img: np.ndarray) -> np.ndarray:
    return (img.min(axis=2) >= WHITE_MIN_CHANNEL).astype(np.uint8)


def accent_mask(img: np.ndarray) -> np.ndarray:
    hsv = cv2.cvtColor(img, cv2.COLOR_BGR2HSV)
    s, v = hsv[:, :, 1], hsv[:, :, 2]
    return ((s >= ACCENT_MIN_SAT) & (v >= ACCENT_MIN_VAL)).astype(np.uint8)


def groups_from_counts(counts: List[int], min_pixels: int = GROUP_MIN_PIXELS,
                       gap: int = 2, min_len: int = GROUP_MIN_FRAMES) -> List[tuple[int, int]]:
    idx = [i for i, c in enumerate(counts) if c >= min_pixels]
    if not idx:
        return []
    groups: List[tuple[int, int]] = []
    start = prev = idx[0]
    for i in idx[1:]:
        if i - prev <= gap + 1:
            prev = i
        else:
            if prev - start + 1 >= min_len:
                groups.append((start, prev))
            start = prev = i
    if prev - start + 1 >= min_len:
        groups.append((start, prev))
    return groups


def group_final_shape(masks: Dict[int, np.ndarray], start: int, end: int) -> np.ndarray:
    frames = [f for f in range(max(start, end - 5), end + 1) if f in masks]
    if not frames:
        return np.zeros_like(next(iter(masks.values())))
    out = masks[frames[0]].copy()
    for f in frames[1:]:
        out = cv2.bitwise_and(out, masks[f])
    return out


def word_components(shape: np.ndarray, h: int) -> List[Sequence[int]]:
    dil = cv2.dilate(shape * 255, np.ones((5, 9), np.uint8))  # join letters horizontally
    n, _, stats, _ = cv2.connectedComponentsWithStats(dil, connectivity=8)
    boxes = []
    for i in range(1, n):
        x, y, w, bh, area = [int(v) for v in stats[i]]
        if bh < max(6, int(h * 0.018)) or area < 250:
            continue
        if w / max(bh, 1) < 1.1:
            continue
        boxes.append((x, y, w, bh))
    return boxes


def onset_for(wordmask: np.ndarray, masks: Dict[int, np.ndarray], start: int, end: int) -> tuple[int, float, float]:
    total = float(wordmask.sum()) or 1.0
    for f in range(max(0, start - 4), end + 1):
        cur = masks.get(f)
        prev = masks.get(f - 1)
        if cur is None:
            continue
        newly = cv2.bitwise_and(cur, cv2.bitwise_not(prev if prev is not None else np.zeros_like(cur)))
        newly = cv2.bitwise_and(newly, wordmask)
        new_ratio = float(newly.sum()) / total
        future = [masks[k] for k in range(f, min(f + SUSTAIN_WINDOW, end + 1)) if k in masks]
        if not future:
            continue
        stays = float(np.median([
            float(cv2.bitwise_and(m, wordmask).sum()) / total for m in future
        ]))
        if new_ratio >= NEW_PIXEL_RATIO and stays >= SUSTAIN_RATIO:
            return f, round(new_ratio, 3), round(stays, 3)

    first = masks.get(start)
    if first is not None:
        cover = float(cv2.bitwise_and(first, wordmask).sum()) / total
        if cover >= 0.50:
            return start, round(cover, 3), round(cover, 3)
    return -1, 0.0, 0.0


def animation_type(wordmask: np.ndarray, masks: Dict[int, np.ndarray], onset: int, end: int,
                   final_count: float) -> tuple[str, Dict[str, float]]:
    series = []
    centroids = []
    for f in range(max(0, onset - 2), min(end + 3, max(masks) + 1)):
        m = masks.get(f)
        if m is None:
            continue
        inside = cv2.bitwise_and(m, wordmask)
        cnt = float(inside.sum())
        series.append(cnt)
        ys, xs = np.nonzero(inside)
        centroids.append((float(xs.mean()), float(ys.mean())) if len(xs) else (0.0, 0.0))
    if len(series) < 2:
        return "static", {"frames": len(series)}
    jumps = [series[i + 1] - series[i] for i in range(len(series) - 1)]
    max_jump = max(jumps) if jumps else 0.0
    shift = 0.0
    if centroids:
        valid = [c for c in centroids if c != (0.0, 0.0)]
        if len(valid) > 1:
            shift = max(abs(valid[-1][0] - valid[0][0]), abs(valid[-1][1] - valid[0][1]))
    if final_count > 0 and max_jump >= final_count * 0.55:
        return "pop", {"max_one_frame_jump": round(max_jump, 1), "final_pixels": round(final_count, 1)}
    rising = sum(1 for j in jumps if j > 0)
    if shift >= 3.0:
        return "slide", {"centroid_shift_px": round(shift, 2)}
    if rising >= 2:
        return "fade", {"rising_frames": rising}
    return "static", {"frames": len(series)}


def colour_name(bgr: Sequence[float]) -> str:
    b, g, r = [float(v) for v in bgr]
    if max(b, g, r) < 40:
        return "black"
    if min(b, g, r) > 200:
        return "white"
    if r >= g and r >= b:
        return "red" if g < 140 else ("orange" if g < 200 and b < 120 else "yellow")
    if g >= r and g >= b:
        return "green"
    if b >= r and b >= g:
        return "blue"
    return "colour"


def ocr_text(img: np.ndarray, box: Sequence[int]) -> tuple[str, str]:
    """Optional OCR. Installs pytesseract only when this step is asked for."""
    try:
        rep = ensure(["pytesseract"], optional=True)
    except Exception:
        return "", "pytesseract install failed"
    if "pytesseract" in rep.get("unavailable", []):
        return "", "pytesseract unavailable"
    try:
        import pytesseract  # type: ignore

        x, y, w, h = box
        crop = img[max(0, y - 2):y + h + 2, max(0, x - 2):x + w + 2]
        up = cv2.resize(crop, None, fx=3, fy=3, interpolation=cv2.INTER_CUBIC)
        text = pytesseract.image_to_string(up, config="--psm 7").strip()
        return text, "pytesseract"
    except Exception as exc:
        return "", f"pytesseract unavailable ({type(exc).__name__})"


def montage(frames: List[Path], onset: int, box: Sequence[int], out: Path, top: int = 2, bottom: int = 3) -> str | None:
    imgs = []
    for f in range(max(0, onset - top), min(len(frames), onset + bottom + 1)):
        img = imread(frames[f])
        h, w = img.shape[:2]
        x, y, bw, bh = clamp_box((box[0] - bw_pad(box), box[1] - bh_pad(box),
                                  box[2] + 2 * bw_pad(box), box[3] + 2 * bh_pad(box)), w, h)
        crop = cv2.resize(img[y:y + bh, x:x + bw], None, fx=2, fy=2, interpolation=cv2.INTER_NEAREST)
        crop = cv2.copyMakeBorder(crop, 18, 2, 2, 2, cv2.BORDER_CONSTANT, value=(20, 20, 20))
        cv2.putText(crop, f"f{f}", (5, 14), cv2.FONT_HERSHEY_SIMPLEX, 0.45,
                    (255, 255, 255) if f == onset else (160, 160, 160), 1, cv2.LINE_AA)
        imgs.append(crop)
    if not imgs:
        return None
    hmax = max(i.shape[0] for i in imgs)
    imgs = [cv2.copyMakeBorder(i, 0, hmax - i.shape[0], 0, 0, cv2.BORDER_CONSTANT, value=(0, 0, 0)) for i in imgs]
    out.parent.mkdir(parents=True, exist_ok=True)
    cv2.imwrite(str(out), np.hstack(imgs))
    return str(out)


def bw_pad(box: Sequence[int]) -> int:
    return max(6, int(box[2] * 0.12))


def bh_pad(box: Sequence[int]) -> int:
    return max(6, int(box[3] * 0.35))


def main() -> int:
    utf8()
    ap = argparse.ArgumentParser(description="Extract word boxes, onsets, colours and font sizes.")
    ap.add_argument("--workdir", required=True)
    ap.add_argument("--ocr", action="store_true", help="Also read the strings (installs pytesseract if needed).")
    args = ap.parse_args()

    work = need_dir(args.workdir)
    frames = frame_paths(work / "frames")
    if not frames:
        raise SystemExit("[forensics] no frames found; run probe_segment.py first")

    sample = imread(frames[0])
    h, w = sample.shape[:2]
    white_counts: List[int] = []
    accent_counts: List[int] = []
    for p in frames:
        img = imread(p)
        white_counts.append(int(white_mask(img).sum()))
        accent_counts.append(int(accent_mask(img).sum()))

    tiles = (read_json(work / "appear_map.json", {}) or {}).get("tiles", [])
    probe = read_json(work / "probe.json", {}) or {}
    cut_frames = set(probe.get("cuts", {}).get("coarse_t0_25", [])) | set(probe.get("cuts", {}).get("fine_t0_08", []))
    words: List[Dict[str, Any]] = []
    downgrade_notes: List[str] = []

    def on_tile(box: Sequence[int]) -> bool:
        x, y, bw, bh = box
        for t in tiles:
            tx, ty, tw, th = t["box"]
            ix0, iy0 = max(x, tx), max(y, ty)
            ix1, iy1 = min(x + bw, tx + tw), min(y + bh, ty + th)
            inter = max(0, ix1 - ix0) * max(0, iy1 - iy0)
            if inter > 0.30 * max(1, bw * bh):
                return True
        return False

    def process(kind: str, counts: List[int], mask_fn) -> None:
        for gi, (start, end) in enumerate(groups_from_counts(counts)):
            masks = {f: mask_fn(imread(frames[f])) for f in range(max(0, start - 6), min(len(frames), end + 7))}
            final = group_final_shape(masks, start, end)
            if final.sum() < GROUP_MIN_PIXELS:
                continue
            for comp in word_components(final, h):
                x, y, bw, bh = clamp_box(comp, w, h)
                if on_tile((x, y, bw, bh)):
                    continue
                wordmask = np.zeros_like(final)
                wordmask[y:y + bh, x:x + bw] = final[y:y + bh, x:x + bw]
                final_count = float(wordmask.sum())
                if final_count < 40:
                    continue
                onset, new_ratio, stays = onset_for(wordmask, masks, start, end)
                if onset < 0:
                    continue
                fill = final_count / float(max(1, bw * bh))
                aspect = bw / float(max(1, bh))
                if not (0.05 <= fill <= 0.55):
                    continue
                if not (1.3 <= aspect <= 12.0):
                    continue
                if bh > 0.16 * h or bh < max(10.0, 0.022 * h):
                    continue
                if bw < 1.6 * bh:
                    continue
                if any(abs(onset - c) <= 1 for c in cut_frames) and (aspect < 2.0 or fill > 0.45):
                    continue
                anim, anim_detail = animation_type(wordmask, masks, onset, end, final_count)
                if kind == "accent":
                    if anim == "static":
                        continue
                    fut = [masks[k] for k in range(onset, min(max(masks) + 1, onset + 8)) if k in masks]
                    if fut:
                        stab = float(np.median([float(cv2.bitwise_and(m, wordmask).sum()) / max(1.0, final_count)
                                                for m in fut]))
                        if stab < 0.75:
                            continue
                region = imread(frames[min(onset, len(frames) - 1)])[y:y + bh, x:x + bw]
                hsv = cv2.cvtColor(region, cv2.COLOR_BGR2HSV)
                sat = hsv[:, :, 1] >= ACCENT_MIN_SAT
                if kind == "accent" and sat.any():
                    bgr = np.median(region[sat], axis=0)
                else:
                    bgr = np.array([255.0, 255.0, 255.0])
                text, ocr_src = ("", "not requested")
                if args.ocr:
                    text, ocr_src = ocr_text(imread(frames[min(onset, len(frames) - 1)]), (x, y, bw, bh))
                    if ocr_src.startswith("pytesseract unavailable"):
                        downgrade_notes.append(ocr_src)
                n_chars = len(text.replace(" ", ""))
                if n_chars >= 2:
                    font_px = bw / (0.58 * n_chars)
                    method = "ink-width fitted to OCR string"
                else:
                    font_px = bh / 0.72
                    method = "ink-height (no OCR string)"
                word = {
                    "id": f"word_{len(words) + 1:02d}",
                    "text": text,
                    "ocr_source": ocr_src,
                    "kind": kind,
                    "onset_frame": int(onset),
                    "onset_ratio_new": new_ratio,
                    "onset_sustained": stays,
                    "ink_box": [x, y, bw, bh],
                    "colour_rgb": [int(bgr[2]), int(bgr[1]), int(bgr[0])],
                    "colour_name": colour_name(bgr),
                    "font_size_px": round(float(font_px), 1),
                    "font_size_method": method,
                    "animation": anim,
                    "animation_detail": anim_detail,
                    "confidence": round(min(1.0, 0.55 + new_ratio * 0.3 + stays * 0.15), 2),
                }
                word["montage"] = montage(frames, int(onset), (x, y, bw, bh),
                                          work / "montage" / f"{word['id']}.png")
                words.append(word)

    process("white", white_counts, white_mask)
    process("accent", accent_counts, accent_mask)

    # Drop accent duplicates that overlap a white word (same glyphs counted twice).
    kept: List[Dict[str, Any]] = []
    for wd in words:
        if wd["kind"] == "accent" and any(
            k["kind"] == "white" and box_iou(wd["ink_box"], k["ink_box"]) > 0.55 for k in words
        ):
            continue
        kept.append(wd)
    for i, wd in enumerate(kept, 1):
        wd["id"] = f"word_{i:02d}"

    kept.sort(key=lambda d: (d["onset_frame"], d["ink_box"][1], d["ink_box"][0]))
    for i, wd in enumerate(kept, 1):
        wd["id"] = f"word_{i:02d}"

    payload = {
        "words": kept,
        "word_count": len(kept),
        "params": {
            "white_min_channel": WHITE_MIN_CHANNEL,
            "accent_min_sat": ACCENT_MIN_SAT,
            "new_pixel_ratio": NEW_PIXEL_RATIO,
            "sustain_ratio": SUSTAIN_RATIO,
            "sustain_window": SUSTAIN_WINDOW,
        },
        "downgrades": sorted(set(downgrade_notes)),
        "notes": [
            "Onset uses newly-white pixel mass from the group's final shape, not a raw global threshold.",
            "Stricter >90% sustained rules mistime words; 50% over 4 frames is the calibrated rule here.",
            "Font size varies per word; check the montage crops before trusting a value.",
        ],
    }
    write_json(work / "text_words.json", payload)

    print(f"[forensics] words: {len(kept)}")
    for wd in kept[:12]:
        print(f"  {wd['id']} f{wd['onset_frame']:>4} ink{wd['ink_box']} {wd['colour_name']:<6} "
              f"{wd['font_size_px']:>5.1f}px {wd['animation']:<6} '{wd['text'][:24]}'")
    if kept:
        print(f"[forensics] verify the onset crops in {work / 'montage'}")
    for note in payload["downgrades"]:
        print(f"[forensics] downgrade: {note}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
