#!/usr/bin/env python3
"""Step 12 (optional) - convert a template spec into reel_jury structural fields."""

from __future__ import annotations

import argparse
from pathlib import Path

try:
    from ensure_deps import ensure
except ImportError:  # pragma: no cover
    from .ensure_deps import ensure

ensure(["opencv-python-headless", "numpy", "Pillow", "imageio-ffmpeg"])

from reelutil import need_dir, read_json, utf8, write_json


def main() -> int:
    utf8()
    ap = argparse.ArgumentParser(description="Convert template_spec.json into a reel_jury packet skeleton.")
    ap.add_argument("--workdir", required=True)
    ap.add_argument("--out", help="Output packet path (default: <workdir>/reel_packet.json).")
    args = ap.parse_args()

    work = need_dir(args.workdir)
    spec = read_json(work / "template_spec.json")
    probe = read_json(work / "probe.json")
    if not spec or not probe:
        raise SystemExit("[forensics] need template_spec.json and probe.json")

    fps = float(spec["canvas"]["fps"]) or 30.0
    shots = spec["timeline"]["shots"]
    cuts = spec["timeline"]["cuts"]
    words = [l for l in spec["layers"] if l["type"] == "text"]
    duration = spec["canvas"]["frame_count"] / fps if fps else 0.0
    avg_shot = (sum(s["end"] - s["start"] + 1 for s in shots) / len(shots) / fps) if shots else duration
    hook = min((int(l["start_frame"]) for l in spec["layers"] if l["type"] in ("text", "tile", "polaroid")),
               default=0)

    packet = {
        "topic": "[your topic]",
        "target_audience": "[your audience]",
        "hook": "[write your hook; the structure below comes from the reference edit]",
        "on_screen_text": [l["text"]["value"] for l in words][:8] or ["[your on-screen text]"],
        "script_beats": ["[your spoken line %d]" % (i + 1) for i in range(max(3, len(words) or 4))],
        "caption": "[your caption]",
        "keywords": [],
        "target_duration_s": round(duration, 2),
        "wpm": 165,
        "forensics": {
            "source": spec["source"]["name"],
            "fps": fps,
            "duration_s": round(duration, 2),
            "cut_count": len(cuts),
            "average_shot_length_s": round(avg_shot, 2),
            "hook_first_element_frame": hook,
            "hook_first_element_ms": round(hook / fps * 1000.0, 1) if fps else 0.0,
            "words_per_second": round(len(words) / duration, 3) if duration else 0.0,
            "text_layer_count": len(words),
            "local_effect_count": len(spec.get("local_effects") or []),
            "cuts": cuts,
        },
        "notes": [
            "Structural fields are measured from the reference edit; creative text is a placeholder.",
            "Do not copy the reference's claims or media. Use your own topic, proof and licensed audio.",
            "reel_jury.py can review this structure; replace every [placeholder] before scoring prose.",
        ],
    }
    out = Path(args.out) if args.out else work / "reel_packet.json"
    write_json(out, packet)

    f = packet["forensics"]
    print(f"[forensics] packet -> {out}")
    print(f"  cuts={f['cut_count']}  avg shot={f['average_shot_length_s']}s  "
          f"hook at {f['hook_first_element_ms']}ms  words/s={f['words_per_second']}")
    print("  replace every [placeholder] with your own topic and proof before running reel_jury.py")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
