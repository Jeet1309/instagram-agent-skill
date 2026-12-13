#!/usr/bin/env python3
"""Step 8 - merge every measurement into template_spec.json and Template_Guide.md."""

from __future__ import annotations

import argparse
from pathlib import Path
from typing import Any, Dict, List, Sequence

try:
    from ensure_deps import ensure
except ImportError:  # pragma: no cover
    from .ensure_deps import ensure

ensure(["opencv-python-headless", "numpy", "Pillow", "imageio-ffmpeg"])

from reelutil import need_dir, read_json, utf8, write_json

TOL = {"tile": 3, "text": 3, "polaroid": 10, "media_slot": 10, "shape": 10, "sticker": 3}


def scale_box(box: Sequence[float], sx: float, sy: float) -> List[int]:
    return [int(round(box[0] * sx)), int(round(box[1] * sy)),
            max(1, int(round(box[2] * sx))), max(1, int(round(box[3] * sy)))]


def fit_content(aw: int, ah: int, cw: int, ch: int) -> Dict[str, float]:
    """Fit the source aspect into the canvas with letterboxing (never stretch)."""
    s = min(cw / float(aw), ch / float(ah))
    w, h = int(round(aw * s)), int(round(ah * s))
    return {"x": (cw - w) // 2, "y": (ch - h) // 2, "w": w, "h": h, "scale": s}


def canvas_box(box: Sequence[float], content: Dict[str, float]) -> List[int]:
    s = content["scale"]
    return [int(round(content["x"] + box[0] * s)), int(round(content["y"] + box[1] * s)),
            max(1, int(round(box[2] * s))), max(1, int(round(box[3] * s)))]


def first_shot_for(probe: Dict[str, Any], frame: int) -> Dict[str, Any]:
    for s in probe["shots"]:
        if s["start"] <= frame <= s["end"]:
            return s
    return probe["shots"][-1]


def main() -> int:
    utf8()
    ap = argparse.ArgumentParser(description="Build template_spec.json + Template_Guide.md.")
    ap.add_argument("--workdir", required=True)
    ap.add_argument("--canvas", default="1080x1920")
    args = ap.parse_args()

    work = need_dir(args.workdir)
    probe = read_json(work / "probe.json")
    if not probe:
        raise SystemExit("[forensics] run probe_segment.py first")
    appear = read_json(work / "appear_map.json", {}) or {}
    words_doc = read_json(work / "text_words.json", {}) or {}
    clip = read_json(work / "clip_mask.json", {}) or {}
    motion = read_json(work / "speed_motion.json", {}) or {}
    local = read_json(work / "local_effects.json", {}) or {}
    audio = read_json(work / "audio_beats.json", {}) or {}

    cw, ch = [int(v) for v in args.canvas.lower().split("x")]
    aw = int(probe["analysis"]["frame_width"])
    ah = int(probe["analysis"]["frame_height"])
    content = fit_content(aw, ah, cw, ch)
    s = content["scale"]
    sx = sy = s
    fps = float(probe["source"]["fps"])
    frame_count = int(probe["source"]["frame_count"])

    shots_by_index = {s["index"]: s for s in probe["shots"]}
    speed_by_index = {s["index"]: s for s in (motion.get("shots") or [])}
    mask_by_index = {i + 1: s for i, s in enumerate(clip.get("shots") or [])}
    cut_types = {c["frame"]: c["type"] for c in (motion.get("cuts") or [])}

    layers: List[Dict[str, Any]] = []

    # 1) clip / media slots, one per shot
    for si, shot in shots_by_index.items():
        m = mask_by_index.get(si, {})
        series = m.get("box_series") or []
        animated = False
        box_keyframes = None
        if len(series) >= 2:
            xs = [b["box"][0] for b in series] + [b["box"][0] + b["box"][2] for b in series]
            ys = [b["box"][1] for b in series] + [b["box"][1] + b["box"][3] for b in series]
            animated = ((max(xs) - min(xs) > 4) or (max(ys) - min(ys) > 4)) and not m.get("no_footage")
        if animated:
            box_keyframes = [[int(b["frame"]), canvas_box(b["box"], content)] for b in series]
            box = box_keyframes[0][1]
        else:
            box = canvas_box(m.get("box_50") or [0, 0, aw, ah], content)
        sp = speed_by_index.get(si, {})
        layers.append({
            "id": f"clip_{si:02d}",
            "type": "media_slot",
            "slot": f"clip_{si:02d}",
            "z": 0,
            "start_frame": shot["start"],
            "end_frame": shot["end"],
            "box": box,
            "box_keyframes": box_keyframes,
            "transforms": [[shot["start"], {"dx": 0, "dy": 0, "scale": 1.0, "rotation_deg": 0, "opacity": 1.0}]],
            "mask": {
                "shape": "rect",
                "radius_px": round(float(m.get("corner_radius_px", 0)) * s, 1),
                "feather_sigma_px": round(float(m.get("feather_sigma_px", 0)) * s, 2),
                "animated": bool(animated),
            },
            "effects": [],
            "speed": float(sp.get("speed", 1.0)),
            "transition": {
                "in": cut_types.get(shot["start"], "hard_cut"),
                "out": "hard_cut",
                "duration_frames": 0,
            },
            "tolerance": {"box_px": TOL["media_slot"], "frame": 1},
            "confidence": 0.85 if m else 0.6,
            "provenance": "clip_mask.py + speed_motion.py",
        })

    # 2) pop-in tiles / polaroids
    for ti, tile in enumerate(appear.get("tiles") or [], 1):
        tilt = float(tile.get("tilt_deg") or 0.0)
        is_polaroid = abs(tilt) >= 0.75
        shot = first_shot_for(probe, int(tile["pop_frame"]))
        layers.append({
            "id": f"tile_{ti:02d}",
            "type": "polaroid" if is_polaroid else "tile",
            "slot": f"tile_{ti:02d}",
            "z": 30 if is_polaroid else 10,
            "start_frame": int(tile["pop_frame"]),
            "end_frame": shot["end"],
            "box": canvas_box(tile["box"], content),
            "transforms": [[int(tile["pop_frame"]),
                            {"dx": 0, "dy": 0, "scale": 1.0, "rotation_deg": tilt, "opacity": 1.0}]],
            "mask": {"shape": "rect", "radius_px": 0, "feather_sigma_px": 0.0},
            "effects": [],
            "speed": 1.0,
            "transition": {"in": "pop", "out": "cut", "duration_frames": 0},
            "tolerance": {"box_px": TOL["polaroid" if is_polaroid else "tile"], "frame": 1},
            "confidence": 0.75 if not tile.get("uncertainty_px") else 0.55,
            "provenance": "appear_map.py",
        })

    # 3) words, left-to-right order per row, frame accurate
    words = words_doc.get("words") or []
    for wi, wd in enumerate(words, 1):
        onset = int(wd["onset_frame"])
        later = [int(w["onset_frame"]) for w in words if int(w["onset_frame"]) > onset]
        shot = first_shot_for(probe, onset)
        end = min(later) - 1 if later and min(later) - onset <= int(fps * 6) else shot["end"]
        layers.append({
            "id": f"text_{wi:02d}",
            "type": "text",
            "slot": "",
            "z": 20,
            "start_frame": onset,
            "end_frame": max(onset, end),
            "box": canvas_box(wd["ink_box"], content),
            "transforms": [[onset, {"dx": 0, "dy": 0, "scale": 1.0, "rotation_deg": 0, "opacity": 1.0}]],
            "mask": {"shape": "rect", "radius_px": 0, "feather_sigma_px": 0.0},
            "effects": [],
            "speed": 1.0,
            "transition": {"in": wd.get("animation", "pop"), "out": "cut", "duration_frames": 0},
            "text": {
                "value": wd.get("text") or "[word]",
                "font_px": round(float(wd["font_size_px"]) * s, 1),
                "colour_rgb": wd["colour_rgb"],
                "animation": wd.get("animation", "pop"),
                "align": "center",
            },
            "tolerance": {"box_px": TOL["text"], "frame": 1},
            "confidence": float(wd.get("confidence", 0.6)),
            "provenance": "text_words.py",
        })

    # 4) local effects: documented on layers and applied as a post pass
    local_scaled: List[Dict[str, Any]] = []
    unconfirmed: List[Dict[str, Any]] = []
    for fx in local.get("regions") or []:
        if fx.get("effect") == "unknown_local_effect" or float(fx.get("confidence", 0)) < 0.50:
            unconfirmed.append({
                "id": fx.get("id"),
                "effect": fx.get("effect"),
                "region": canvas_box(fx["region"]["box"], content),
                "start_frame": fx.get("start_frame"),
                "end_frame": fx.get("end_frame"),
                "confidence": fx.get("confidence", 0.0),
                "measurements": fx.get("measurements", {}),
            })
            continue
        region = canvas_box(fx["region"]["box"], content)
        item = {
            "id": fx["id"],
            "type": fx["effect"],
            "start_frame": int(fx["start_frame"]),
            "end_frame": int(fx["end_frame"]),
            "region": region,
            "shape": fx["region"].get("shape", "rect"),
            "feather_px": round(float(fx["region"].get("feather_px", 0.0)) * s, 2),
            "params": fx.get("params", {}),
            "confidence": float(fx.get("confidence", 0.0)),
            "measurements": fx.get("measurements", {}),
            "applied_in": "post_pass",
        }
        if "sigma_px" in item["params"]:
            item["params"]["sigma_px_canvas"] = round(float(item["params"]["sigma_px"]) * s, 2)
        if "block_px" in item["params"]:
            item["params"]["block_px_canvas"] = max(2, int(round(float(item["params"]["block_px"]) * s)))
        local_scaled.append(item)

        for layer in layers:
            if layer["type"] in ("media_slot", "tile", "polaroid") and _overlap(region, layer["box"]) >= 0.5:
                layer["effects"].append({**item, "applied_in": "post_pass"})
                break

    spec = {
        "schema_version": "1.0",
        "source": {
            "name": probe["source"]["name"],
            "fps": fps,
            "width": probe["source"]["width"],
            "height": probe["source"]["height"],
            "duration_s": probe["source"]["duration_s"],
            "frame_count": frame_count,
            "has_audio": probe["source"]["has_audio"],
        },
        "canvas": {
            "width": cw, "height": ch, "fps": fps, "frame_count": frame_count,
            "duration_s": round(frame_count / fps, 3) if fps else 0.0,
            "background": "#000000",
        },
        "analysis": {"width": aw, "height": ah},
        "content": content,
        "timeline": {
            "cuts": probe["cuts"]["coarse_t0_25"],
            "shots": [
                {
                    "index": si,
                    "start": s["start"],
                    "end": s["end"],
                    "speed": float(speed_by_index.get(si, {}).get("speed", 1.0)),
                    "transition_in": cut_types.get(s["start"], "hard_cut"),
                }
                for si, s in shots_by_index.items()
            ],
        },
        "audio": {
            "bpm": audio.get("bpm"),
            "beats_s": (audio.get("beats_s") or [])[:400],
            "note": "Audio is not embedded. Use your own licensed track; beat offsets are in audio_beats.json.",
        },
        "local_effects": sorted(local_scaled, key=lambda e: -e["confidence"])[:6],
        "unconfirmed_local_effects": unconfirmed,
        "layers": layers,
        "unmeasured": [
            "font family and exact typeface",
            "exact colour LUT / editor preset names",
            "source footage and photos (not embedded)",
            "original audio track (not embedded)",
            "sub-pixel motion blur and codec-specific artefacts",
        ],
        "privacy": "No source frames, audio or photos are embedded. Face boxes were used only to locate effects; no identity data was stored.",
    }

    write_json(work / "template_spec.json", spec)
    guide = render_guide(spec, work)
    (work / "Template_Guide.md").write_text(guide, encoding="utf-8")

    print(f"[forensics] spec: {len(layers)} layers on {cw}x{ch}, {len(local_scaled)} local effects")
    print(f"[forensics] wrote {work / 'template_spec.json'}")
    print(f"[forensics] wrote {work / 'Template_Guide.md'}")
    return 0


def _overlap(a: Sequence[int], b: Sequence[int]) -> float:
    ax, ay, aw, ah = a
    bx, by, bw, bh = b
    x0, y0 = max(ax, bx), max(ay, by)
    x1, y1 = min(ax + aw, bx + bw), min(ay + ah, by + bh)
    inter = max(0, x1 - x0) * max(0, y1 - y0)
    return inter / float(max(1, aw * ah))


def render_guide(spec: Dict[str, Any], work: Path) -> str:
    c = spec["canvas"]
    s = spec["source"]
    lines = [
        "# Reel Template Guide",
        "",
        f"Source: `{s['name']}` - {s['width']}x{s['height']} @ {s['fps']:.3f} fps, "
        f"{s['frame_count']} frames ({s['duration_s']}s).",
        f"Rebuild canvas: **{c['width']}x{c['height']}** @ {c['fps']:.3f} fps. "
        "All boxes are canvas pixels. Timings are frames (0-based).",
        "",
        "> This guide describes structure only. It contains no source frames, photos or audio.",
        "> Use your own media in the named slots and your own licensed audio.",
        "",
        "## Shots",
        "",
        "| # | Frames | Time | Speed | Transition in |",
        "| --- | --- | --- | --- | --- |",
    ]
    for sh in spec["timeline"]["shots"]:
        t0 = sh["start"] / c["fps"] if c["fps"] else 0
        t1 = sh["end"] / c["fps"] if c["fps"] else 0
        lines.append(f"| {sh['index']} | {sh['start']}-{sh['end']} | {t0:.2f}-{t1:.2f}s | "
                     f"{sh['speed']}x | {sh['transition_in']} |")

    lines += ["", "## Clip-wise template", "",
              "| Shot | Frames | Duration | Clip slot | Speed | Mask | Transition |",
              "| --- | --- | --- | --- | --- | --- | --- |"]
    clip_by_shot = {l["id"]: l for l in spec["layers"] if l["type"] == "media_slot"}
    for sh in spec["timeline"]["shots"]:
        lid = f"clip_{sh['index']:02d}"
        layer = clip_by_shot.get(lid, {})
        m = layer.get("mask") or {}
        lines.append(f"| {sh['index']} | {sh['start']}-{sh['end']} | "
                     f"{(sh['end'] - sh['start'] + 1) / c['fps']:.2f}s | `{lid}` | {sh['speed']}x | "
                     f"{m.get('shape', '-')} r={m.get('radius_px', 0)} | {sh['transition_in']} |")

    lines += ["", "## Layers", "",
              "| ID | Type | Slot | Frames | Box (x,y,w,h) | Mask | Speed | Tolerance | Conf |",
              "| --- | --- | --- | --- | --- | --- | --- | --- | --- |"]
    for l in spec["layers"]:
        m = l["mask"]
        mask = f"{m['shape']} r={m.get('radius_px', 0)} σ={m.get('feather_sigma_px', 0)}"
        lines.append(f"| {l['id']} | {l['type']} | {l.get('slot') or '-'} | "
                     f"{l['start_frame']}-{l['end_frame']} | {tuple(l['box'])} | {mask} | "
                     f"{l.get('speed', 1)}x | ±{l['tolerance']['box_px']}px/±{l['tolerance']['frame']}f | "
                     f"{l.get('confidence', 0):.2f} |")

    words = [l for l in spec["layers"] if l["type"] == "text"]
    if words:
        lines += ["", "## Words", "",
                  "| ID | Frame | Time | Text | Colour | Font px | Animation |",
                  "| --- | --- | --- | --- | --- | --- | --- |"]
        for l in words:
            t = l["start_frame"] / c["fps"] if c["fps"] else 0
            lines.append(f"| {l['id']} | {l['start_frame']} | {t:.3f}s | "
                         f"{l['text']['value']} | {tuple(l['text']['colour_rgb'])} | "
                         f"{l['text']['font_px']} | {l['text']['animation']} |")

    fx = spec.get("local_effects") or []
    if fx:
        lines += ["", "## Local effects", "",
                  "| ID | Effect | Frames | Region | Params | Conf |",
                  "| --- | --- | --- | --- | --- | --- |"]
        for e in fx:
            params = ", ".join(f"{k}={v}" for k, v in e["params"].items()
                               if isinstance(v, (int, float, str)))
            lines.append(f"| {e['id']} | {e['type']} | {e['start_frame']}-{e['end_frame']} | "
                         f"{tuple(e['region'])} | {params or 'raw measurements'} | {e['confidence']:.2f} |")

    clips = [l for l in spec["layers"] if l["type"] in ("media_slot", "tile", "polaroid")]
    lines += ["", "## Clips", "",
              "| Slot | Depth on screen | Notes |", "| --- | --- | --- |"]
    for l in clips:
        frames = l["end_frame"] - l["start_frame"] + 1
        lines.append(f"| `{l['slot']}` | {frames} f ({frames / c['fps']:.2f}s) | "
                     f"{'follows the source clip speed ' + str(l.get('speed')) + 'x' if l['type'] == 'media_slot' else 'pop-in layer'} |")

    lines += [
        "", "## Not measured", "",
        *[f"- {u}" for u in spec.get("unmeasured", [])],
        "", "## Copy-paste agent prompt", "",
        "```text",
        "Rebuild this Reel from template_spec.json.",
        f"Canvas {c['width']}x{c['height']} at {c['fps']} fps, {c['frame_count']} frames.",
        "Use my own photos/clips in the named slots (clip_01, tile_01, polaroid_01, ...) and my own licensed audio.",
        "Keep every start_frame/end_frame exactly; text must pop on its frame and fit its ink box.",
        "Apply each local effect inside its region with the stated parameters.",
        "Do not add narration or claims that are not in the spec.",
        f"Verification tolerances: text/tile ±{TOL['text']}px and ±1 frame; polaroid/mask ±{TOL['polaroid']}px.",
        "```",
    ]
    return "\n".join(lines) + "\n"


if __name__ == "__main__":
    raise SystemExit(main())
