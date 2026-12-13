#!/usr/bin/env python3
"""Step 9 - render template_spec.json with the user's own slot media.

Media slots are looked up in --media as <slot>.(png|jpg|jpeg|webp|mp4|mov|webm).
Missing media renders a labelled placeholder, so the structure can be verified
before any of the user's footage is involved.
"""

from __future__ import annotations

import argparse
import math
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

try:
    from ensure_deps import ensure
except ImportError:  # pragma: no cover
    from .ensure_deps import ensure

ensure(["opencv-python-headless", "numpy", "Pillow", "imageio-ffmpeg"])

import cv2
import numpy as np
from PIL import Image, ImageDraw, ImageFont

from reelutil import FFMPEG, need_dir, read_json, run, utf8, write_json

EXT_IMG = (".png", ".jpg", ".jpeg", ".webp", ".bmp")
EXT_VID = (".mp4", ".mov", ".webm", ".mkv", ".m4v")

_FONT_CANDIDATES = [
    "C:/Windows/Fonts/arialbd.ttf", "C:/Windows/Fonts/arial.ttf",
    "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
    "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
    "/System/Library/Fonts/Supplemental/Arial Bold.ttf",
]


def load_font(px: int) -> ImageFont.FreeTypeFont:
    for path in _FONT_CANDIDATES:
        if Path(path).exists():
            try:
                return ImageFont.truetype(path, max(6, int(px)))
            except Exception:
                continue
    try:
        return ImageFont.load_default(size=max(6, int(px)))
    except TypeError:
        return ImageFont.load_default()


def find_media(media: Path | None, slot: str) -> Path | None:
    if not media or not slot:
        return None
    for ext in EXT_IMG + EXT_VID:
        p = media / f"{slot}{ext}"
        if p.exists():
            return p
    return None


class ClipReader:
    def __init__(self) -> None:
        self._caps: Dict[str, cv2.VideoCapture] = {}

    def frame(self, path: Path, t: float) -> np.ndarray | None:
        key = str(path)
        cap = self._caps.get(key)
        if cap is None:
            cap = cv2.VideoCapture(key)
            self._caps[key] = cap
        if not cap.isOpened():
            return None
        cap.set(cv2.CAP_PROP_POS_MSEC, max(0.0, t * 1000.0))
        ok, img = cap.read()
        return img if ok else None

    def close(self) -> None:
        for cap in self._caps.values():
            cap.release()
        self._caps.clear()


_READER = ClipReader()


def placeholder(size: Tuple[int, int], label: str) -> np.ndarray:
    w, h = size
    yy = np.linspace(0, 1, max(1, h), dtype=np.float32).reshape(-1, 1)
    base = (40 + 45 * yy) * np.ones((1, max(1, w)), np.float32)
    img = np.dstack([base, base * 1.02, base * 1.06]).clip(0, 255).astype(np.uint8)
    cv2.putText(img, label[:26], (8, max(16, h // 2)), cv2.FONT_HERSHEY_SIMPLEX,
                0.5, (230, 230, 230), 1, cv2.LINE_AA)
    cv2.putText(img, f"{w}x{h}", (8, max(30, h // 2 + 18)), cv2.FONT_HERSHEY_SIMPLEX,
                0.4, (170, 170, 170), 1, cv2.LINE_AA)
    return img


def fit_cover(img: np.ndarray, size: Tuple[int, int]) -> np.ndarray:
    w, h = size
    ih, iw = img.shape[:2]
    scale = max(w / float(iw), h / float(ih))
    nw, nh = max(1, int(round(iw * scale))), max(1, int(round(ih * scale)))
    resized = cv2.resize(img, (nw, nh), interpolation=cv2.INTER_AREA)
    x = max(0, (nw - w) // 2)
    y = max(0, (nh - h) // 2)
    return resized[y:y + h, x:x + w]


def rounded_mask(size: Tuple[int, int], radius: float, feather_sigma: float) -> np.ndarray:
    w, h = size
    mask = np.zeros((h, w), np.uint8)
    r = int(max(0, min(radius, min(w, h) / 2)))
    if r <= 1:
        mask[:] = 255
    else:
        cv2.rectangle(mask, (r, 0), (w - r, h), 255, -1)
        cv2.rectangle(mask, (0, r), (w, h - r), 255, -1)
        for cx, cy in ((r, r), (w - r, r), (r, h - r), (w - r, h - r)):
            cv2.circle(mask, (cx, cy), r, 255, -1)
    alpha = mask.astype(np.float32) / 255.0
    if feather_sigma and feather_sigma > 0.3:
        k = int(max(3, round(feather_sigma * 4) | 1))
        alpha = cv2.GaussianBlur(alpha, (k, k), feather_sigma)
    return alpha


def apply_whole_effects(img: np.ndarray, effects: Sequence[Dict[str, Any]], scale: float) -> np.ndarray:
    out = img
    for fx in effects:
        if fx.get("region"):
            continue  # region effects run in the post pass
        kind = fx.get("type")
        p = fx.get("params") or {}
        if kind == "gaussian_blur":
            s = float(p.get("sigma_px", 1.0)) * scale
            out = cv2.GaussianBlur(out, (0, 0), max(0.3, s))
        elif kind == "pixelate":
            b = max(2, int(round(float(p.get("block_px", 8)) * scale)))
            small = cv2.resize(out, (max(1, out.shape[1] // b), max(1, out.shape[0] // b)),
                               interpolation=cv2.INTER_AREA)
            out = cv2.resize(small, (out.shape[1], out.shape[0]), interpolation=cv2.INTER_NEAREST)
        elif kind == "tint":
            g = p.get("gain_bgr") or [1, 1, 1]
            out = np.clip(out.astype(np.float32) * np.array(g, np.float32).reshape(1, 1, 3), 0, 255).astype(np.uint8)
        elif kind == "glow_or_bloom":
            s = max(2.0, float(p.get("feather_px", 8.0)) * scale)
            blur = cv2.GaussianBlur(out, (0, 0), s)
            out = cv2.addWeighted(out, 0.75, blur, 0.45, 0)
    return out


def layer_box(layer: Dict[str, Any], frame: int) -> List[float]:
    """Interpolate box_keyframes when present, else the static box."""
    kf = layer.get("box_keyframes") or []
    if not kf:
        return list(layer["box"])
    if frame <= kf[0][0]:
        return list(kf[0][1])
    if frame >= kf[-1][0]:
        return list(kf[-1][1])
    for i in range(len(kf) - 1):
        f0, a = kf[i]
        f1, b = kf[i + 1]
        if f0 <= frame <= f1 and f1 > f0:
            t = (frame - f0) / float(f1 - f0)
            return [va + (vb - va) * t for va, vb in zip(a, b)]
    return list(layer["box"])


def transform_at(layer: Dict[str, Any], frame: int) -> Dict[str, float]:
    keys = layer.get("transforms") or []
    if not keys:
        return {"dx": 0, "dy": 0, "scale": 1.0, "rotation_deg": 0.0, "opacity": 1.0}
    if frame <= keys[0][0]:
        return {**{"dx": 0, "dy": 0, "scale": 1.0, "rotation_deg": 0.0, "opacity": 1.0}, **keys[0][1]}
    if frame >= keys[-1][0]:
        return {**{"dx": 0, "dy": 0, "scale": 1.0, "rotation_deg": 0.0, "opacity": 1.0}, **keys[-1][1]}
    for i in range(len(keys) - 1):
        f0, a = keys[i]
        f1, b = keys[i + 1]
        if f0 <= frame <= f1 and f1 > f0:
            t = (frame - f0) / float(f1 - f0)
            out = {}
            for k in ("dx", "dy", "scale", "rotation_deg", "opacity"):
                va = float(a.get(k, {"dx": 0, "dy": 0, "scale": 1, "rotation_deg": 0, "opacity": 1}[k]))
                vb = float(b.get(k, {"dx": 0, "dy": 0, "scale": 1, "rotation_deg": 0, "opacity": 1}[k]))
                out[k] = va + (vb - va) * t
            return out
    return {"dx": 0, "dy": 0, "scale": 1.0, "rotation_deg": 0.0, "opacity": 1.0}


def paste_rotated(canvas: np.ndarray, img: np.ndarray, alpha: np.ndarray,
                  centre: Tuple[float, float], rotation_deg: float, opacity: float) -> None:
    h, w = img.shape[:2]
    if abs(rotation_deg) > 0.05:
        M = cv2.getRotationMatrix2D((w / 2, h / 2), -rotation_deg, 1.0)
        img = cv2.warpAffine(img, M, (w, h), flags=cv2.INTER_LINEAR, borderValue=(0, 0, 0))
        alpha = cv2.warpAffine(alpha, M, (w, h), flags=cv2.INTER_LINEAR, borderValue=0)
    x0 = int(round(centre[0] - w / 2))
    y0 = int(round(centre[1] - h / 2))
    ch, cw = canvas.shape[:2]
    sx0, sy0 = max(0, x0), max(0, y0)
    sx1, sy1 = min(cw, x0 + w), min(ch, y0 + h)
    if sx1 <= sx0 or sy1 <= sy0:
        return
    ix0, iy0 = sx0 - x0, sy0 - y0
    patch = img[iy0:iy0 + (sy1 - sy0), ix0:ix0 + (sx1 - sx0)].astype(np.float32)
    a = alpha[iy0:iy0 + (sy1 - sy0), ix0:ix0 + (sx1 - sx0)][:, :, None] * float(np.clip(opacity, 0, 1))
    roi = canvas[sy0:sy1, sx0:sx1].astype(np.float32)
    canvas[sy0:sy1, sx0:sx1] = (roi * (1 - a) + patch * a).clip(0, 255).astype(np.uint8)


def draw_text_layer(canvas: np.ndarray, layer: Dict[str, Any], box: Sequence[int], tr: Dict[str, float]) -> None:
    t = layer.get("text") or {}
    value = str(t.get("value") or "").strip() or "[text]"
    x, y, w, h = box
    target = max(6, int(round(float(t.get("font_px", max(10, h * 0.8))) * tr.get("scale", 1.0))))
    font = load_font(target)
    probe = Image.new("RGBA", (4, 4))
    d = ImageDraw.Draw(probe)
    bbox = d.textbbox((0, 0), value, font=font)
    tw = max(1, bbox[2] - bbox[0])
    if tw > 0:
        fitted = max(6, int(round(target * (w / float(tw)))))
        if fitted != target:
            font = load_font(fitted)
            bbox = d.textbbox((0, 0), value, font=font)
            tw = max(1, bbox[2] - bbox[0])
    th = max(1, bbox[3] - bbox[1])
    layer_img = Image.new("RGBA", (max(w + 8, tw + 8), max(h + 8, th + 8)), (0, 0, 0, 0))
    ld = ImageDraw.Draw(layer_img)
    rgb = tuple(int(v) for v in (t.get("colour_rgb") or [255, 255, 255]))
    ld.text(((layer_img.width - tw) / 2 - bbox[0], (layer_img.height - th) / 2 - bbox[1]),
            value, font=font, fill=(rgb[0], rgb[1], rgb[2], 255))
    arr = np.array(layer_img)
    alpha = arr[:, :, 3].astype(np.float32) / 255.0
    bgr = cv2.cvtColor(arr[:, :, :3], cv2.COLOR_RGB2BGR)
    centre = (x + w / 2 + tr.get("dx", 0), y + h / 2 + tr.get("dy", 0))
    paste_rotated(canvas, bgr, alpha, centre, float(tr.get("rotation_deg", 0.0)), tr.get("opacity", 1.0))


def draw_shape_layer(canvas: np.ndarray, layer: Dict[str, Any], box: Sequence[int], tr: Dict[str, float]) -> None:
    x, y, w, h = box
    m = layer.get("mask") or {"shape": "rect"}
    alpha = rounded_mask((w, h), float(m.get("radius_px", 0)) * tr.get("scale", 1.0),
                         float(m.get("feather_sigma_px", 0)) * tr.get("scale", 1.0))
    if m.get("shape") == "ellipse":
        ell = np.zeros((h, w), np.float32)
        cv2.ellipse(ell, (w // 2, h // 2), (max(1, w // 2 - 1), max(1, h // 2 - 1)), 0, 0, 360, 1.0, -1)
        alpha = alpha * ell
    colour = (layer.get("text") or {}).get("colour_rgb") or [235, 235, 235]
    bgr = np.array([colour[2], colour[1], colour[0]], np.uint8)
    patch = np.ones((h, w, 3), np.uint8) * bgr.reshape(1, 1, 3)
    paste_rotated(canvas, patch, alpha, (x + w / 2 + tr.get("dx", 0), y + h / 2 + tr.get("dy", 0)),
                  tr.get("rotation_deg", 0.0), tr.get("opacity", 1.0))


def render_frame(spec: Dict[str, Any], frame: int, out_size: Tuple[int, int],
                 media: Path | None = None, debug: bool = False) -> np.ndarray:
    cw, ch = int(spec["canvas"]["width"]), int(spec["canvas"]["height"])
    W, H = out_size
    sx, sy = W / float(cw), H / float(ch)
    analysis_h = float((spec.get("analysis") or {}).get("height") or ch)
    canvas_to_analysis = ch / max(1.0, analysis_h)
    canvas = np.zeros((H, W, 3), np.uint8)
    bg = spec["canvas"].get("background") or "#000000"
    if bg.startswith("#") and len(bg) == 7:
        canvas[:] = (int(bg[5:7], 16), int(bg[3:5], 16), int(bg[1:3], 16))
    fps = float(spec["canvas"]["fps"]) or 30.0

    for layer in sorted(spec["layers"], key=lambda l: int(l.get("z", 0))):
        if not (int(layer["start_frame"]) <= frame <= int(layer["end_frame"])):
            continue
        tr = transform_at(layer, frame)
        base_box = layer_box(layer, frame)
        bx, by, bw, bh = [int(round(v * (sx if i % 2 == 0 else sy))) for i, v in enumerate(base_box)]
        bw, bh = max(1, bw), max(1, bh)
        # pop-in: no fade unless the transition says so
        opacity = float(tr.get("opacity", 1.0))
        transition_in = (layer.get("transition") or {}).get("in")
        if transition_in == "fade":
            dur = max(1, int((layer.get("transition") or {}).get("duration_frames", 4)))
            k = frame - int(layer["start_frame"])
            opacity *= min(1.0, k / float(dur))

        if layer["type"] == "text":
            draw_text_layer(canvas, layer, (bx, by, bw, bh), {**tr, "opacity": opacity})
            continue
        if layer["type"] in ("shape", "sticker"):
            draw_shape_layer(canvas, layer, (bx, by, bw, bh), {**tr, "opacity": opacity})
            continue

        src = find_media(media, layer.get("slot") or "")
        if src is None:
            img = placeholder((bw, bh), layer.get("slot") or layer["id"])
        elif src.suffix.lower() in EXT_VID:
            src_t = max(0.0, (frame - int(layer["start_frame"])) / fps * float(layer.get("speed", 1.0)))
            got = _READER.frame(src, src_t)
            img = fit_cover(got, (bw, bh)) if got is not None else placeholder((bw, bh), layer.get("slot") or "")
        else:
            raw = cv2.imdecode(np.fromfile(str(src), dtype=np.uint8), cv2.IMREAD_COLOR)
            img = fit_cover(raw, (bw, bh)) if raw is not None else placeholder((bw, bh), layer.get("slot") or "")

        img = apply_whole_effects(img, layer.get("effects") or [], sx)
        m = layer.get("mask") or {"shape": "rect"}
        alpha = rounded_mask((bw, bh), float(m.get("radius_px", 0)) * sx, float(m.get("feather_sigma_px", 0)) * sx)
        paste_rotated(canvas, img, alpha, (bx + bw / 2 + tr.get("dx", 0) * sx, by + bh / 2 + tr.get("dy", 0) * sy),
                      tr.get("rotation_deg", 0.0), opacity)

    # Region-only effects run as a post pass over the composited frame.
    for fx in spec.get("local_effects") or []:
        if not (int(fx["start_frame"]) <= frame <= int(fx["end_frame"])):
            continue
        x, y, w, h = [int(round(v * (sx if i % 2 == 0 else sy))) for i, v in enumerate(fx["region"])]
        x, y = max(0, x), max(0, y)
        w, h = min(max(1, w), W - x), min(max(1, h), H - y)
        if w <= 2 or h <= 2:
            continue
        roi = canvas[y:y + h, x:x + w]
        feather = max(0.0, float(fx.get("feather_px", 0.0)) * sx)
        sigma = feather / 2.56 if feather > 0 else 0.0
        p = fx.get("params") or {}
        kind = fx["type"]
        if kind == "gaussian_blur":
            sigma_canvas = float(p.get("sigma_px_canvas") or float(p.get("sigma_px", 1.0)) * canvas_to_analysis)
            out = cv2.GaussianBlur(roi, (0, 0), max(0.3, sigma_canvas * sy))
        elif kind == "pixelate":
            block_canvas = int(p.get("block_px_canvas") or round(float(p.get("block_px", 8)) * canvas_to_analysis))
            b = max(2, int(round(block_canvas * sy)))
            small = cv2.resize(roi, (max(1, w // b), max(1, h // b)), interpolation=cv2.INTER_AREA)
            out = cv2.resize(small, (w, h), interpolation=cv2.INTER_NEAREST)
        elif kind == "tint":
            g = p.get("gain_bgr") or [1, 1, 1]
            out = np.clip(roi.astype(np.float32) * np.array(g, np.float32).reshape(1, 1, 3), 0, 255).astype(np.uint8)
        elif kind == "glow_or_bloom":
            out = cv2.addWeighted(roi, 0.7, cv2.GaussianBlur(roi, (0, 0), max(2.0, h * 0.08)), 0.45, 0)
        else:
            out = roi
        if sigma > 0.3:
            a = rounded_mask((w, h), 0, sigma)[:, :, None]
        else:
            a = 1.0
        canvas[y:y + h, x:x + w] = (roi.astype(np.float32) * (1 - a) + out.astype(np.float32) * a).clip(0, 255).astype(np.uint8)

        if debug:
            cv2.rectangle(canvas, (x, y), (x + w, y + h), (0, 0, 255), 1)
    return canvas


def parse_frames(text: str, frame_count: int) -> List[int]:
    if not text or text == "all":
        return list(range(frame_count))
    out = []
    for part in text.split(","):
        part = part.strip()
        if not part:
            continue
        if "-" in part:
            a, b = part.split("-")[:2]
            out.extend(range(int(a), int(b) + 1))
        else:
            out.append(int(part))
    return [f for f in out if 0 <= f < frame_count]


def main() -> int:
    utf8()
    ap = argparse.ArgumentParser(description="Render a template_spec.json with slot media.")
    ap.add_argument("--spec", required=True)
    ap.add_argument("--out", required=True, help="Output directory for PNG frames.")
    ap.add_argument("--media", help="Directory containing slot files (tile_01.png, clip_01.mp4, ...).")
    ap.add_argument("--scale", type=float, default=1.0, help="Canvas scale (1.0 = 1080x1920).")
    ap.add_argument("--frames", default="all", help='Frame list: "all", "0,15,30" or "0-40".')
    ap.add_argument("--audio", help="Your own licensed audio file to mux into --video-out.")
    ap.add_argument("--video-out", help="Encode an MP4 as well (requires --audio for a soundtrack).")
    ap.add_argument("--debug", action="store_true", help="Draw effect region outlines.")
    args = ap.parse_args()

    spec = read_json(Path(args.spec))
    if not spec:
        raise SystemExit("[forensics] could not read spec")
    cw, ch = int(spec["canvas"]["width"]), int(spec["canvas"]["height"])
    W, H = max(2, int(round(cw * args.scale))), max(2, int(round(ch * args.scale)))
    out = need_dir(args.out)
    media = Path(args.media).expanduser().resolve() if args.media else None
    if media and not media.exists():
        raise SystemExit(f"[forensics] media directory not found: {media}")

    frames = parse_frames(args.frames, int(spec["canvas"]["frame_count"]))
    for f in frames:
        img = render_frame(spec, f, (W, H), media, debug=args.debug)
        cv2.imencode(".png", img)[1].tofile(str(out / f"render_{f:06d}.png"))
    _READER.close()

    print(f"[forensics] rendered {len(frames)} frames at {W}x{H} -> {out}")

    if args.video_out:
        fps = float(spec["canvas"]["fps"]) or 30.0
        seq_dir = out
        numbers = sorted(int(p.stem.split("_")[-1]) for p in out.glob("render_*.png"))
        expected = list(range(min(numbers), min(numbers) + len(numbers))) if numbers else []
        if numbers != expected:
            seq_dir = out / "_seq"
            seq_dir.mkdir(parents=True, exist_ok=True)
            for old in seq_dir.glob("*.png"):
                old.unlink()
            for i, n in enumerate(numbers):
                src_p = out / f"render_{n:06d}.png"
                (seq_dir / f"seq_{i:06d}.png").write_bytes(src_p.read_bytes())
        cmd = [FFMPEG, "-y", "-hide_banner", "-loglevel", "error",
               "-framerate", f"{fps:.6f}", "-i", str(seq_dir / ("seq_%06d.png" if seq_dir != out else "render_%06d.png"))]
        if args.audio:
            cmd += ["-i", str(Path(args.audio).expanduser().resolve()), "-c:a", "aac", "-shortest", "-map", "0:v:0", "-map", "1:a:0"]
        cmd += ["-c:v", "libx264", "-pix_fmt", "yuv420p", "-crf", "18", str(Path(args.video_out).expanduser())]
        p = run(cmd, timeout=3600)
        if p.returncode != 0:
            print("[forensics] video encode failed\n" + (p.stderr or "")[-600:])
            return 1
        print(f"[forensics] video -> {args.video_out}")

    if media is None or not any(find_media(media, l.get("slot") or "") for l in spec["layers"] if l.get("slot")):
        print("[forensics] no slot media found: this is a placeholder render. "
              "Add your own photos/clips in --media before publishing.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
