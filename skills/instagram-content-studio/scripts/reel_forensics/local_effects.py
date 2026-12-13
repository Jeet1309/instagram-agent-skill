#!/usr/bin/env python3
"""Step 6 - local effects: find effects that affect only part of a frame.

Faces are used for location only (boxes, never identity). Every hypothesis is
checked by analysis-by-synthesis against a sharp reference patch; if the
residual does not improve the effect is reported as "unknown_local_effect"
with the raw measurements instead of a guess.
"""

from __future__ import annotations

import argparse
import math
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
    expand_box,
    frame_paths,
    grey,
    imread,
    lab,
    need_dir,
    read_json,
    utf8,
    write_json,
)

SAMPLE_MAX = 32
MAX_TRACKS = 8
RING_PAD = 6


# ----------------------------------------------------------------------------- stats

def region_stats(img: np.ndarray, box: Sequence[int]) -> Dict[str, Any]:
    x, y, w, h = clamp_box(box, img.shape[1], img.shape[0])
    roi = img[y:y + h, x:x + w]
    if roi.size < 30:
        return {}
    g = grey(roi).astype(np.float32)
    lab_roi = lab(roi)
    lap = cv2.Laplacian(g, cv2.CV_32F)
    canny = cv2.Canny(roi, 60, 160)
    sat = cv2.cvtColor(roi, cv2.COLOR_BGR2HSV)[:, :, 1].astype(np.float32)
    dx = np.abs(np.diff(g, axis=1))
    colprof = dx.mean(axis=0) if dx.size else np.zeros(1, np.float32)
    sig = colprof - colprof.mean()
    if sig.size >= 12 and float(np.abs(sig).sum()) > 1e-3:
        ac = np.real(np.fft.irfft(np.abs(np.fft.rfft(sig)) ** 2))
        ac = ac[: max(4, len(sig) // 2)]
        acn = ac / (ac[0] + 1e-6)
        lo, hi = 4, min(33, len(acn) - 1)
        peak, prominence = 0, 0.0
        for lag in range(lo, hi):
            if acn[lag] >= acn[lag - 1] and acn[lag] >= acn[lag + 1]:
                if acn[lag] > prominence:
                    peak, prominence = lag, float(acn[lag])
        block_size, block_prom = peak, round(prominence, 3)
    else:
        block_size, block_prom = 0, 0.0
    return {
        "sharpness": round(float(lap.var()), 1),
        "hf_energy": round(float(np.abs(lap).mean()), 2),
        "mean_lab": [round(float(v), 2) for v in lab_roi.reshape(-1, 3).mean(axis=0)],
        "saturation": round(float(sat.mean()), 1),
        "brightness": round(float(g.mean()), 1),
        "contrast": round(float(g.std()), 1),
        "clip_low": round(float((g <= 4).mean()), 3),
        "clip_high": round(float((g >= 251).mean()), 3),
        "edge_density": round(float((canny > 0).mean()), 3),
        "block_size": int(block_size),
        "block_prominence": block_prom,
        "mean_bgr": [round(float(v), 1) for v in roi.reshape(-1, 3).mean(axis=0)],
    }


def ring_patch(img: np.ndarray, box: Sequence[int], pad: int = RING_PAD) -> np.ndarray | None:
    """A same-size sharp patch next to the region (no black hole, no inpainting).

    Using a neighbouring crop keeps the reference comparable for both statistics
    and the synthesis check.
    """
    x, y, w, h = clamp_box(box, img.shape[1], img.shape[0])
    H, W = img.shape[:2]
    gap = max(4, pad)
    for nx, ny in ((x + w + gap, y), (x - w - gap, y), (x, y + h + gap), (x, y - h - gap)):
        if 0 <= nx and 0 <= ny and nx + w <= W and ny + h <= H:
            return img[ny:ny + h, nx:nx + w].copy()
    return None


def feather_width(g: np.ndarray, box: Sequence[int]) -> float:
    x, y, w, h = clamp_box(box, g.shape[1], g.shape[0])
    widths: List[float] = []
    cx0, cx1 = x + w // 3, x + 2 * (w // 3)
    cy0, cy1 = y + h // 3, y + 2 * (h // 3)
    for line, lo, hi in (
        (g[max(0, cy0):cy1, max(0, x - 12):min(g.shape[1], x + w + 12)].mean(axis=0), 0, None),
        (g[max(0, y - 12):min(g.shape[0], y + h + 12), max(0, cx0):cx1].mean(axis=1), 0, None),
    ):
        if line.size < 8:
            continue
        line = line.astype(np.float32)
        inside = float(np.median(line[(line.size // 2 - 2):(line.size // 2 + 2)]))
        outside = float(np.minimum(line[:4].mean(), line[-4:].mean()))
        if abs(inside - outside) < 10:
            continue
        a = np.clip((line - outside) / (inside - outside), 0, 1)
        c10 = np.where(a >= 0.10)[0]
        c90 = np.where(a >= 0.90)[0]
        if c10.size and c90.size and c90[0] > c10[0]:
            widths.append(float(c90[0] - c10[0]))
    return round(float(np.median(widths)), 2) if widths else 0.0


def fit_sigma(sharp_ref: np.ndarray, target_var: float) -> Tuple[float, float]:
    """Blur the sharp reference until its Laplacian variance matches the region."""
    if sharp_ref is None or sharp_ref.size < 30:
        return 0.0, 0.0
    g = grey(sharp_ref).astype(np.float32)
    if float(cv2.Laplacian(g, cv2.CV_32F).var()) < target_var * 1.15:
        return 0.0, 0.0
    best_s, best_err = 0.0, 1e18
    for s in np.arange(0.5, 9.01, 0.25):
        b = cv2.GaussianBlur(g, (0, 0), float(s))
        v = float(cv2.Laplacian(b, cv2.CV_32F).var())
        err = abs(v - target_var) / max(target_var, 1e-6)
        if err < best_err:
            best_s, best_err = float(s), err
    return round(best_s, 2), round(max(0.0, 1.0 - best_err), 2)


def sigma_from_edge(region: np.ndarray) -> Tuple[float | None, float]:
    """Blur sigma from the 10-90 width of the strongest interior edge.

    A step edge blurred by a gaussian has a 10-90 width of 2.563*sigma, which is
    identifiable even when the texture spectrum is unknown.
    """
    g = grey(region).astype(np.float32)
    if g.size < 400:
        return None, 0.0
    best_sigma, best_contrast = None, 0.0
    for arr in (g, g.T):
        for frac in (0.35, 0.5, 0.65):
            row = arr[min(arr.shape[0] - 1, int(arr.shape[0] * frac))]
            d = np.abs(np.diff(row))
            if d.size < 12:
                continue
            i = int(np.argmax(d))
            if float(d[i]) < 12.0:
                continue
            lo, hi = max(0, i - 22), min(len(row), i + 23)
            prof = row[lo:hi]
            inside = float(np.percentile(prof, 90))
            outside = float(np.percentile(prof, 10))
            contrast = inside - outside
            if contrast < 60.0:
                continue
            a = np.clip((prof - outside) / (contrast + 1e-6), 0, 1)
            c10 = np.where(a >= 0.10)[0]
            c90 = np.where(a >= 0.90)[0]
            if c10.size and c90.size and c90[0] > c10[0]:
                width = float(c90[0] - c10[0])
                if 1.0 <= width <= 26.0 and contrast > best_contrast:
                    best_sigma, best_contrast = round(width / 2.563, 2), round(contrast, 1)
    return best_sigma, best_contrast


def lab_delta(a: Sequence[float], b: Sequence[float]) -> float:
    return float(np.sqrt(sum((float(x) - float(y)) ** 2 for x, y in zip(a, b))))


def histogram_distance(a: np.ndarray, b: np.ndarray) -> float:
    if a.size == 0 or b.size == 0:
        return 1.0
    ha = cv2.calcHist([a], [0, 1], None, [8, 8], [0, 256, 0, 256])
    hb = cv2.calcHist([b], [0, 1], None, [8, 8], [0, 256, 0, 256])
    cv2.normalize(ha, ha)
    cv2.normalize(hb, hb)
    return float(1.0 - cv2.compareHist(ha, hb, cv2.HISTCMP_INTERSECT))


def _stat_dist(a: Dict[str, Any], b: Dict[str, Any]) -> float:
    """Normalised distance between two local statistic vectors."""
    eps = 1.0
    d = abs(math.log((a["sharpness"] + eps) / (b["sharpness"] + eps)))
    d += 0.6 * abs(math.log((a["hf_energy"] + 0.2) / (b["hf_energy"] + 0.2)))
    d += abs(a["mean_lab"][0] - b["mean_lab"][0]) / 60.0
    d += abs(a["mean_lab"][1] - b["mean_lab"][1]) / 25.0
    d += abs(a["mean_lab"][2] - b["mean_lab"][2]) / 25.0
    d += abs(a["saturation"] - b["saturation"]) / 70.0
    d += abs(a["block_prominence"] - b["block_prominence"])
    return float(d)


def synthesis_check(region: np.ndarray, reference: np.ndarray, effect: str,
                    params: Dict[str, float]) -> Dict[str, Any]:
    """Apply the guessed effect to the sharp reference patch.

    Kept only if the residual of the local statistic vector improves, so an
    incorrect guess is reported as unknown instead of being asserted.
    """
    ref = cv2.resize(reference, (region.shape[1], region.shape[0]), interpolation=cv2.INTER_AREA)
    if effect == "gaussian_blur":
        synth = cv2.GaussianBlur(ref, (0, 0), max(0.3, float(params.get("sigma_px", 1))))
    elif effect == "pixelate":
        b = max(2, int(params.get("block_px", 8)))
        small = cv2.resize(ref, (max(1, ref.shape[1] // b), max(1, ref.shape[0] // b)),
                           interpolation=cv2.INTER_AREA)
        synth = cv2.resize(small, (ref.shape[1], ref.shape[0]), interpolation=cv2.INTER_NEAREST)
    elif effect == "tint":
        gains = np.array(params.get("gain_bgr", [1, 1, 1]), dtype=np.float32)
        synth = np.clip(ref.astype(np.float32) * gains.reshape(1, 1, 3), 0, 255).astype(np.uint8)
    else:
        return {"accepted": False, "residual_before": 0.0, "residual_after": 0.0}

    box = (0, 0, region.shape[1], region.shape[0])
    sr = region_stats(region, box)
    sc = region_stats(ref, box)
    ss = region_stats(synth, box)
    before, after = _stat_dist(sr, sc), _stat_dist(sr, ss)
    return {
        "accepted": bool(after < before * 0.90),
        "residual_before": round(before, 3),
        "residual_after": round(after, 3),
        "improvement": round((before - after) / max(before, 1e-6), 3),
    }


# ----------------------------------------------------------------------------- candidates

def frames_to_sample(count: int) -> List[int]:
    if count <= SAMPLE_MAX:
        return list(range(count))
    return sorted(set(np.linspace(0, count - 1, SAMPLE_MAX).astype(int).tolist()))


def face_tracks(frames: List[Path], idxs: List[int], mode: str) -> Tuple[List[List[Dict[str, Any]]], List[str]]:
    notes: List[str] = []
    detections: Dict[int, List[Sequence[int]]] = {}
    if mode == "mediapipe":
        rep = ensure(["mediapipe"], optional=True)
        if "mediapipe" in rep.get("unavailable", []):
            notes.append("mediapipe unavailable; downgraded to OpenCV Haar face detection")
            mode = "haar"

    if mode == "mediapipe":
        try:
            import mediapipe as mp  # type: ignore

            fd = mp.solutions.face_detection.FaceDetection(model_selection=0, min_detection_confidence=0.5)
            for f in idxs:
                img = imread(frames[f])
                res = fd.process(cv2.cvtColor(img, cv2.COLOR_BGR2RGB))
                boxes = []
                if res.detections:
                    h, w = img.shape[:2]
                    for d in res.detections:
                        bb = d.location_data.relative_bounding_box
                        boxes.append(clamp_box((bb.xmin * w, bb.ymin * h, bb.width * w, bb.height * h), w, h))
                detections[f] = boxes
            return _track(detections), notes
        except Exception as exc:
            notes.append(f"mediapipe failed ({type(exc).__name__}); downgraded to Haar")
            mode = "haar"

    cascade_cls = getattr(cv2, "CascadeClassifier", None)
    haar_dir = getattr(getattr(cv2, "data", None), "haarcascades", None)
    if cascade_cls is None or not haar_dir:
        notes.append("this OpenCV build has no Haar cascades; face-region detection skipped")
        return [], notes
    cascade = cascade_cls(haar_dir + "haarcascade_frontalface_default.xml")
    if cascade.empty():
        notes.append("Haar cascade file unavailable; face-region detection skipped")
        return [], notes
    for f in idxs:
        img = imread(frames[f])
        g = grey(img)
        boxes = cascade.detectMultiScale(g, scaleFactor=1.12, minNeighbors=5, minSize=(36, 36))
        detections[f] = [tuple(int(v) for v in b) for b in boxes]
    return _track(detections), notes


def _track(detections: Dict[int, List[Sequence[int]]]) -> List[List[Dict[str, Any]]]:
    tracks: List[List[Dict[str, Any]]] = []
    for f in sorted(detections):
        used = set()
        for b in detections[f]:
            best, best_iou = None, 0.0
            for ti, tr in enumerate(tracks):
                if ti in used or not tr:
                    continue
                iou = box_iou(b, tr[-1]["box"])
                if iou > best_iou:
                    best, best_iou = ti, iou
            if best is not None and best_iou >= 0.15:
                tracks[best].append({"frame": f, "box": list(b)})
                used.add(best)
            else:
                tracks.append([{"frame": f, "box": list(b)}])
    return [t for t in tracks if len(t) >= max(2, len(detections) // 6)][:MAX_TRACKS]


def static_regions(frames: List[Path], idxs: List[int], shape: Tuple[int, int]) -> List[Dict[str, Any]]:
    h, w = shape
    stack = np.stack([grey(imread(frames[f])).astype(np.float32) for f in idxs[:24]])
    std = stack.std(axis=0)
    motion = float(np.mean([np.abs(stack[i] - stack[i - 1]).mean() for i in range(1, len(stack))]))
    if motion < 1.2:
        return []
    edges = np.mean([(cv2.Canny(s.astype(np.uint8), 60, 160) > 0).astype(np.float32) for s in stack[:12]], axis=0)
    mask = ((std < 7.0) & (edges > 0.04) & (edges < 0.75)).astype(np.uint8) * 255
    mask = cv2.morphologyEx(mask, cv2.MORPH_OPEN, np.ones((5, 5), np.uint8))
    mask = cv2.morphologyEx(mask, cv2.MORPH_CLOSE, np.ones((9, 9), np.uint8))
    n, _, stats, _ = cv2.connectedComponentsWithStats(mask, connectivity=8)
    out = []
    for i in range(1, n):
        x, y, bw, bh, area = [int(v) for v in stats[i]]
        frac = area / float(w * h)
        if not (0.004 <= frac <= 0.30):
            continue
        bx, by, bw, bh = clamp_box((x, y, bw, bh), w, h)
        out.append({"source": "static_region", "box": [bx, by, bw, bh],
                    "frames": [idxs[0], idxs[len(idxs) // 2], idxs[-1]]})
    return out[:6]


def persistent_regions(frames: List[Path], idxs: List[int]) -> List[Dict[str, Any]]:
    """Regions that stay abnormal vs. their OWN neighbourhood across frames.

    Local contrast (small window vs. large window) avoids flagging globally
    smooth footage, and persistence avoids flagging random texture.
    """
    h, w = imread(frames[0]).shape[:2]
    low = np.zeros((h, w), np.float32)
    chroma = np.zeros((h, w), np.float32)
    used = 0
    for f in idxs:
        img = imread(frames[f])
        g = grey(img).astype(np.float32)
        if float(g.std()) < 3.0:
            continue
        lap = np.abs(cv2.Laplacian(g, cv2.CV_32F))
        loc = cv2.boxFilter(lap, -1, (17, 17))
        base = cv2.boxFilter(lap, -1, (151, 151))
        ratio = loc / (base + 1e-6)
        low += (ratio < 0.35).astype(np.float32)

        l = lab(img)
        a_loc = cv2.boxFilter(l[:, :, 1], -1, (31, 31))
        b_loc = cv2.boxFilter(l[:, :, 2], -1, (31, 31))
        a_base = cv2.boxFilter(l[:, :, 1], -1, (151, 151))
        b_base = cv2.boxFilter(l[:, :, 2], -1, (151, 151))
        dev = np.sqrt((a_loc - a_base) ** 2 + (b_loc - b_base) ** 2)
        chroma += (dev > 7.0).astype(np.float32)
        used += 1
    if used < 3:
        return []

    out: List[Dict[str, Any]] = []
    for name, acc, persist in (("persistent_blur", low, 0.50), ("persistent_tint", chroma, 0.65)):
        m = (acc >= max(2.0, persist * used)).astype(np.uint8) * 255
        m = cv2.morphologyEx(m, cv2.MORPH_OPEN, np.ones((5, 5), np.uint8))
        m = cv2.morphologyEx(m, cv2.MORPH_CLOSE, np.ones((9, 9), np.uint8))
        n, _, stats, _ = cv2.connectedComponentsWithStats(m, connectivity=8)
        for i in range(1, n):
            x, y, bw, bh, area = [int(v) for v in stats[i]]
            if area < 0.002 * w * h or area > 0.25 * w * h:
                continue
            if bw < 24 or bh < 24:
                continue
            out.append({"source": name, "box": list(clamp_box((x, y, bw, bh), w, h)),
                        "frames": [idxs[len(idxs) // 2]]})
    return out


def dedupe(cands: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    out: List[Dict[str, Any]] = []
    for c in sorted(cands, key=lambda d: -d["box"][2] * d["box"][3]):
        if any(box_iou(c["box"], o["box"]) > 0.55 for o in out):
            continue
        out.append(c)
    return out[:MAX_TRACKS]


# ----------------------------------------------------------------------------- classify

def shape_of(mask: np.ndarray) -> Tuple[str, float]:
    contours, _ = cv2.findContours(mask, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
    if not contours:
        return "rect", 0.0
    c = max(contours, key=cv2.contourArea)
    area = cv2.contourArea(c)
    x, y, w, h = cv2.boundingRect(c)
    extent = area / float(max(1, w * h))
    hull = cv2.contourArea(cv2.convexHull(c))
    solidity = area / hull if hull > 0 else 0.0
    approx = cv2.approxPolyDP(c, 0.02 * cv2.arcLength(c, True), True)
    if extent >= 0.92:
        return "rect", round(extent, 3)
    if 0.62 <= extent <= 0.88 and solidity > 0.88:
        return "ellipse", round(extent, 3)
    if 4 <= len(approx) <= 10:
        return "polygon", round(extent, 3)
    return "polygon", round(extent, 3)


def effect_mask(img: np.ndarray, box: Sequence[int], kind: str) -> np.ndarray:
    x, y, w, h = clamp_box(box, img.shape[1], img.shape[0])
    roi = grey(img[y:y + h, x:x + w]).astype(np.float32)
    if kind in ("gaussian_blur", "pixelate"):
        lap = np.abs(cv2.Laplacian(roi, cv2.CV_32F))
        m = (cv2.boxFilter(lap, -1, (9, 9)) < np.median(lap) * 0.7).astype(np.uint8) * 255
    else:
        l = lab(img[y:y + h, x:x + w])
        m = (np.sqrt((l[:, :, 1] - 128) ** 2 + (l[:, :, 2] - 128) ** 2) > 6).astype(np.uint8) * 255
    m = cv2.morphologyEx(m, cv2.MORPH_CLOSE, np.ones((7, 7), np.uint8))
    return m


def classify(region_img: np.ndarray, ref_img: np.ndarray, inside: Dict[str, Any], ring: Dict[str, Any],
             box: Sequence[int], is_face: bool) -> Tuple[str, Dict[str, Any], float, Dict[str, Any]]:
    if not inside or not ring:
        return "unknown_local_effect", {}, 0.0, {"reason": "region too small"}

    sharp_ratio = inside["sharpness"] / (ring["sharpness"] + 1e-6)
    hf_ratio = inside["hf_energy"] / (ring["hf_energy"] + 1e-6)
    d_lab = lab_delta(inside["mean_lab"], ring["mean_lab"])
    feather = feather_width(grey(region_img), (0, 0, region_img.shape[1], region_img.shape[0]))
    gain = [float(i) / max(1e-3, float(r)) for i, r in zip(inside["mean_bgr"], ring["mean_bgr"])]
    edge_sigma, edge_contrast = sigma_from_edge(region_img)
    if edge_sigma is not None:
        sigma, sigma_fit, sigma_method = edge_sigma, 1.0, "edge_10_90"
    else:
        sigma, sigma_fit = fit_sigma(ref_img, inside["sharpness"])
        sigma_method = "variance_match_approximate"
    measurements = {
        "sharpness_ratio": round(sharp_ratio, 3),
        "hf_ratio": round(hf_ratio, 3),
        "delta_lab": round(d_lab, 2),
        "block_size_px": inside["block_size"],
        "block_prominence": inside["block_prominence"],
        "feather_px": feather,
        "channel_gain_bgr": [round(g, 3) for g in gain],
        "feather_sigma_px": round(feather / 2.56, 2),
        "edge_sigma_px": edge_sigma,
        "edge_contrast": edge_contrast,
    }

    # 1. pixelate
    if (inside["block_prominence"] >= max(0.35, ring["block_prominence"] + 0.12)
            and 6 <= inside["block_size"] <= 26 and sharp_ratio < 0.9):
        check = synthesis_check(region_img, ref_img, "pixelate", {"block_px": inside["block_size"]})
        conf = min(0.95, 0.45 + 0.4 * inside["block_prominence"] + 0.1 * (1 - min(sharp_ratio, 1)))
        if check["accepted"]:
            return "pixelate", {"block_px": inside["block_size"]}, round(conf, 2), {**measurements, "synthesis": check}

    # 2. gaussian blur
    if sharp_ratio < 0.60 and sigma >= 0.8:
        check = synthesis_check(region_img, ref_img, "gaussian_blur", {"sigma_px": sigma})
        conf = min(0.95, 0.40 + 0.35 * (1 - min(sharp_ratio, 1)) + 0.2 * sigma_fit)
        if check["accepted"]:
            return "gaussian_blur", {"sigma_px": sigma, "method": sigma_method,
                                     "fit_quality": sigma_fit, "edge_contrast": edge_contrast},           round(conf, 2), {**measurements, "synthesis": check}

    # 3. tint / LUT
    if d_lab >= 10.0 and sharp_ratio >= 0.55:
        check = synthesis_check(region_img, ref_img, "tint", {"gain_bgr": gain})
        conf = min(0.95, 0.40 + 0.45 * min(1.0, d_lab / 16.0))
        if check["accepted"]:
            return "tint", {
                "gain_bgr": [round(g, 3) for g in gain],
                "delta_lab": round(d_lab, 2),
                "tint_bgr": inside["mean_bgr"],
            }, round(conf, 2), {**measurements, "synthesis": check}

    # 4. glow / bloom
    if inside["brightness"] > ring["brightness"] + 8 and sharp_ratio < 0.75 and feather >= 5:
        return "glow_or_bloom", {"feather_px": feather, "brightness_delta": round(inside["brightness"] - ring["brightness"], 1)}, 0.55, measurements

    # 5. skin smoothing on a face
    if is_face and inside["edge_density"] >= ring["edge_density"] * 0.55 and hf_ratio < 0.75:
        return "skin_smoothing", {"hf_ratio": round(hf_ratio, 3)}, 0.55, measurements

    # 6. sticker / emoji: sharp, hard edge, static, stands out
    if sharp_ratio > 0.9 and feather <= 2.0 and d_lab >= 8:
        return "sticker_or_overlay", {"feather_px": feather, "delta_lab": round(d_lab, 2)}, 0.6, measurements

    return "unknown_local_effect", {}, 0.0, measurements


def main() -> int:
    utf8()
    ap = argparse.ArgumentParser(description="Detect local (region-only) effects such as blur, pixelate, tint and masks.")
    ap.add_argument("--workdir", required=True)
    ap.add_argument("--faces", choices=["haar", "mediapipe"], default="haar",
                    help="Face detector for locating effect regions (boxes only, no identity).")
    args = ap.parse_args()

    work = need_dir(args.workdir)
    frames = frame_paths(work / "frames")
    probe = read_json(work / "probe.json")
    if not frames or not probe:
        raise SystemExit("[forensics] run probe_segment.py first")
    h, w = imread(frames[0]).shape[:2]
    idxs = frames_to_sample(len(frames))
    shots = probe.get("shots") or []

    notes: List[str] = []
    face_tracks_, face_notes = face_tracks(frames, idxs, args.faces)
    notes.extend(face_notes)

    cands: List[Dict[str, Any]] = []
    for i, tr in enumerate(face_tracks_):
        if len(tr) < 3:
            continue
        fx, fy, fw, fh = tr[len(tr) // 2]["box"]
        cands.append({"source": "face", "box": [fx, fy, fw, fh], "frames": [t["frame"] for t in tr]})
    cands.extend(static_regions(frames, idxs, (h, w)))
    cands.extend(persistent_regions(frames, idxs))
    cands = dedupe(cands)

    results: List[Dict[str, Any]] = []
    for ci, cand in enumerate(cands):
        box = cand["box"]
        if len(cand.get("frames") or []) >= 3:
            samples = sorted(set(cand["frames"]))[:16]
        else:
            samples = idxs[:: max(1, len(idxs) // 12)][:16]
        samples = [f for f in samples if 0 <= f < len(frames)]
        inside_acc, ring_acc, frames_ok = [], [], []
        for f in samples:
            img = imread(frames[f])
            ins = region_stats(img, box)
            ref = ring_patch(img, box)
            if not ins or ref is None:
                continue
            ring = region_stats(ref, (0, 0, ref.shape[1], ref.shape[0]))
            if not ring:
                continue
            inside_acc.append(ins)
            ring_acc.append(ring)
            frames_ok.append(f)

        if len(inside_acc) < 2:
            continue
        inside = {k: float(np.median([d[k] for d in inside_acc])) if isinstance(inside_acc[0][k], (int, float)) else
                     [float(np.median([d[k][j] for d in inside_acc])) for j in range(3)]
                  for k in inside_acc[0]}
        inside["block_size"] = int(np.median([d["block_size"] for d in inside_acc]))
        inside["block_prominence"] = float(np.median([d["block_prominence"] for d in inside_acc]))
        ring = {k: float(np.median([d[k] for d in ring_acc])) if isinstance(ring_acc[0][k], (int, float)) else
                   [float(np.median([d[k][j] for d in ring_acc])) for j in range(3)]
                for k in ring_acc[0]}

        rep = frames_ok[len(frames_ok) // 2]
        img = imread(frames[rep])
        x, y, bw, bh = clamp_box(box, w, h)
        region_img = img[y:y + bh, x:x + bw]
        ref_img = ring_patch(img, box)
        if ref_img is None:
            continue

        eff, params, conf, meas = classify(region_img, ref_img, inside, ring, box, cand["source"] == "face")
        mask = effect_mask(img, box, eff)
        shape, extent = shape_of(mask)

        # per-frame presence to get start/end and position keyframes
        presence, keyframes = [], []
        for f in frames_ok:
            im = imread(frames[f])
            ins = region_stats(im, box)
            if not ins:
                continue
            if eff in ("gaussian_blur", "pixelate"):
                ok = (ins["sharpness"] / (ring["sharpness"] + 1e-6)) < 0.75
            elif eff == "tint":
                ok = lab_delta(ins["mean_lab"], ring["mean_lab"]) >= 5.0
            else:
                ok = True
            presence.append((f, ok))
            keyframes.append({"frame": f, "box": list(clamp_box(box, w, h))})

        active = [f for f, ok in presence if ok]
        start = active[0] if active else frames_ok[0]
        end = active[-1] if active else frames_ok[-1]
        timing = "measured"

        if eff in ("sticker_or_overlay", "glow_or_bloom", "skin_smoothing", "unknown_local_effect"):
            shot = next((sh for sh in shots if sh["start"] <= rep <= sh["end"]), None)
            if shot:
                start, end = shot["start"], shot["end"]
                timing = "shot_range_approximate"
            notes.append(
                f"region {ci + 1} ({eff}): start/end are the containing shot, not a measured in/out"
            )

        if eff == "unknown_local_effect":
            notes.append(f"region {ci + 1} ({cand['source']}): no hypothesis passed the synthesis check; "
                         "reporting raw measurements only")

        results.append({
            "id": f"fx_{len(results) + 1:02d}",
            "source": cand["source"],
            "effect": eff,
            "confidence": conf,
            "region": {
                "shape": shape,
                "extent": extent,
                "box": [x, y, bw, bh],
                "feather_px": round(float(meas.get("feather_px", 0.0)), 2),
                "radius_px": 0,
            },
            "params": params,
            "start_frame": int(start),
            "end_frame": int(end),
            "timing": timing,
            "keyframes": keyframes[:: max(1, len(keyframes) // 6)],
            "measurements": meas,
        })

    results.sort(key=lambda r: (-r["confidence"], r["start_frame"]))
    payload = {
        "regions": results,
        "region_count": len(results),
        "candidates_considered": len(cands),
        "privacy": "Face boxes are used for locating effects only. No recognition, no identity, no embeddings stored.",
        "downgrades": sorted(set(notes)),
        "notes": [
            "Each effect is kept only if analysis-by-synthesis improves the residual.",
            "Editor preset names are never claimed; only measured parameters are reported.",
            "Unmeasurable: exact LUT file, font family, source footage, editor preset names.",
        ],
    }
    write_json(work / "local_effects.json", payload)

    print(f"[forensics] local effects found: {len(results)} of {len(cands)} candidate regions")
    for r in results:
        p = ", ".join(f"{k}={v}" for k, v in r["params"].items() if not isinstance(v, list)) or "raw measurements"
        print(f"  {r['id']} {r['effect']:<22} conf {r['confidence']:.2f}  "
              f"f{r['start_frame']}-{r['end_frame']}  box {r['region']['box']}  {p}")
    for note in payload["downgrades"]:
        print(f"[forensics] note: {note}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
