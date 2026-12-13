#!/usr/bin/env python3
"""Step 1 - probe the user's video, extract analysis frames, detect cuts, build contact sheets."""

from __future__ import annotations

import argparse
from pathlib import Path

try:  # script mode
    from ensure_deps import ensure
except ImportError:  # pragma: no cover - package mode
    from .ensure_deps import ensure

ensure(["opencv-python-headless", "numpy", "Pillow", "imageio-ffmpeg"])

import re

import cv2
import numpy as np
from PIL import Image, ImageDraw

from reelutil import (
    ANALYSIS_WIDTH,
    FFMPEG,
    frame_paths,
    need_dir,
    need_file,
    probe_video,
    read_json,
    scene_cuts,
    shot_ranges,
    utf8,
    write_json,
    run,
)


def extract_audio(video: Path, out_wav: Path) -> bool:
    p = run([FFMPEG, "-y", "-hide_banner", "-loglevel", "error", "-i", str(video),
             "-vn", "-ac", "1", "-ar", "22050", "-f", "wav", str(out_wav)], timeout=1800)
    return p.returncode == 0 and out_wav.exists() and out_wav.stat().st_size > 1024


def contact_sheets(frames: list[Path], shots: list[tuple[int, int]], out_dir: Path,
                   per_second: float = 2.0, fps: float = 30.0, cols: int = 8, rows: int = 6) -> list[str]:
    """2 fps contact sheets, 8x6 tiles, labelled with frame + timecode + shot id."""
    step = max(1, int(round(fps / per_second)))
    picked = frames[::step][: cols * rows * 12]
    out_dir.mkdir(parents=True, exist_ok=True)
    made: list[str] = []
    tile_w = 240
    for page in range(0, len(picked), cols * rows):
        chunk = picked[page:page + cols * rows]
        if not chunk:
            continue
        first = cv2.imread(str(chunk[0]))
        th, tw = first.shape[:2]
        scale = tile_w / float(tw)
        tile_h = int(round(th * scale))
        sheet = Image.new("RGB", (cols * tile_w, rows * (tile_h + 22)), (18, 18, 18))
        draw = ImageDraw.Draw(sheet)
        for idx, path in enumerate(chunk):
            img = cv2.imread(str(path))
            if img is None:
                continue
            img = cv2.resize(img, (tile_w, tile_h), interpolation=cv2.INTER_AREA)
            r, c = divmod(idx, cols)
            x, y = c * tile_w, r * (tile_h + 22)
            sheet.paste(Image.fromarray(cv2.cvtColor(img, cv2.COLOR_BGR2RGB)), (x, y))
            fi = int(re.search(r"(\d+)", path.stem).group(1)) - 1
            sec = fi / fps if fps else 0.0
            shot = next((n for n, (a, b) in enumerate(shots, 1) if a <= fi <= b), 0)
            draw.rectangle([x, y + tile_h, x + tile_w - 1, y + tile_h + 21], fill=(0, 0, 0))
            draw.text((x + 5, y + tile_h + 4), f"f{fi}  {sec:05.2f}s  shot{shot}", fill=(235, 235, 235))
        name = out_dir / f"contact_{page // (cols * rows) + 1:02d}.png"
        sheet.save(name)
        made.append(str(name))
    return made


def main() -> int:
    utf8()
    ap = argparse.ArgumentParser(description="Probe a user-supplied Reel and build analysis frames/cuts.")
    ap.add_argument("--video", required=True, help="Path to the user's video file.")
    ap.add_argument("--workdir", required=True, help="Analysis directory to create/use.")
    ap.add_argument("--width", type=int, default=ANALYSIS_WIDTH, help="Analysis frame width (<=480).")
    ap.add_argument("--no-extract", action="store_true", help="Reuse existing frames/ in workdir.")
    args = ap.parse_args()

    video = need_file(args.video)
    work = need_dir(args.workdir)
    frames_dir = work / "frames"

    info = probe_video(video)
    fps = float(info["fps"])

    if args.no_extract and frame_paths(frames_dir):
        files = frame_paths(frames_dir)
        extracted = {"count": len(files), "width": cv2.imread(str(files[0])).shape[1],
                     "height": cv2.imread(str(files[0])).shape[0]}
        note = "reused existing frames"
    else:
        from reelutil import save_frames

        extracted = save_frames(video, frames_dir, width=min(args.width, ANALYSIS_WIDTH))
        note = "extracted every frame"

    cuts_coarse = scene_cuts(video, fps, 0.25)
    cuts_fine = scene_cuts(video, fps, 0.08)
    shots = shot_ranges(cuts_coarse, extracted["count"])
    sheets = contact_sheets(frame_paths(frames_dir), shots, work / "sheets", fps=fps)

    audio_path = work / "audio.wav"
    has_audio_file = extract_audio(video, audio_path) if info["has_audio"] else False

    probe = {
        "source": {
            "path": str(video),
            "name": video.name,
            "fps": round(fps, 6),
            "width": info["width"],
            "height": info["height"],
            "duration_s": round(float(info["duration"]), 3),
            "frame_count": extracted["count"],
            "has_audio": bool(info["has_audio"]),
            "codec": info["codec"],
            "probe_source": info["probe_source"],
        },
        "analysis": {
            "frame_dir": str(frames_dir),
            "frame_width": extracted["width"],
            "frame_height": extracted["height"],
            "scale_from_source": round(extracted["width"] / float(info["width"]), 6),
            "note": note,
        },
        "cuts": {
            "coarse_t0_25": cuts_coarse,
            "fine_t0_08": cuts_fine,
            "snapped_to_frame": True,
        },
        "shots": [{"index": i + 1, "start": a, "end": b,
                   "start_s": round(a / fps, 3) if fps else 0.0,
                   "end_s": round(b / fps, 3) if fps else 0.0} for i, (a, b) in enumerate(shots)],
        "contact_sheets": sheets,
        "audio_wav": str(audio_path) if has_audio_file else None,
    }
    write_json(work / "probe.json", probe)

    print(f"[forensics] probed {video.name}: {info['width']}x{info['height']} @ {fps:.3f} fps, "
          f"{extracted['count']} frames, {float(info['duration']):.2f}s, audio={bool(info['has_audio'])}")
    print(f"[forensics] cuts: {len(cuts_coarse)} coarse (T=0.25), {len(cuts_fine)} fine (T=0.08); "
          f"{len(shots)} shots")
    print(f"[forensics] analysis frames: {frames_dir} ({extracted['width']}px wide)")
    print(f"[forensics] LOOK AT THESE BEFORE TRUSTING NUMBERS: {', '.join(sheets) or 'none'}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
