#!/usr/bin/env python3
"""Shared helpers for the Reel Template Forensics module (no analysis logic)."""

from __future__ import annotations

import json
import math
import os
import re
import subprocess
import sys
from pathlib import Path
from typing import Any, Dict, Iterable, List, Sequence, Tuple

from ensure_deps import ensure, ensure_ffmpeg, ffprobe_path

ensure(["opencv-python-headless", "numpy", "Pillow", "imageio-ffmpeg"])

import cv2  # noqa: E402
import numpy as np  # noqa: E402

FFMPEG = ensure_ffmpeg()
FFPROBE = ffprobe_path()
ANALYSIS_WIDTH = 480


def utf8() -> None:
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")  # type: ignore[attr-defined]
        except Exception:
            pass


def need_file(path: str | os.PathLike) -> Path:
    p = Path(path).expanduser().resolve()
    if not p.exists():
        raise SystemExit(f"[forensics] file not found: {p}")
    return p


def need_dir(path: str | os.PathLike) -> Path:
    p = Path(path).expanduser().resolve()
    p.mkdir(parents=True, exist_ok=True)
    return p


def run(cmd: Sequence[str], timeout: int | None = None) -> subprocess.CompletedProcess:
    return subprocess.run(
        list(cmd), capture_output=True, text=True, errors="replace", timeout=timeout
    )


def write_json(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8")


def read_json(path: Path, default: Any = None) -> Any:
    if not Path(path).exists():
        return default
    return json.loads(Path(path).read_text(encoding="utf-8-sig"))


def _ratio(text: str) -> float:
    try:
        if "/" in text:
            a, b = text.split("/")[:2]
            return float(a) / float(b) if float(b) else 0.0
        return float(text)
    except Exception:
        return 0.0


def probe_video(path: Path) -> Dict[str, Any]:
    """ffprobe when present, otherwise imageio-ffmpeg metadata."""
    info: Dict[str, Any] = {
        "path": str(path),
        "fps": 0.0,
        "width": 0,
        "height": 0,
        "duration": 0.0,
        "frames": 0,
        "has_audio": False,
        "codec": "",
        "probe_source": "",
    }
    if FFPROBE:
        p = run(
            [
                FFPROBE, "-v", "error",
                "-select_streams", "v:0",
                "-show_entries",
                "stream=r_frame_rate,avg_frame_rate,width,height,nb_frames,duration,codec_name",
                "-show_entries", "format=duration",
                "-of", "json", str(path),
            ]
        )
        try:
            data = json.loads(p.stdout or "{}")
            st = (data.get("streams") or [{}])[0]
            fmt = data.get("format") or {}
            info.update(
                fps=_ratio(st.get("avg_frame_rate") or "") or _ratio(st.get("r_frame_rate") or ""),
                width=int(st.get("width") or 0),
                height=int(st.get("height") or 0),
                duration=float(st.get("duration") or fmt.get("duration") or 0.0),
                frames=int(st.get("nb_frames") or 0),
                codec=str(st.get("codec_name") or ""),
                probe_source="ffprobe",
            )
        except Exception:
            pass

    if not info["fps"] or not info["width"]:
        try:
            import imageio_ffmpeg  # type: ignore

            gen = imageio_ffmpeg.read_frames(str(path), pix_fmt="rgb24")
            meta = next(gen)
            gen.close()
            size = meta.get("size") or (0, 0)
            info.update(
                fps=float(meta.get("fps") or 0.0),
                width=int(size[0]),
                height=int(size[1]),
                duration=float(meta.get("duration") or 0.0),
                codec=str(meta.get("codec") or ""),
                probe_source="imageio-ffmpeg",
            )
        except Exception:
            pass

    if info["fps"] and info["duration"] and not info["frames"]:
        info["frames"] = int(round(info["duration"] * info["fps"]))

    if not info["has_audio"]:
        p = run([FFMPEG, "-hide_banner", "-i", str(path)])
        info["has_audio"] = bool(re.search(r"Stream #\d+:\d+.*: Audio:", p.stderr or ""))

    if not info["fps"] or not info["width"]:
        raise SystemExit(f"[forensics] could not read video metadata: {path}")
    return info


def frame_paths(frames_dir: Path) -> List[Path]:
    files = sorted(frames_dir.glob("f_*.png"))
    if not files:
        files = sorted(frames_dir.glob("*.png"))
    return files


def frame_index(path: Path) -> int:
    m = re.search(r"(\d+)", path.stem)
    return int(m.group(1)) - 1 if m else -1


def imread(path: Path) -> np.ndarray:
    data = np.fromfile(str(path), dtype=np.uint8)
    img = cv2.imdecode(data, cv2.IMREAD_COLOR)
    if img is None:
        raise SystemExit(f"[forensics] could not read image: {path}")
    return img


def imwrite(path: Path, img: np.ndarray) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    ok, buf = cv2.imencode(path.suffix or ".png", img)
    if not ok:
        raise SystemExit(f"[forensics] could not encode image: {path}")
    buf.tofile(str(path))


def save_frames(video: Path, out_dir: Path, width: int = ANALYSIS_WIDTH) -> Dict[str, Any]:
    """Extract every source frame as PNG, downscaled to `width` (keeps indexing)."""
    out_dir.mkdir(parents=True, exist_ok=True)
    for old in out_dir.glob("f_*.png"):
        old.unlink()
    p = run(
        [
            FFMPEG, "-y", "-hide_banner", "-loglevel", "error",
            "-i", str(video),
            "-an",
            "-fps_mode", "passthrough",
            "-vf", f"scale={width}:-1:flags=area",
            str(out_dir / "f_%06d.png"),
        ],
        timeout=3600,
    )
    files = frame_paths(out_dir)
    if not files:
        # Older ffmpeg without -fps_mode.
        p = run(
            [
                FFMPEG, "-y", "-hide_banner", "-loglevel", "error",
                "-i", str(video), "-an", "-vsync", "0",
                "-vf", f"scale={width}:-1:flags=area",
                str(out_dir / "f_%06d.png"),
            ],
            timeout=3600,
        )
        files = frame_paths(out_dir)
    if not files:
        raise SystemExit("[forensics] frame extraction produced no PNGs\n" + (p.stderr or "")[-600:])
    size = imread(files[0]).shape[:2]
    return {"dir": str(out_dir), "count": len(files), "height": int(size[0]), "width": int(size[1])}


def scene_cuts(video: Path, fps: float, threshold: float) -> List[int]:
    """ffmpeg scene score > threshold, snapped to the nearest source frame."""
    p = run(
        [
            FFMPEG, "-hide_banner", "-i", str(video),
            "-filter:v", f"select='gt(scene,{threshold})',showinfo",
            "-f", "null", "-",
        ],
        timeout=3600,
    )
    times = [float(m) for m in re.findall(r"pts_time:([0-9]+\.?[0-9]*)", p.stderr or "")]
    frames = sorted({int(round(t * fps)) for t in times if t > 0})
    return frames


def shot_ranges(cuts: Iterable[int], frame_count: int) -> List[Tuple[int, int]]:
    stamps = [0] + [c for c in sorted(set(cuts)) if 0 < c < frame_count] + [frame_count]
    return [(stamps[i], stamps[i + 1] - 1) for i in range(len(stamps) - 1) if stamps[i + 1] > stamps[i]]


def grey(img: np.ndarray) -> np.ndarray:
    return cv2.cvtColor(img, cv2.COLOR_BGR2GRAY)


def lab(img: np.ndarray) -> np.ndarray:
    return cv2.cvtColor(img, cv2.COLOR_BGR2LAB).astype(np.float32)


def clamp_box(box: Sequence[float], w: int, h: int) -> Tuple[int, int, int, int]:
    x, y, bw, bh = [int(round(v)) for v in box]
    x0 = max(0, min(w - 1, x))
    y0 = max(0, min(h - 1, y))
    x1 = max(x0 + 1, min(w, x + max(1, bw)))
    y1 = max(y0 + 1, min(h, y + max(1, bh)))
    return x0, y0, x1 - x0, y1 - y0


def expand_box(box: Sequence[float], pad: float, w: int, h: int) -> Tuple[int, int, int, int]:
    x, y, bw, bh = box
    return clamp_box((x - pad, y - pad, bw + 2 * pad, bh + 2 * pad), w, h)


def box_iou(a: Sequence[float], b: Sequence[float]) -> float:
    ax, ay, aw, ah = a
    bx, by, bw, bh = b
    x0, y0 = max(ax, bx), max(ay, by)
    x1, y1 = min(ax + aw, bx + bw), min(ay + ah, by + bh)
    inter = max(0.0, x1 - x0) * max(0.0, y1 - y0)
    union = aw * ah + bw * bh - inter
    return float(inter / union) if union > 0 else 0.0


def median_filter(mask: np.ndarray, k: int = 5) -> np.ndarray:
    k = max(3, k | 1)
    return cv2.medianBlur((mask.astype(np.uint8) * 255), k)


def binarize(mask: np.ndarray) -> np.ndarray:
    return (mask > 127).astype(np.uint8)


def smooth_1d(values: np.ndarray, k: int = 15) -> np.ndarray:
    k = max(3, int(k) | 1)
    kernel = np.ones(k, dtype=np.float32) / k
    return np.convolve(values.astype(np.float32), kernel, mode="same")


def reading_order(boxes: List[Dict[str, Any]], rows: int = 6) -> List[Dict[str, Any]]:
    """Group boxes into rows by vertical overlap, then sort each row left to right."""
    if not boxes:
        return []
    ordered = sorted(boxes, key=lambda b: (b["box"][1], b["box"][0]))
    out: List[Dict[str, Any]] = []
    row: List[Dict[str, Any]] = []
    row_y = None
    for b in ordered:
        y = b["box"][1]
        if row_y is None or abs(y - row_y) <= max(4, b["box"][3] * 0.6):
            row.append(b)
            row_y = y if row_y is None else (row_y * (len(row) - 1) + y) / len(row)
        else:
            out.extend(sorted(row, key=lambda x: x["box"][0]))
            row, row_y = [b], y
    out.extend(sorted(row, key=lambda x: x["box"][0]))
    return out


def downsample_for_flow(img: np.ndarray, width: int = 320) -> Tuple[np.ndarray, float]:
    h, w = img.shape[:2]
    if w <= width:
        return img, 1.0
    scale = width / float(w)
    return cv2.resize(img, (width, int(round(h * scale))), interpolation=cv2.INTER_AREA), scale


def phase_shift(a: np.ndarray, b: np.ndarray) -> Tuple[float, float]:
    """Sub-pixel translation between two same-size patches (dx, dy)."""
    a = a.astype(np.float32)
    b = b.astype(np.float32)
    win = cv2.createHanningWindow((a.shape[1], a.shape[0]), cv2.CV_32F)
    (dx, dy), _ = cv2.phaseCorrelate(a, b, win)
    return float(dx), float(dy)


def ms(frame: int, fps: float) -> float:
    return round(frame / fps * 1000.0, 1) if fps else 0.0


def pearson(a: np.ndarray, b: np.ndarray) -> float:
    a = a.astype(np.float64).ravel()
    b = b.astype(np.float64).ravel()
    if a.size < 2:
        return 0.0
    a -= a.mean()
    b -= b.mean()
    denom = math.sqrt(float((a * a).sum()) * float((b * b).sum()))
    return float((a * b).sum() / denom) if denom else 0.0
