#!/usr/bin/env python3
"""Step 7 - tempo/beats and the offset from every cut and word pop to the nearest beat."""

from __future__ import annotations

import argparse
import subprocess
from pathlib import Path
from typing import Any, Dict, List, Tuple

try:
    from ensure_deps import ensure
except ImportError:  # pragma: no cover
    from .ensure_deps import ensure

ensure(["opencv-python-headless", "numpy", "Pillow", "imageio-ffmpeg"])

import numpy as np

from reelutil import FFMPEG, need_dir, read_json, run, utf8, write_json

SR = 22050
HOP = 512
N_FFT = 1024


def decode_pcm(wav: Path) -> np.ndarray:
    p = subprocess.run(
        [FFMPEG, "-v", "error", "-i", str(wav), "-f", "f32le", "-ac", "1", "-ar", str(SR), "-"],
        capture_output=True, timeout=1800,
    )
    if p.returncode != 0 or not p.stdout:
        raise SystemExit("[forensics] could not decode audio\n" + (p.stderr or b"")[-400:].decode("utf-8", "replace"))
    return np.frombuffer(p.stdout, dtype=np.float32).copy()


def spectral_flux(y: np.ndarray) -> np.ndarray:
    if y.size < N_FFT * 4:
        return np.zeros(1, np.float32)
    win = np.hanning(N_FFT).astype(np.float32)
    frames = np.lib.stride_tricks.sliding_window_view(y, N_FFT)[::HOP]
    spec = np.abs(np.fft.rfft(frames * win, axis=1)).astype(np.float64)
    flux = np.zeros(spec.shape[0], np.float64)
    flux[1:] = np.maximum(0.0, np.diff(spec, axis=0)).sum(axis=1)
    peak = float(flux.max()) if flux.size else 0.0
    if peak > 0 and np.isfinite(peak):
        flux = flux / peak
    return np.nan_to_num(flux, nan=0.0, posinf=0.0, neginf=0.0)


def tempo_from_flux(flux: np.ndarray) -> Tuple[float, float]:
    ac = np.correlate(flux, flux, mode="full")[len(flux) - 1:]
    if ac.size < 10 or ac[0] <= 0:
        return 0.0, 0.0
    fps = SR / HOP
    lo = int(60.0 / 220.0 * fps)
    hi = int(60.0 / 50.0 * fps)
    hi = min(hi, ac.size - 2)
    if hi <= lo + 2:
        return 0.0, 0.0
    window = ac[lo:hi]
    peak = float(window.max()) if window.size else 0.0
    picks = [i for i in range(1, len(window) - 1)
             if window[i] >= window[i - 1] and window[i] >= window[i + 1] and window[i] >= 0.85 * peak]
    # Prefer the fastest strong periodicity so a 120 BPM click is not read as 60 BPM.
    lag = (min(picks) if picks else int(np.argmax(window))) + lo
    a, b, c = ac[lag - 1], ac[lag], ac[lag + 1] if lag + 1 < ac.size else 0.0
    denom = (a - 2 * b + c)
    delta = 0.5 * (a - c) / denom if abs(denom) > 1e-9 else 0.0
    lag = lag + float(np.clip(delta, -0.5, 0.5))
    bpm = 60.0 * fps / lag if lag else 0.0
    while bpm > 200.0 and bpm / 2.0 >= 50.0:
        bpm /= 2.0
    while 0.0 < bpm < 50.0 and bpm * 2.0 <= 220.0:
        bpm *= 2.0
    return round(float(bpm), 2), round(float(ac[int(round(lag))] / (ac[0] + 1e-9)), 3)


def peaks(flux: np.ndarray, min_gap_s: float = 0.12) -> List[float]:
    fps = SR / HOP
    thr = float(flux.mean() + 0.60 * flux.std())
    out: List[float] = []
    last = -1e9
    for i in range(1, len(flux) - 1):
        if flux[i] >= thr and flux[i] >= flux[i - 1] and flux[i] >= flux[i + 1]:
            t = i * HOP / SR
            if t - last >= min_gap_s:
                out.append(round(t, 4))
                last = t
    return out


def nearest_offset(t: float, beats: List[float]) -> Tuple[float | None, float | None]:
    if not beats:
        return None, None
    best = min(beats, key=lambda b: abs(b - t))
    return round((t - best) * 1000.0, 1), round(best, 4)


def main() -> int:
    utf8()
    ap = argparse.ArgumentParser(description="Beat grid and cut/word-pop offsets.")
    ap.add_argument("--workdir", required=True)
    ap.add_argument("--librosa", action="store_true",
                    help="Try librosa first (installed only when this flag is used).")
    args = ap.parse_args()

    work = need_dir(args.workdir)
    probe = read_json(work / "probe.json")
    if not probe:
        raise SystemExit("[forensics] run probe_segment.py first")
    wav = probe.get("audio_wav")
    if not wav or not Path(wav).exists():
        payload = {"bpm": None, "beats_s": [], "reason": "no audio stream found in the source video",
                   "cuts": [], "word_pops": [], "downgrades": []}
        write_json(work / "audio_beats.json", payload)
        print("[forensics] no audio stream; beat analysis skipped")
        return 0

    fps = float(probe["source"]["fps"])
    downgrades: List[str] = []
    bpm = 0.0
    beats: List[float] = []
    source = "numpy spectral flux"

    if args.librosa:
        rep = ensure(["librosa"], optional=True)
        if "librosa" not in rep.get("unavailable", []):
            try:
                import librosa  # type: ignore

                y, sr = librosa.load(str(wav), sr=SR, mono=True)
                tempo, beat_frames = librosa.beat.beat_track(y=y, sr=sr, hop_length=HOP)
                bpm = float(np.atleast_1d(tempo)[0])
                beats = [round(float(v), 4) for v in librosa.frames_to_time(beat_frames, sr=sr, hop_length=HOP)]
                source = "librosa"
            except Exception as exc:
                downgrades.append(f"librosa failed ({type(exc).__name__}); using numpy spectral flux")
        else:
            downgrades.append("librosa could not be installed; using numpy spectral flux")

    if not beats:
        y = decode_pcm(Path(wav))
        flux = spectral_flux(y)
        bpm, strength = tempo_from_flux(flux)
        beats = peaks(flux)
        source = "numpy spectral flux"
        downgrades.append(f"numpy fallback tempo strength = {strength}")

    if not beats and bpm:
        period = 60.0 / bpm
        count = int(max(1, (len(decode_pcm(Path(wav))) / float(SR)) / period))
        beats = [round(i * period, 4) for i in range(count)]

    cuts = []
    for c in probe["cuts"]["coarse_t0_25"]:
        t = c / fps if fps else 0.0
        delta, beat = nearest_offset(t, beats)
        cuts.append({"frame": c, "time_s": round(t, 4), "nearest_beat_s": beat, "offset_ms": delta})

    words = (read_json(work / "text_words.json", {}) or {}).get("words", [])
    pops = []
    for wd in words:
        t = wd["onset_frame"] / fps if fps else 0.0
        delta, beat = nearest_offset(t, beats)
        pops.append({"id": wd["id"], "frame": wd["onset_frame"], "time_s": round(t, 4),
                     "nearest_beat_s": beat, "offset_ms": delta})

    payload = {
        "bpm": round(bpm, 2) if bpm else None,
        "beat_count": len(beats),
        "beats_s": beats[:4000],
        "source": source,
        "cuts": cuts,
        "word_pops": pops,
        "downgrades": downgrades,
        "notes": ["offset_ms = event time - nearest beat (positive = event lands after the beat)."],
    }
    write_json(work / "audio_beats.json", payload)

    print(f"[forensics] audio: {source}, BPM={payload['bpm']}, beats={len(beats)}")
    def off(v):
        return f"{v:+.0f} ms" if v is not None else "no beat"

    for c in cuts[:8]:
        print(f"  cut f{c['frame']} {c['time_s']:.3f}s -> beat {c['nearest_beat_s']} ({off(c['offset_ms'])})")
    for p in pops[:8]:
        print(f"  {p['id']} f{p['frame']} {p['time_s']:.3f}s -> beat {p['nearest_beat_s']} ({off(p['offset_ms'])})")
    for d in downgrades:
        print(f"[forensics] downgrade: {d}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
