#!/usr/bin/env python3
"""Step 11 - synthetic end-to-end selftest.

Generates a video with known pop frames plus a blurred, a pixelated and a tinted
patch, runs every pipeline step as a subprocess (so the auto-install path is
exercised too), and asserts the spec recovers them. No copyrighted samples.
"""

from __future__ import annotations

import argparse
import json
import math
import shutil
import subprocess
import sys
import wave
from pathlib import Path

try:
    from ensure_deps import ensure
except ImportError:  # pragma: no cover
    from .ensure_deps import ensure

ensure(["opencv-python-headless", "numpy", "Pillow", "imageio-ffmpeg"])

import cv2
import numpy as np

from reelutil import FFMPEG, need_dir, read_json, run, utf8

HERE = Path(__file__).resolve().parent
W, H, FPS, FRAMES = 480, 854, 24, 96
CUT = 24
TILE1 = {"box": (30, 60, 150, 120), "pop": 5, "colour": (230, 120, 40)}
TILE2 = {"box": (280, 90, 130, 170), "pop": 12, "colour": (60, 200, 120), "angle": 8.0}
BLUR = {"box": (40, 230, 130, 130), "sigma": 4.0}
PIXEL = {"box": (300, 260, 130, 130), "block": 8}
TINT = {"box": (50, 470, 160, 130), "gain_bgr": (0.70, 0.95, 1.30)}
TEXT1 = {"text": "HELLO", "org": (60, 700), "frame": 30}
TEXT2 = {"text": "WORLD", "org": (60, 790), "frame": 42}
BPM = 120.0


def rounded_tile(w: int, h: int, colour, angle: float = 0.0) -> np.ndarray:
    tile = np.zeros((h, w, 3), np.uint8)
    r = min(w, h) // 8
    cv2.rectangle(tile, (r, 0), (w - r, h), colour, -1)
    cv2.rectangle(tile, (0, r), (w, h - r), colour, -1)
    for cx, cy in ((r, r), (w - r, r), (r, h - r), (w - r, h - r)):
        cv2.circle(tile, (cx, cy), r, colour, -1)
    cv2.rectangle(tile, (6, 6), (w - 7, h - 7), (245, 245, 245), 2)
    if abs(angle) > 0.01:
        M = cv2.getRotationMatrix2D((w / 2, h / 2), angle, 1.0)
        tile = cv2.warpAffine(tile, M, (w, h), flags=cv2.INTER_LINEAR, borderValue=(0, 0, 0))
    return tile


def background(tex: np.ndarray, f: int) -> np.ndarray:
    ox = 20 + int(f * 1.6)
    oy = 10 + int(8 * math.sin(f / 9.0))
    return tex[oy:oy + H, ox:ox + W].copy()


def build_texture(rng: np.random.Generator) -> np.ndarray:
    """High-frequency texture: local blur/pixelate is only measurable on detail."""
    big = rng.integers(0, 255, (H + 320, W + 360, 3), dtype=np.uint8)
    big = cv2.GaussianBlur(big, (3, 3), 0)
    for _ in range(160):
        x = int(rng.integers(0, big.shape[1] - 60))
        y = int(rng.integers(0, big.shape[0] - 60))
        w = int(rng.integers(8, 44))
        h = int(rng.integers(8, 44))
        c = tuple(int(v) for v in rng.integers(0, 255, 3))
        cv2.rectangle(big, (x, y), (x + w, y + h), c, -1)
    for _ in range(240):
        p1 = (int(rng.integers(0, big.shape[1])), int(rng.integers(0, big.shape[0])))
        p2 = (p1[0] + int(rng.integers(-120, 120)), p1[1] + int(rng.integers(-120, 120)))
        g = int(rng.integers(10, 245))
        cv2.line(big, p1, p2, (g, g, g), 1)
    for _ in range(80):
        x = int(rng.integers(0, big.shape[1] - 40))
        y = int(rng.integers(0, big.shape[0] - 40))
        cv2.circle(big, (x, y), int(rng.integers(4, 18)), (255, 255, 255), 1)
    return big


def write_frames(frames_dir: Path) -> None:
    rng = np.random.default_rng(7)
    tex = build_texture(rng)
    frames_dir.mkdir(parents=True, exist_ok=True)
    for old in frames_dir.glob("*.png"):
        old.unlink()
    t1 = rounded_tile(*TILE1["box"][2:], TILE1["colour"])
    t2 = rounded_tile(*TILE2["box"][2:], TILE2["colour"], TILE2["angle"])
    for f in range(FRAMES):
        if f < CUT:
            frame = np.zeros((H, W, 3), np.uint8)
            if f >= TILE1["pop"]:
                x, y, w, h = TILE1["box"]
                frame[y:y + h, x:x + w] = t1
            if f >= TILE2["pop"]:
                x, y, w, h = TILE2["box"]
                frame[y:y + h, x:x + w] = t2
        else:
            frame = background(tex, f)

            x, y, w, h = BLUR["box"]
            # A known high-contrast step makes the blur sigma identifiable.
            cv2.rectangle(frame, (x + 18, y + 18), (x + w - 18, y + h // 2 - 4), (250, 250, 250), -1)
            cv2.rectangle(frame, (x + 18, y + h // 2 + 4), (x + w - 18, y + h - 18), (8, 8, 8), -1)
            frame[y:y + h, x:x + w] = cv2.GaussianBlur(frame[y:y + h, x:x + w], (0, 0), BLUR["sigma"])

            x, y, w, h = PIXEL["box"]
            b = PIXEL["block"]
            small = cv2.resize(frame[y:y + h, x:x + w], (w // b, h // b), interpolation=cv2.INTER_AREA)
            frame[y:y + h, x:x + w] = cv2.resize(small, (w, h), interpolation=cv2.INTER_NEAREST)

            x, y, w, h = TINT["box"]
            roi = frame[y:y + h, x:x + w].astype(np.float32) * np.array(TINT["gain_bgr"], np.float32)
            frame[y:y + h, x:x + w] = np.clip(roi, 0, 255).astype(np.uint8)

            for t in (TEXT1, TEXT2):
                if f >= t["frame"]:
                    cv2.putText(frame, t["text"], (t["org"][0], t["org"][1]),
                                cv2.FONT_HERSHEY_SIMPLEX, 1.7, (255, 255, 255), 4, cv2.LINE_AA)
        cv2.imwrite(str(frames_dir / f"sim_{f:06d}.png"), frame)


def write_audio(path: Path, seconds: float = FRAMES / FPS) -> None:
    sr = 22050
    n = int(sr * seconds)
    y = np.zeros(n, np.float32)
    rng = np.random.default_rng(3)
    period = 60.0 / BPM
    t = 0.0
    while t < seconds:
        i = int(t * sr)
        L = min(400, n - i)
        env = np.exp(-np.linspace(0, 8, L)).astype(np.float32)
        y[i:i + L] += (0.6 * rng.standard_normal(L) * env)
        t += period
    y = np.clip(y / (np.abs(y).max() + 1e-6) * 0.8, -1, 1)
    pcm = (y * 32767).astype(np.int16)
    with wave.open(str(path), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sr)
        wf.writeframes(pcm.tobytes())


def make_video(out_dir: Path) -> Path:
    frames = need_dir(out_dir / "src_frames")
    write_frames(frames)
    audio = out_dir / "click.wav"
    write_audio(audio)
    video = out_dir / "synthetic_reel.mp4"
    p = run([FFMPEG, "-y", "-hide_banner", "-loglevel", "error",
             "-framerate", str(FPS), "-start_number", "0", "-i", str(frames / "sim_%06d.png"),
             "-i", str(audio), "-c:v", "libx264", "-pix_fmt", "yuv420p", "-crf", "16",
             "-c:a", "aac", "-shortest", str(video)], timeout=1800)
    if p.returncode != 0 or not video.exists():
        raise SystemExit("[selftest] could not encode the synthetic video\n" + (p.stderr or "")[-600:])
    return video


def step(script: str, args: list[str]) -> None:
    cmd = [sys.executable, "-X", "utf8", str(HERE / script)] + args
    p = subprocess.run(cmd, cwd=str(HERE), capture_output=True, text=True, errors="replace", timeout=3600)
    if p.returncode != 0:
        print(f"\n[selftest] FAILED: {script} exited {p.returncode}")
        print(p.stdout[-3000:])
        print(p.stderr[-3000:])
        raise SystemExit(1)
    for line in (p.stdout or "").strip().splitlines()[-3:]:
        print(f"    {line}")


def iou(a, b) -> float:
    ax, ay, aw, ah = a
    bx, by, bw, bh = b
    x0, y0 = max(ax, bx), max(ay, by)
    x1, y1 = min(ax + aw, bx + bw), min(ay + ah, by + bh)
    inter = max(0, x1 - x0) * max(0, y1 - y0)
    return inter / float(max(1, aw * ah + bw * bh - inter))


def check(name: str, ok: bool, detail: str = "") -> bool:
    print(f"  {'PASS' if ok else 'FAIL'}  {name}{('  ' + detail) if detail else ''}")
    return ok


def main() -> int:
    utf8()
    ap = argparse.ArgumentParser(description="Synthetic end-to-end selftest for Reel Template Forensics.")
    ap.add_argument("--out", default=str(HERE / "_selftest_run"))
    ap.add_argument("--keep", action="store_true", help="Keep the previous run instead of wiping it.")
    args = ap.parse_args()

    root = Path(args.out)
    if root.exists() and not args.keep:
        shutil.rmtree(root, ignore_errors=True)
    work = need_dir(root / "work")

    print("[selftest] building synthetic video (known pops, blur, pixelate, tint, 120 BPM clicks)")
    video = make_video(root)

    print("[selftest] running the pipeline through the CLI (auto-install path included)")
    step("probe_segment.py", ["--video", str(video), "--workdir", str(work)])
    step("appear_map.py", ["--workdir", str(work)])
    step("text_words.py", ["--workdir", str(work)])
    step("clip_mask.py", ["--workdir", str(work)])
    step("speed_motion.py", ["--workdir", str(work)])
    step("local_effects.py", ["--workdir", str(work)])
    step("audio_beats.py", ["--workdir", str(work)])
    step("build_spec.py", ["--workdir", str(work)])
    step("render_template.py", ["--spec", str(work / "template_spec.json"),
                                "--out", str(work / "render"), "--scale", "0.45", "--frames", "0,30,48,60"])
    step("verify_overlay.py", ["--workdir", str(work), "--frames", "5,12,30,48"])
    step("forensics_to_packet.py", ["--workdir", str(work)])

    probe = read_json(work / "probe.json")
    appear = read_json(work / "appear_map.json", {}) or {}
    words = (read_json(work / "text_words.json", {}) or {}).get("words", [])
    effects = (read_json(work / "local_effects.json", {}) or {}).get("regions", [])
    audio = read_json(work / "audio_beats.json", {}) or {}
    spec = read_json(work / "template_spec.json", {}) or {}
    verify = read_json(work / "verify" / "verify_report.json", {}) or {}
    packet = read_json(work / "reel_packet.json", {}) or {}

    ok = True
    print("\n[selftest] assertions")
    ok &= check("probe fps/frames", abs(float(probe["source"]["fps"]) - FPS) < 0.01
                and abs(int(probe["source"]["frame_count"]) - FRAMES) <= 2,
                f"fps={probe['source']['fps']} frames={probe['source']['frame_count']}")

    cut_frames = set(probe["cuts"]["coarse_t0_25"]) | set(probe["cuts"]["fine_t0_08"])
    ok &= check("cut recovered", any(abs(c - CUT) <= 1 for c in cut_frames), f"cuts={sorted(cut_frames)[:6]}")

    pops = sorted(t["pop_frame"] for t in appear.get("tiles", []))
    ok &= check("pop frames recovered", any(abs(p - TILE1["pop"]) <= 1 for p in pops)
                and any(abs(p - TILE2["pop"]) <= 1 for p in pops), f"pops={pops}")

    tile_boxes = [t["box"] for t in appear.get("tiles", [])]
    ok &= check("tile boxes", any(iou(b, TILE1["box"]) > 0.45 for b in tile_boxes)
                and any(iou(b, TILE2["box"]) > 0.45 for b in tile_boxes),
                f"boxes={tile_boxes}")

    onsets = sorted(w["onset_frame"] for w in words)
    ok &= check("word onsets recovered", any(abs(o - TEXT1["frame"]) <= 1 for o in onsets)
                and any(abs(o - TEXT2["frame"]) <= 1 for o in onsets), f"onsets={onsets}")

    def find_effect(kind, box):
        for e in effects:
            if e["effect"] == kind and iou(e["region"]["box"], box) > 0.25:
                return e
        return None

    blur = find_effect("gaussian_blur", BLUR["box"])
    ok &= check("blur sigma", bool(blur) and abs(float(blur["params"].get("sigma_px", 0)) - BLUR["sigma"]) <= 1.5,
                f"got {blur['params'].get('sigma_px') if blur else None} "
                f"via {blur['params'].get('method') if blur else None}")

    pix = find_effect("pixelate", PIXEL["box"])
    ok &= check("pixelate block", bool(pix) and abs(int(pix["params"].get("block_px", 0)) - PIXEL["block"]) <= 2,
                f"got {pix['params'].get('block_px') if pix else None}")

    tint = find_effect("tint", TINT["box"])
    gain_ok = bool(tint) and float(tint["params"]["gain_bgr"][2]) > float(tint["params"]["gain_bgr"][0])
    ok &= check("tint (warm) recovered", gain_ok,
                f"gain_bgr={tint['params'].get('gain_bgr') if tint else None}")

    ok &= check("audio BPM", bool(audio.get("bpm")) and abs(float(audio["bpm"]) - BPM) <= 6,
                f"bpm={audio.get('bpm')}")

    ok &= check("spec layers", len(spec.get("layers", [])) >= 6, f"layers={len(spec.get('layers', []))}")
    ok &= check("spec local effects", len(spec.get("local_effects", [])) >= 3,
                f"effects={len(spec.get('local_effects', []))}")
    ok &= check("verification report", bool(verify) and "pass" in verify,
                f"pass={verify.get('pass')} failures={verify.get('failures')}")
    ok &= check("reel_jury packet", int((packet.get("forensics") or {}).get("cut_count", 0)) >= 1,
                f"cuts={(packet.get('forensics') or {}).get('cut_count')}")

    print("\n[selftest]", "PASS" if ok else "FAIL")
    print(f"[selftest] artifacts: {root}")
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
