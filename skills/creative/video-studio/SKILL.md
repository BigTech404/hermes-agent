---
name: video-studio
description: "Expert video editing: stitch Grok Imagine clips + stills into a finished, smoothly-edited piece (Ken Burns, designed transitions, captions, narration)."
version: 1.0.0
platforms: [macos, linux]
---

# Video Studio — edit like a pro, not a slideshow

## When to use

Use whenever the user wants a **finished video**, not a single raw clip:
explainer videos, social shorts/reels, product or feature walkthroughs, photo
montages with motion, narrated pieces, title sequences. Trigger phrases:
"make a video", "turn this script/transcript into a video", "edit these clips",
"explainer", "reel", "montage", "add captions/narration/music".

If the user only wants ONE short shot with no editing, `video_generate` alone is
enough. The moment there are multiple shots, motion, transitions, captions, or
narration, this skill is the right tool.

## Creative standard

This is editing, not concatenation. The difference between amateur and expert is
**motion discipline and timing**, and that is the whole point of this skill.

- **Every still moves, but slowly.** A static image on screen reads as a
  slideshow. Apply an eased Ken Burns (`push-in`/`pull-out`/a slow pan) — but
  keep it gentle (zoom 1.0→1.10 over the shot, not a lurch). Motion should be
  felt, not noticed.
- **Cut on the beat of the narration.** Shot length follows the script. A shot
  holds exactly as long as its line of narration, plus ~0.3s of breathing room.
  Never leave a shot up after its point is made.
- **Transitions are punctuation, not decoration.** Default to a short `fade`
  (~0.4–0.6s). Reach for `slide`/`wipe` only at section changes, and `dipToBlack`
  only at a true chapter break. A whip/flip on every cut is the mark of an
  amateur — restraint reads as expertise.
- **One visual language.** Pick an aspect ratio up front (16:9 for YouTube/landscape,
  9:16 for shorts/reels) and a single caption style, and hold them for the whole
  piece.
- **Legible captions, always.** Burned captions track the narration. Keep them
  short (one clause), high-contrast, lower-third or bottom. You usually don't
  hand-time them: pass `auto_captions: true` with a `narration` track and the
  tool transcribes the voice (local whisper, word-level timing) and lays
  correctly-timed phrase cues onto every shot that lacks an explicit caption.
- **Sound is half the edit.** A narration track and a quiet, ducked music bed do
  more for "professional" than any transition. Pass both `narration` and `music`
  and the bed is **auto-ducked under the voice** — the tool analyses the
  narration for where speech actually is and bakes a volume curve that dips the
  music while the narrator talks and swells it back in the pauses. Set
  `music_volume` to the *full* (gap) level; the duck below it is automatic.

## The pipeline

The studio is a Remotion project at `skills/creative/video-studio/studio` driven
by the **`video_compose`** tool. The end-to-end flow for a script → finished
video:

1. **Plan the shots.** Break the script/transcript into beats. Each beat is one
   shot with: a visual idea, a ≤15s duration, and the caption line. Aim shot
   length at the narration for that beat.

2. **Generate each shot** with `video_generate` (Grok Imagine et al.). Because
   every clip is capped at ~15s, a long piece is ALWAYS several clips — this is
   expected, not a limitation to hide. Tell the user up front the final video is
   N stitched shots. For art-directed consistency, generate a still first
   (`image_generate`) and animate it (`video_generate` with `image_url`).
   Download each result to a local path.

3. **Generate narration** with the TTS tool (one track for the whole script, or
   per-shot lines). Save to a local audio file.

4. **Compose** with `video_compose`: pass the ordered `shots` (local clip/still
   paths), per-shot `duration`/`motion`/`transition`/`caption`/`title`, the
   `narration` path, optional `music`, and the `aspect_ratio`. Durations and
   timings are in **seconds**; video clip durations auto-detect if omitted. It
   returns the finished file path in `video`. Two things happen automatically
   when you pass `narration`: the `music` bed is **ducked** under the voice, and
   with `auto_captions: true` the voice is **transcribed into timed captions** —
   so you rarely hand-write caption windows.

5. **Deliver.** Display the result with `![video](path)` so the gateway sends it.

### Defaults this skill assumes (the way the owner wants it)

- **Long-form via stitched shots.** Always plan N shots to cover the full
  script; never truncate the narration to fit one 15s clip.
- **Stills get auto Ken Burns; clips don't** (the footage already moves) unless
  the user asks.
- **Fade ~0.5s between shots** unless a section change calls for more.
- State the 15s-per-clip reality and the shot count to the user before kicking
  off a long generation run.

## `video_compose` quick reference

```jsonc
{
  "aspect_ratio": "16:9",          // 9:16 for shorts; 1:1, 4:5, 21:9 also valid
  "resolution": "1080p",
  "fps": 30,
  "narration": "/abs/narration.mp3",
  "auto_captions": true,            // transcribe narration → timed captions
  "music": "/abs/bed.mp3",          // optional, auto-ducked under narration
  "shots": [
    { "src": "/abs/shot1.mp4", "caption": "The hook.",
      "title": "Title", "subtitle": "subtitle", "title_position": "center" },
    { "src": "/abs/shot2.mp4", "transition": "slide", "transition_duration": 0.5,
      "captions": [ { "text": "A point", "start": 0.3, "end": 3.0 } ] },
    { "src": "/abs/photo.jpg", "duration": 4, "motion": "push-in",
      "transition": "fade", "caption": "A still, gently pushed in." }
  ]
}
```

- `motion`: `auto` | `push-in` | `pull-out` | `pan-left` | `pan-right` |
  `tilt-up` | `none`, or an explicit `{zoomFrom,zoomTo,panFromX,panToX,...}`.
- `transition`: `fade` | `slide` | `wipe` | `flip` | `clockWipe` | `dipToBlack` |
  `none` (transition is the cut INTO that shot).
- `shots` items may also be a bare `"src"` string for a quick cut.

## Prerequisites

- The studio project must have its deps installed once:
  `cd skills/creative/video-studio/studio && npm install`. The `video_compose`
  tool's availability check verifies this and the tool stays hidden until it's
  done — so an unconfigured studio fails fast, it never errors mid-render.
- `ffprobe` (for clip duration auto-detection) and a full `ffmpeg`.
- First render downloads a headless Chromium shell (one-time, ~1 min).

## Resolution & the 720p cap

Grok Imagine generates at **480p/720p only** — a model limit. You usually don't
need to do anything about it: `video_compose` renders the final master at the
composition size (1080p by default), and compositing **scales the 720p source
clips up to fill** during the render. So the delivered file is already a 1080p
(or 9:16/4K) master with eased motion baked in — good enough for most uses.

For genuinely crisp upscaling beyond bilinear, a dedicated pass is the
follow-up:

- **Real-ESRGAN** super-resolution (720p → 1080p/4K) as a post-compose step.
  Not yet wired — `realesrgan-ncnn-vulkan` isn't installed; add it + a
  post-pass before relying on true 4K detail.
- **RIFE/FILM** frame interpolation to smooth and bump fps on short clips.
- Both are deliberately out of scope for v1; add them as a post-compose pass on
  the rendered master.

## Reliability (generation)

`video_generate` now **pre-flights** before a long job: if the backend isn't
enabled or not signed in, it returns an immediate, clear "not set up" instead of
failing after a wait. Transient submit/poll hiccups retry with backoff, and a
failed/timed-out generation is retried once. The ~15s clip cap is surfaced in
the tool description — plan N shots and stitch (see `plan_shots` in
`tools/video_generation_tool.py`).

## Iterating on the look

All visual logic lives in the Remotion project (`studio/src`), not the tool, so
the look can evolve without changing the tool surface. To preview interactively:
`cd studio && npm run studio`. To tune motion/transition feel, edit
`src/components/KenBurns.tsx` and `src/Edit.tsx`.
