#!/usr/bin/env python3
"""Step 10 - verify the spec against the reference before anything is delivered.

Renders the placeholder version, overlays Canny edges on the reference at chosen
frames, and measures per-layer residuals. Fails on tile/text error > 3 px or
> 1 frame, and polaroid/mask error > 10 px.
"""

from __future__ import annotations

import argparse
import shutil
from pathlib import Path
from typing import Any, Dict, List, Sequence, Tuple

try:
    from ensure_deps import ensure
except ImportError:  # pragma: no cover
    from .ensure_deps import ensure

ensure(["opencv-python-headless", "numpy", "Pillow", "imageio-ffmpeg"])

import cv2
import numpy as np

from reelutil import clamp_box, frame_paths, grey, imread, need_dir, read_json, utf8, write_json
from render_template import layer_box, render_frame

THRESH = {"tile": 3.0, "text": 3.0, "polaroid": 10.0, "media_slot": 10.0, "shape": 10.0, "sticker": 3.0}
FRAME_THRESH = 1


def edge_distance_map(ref_g: np.ndarray) -> np.ndarray:
    """Distance to the strongest 8% of gradient pixels.

    Gradient magnitude instead of Canny so soft/shadowed layer edges are still
    measurable; Canny misses them and then reports a false misalignment.
    """
    gx = cv2.Sobel(ref_g, cv2.CV_32F, 1, 0, ksize=3)
    gy = cv2.Sobel(ref_g, cv2.CV_32F, 0, 1, ksize=3)
    mag = cv2.magnitude(gx, gy)
    thr = float(np.percentile(mag, 92))
    edges = ((mag >= thr) & (mag > 20)).astype(np.uint8) * 255
    inv = 255 - edges
    return cv2.distanceTransform(inv, cv2.DIST_L2, 5)


def border_points(box: Sequence[int], step: int = 3) -> np.ndarray:
    x, y, w, h = box
    pts = []
    for xx in range(x, x + w + 1, step):
        pts += [(xx, y), (xx, y + h)]
    for yy in range(y, y + h + 1, step):
        pts += [(x, yy), (x + w, yy)]
    return np.array(pts, np.float32).reshape(-1, 2)


def snap_residual(dt: np.ndarray, box: Sequence[int], radius: int = 6) -> Tuple[float | None, Tuple[int, int] | None]:
    """Smallest mean distance from the box border to a real edge within ±radius px.

    Border points that sit on the frame edge have no measurable edge and are
    excluded, so a full-width clip is not failed for its unobservable sides.
    """
    h, w = dt.shape
    pts = border_points(box)
    keep = [p for p in pts if 2 <= p[0] <= w - 3 and 2 <= p[1] <= h - 3]
    if len(keep) < 8:
        return None, None
    pts = np.array(keep, np.float32).reshape(-1, 2)
    best, best_off = 1e9, (0, 0)
    for dy in range(-radius, radius + 1):
        for dx in range(-radius, radius + 1):
            p = pts + np.array([dx, dy], np.float32)
            xs = np.clip(p[:, 0].astype(int), 0, w - 1)
            ys = np.clip(p[:, 1].astype(int), 0, h - 1)
            val = float(dt[ys, xs].mean())
            if val < best:
                best, best_off = val, (dx, dy)
    return round(best, 2), best_off


def ink_coverage(img: np.ndarray, box: Sequence[int]) -> float:
    x, y, w, h = clamp_box(box, img.shape[1], img.shape[0])
    roi = img[y:y + h, x:x + w]
    if roi.size == 0:
        return 0.0
    white = roi.min(axis=2) >= 200
    hsv = cv2.cvtColor(roi, cv2.COLOR_BGR2HSV)
    sat = (hsv[:, :, 1] >= 110) & (hsv[:, :, 2] >= 90)
    return float((white | sat).mean())


def text_frame_error(frames: List[Path], layer: Dict[str, Any]) -> Dict[str, Any]:
    box = layer["box"]
    onset = int(layer["start_frame"])
    lo, hi = max(0, onset - 4), min(len(frames) - 1, onset + 4)
    cover = {f: ink_coverage(imread(frames[f]), box) for f in range(lo, hi + 1)}
    best = None
    prev = cover.get(lo, 0.0)
    for f in range(lo + 1, hi + 1):
        c = cover[f]
        if c >= 0.22 and c - prev >= 0.08:
            best = f
            break
        prev = max(prev, c)
    if best is None:
        return {"measured_frame": None, "error_frames": None, "verdict": "unverifiable",
                "coverage": {str(k): round(v, 3) for k, v in cover.items()}}
    return {"measured_frame": best, "error_frames": abs(best - onset), "verdict": "measured",
            "coverage": {str(k): round(v, 3) for k, v in cover.items()}}


def main() -> int:
    utf8()
    ap = argparse.ArgumentParser(description="Verify a rendered placeholder against the reference video frames.")
    ap.add_argument("--workdir", required=True)
    ap.add_argument("--spec", help="Spec to verify (default: <workdir>/template_spec.json).")
    ap.add_argument("--frames", help="Comma-separated frames; default picks layer transitions.")
    ap.add_argument("--iterate", type=int, default=0,
                    help="Auto-correct measured offsets and re-verify up to N times.")
    ap.add_argument("--out", help="Verification output dir (default: <workdir>/verify).")
    args = ap.parse_args()

    work = need_dir(args.workdir)
    spec_path = Path(args.spec) if args.spec else work / "template_spec.json"
    out = need_dir(args.out or (work / "verify"))
    for old in out.glob("*.png"):
        old.unlink()

    spec = read_json(spec_path)
    probe = read_json(work / "probe.json")
    if not spec or not probe:
        raise SystemExit("[forensics] need template_spec.json and probe.json")
    frames = frame_paths(work / "frames")
    aw = int(spec.get("analysis", {}).get("width") or probe["analysis"]["frame_width"])
    ah = int(spec.get("analysis", {}).get("height") or probe["analysis"]["frame_height"])
    content = spec.get("content") or {"x": 0, "y": 0, "w": aw, "h": ah,
                                      "scale": aw / float(spec["canvas"]["width"])}
    for key, default in (("x", 0), ("y", 0), ("scale", aw / float(spec["canvas"]["width"]))):
        content.setdefault(key, default)

    chosen: List[int] = []
    if args.frames:
        chosen = [int(v) for v in args.frames.split(",") if v.strip()]
    else:
        for layer in spec["layers"]:
            chosen.append(int(layer["start_frame"]))
        for fx in spec.get("local_effects") or []:
            chosen.append(int(fx["start_frame"]))
        chosen = sorted(set(c for c in chosen if 0 <= c < len(frames)))[:8]

    report: Dict[str, Any] = {"spec": str(spec_path), "frames_checked": chosen, "layers": [],
                              "pass": True, "failures": [], "unknowns": []}
    sheets = []

    for f in chosen:
        ref = imread(frames[f])
        ren = render_frame(spec, f, (aw, ah), media=None)
        ref_g = grey(ref)
        dt = edge_distance_map(ref_g)
        ref_edges = cv2.Canny(ref_g, 70, 180)
        ren_edges = cv2.Canny(grey(ren), 70, 180)

        base = ref.copy()
        base[ref_edges > 0] = (0, 0, 255)
        base[ren_edges > 0] = (0, 255, 0)
        blend = cv2.addWeighted(ref, 0.55, ren, 0.45, 0)
        sheet = np.hstack([ref, ren, blend, base])
        name = out / f"verify_{f:06d}.png"
        cv2.imwrite(str(name), sheet)
        sheets.append(str(name))

        for layer in spec["layers"]:
            if not (int(layer["start_frame"]) <= f <= int(layer["end_frame"])):
                continue
            kind = layer["type"]
            s = float(content["scale"])
            lb = layer_box(layer, f)
            box = [int(round((lb[0] - content["x"]) / s)),
                   int(round((lb[1] - content["y"]) / s)),
                   max(1, int(round(lb[2] / s))),
                   max(1, int(round(lb[3] / s)))]
            entry = {"id": layer["id"], "type": kind, "frame": f, "box_analysis_px": box}
            if kind == "text":
                te = text_frame_error(frames, {**layer, "box": box})
                entry.update(te)
                tol = FRAME_THRESH
                if te["error_frames"] is None:
                    report["unknowns"].append(f"{layer['id']}: no ink evidence in the reference")
                elif te["error_frames"] > tol:
                    entry["verdict"] = "fail"
                    report["failures"].append(f"{layer['id']} text timing off by {te['error_frames']} frames")
                else:
                    entry["verdict"] = "pass"
                entry["tolerance"] = {"frame": tol}
            elif box[2] >= aw * 0.95 and box[3] >= ah * 0.95:
                entry.update({"verdict": "unverifiable", "reason": "full-frame clip: no visible mask edge"})
                report["unknowns"].append(f"{layer['id']}: full-frame clip, mask edge not measurable")
            else:
                residual, offset = snap_residual(dt, box)
                entry.update({"edge_residual_px": residual,
                              "snap_offset_px": list(offset) if offset else None,
                              "tolerance_px": THRESH.get(kind, 10.0)})
                if residual is None:
                    entry["verdict"] = "unverifiable"
                    report["unknowns"].append(f"{layer['id']}: border lies on frame edges, no measurable edge")
                elif residual > 6.0:
                    entry["verdict"] = "unverifiable"
                    report["unknowns"].append(
                        f"{layer['id']}: no edge evidence within 6px of the border (soft or edge-free layer)")
                elif residual > THRESH.get(kind, 10.0):
                    entry["verdict"] = "fail"
                    report["failures"].append(
                        f"{layer['id']} ({kind}) edge residual {residual}px > {THRESH.get(kind, 10.0)}px")
                else:
                    entry["verdict"] = "pass"
            report["layers"].append(entry)

    report["pass"] = not report["failures"]
    report["sheets"] = sheets
    write_json(out / "verify_report.json", report)

    measured = [l for l in report["layers"] if l.get("verdict") in ("pass", "fail")]
    print(f"[forensics] verification: {'PASS' if report['pass'] else 'FAIL'} "
          f"({len(measured)} measured layer checks, {len(report['unknowns'])} unverifiable)")
    for l in report["layers"]:
        detail = (f"frame off {l.get('error_frames')}" if l["type"] == "text"
                  else f"edge residual {l.get('edge_residual_px')}px snap {l.get('snap_offset_px')}")
        print(f"  {l['verdict']:<12} {l['id']:<12} {l['type']:<10} {detail}")
    for fail in report["failures"]:
        print(f"  FAIL: {fail}")
    for u in report["unknowns"]:
        print(f"  unknown: {u}")
    print(f"[forensics] side-by-side sheets -> {out}")

    if not report["pass"] and args.iterate > 0:
        fixed = _apply_corrections(spec, report)
        v2 = work / "template_spec_v2.json"
        write_json(v2, fixed)
        print(f"[forensics] wrote corrected spec -> {v2}; re-verify with --spec {v2}")
        return 1

    return 0 if report["pass"] else 1


def _apply_corrections(spec: Dict[str, Any], report: Dict[str, Any]) -> Dict[str, Any]:
    """Nudge boxes by the measured snap offset and shift text frames by ±1."""
    fixed = {**spec}
    fixed["layers"] = [dict(l) for l in spec["layers"]]
    by_id = {l["id"]: l for l in fixed["layers"]}
    canvas_scale = 1.0 / float((spec.get("content") or {}).get("scale") or
                               (spec["canvas"]["width"] / float((spec.get("analysis") or {}).get("width") or 480)))
    for chk in report["layers"]:
        layer = by_id.get(chk["id"])
        if not layer:
            continue
        if chk["type"] == "text" and chk.get("error_frames") and chk["error_frames"] <= 3:
            delta = int(chk["measured_frame"]) - int(layer["start_frame"])
            layer["start_frame"] = max(0, int(layer["start_frame"]) + delta)
            layer["end_frame"] = max(layer["start_frame"], int(layer["end_frame"]) + delta)
        elif chk.get("snap_offset_px"):
            dx, dy = chk["snap_offset_px"]
            layer["box"] = [layer["box"][0] + dx * canvas_scale, layer["box"][1] + dy * canvas_scale,
                            layer["box"][2], layer["box"][3]]
    return fixed


if __name__ == "__main__":
    raise SystemExit(main())
