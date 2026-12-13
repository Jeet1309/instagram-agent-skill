# Reel Template Forensics

Reverse-engineer the **edit** of a Reel the user supplies: cut timing, pop-in layers, text onsets, clip masks, speed, and region-only effects (blur / pixelate / tint on a face or object). Output is a frame-accurate, media-free `template_spec.json` plus a renderer, so the user can rebuild the same structure with their own photos, clips and licensed audio.

Rules: the user supplies the video; nothing is downloaded, scraped or logged into. Face detection is used only to locate regions for effect analysis (boxes only, never identity). Specs never embed the source's frames, audio or photos.

## One-time dependency install

Each script calls `ensure_deps.ensure(...)` at the top and prints one line per installed package. Fixed allowlist only, never sudo:

- core: `opencv-python-headless`, `numpy`, `Pillow`, `imageio-ffmpeg`
- optional, installed only when a step asks: `librosa`, `pytesseract`, `mediapipe`

`ffmpeg`/`ffprobe` use the system binaries when present, otherwise the `imageio-ffmpeg` bundle. If the registry is unreachable, the script prints one line and stops instead of continuing with tools missing. Optional packages degrade: numpy spectral flux instead of librosa, Haar instead of mediapipe, and the downgrade is printed.

## 12-step workflow

1. `probe_segment.py` — ffprobe (fps, size, duration, audio), all frames as PNG at <=480 px, scene cuts at `T=0.25` and `T=0.08` snapped to frames, plus a 2 fps 8x6 contact sheet. **Look at the contact sheet before trusting any number.**
2. `appear_map.py` — first-non-black frame map for pop-in layers on a black intro, tile boxes with pop frames, frame-diff `minAreaRect` events (size, centre, tilt). Tilt normalised to (-45, 45], positive = clockwise. Edge-touching boxes reconstruct the centre and carry ±10 px.
3. `text_words.py` — pure-white mask (min channel >= 225) ANDed over the last 3-6 frames of each group, dilated 9x5, components as word boxes. Onset = first frame with >=45% newly-white pixels and >=50% sustained over 4 frames. Accent words use a colour mask. Records ink box, colour, per-word fitted font size, animation, optional OCR, and a crop montage around each onset.
4. `clip_mask.py` — per-shot visible box, 50%-alpha edge, 10-90 feather width, `sigma = width / 2.56`, corner radius, aspect, canvas percent; per-frame box series when the mask moves.
5. `speed_motion.py` — duplicate-frame ratio -> unique fps -> speed, freezes, ramps; optical flow (goodFeaturesToTrack + LK + estimateAffinePartial2D) for zoom/pan/rotation/shake; cut type (hard, dip to black/white, crossfade, flash, whip/blur, glitch).
6. `local_effects.py` — region-only effects. Candidates from faces (Haar, or mediapipe if installed), persistent static regions, and persistent local sharpness/chroma anomalies. Inside vs neighbouring patch: sharpness, HF energy, blockiness, Lab shift, saturation, clipping, boundary feather, flicker. Classifies blur (sigma from the 10-90 edge width, else variance match), pixelate (block px), tint/LUT (Lab delta, per-channel gain), glow, skin smoothing, sticker, mask shape, reveal. Every guess must pass analysis-by-synthesis or it is reported as `unknown_local_effect` with raw measurements.
7. `audio_beats.py` — beats via librosa when installed, else numpy spectral flux; BPM and the offset in ms from every cut and word pop to the nearest beat.
8. `build_spec.py` + `spec_schema.json` — merge into `template_spec.json` on a 1080x1920 canvas (letterboxed, never stretched), layers of `media_slot | tile | polaroid | text | shape | sticker`, plus `Template_Guide.md`.
9. `render_template.py` — render with slot files (`clip_01`, `tile_01`, `polaroid_01`, ...), placeholders for missing media, hard-pop text fitted to its ink box, rounded/feathered masks, speed, transitions and local effects. Options: `--scale --frames --audio`.
10. `verify_overlay.py` — render the placeholder, overlay edges on the reference, side-by-side sheets, per-layer residuals. Fails if tile/text > 3 px or > 1 frame, polaroid/mask > 10 px. Iterate (`--iterate 1`) before delivering.
11. `selftest.py` — synthetic video with known pops, a blurred patch with a known step edge, a pixelated patch, a tinted patch and a 120 BPM click track; runs the whole pipeline and asserts recovery.
12. `forensics_to_packet.py` (optional) — convert the spec into `reel_jury.py` packet fields (cut count, average shot length, hook timing, words per second).

## Schema summary

```
template_spec.json
  source {name,fps,width,height,frame_count,has_audio}
  canvas {width:1080,height:1920,fps,frame_count,background}
  content {x,y,w,h,scale}          # letterboxed source inside the canvas
  analysis {width,height}
  timeline {cuts[], shots[{index,start,end,speed,transition_in}]}
  audio {bpm,beats_s[],note}
  local_effects[]                  # confirmed region effects, applied in a post pass
  unconfirmed_local_effects[]      # raw measurements that failed synthesis
  layers[] {
    id,type,slot,z,start_frame,end_frame,box,box_keyframes?,
    transforms[[frame,{dx,dy,scale,rotation_deg,opacity}]],
    mask{shape,radius_px,feather_sigma_px,animated?},
    effects[],speed,transition{in,out,duration_frames},
    text{value,font_px,colour_rgb,animation,align}?,
    tolerance{box_px,frame},confidence,provenance
  }
  unmeasured[]                     # fonts, LUTs, source footage, original audio, presets
  privacy
```

## Verification checklist

- Contact sheet viewed for every probe run.
- Crop montage viewed around every word onset; montage around every cut when in doubt.
- Cuts snapped to integer frames; onsets are frames, never rounded to 0.5 s.
- Layer order is explicit: clips (0) < tiles (10) < text (20) < polaroids (30) < stickers (40).
- Mask reported as the 50% box plus feather sigma, not the visible bbox.
- Every local effect has parameters, a confidence and either a synthesis pass or an explicit "unknown".
- `verify_overlay.py` passes, or the unverified layers are named in the hand-off.
- The hand-off states tolerances, confidence, and everything not measured.

## Lessons (hard-won, keep these)

- Measure, but verify visually with crop montages around every onset and cut.
- Naive white thresholds fail on moving footage; use pixel-set persistence from the group's last frames.
- Layers and words often pop exactly on, or 1-3 frames off, a cut. Keep frame precision; never round to 0.5 s.
- Layer order matters (grid < text < polaroids).
- Font size varies per word: fit ink boxes, not one font size.
- For masks report the 50% box and feather sigma, not the visible bbox.
- Slow motion shows up as duplicated frames, not blur.
- Always state tolerances and confidence, and list what could not be measured (fonts, audio, source footage, editor preset names).

## Example

```sh
cd skills/instagram-content-studio
python scripts/reel_forensics/probe_segment.py --video my_reel.mp4 --workdir run
python scripts/reel_forensics/appear_map.py --workdir run
python scripts/reel_forensics/text_words.py --workdir run
python scripts/reel_forensics/clip_mask.py --workdir run
python scripts/reel_forensics/speed_motion.py --workdir run
python scripts/reel_forensics/local_effects.py --workdir run
python scripts/reel_forensics/audio_beats.py --workdir run
python scripts/reel_forensics/build_spec.py --workdir run
python scripts/reel_forensics/render_template.py --spec run/template_spec.json --out run/render --media my_media --scale 0.5
python scripts/reel_forensics/verify_overlay.py --workdir run
python scripts/reel_forensics/forensics_to_packet.py --workdir run
python scripts/reel_forensics/selftest.py
```

`my_media` is the user's own folder: `clip_01.mp4`, `tile_01.png`, `polaroid_01.png`, and a licensed audio track passed with `--audio`.
