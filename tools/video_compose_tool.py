#!/usr/bin/env python3
"""
Video Compose Tool
==================

``video_compose`` — the *editor* half of Hermes' video stack. Where
``video_generate`` produces individual ≤15s clips (Grok Imagine et al.),
``video_compose`` assembles clips and/or stills into one finished, smoothly
edited piece: eased Ken Burns, designed transitions, burned captions, title
cards, and a narration/music bed.

It is a thin Python bridge over a Remotion project that lives at
``skills/creative/video-studio/studio``. The tool's job is:

  1. take a friendly, *seconds*-based edit spec from the model,
  2. fill expert defaults (auto Ken Burns, sensible transitions), probing clip
     durations with ffprobe,
  3. convert to the frame-based props the Remotion composition expects,
  4. invoke ``remotion render`` and return the output file path.

Why Remotion and not ad-hoc ffmpeg: ffmpeg ``zoompan``/``xfade`` stair-step and
look mechanical. Remotion interpolates transforms continuously with real easing
at the composition fps, so motion and transitions read as a designed cut. See
the ``video-studio`` skill for the full creative playbook.

The tool is deliberately backend-thin: all visual logic is in the Remotion
project, so the look can evolve without touching the tool surface.
"""

from __future__ import annotations

import json
import logging
import os
import re
import shutil
import subprocess
import tempfile
import time
import uuid
from pathlib import Path
from typing import Any, Dict, List, Optional

from tools.registry import registry, tool_error, tool_result

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Paths
# ---------------------------------------------------------------------------


def _repo_root() -> Path:
    # tools/video_compose_tool.py -> repo root is the parent of tools/
    return Path(__file__).resolve().parent.parent


def _studio_dir() -> Path:
    return _repo_root() / "skills" / "creative" / "video-studio" / "studio"


def _remotion_bin() -> Optional[Path]:
    bin_path = _studio_dir() / "node_modules" / ".bin" / "remotion"
    return bin_path if bin_path.exists() else None


def _node_bin_dir() -> Optional[str]:
    """Hermes ships its own node under ~/.hermes/node/bin; the Remotion shebang
    (``#!/usr/bin/env node``) needs node on PATH at render time."""
    candidate = Path.home() / ".hermes" / "node" / "bin"
    if (candidate / "node").exists():
        return str(candidate)
    node = shutil.which("node")
    return str(Path(node).parent) if node else None


def _ffprobe() -> Optional[str]:
    return shutil.which("ffprobe") or (
        "/opt/homebrew/bin/ffprobe"
        if Path("/opt/homebrew/bin/ffprobe").exists()
        else None
    )


def _ffmpeg() -> Optional[str]:
    return shutil.which("ffmpeg") or (
        "/opt/homebrew/bin/ffmpeg"
        if Path("/opt/homebrew/bin/ffmpeg").exists()
        else None
    )


def _output_dir() -> Path:
    out = Path.home() / ".hermes" / "generated" / "videos"
    out.mkdir(parents=True, exist_ok=True)
    return out


# ---------------------------------------------------------------------------
# Availability (toolset gate / pre-flight)
# ---------------------------------------------------------------------------


def check_video_compose_requirements() -> bool:
    """Editor is available only when the Remotion project is installed.

    This is the pre-flight that keeps the tool from being offered (and failing
    mid-job) when ``npm install`` has not been run in the studio project.
    """
    return _remotion_bin() is not None and _node_bin_dir() is not None


# ---------------------------------------------------------------------------
# Spec building
# ---------------------------------------------------------------------------

_ASPECTS = {
    "16:9": (1920, 1080),
    "9:16": (1080, 1920),
    "1:1": (1080, 1080),
    "4:5": (1080, 1350),
    "21:9": (2560, 1080),
}

_IMAGE_EXTS = {".jpg", ".jpeg", ".png", ".webp", ".gif", ".bmp", ".heic", ".tiff"}
_VIDEO_EXTS = {".mp4", ".mov", ".m4v", ".webm", ".mkv", ".avi"}


def _is_remote(src: str) -> bool:
    return bool(src) and src.lower().startswith(("http://", "https://", "data:", "blob:"))


def _dims(args: Dict[str, Any]) -> tuple[int, int]:
    if args.get("width") and args.get("height"):
        return int(args["width"]), int(args["height"])
    aspect = str(args.get("aspect_ratio") or "16:9").strip()
    base_w, base_h = _ASPECTS.get(aspect, _ASPECTS["16:9"])
    # Scale to the requested vertical resolution (height for landscape, the
    # short side otherwise) while keeping the aspect ratio.
    res = str(args.get("resolution") or "1080p").lower().rstrip("p")
    try:
        target = int(res)
    except ValueError:
        target = 1080
    short = min(base_w, base_h)
    scale = target / short
    return (round(base_w * scale / 2) * 2, round(base_h * scale / 2) * 2)


def _guess_type(src: str, declared: Optional[str]) -> str:
    if declared in ("video", "image"):
        return declared
    ext = Path(src.split("?")[0]).suffix.lower()
    if ext in _IMAGE_EXTS:
        return "image"
    if ext in _VIDEO_EXTS:
        return "video"
    # Unknown (e.g. a CDN URL with no extension) — assume video; most
    # generated assets are clips.
    return "video"


def _probe_seconds(src: str) -> Optional[float]:
    ffprobe = _ffprobe()
    if not ffprobe or not Path(src).exists():
        return None
    try:
        out = subprocess.run(
            [ffprobe, "-v", "error", "-show_entries", "format=duration",
             "-of", "default=noprint_wrappers=1:nokey=1", src],
            capture_output=True, text=True, timeout=20,
        )
        return float(out.stdout.strip())
    except Exception:
        return None


# ---------------------------------------------------------------------------
# Music ducking — lower the bed under narration, swell it back in the gaps
# ---------------------------------------------------------------------------
#
# "Auto-ducked music" done the way an NLE does it: find where the narration
# actually has speech (ffmpeg silencedetect), then bake a music-volume
# automation CURVE that dips under speech and recovers in the pauses. Computing
# the envelope here — deterministic, ffmpeg-driven — keeps the renderer cheap
# and avoids the per-frame FFT "pumping" of doing it live in the browser. The
# curve is handed to Remotion as ``musicVolumeKeyframes``; the composition
# interpolates it for smooth attack/release. Any failure (no ffmpeg, unparsable
# output) returns None and the caller falls back to a flat ``musicVolume`` — so
# ducking can never break a render.

_DUCK_TO = 0.32          # bed ducks to this fraction of full volume under speech
_DUCK_ATTACK = 0.18      # seconds to dip down before/at speech onset
_DUCK_RELEASE = 0.45     # seconds to recover after speech ends
_SILENCE_NOISE_DB = -30  # quieter than this counts as silence for silencedetect
_SILENCE_MIN_S = 0.35    # ignore silences shorter than this (within-sentence)


def _detect_silences(audio_path: str) -> Optional[List[tuple[float, float]]]:
    """Return ``[(start, end), …]`` silence spans in ``audio_path`` (seconds),
    or None on failure. Parsed from ffmpeg's ``silencedetect`` filter, which
    logs ``silence_start``/``silence_end`` to stderr. A trailing silence that
    runs to EOF is returned with ``end=inf`` and clamped by the caller."""
    ffmpeg = _ffmpeg()
    p = Path(audio_path).expanduser()
    if not ffmpeg or _is_remote(audio_path) or not p.exists():
        return None
    try:
        proc = subprocess.run(
            [ffmpeg, "-hide_banner", "-nostats", "-i", str(p),
             "-af", f"silencedetect=noise={_SILENCE_NOISE_DB}dB:d={_SILENCE_MIN_S}",
             "-f", "null", "-"],
            capture_output=True, text=True, timeout=60,
        )
    except Exception:
        return None
    log = proc.stderr or ""
    starts = [float(m) for m in re.findall(r"silence_start:\s*([0-9.]+)", log)]
    ends = [float(m) for m in re.findall(r"silence_end:\s*([0-9.]+)", log)]
    spans: List[tuple[float, float]] = []
    for i, s in enumerate(starts):
        spans.append((s, ends[i] if i < len(ends) else float("inf")))
    return spans


def _speech_intervals(
    silences: Optional[List[tuple[float, float]]], total: float
) -> List[tuple[float, float]]:
    """Complement of the silence spans over ``[0, total]`` → speech spans."""
    if total <= 0:
        return []
    spans = sorted((max(0.0, s), min(total, e)) for s, e in (silences or []))
    speech: List[tuple[float, float]] = []
    cursor = 0.0
    for s, e in spans:
        if s > cursor:
            speech.append((cursor, min(s, total)))
        cursor = max(cursor, e)
        if cursor >= total:
            break
    if cursor < total:
        speech.append((cursor, total))
    return [(s, e) for s, e in speech if e - s > 1e-3]


def _merge_intervals(
    intervals: List[tuple[float, float]], min_gap: float
) -> List[tuple[float, float]]:
    """Merge intervals separated by less than ``min_gap`` so the bed doesn't bob
    back up between rapid sentences."""
    out: List[tuple[float, float]] = []
    for s, e in sorted(intervals):
        if out and s - out[-1][1] < min_gap:
            out[-1] = (out[-1][0], max(out[-1][1], e))
        else:
            out.append((s, e))
    return out


def _duck_keyframes(
    speech: List[tuple[float, float]],
    total_seconds: float,
    fps: int,
    full: float,
    duck_to: float = _DUCK_TO,
    attack: float = _DUCK_ATTACK,
    release: float = _DUCK_RELEASE,
) -> List[Dict[str, Any]]:
    """Build a music-volume automation curve (``[{frame, volume}, …]``) that
    ducks the bed to ``full*duck_to`` under speech and swells back to ``full``
    in the gaps, with ``attack``/``release`` ramps. Frames come out strictly
    increasing so the renderer can interpolate the points directly."""
    total_frames = max(1, round(total_seconds * fps))
    full = round(float(full), 4)
    duck = round(full * float(duck_to), 4)
    if not speech or full <= 0:
        return [{"frame": 0, "volume": full}]

    # Don't release+re-attack across gaps too short to be worth it.
    merged = _merge_intervals(speech, min_gap=attack + release)

    raw: List[tuple[int, float]] = [(0, full)]
    for s, e in merged:
        raw.append((round(max(0.0, s - attack) * fps), full))
        raw.append((round(s * fps), duck))
        raw.append((round(e * fps), duck))
        raw.append((round((e + release) * fps), full))
    raw.append((total_frames, full))

    # Clamp into range, then enforce strictly-increasing frames (interpolate
    # requires it); on a frame collision keep the quieter value (safer duck).
    raw = [(min(max(0, f), total_frames), v) for f, v in raw]
    raw.sort(key=lambda k: (k[0], k[1]))
    out: List[Dict[str, Any]] = []
    last_f = -1
    for f, v in raw:
        if f == last_f:
            continue  # sorted by (frame, volume) → first kept is the quietest
        out.append({"frame": f, "volume": v})
        last_f = f
    return out


def _motion_preset(name: str, index: int) -> Optional[Dict[str, Any]]:
    name = (name or "auto").lower()
    if name == "none":
        return None
    if name == "auto":
        # Alternate a gentle push-in / pull-out with a small opposing pan so a
        # sequence of stills never feels static or repetitive.
        name = "push-in" if index % 2 == 0 else "pull-out"
    presets = {
        "push-in": {"zoomFrom": 1.0, "zoomTo": 1.10, "panFromX": 0, "panToX": -2},
        "pull-out": {"zoomFrom": 1.10, "zoomTo": 1.0, "panFromX": -2, "panToX": 0},
        "pan-left": {"zoomFrom": 1.08, "zoomTo": 1.08, "panFromX": 3, "panToX": -3},
        "pan-right": {"zoomFrom": 1.08, "zoomTo": 1.08, "panFromX": -3, "panToX": 3},
        "tilt-up": {"zoomFrom": 1.08, "zoomTo": 1.08, "panFromY": 3, "panToY": -3},
    }
    m = presets.get(name)
    if not m:
        return None
    return {"easing": "easeInOut", **m}


def _to_frames(seconds: float, fps: int) -> int:
    return max(1, round(float(seconds) * fps))


def _build_spec(args: Dict[str, Any]) -> tuple[Optional[Dict[str, Any]], Optional[str]]:
    shots_in = args.get("shots")
    if not isinstance(shots_in, list) or not shots_in:
        return None, "shots must be a non-empty array"

    fps = int(args.get("fps") or 30)
    width, height = _dims(args)

    default_transition = str(args.get("transition") or "fade").strip()
    default_transition_secs = float(args.get("transition_duration") or 0.5)

    shots: List[Dict[str, Any]] = []
    for i, raw in enumerate(shots_in):
        if isinstance(raw, str):
            raw = {"src": raw}
        if not isinstance(raw, dict) or not str(raw.get("src") or "").strip():
            return None, f"shot {i} is missing 'src'"
        src = str(raw["src"]).strip()
        if not _is_remote(src) and not Path(src).expanduser().exists():
            return None, (
                f"shot {i} source not found: {src} — pass an absolute local path "
                "to a downloaded clip/image or an http(s) URL."
            )
        stype = _guess_type(src, raw.get("type"))

        # Duration: explicit > probed (video) > default (5s images, 5s fallback).
        dur_secs = raw.get("duration")
        if dur_secs is None and stype == "video":
            dur_secs = _probe_seconds(src)
        if dur_secs is None:
            dur_secs = 5.0
        dur_frames = _to_frames(dur_secs, fps)

        # Motion: explicit dict wins; else a preset name; else auto for images,
        # none for video (the footage already moves).
        motion = raw.get("motion")
        if isinstance(motion, dict):
            motion_spec: Optional[Dict[str, Any]] = {"easing": "easeInOut", **motion}
        else:
            preset = motion if isinstance(motion, str) else (
                "auto" if stype == "image" else "none"
            )
            motion_spec = _motion_preset(preset, i)

        shot: Dict[str, Any] = {
            "src": src,
            "type": stype,
            "durationInFrames": dur_frames,
        }
        if motion_spec:
            shot["motion"] = motion_spec
        if raw.get("trim_start"):
            shot["trimStartInFrames"] = _to_frames(raw["trim_start"], fps)
        if raw.get("volume") is not None:
            shot["volume"] = float(raw["volume"])

        # Transition INTO this shot (skip first).
        if i > 0:
            ttype = str(raw.get("transition") or default_transition).strip()
            tsecs = float(raw.get("transition_duration") or default_transition_secs)
            tframes = min(_to_frames(tsecs, fps), max(1, dur_frames - 1))
            shot["transition"] = {
                "type": ttype,
                "durationInFrames": tframes,
                "direction": str(raw.get("transition_direction") or "from-left"),
            }

        # Captions: list of {text, start, end} in seconds relative to shot, or a
        # single string spanning the shot.
        caps_in = raw.get("captions") or raw.get("caption")
        caps_out: List[Dict[str, Any]] = []
        if isinstance(caps_in, str):
            caps_out.append({"text": caps_in, "from": 0, "to": dur_frames})
        elif isinstance(caps_in, list):
            for c in caps_in:
                if isinstance(c, str):
                    caps_out.append({"text": c, "from": 0, "to": dur_frames})
                elif isinstance(c, dict) and c.get("text"):
                    cf = _to_frames(c.get("start", 0), fps) if c.get("start") else 0
                    ct = _to_frames(c["end"], fps) if c.get("end") else dur_frames
                    caps_out.append({"text": str(c["text"]), "from": cf, "to": min(ct, dur_frames)})
        if caps_out:
            shot["captions"] = caps_out

        # Title card.
        if raw.get("title"):
            title: Dict[str, Any] = {
                "text": str(raw["title"]),
                "position": str(raw.get("title_position") or "center"),
            }
            if raw.get("subtitle"):
                title["subtitle"] = str(raw["subtitle"])
            shot["title"] = title

        shots.append(shot)

    spec: Dict[str, Any] = {
        "fps": fps,
        "width": width,
        "height": height,
        "background": str(args.get("background") or "#000000"),
        "shots": shots,
    }
    for key, field in (("narration", "audio"), ("music", "music")):
        val = str(args.get(key) or "").strip()
        if val and not _is_remote(val) and not Path(val).expanduser().exists():
            return None, f"{key} audio not found: {val}"
    if args.get("narration"):
        spec["audio"] = str(args["narration"]).strip()
    if args.get("audio_volume") is not None:
        spec["audioVolume"] = float(args["audio_volume"])
    if args.get("music"):
        spec["music"] = str(args["music"]).strip()
    if args.get("music_volume") is not None:
        spec["musicVolume"] = float(args["music_volume"])

    # Auto-captions: transcribe the narration and fill time-synced caption cues
    # on shots that don't already have explicit captions. Best-effort — a
    # transcription miss leaves shots uncaptioned, never errors the render.
    if args.get("auto_captions") and args.get("narration"):
        try:
            from tools.video_captions import auto_caption_shots

            auto_caption_shots(
                shots,
                str(args["narration"]).strip(),
                fps,
                model=str(args.get("caption_model") or "base"),
            )
        except Exception as exc:  # never let captioning break a compose
            logger.warning("auto_captions failed, continuing without: %s", exc)

    # Auto-duck the music bed under narration when both are present. Compute the
    # composition's total length (shot durations minus transition overlap), find
    # where the voice actually speaks, and bake a volume curve. Best-effort: any
    # failure leaves the flat `musicVolume` in place.
    if args.get("narration") and args.get("music"):
        total_frames = 0
        for i, s in enumerate(shots):
            total_frames += s["durationInFrames"]
            t = s.get("transition") or {}
            if i > 0 and t.get("type") not in (None, "none"):
                total_frames -= min(t["durationInFrames"], s["durationInFrames"] - 1)
        total_seconds = max(0.0, total_frames / fps)
        narr = str(args["narration"]).strip()
        silences = _detect_silences(narr)
        if silences is not None and total_seconds > 0:
            narr_dur = _probe_seconds(narr) or total_seconds
            speech = _speech_intervals(silences, min(narr_dur, total_seconds))
            full = float(spec.get("musicVolume", 0.18))
            keyframes = _duck_keyframes(speech, total_seconds, fps, full)
            if len(keyframes) > 1:
                spec["musicVolumeKeyframes"] = keyframes
    return spec, None


# ---------------------------------------------------------------------------
# Render
# ---------------------------------------------------------------------------


def _stage_assets(spec: Dict[str, Any]) -> tuple[Dict[str, Any], Path]:
    """Symlink (or copy) every local asset into a job subfolder of the studio's
    own ``public/`` dir and rewrite srcs to ``<job>/<name>`` relative paths.

    Chromium blocks file:// and absolute paths in the renderer; Remotion only
    serves assets from its project ``public/`` dir, where ``staticFile()``
    resolves them. Staging under the *default* public dir (rather than a
    ``--public-dir`` override) is what actually gets served. The job subfolder
    is removed after the render.
    """
    job = f"_compose-{uuid.uuid4().hex[:10]}"
    staging = _studio_dir() / "public" / job
    staging.mkdir(parents=True, exist_ok=True)
    counter = 0

    def stage(src: str) -> str:
        nonlocal counter
        if not src or _is_remote(src):
            return src
        p = Path(src).expanduser()
        if not p.exists():
            return src
        counter += 1
        # Stable, collision-free relative name (forward slashes only).
        name = f"{counter:02d}-{p.name}"
        dest = staging / name
        # A real directory entry, not a symlink — Remotion's static server does
        # not follow symlinks. Hardlink when on the same filesystem (instant,
        # no copy), else copy.
        try:
            os.link(p.resolve(), dest)
        except OSError:
            shutil.copy2(p, dest)
        return f"{job}/{name}"

    staged = json.loads(json.dumps(spec))  # deep copy
    for shot in staged["shots"]:
        shot["src"] = stage(shot["src"])
    if staged.get("audio"):
        staged["audio"] = stage(staged["audio"])
    if staged.get("music"):
        staged["music"] = stage(staged["music"])
    return staged, staging


def _render(spec: Dict[str, Any], out_path: Path) -> tuple[bool, str]:
    studio = _studio_dir()
    remotion = _remotion_bin()
    node_dir = _node_bin_dir()
    if remotion is None:
        return False, (
            "The video-studio Remotion project isn't installed. Run "
            "`npm install` in skills/creative/video-studio/studio."
        )

    staged_spec, staging = _stage_assets(spec)
    props_path = studio / "out" / f"props-{uuid.uuid4().hex}.json"
    props_path.parent.mkdir(parents=True, exist_ok=True)
    props_path.write_text(json.dumps(staged_spec), encoding="utf-8")

    env = dict(os.environ)
    if node_dir:
        env["PATH"] = node_dir + os.pathsep + env.get("PATH", "")

    cmd = [
        str(remotion), "render", "src/index.ts", "Edit", str(out_path),
        f"--props={props_path}", "--log=info",
    ]
    logger.info("video_compose render: %s shots -> %s", len(spec["shots"]), out_path)
    try:
        proc = subprocess.run(
            cmd, cwd=str(studio), env=env,
            capture_output=True, text=True, timeout=1800,
        )
    except subprocess.TimeoutExpired:
        return False, "Render timed out after 30 minutes."
    finally:
        shutil.rmtree(staging, ignore_errors=True)
        try:
            props_path.unlink()
        except OSError:
            pass

    if proc.returncode != 0 or not out_path.exists():
        tail = (proc.stderr or proc.stdout or "").strip()[-800:]
        return False, f"Remotion render failed: {tail or 'unknown error'}"
    return True, ""


def _handle_video_compose(args: Dict[str, Any], **_kw: Any) -> str:
    spec, err = _build_spec(args)
    if err:
        return tool_error(err)
    assert spec is not None

    out_arg = str(args.get("output_path") or "").strip()
    if out_arg:
        out_path = Path(out_arg).expanduser()
        out_path.parent.mkdir(parents=True, exist_ok=True)
    else:
        out_path = _output_dir() / f"edit-{uuid.uuid4().hex[:10]}.mp4"

    started = time.time()
    ok, message = _render(spec, out_path)
    if not ok:
        return tool_error(message, error_type="render_failed")

    total_frames = 0
    for i, s in enumerate(spec["shots"]):
        total_frames += s["durationInFrames"]
        if i > 0 and s.get("transition", {}).get("type") not in (None, "none"):
            total_frames -= min(
                s["transition"]["durationInFrames"], s["durationInFrames"] - 1
            )
    duration = round(total_frames / spec["fps"], 2)

    return tool_result(
        success=True,
        video=str(out_path),
        duration_seconds=duration,
        shots=len(spec["shots"]),
        width=spec["width"],
        height=spec["height"],
        fps=spec["fps"],
        render_seconds=round(time.time() - started, 1),
        note=(
            "Finished edit. Display it with markdown "
            f"![video]({out_path}) so the gateway delivers the file."
        ),
    )


# ---------------------------------------------------------------------------
# Schema + registration
# ---------------------------------------------------------------------------

VIDEO_COMPOSE_SCHEMA: Dict[str, Any] = {
    "name": "video_compose",
    "description": (
        "Assemble video clips and/or still images into ONE finished, smoothly "
        "edited video — eased Ken Burns motion, designed transitions, burned "
        "captions, title cards, and an optional narration/music bed. This is the "
        "EDITOR: use it to stitch the short clips from `video_generate` (each "
        "capped ~15s) into a full-length piece matched to a script, or to turn a "
        "set of images into a motion piece. Motion and transitions are rendered "
        "with real easing (via Remotion), so they look designed — not the choppy "
        "zoom/pan of raw ffmpeg. Durations and timings are in SECONDS; clip "
        "durations are auto-detected when omitted. Returns the output file path "
        "in `video`; display it with markdown ![](path)."
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "shots": {
                "type": "array",
                "description": (
                    "Ordered shots. Each is an object (or a bare src string). "
                    "Fields: `src` (absolute path or URL to a clip/image; "
                    "required), `type` ('video'|'image', auto-detected), "
                    "`duration` (seconds; auto-probed for video, default 5 for "
                    "images), `motion` ('auto'|'push-in'|'pull-out'|'pan-left'|"
                    "'pan-right'|'tilt-up'|'none', or an explicit object), "
                    "`transition` ('fade'|'slide'|'wipe'|'flip'|'clockWipe'|"
                    "'dipToBlack'|'none') and `transition_duration` (seconds) for "
                    "the cut INTO this shot, `transition_direction` ('from-left' "
                    "etc.), `caption` or `captions` (string, or list of "
                    "{text,start,end} in seconds relative to the shot), `title` + "
                    "`subtitle` + `title_position` ('center'|'lower-third'), "
                    "`trim_start` (seconds into the source clip), `volume` (0-1)."
                ),
                "items": {"type": "object"},
            },
            "aspect_ratio": {
                "type": "string",
                "enum": list(_ASPECTS.keys()),
                "description": "Output aspect ratio. Default 16:9. Use 9:16 for shorts/reels.",
            },
            "resolution": {
                "type": "string",
                "description": "Target resolution like '1080p' (default) or '720p'/'1440p'/'2160p'.",
            },
            "width": {"type": "integer", "description": "Explicit width (overrides aspect_ratio/resolution)."},
            "height": {"type": "integer", "description": "Explicit height (overrides aspect_ratio/resolution)."},
            "fps": {"type": "integer", "description": "Frames per second. Default 30."},
            "narration": {
                "type": "string",
                "description": "Optional path/URL to a full-length narration track laid over the whole edit (e.g. TTS output).",
            },
            "music": {
                "type": "string",
                "description": (
                    "Optional path/URL to a music bed. When a `narration` track "
                    "is also given, the bed is automatically SIDECHAIN-DUCKED "
                    "under the voice — it drops while the narrator speaks and "
                    "swells back in the pauses (smooth attack/release). A local "
                    "narration file + ffmpeg are needed for the analysis; "
                    "otherwise the bed plays at a flat `music_volume`."
                ),
            },
            "auto_captions": {
                "type": "boolean",
                "description": (
                    "When true and a `narration` track is given, the tool "
                    "transcribes the voice (local whisper, word-level timing) "
                    "and burns time-synced caption cues onto shots that don't "
                    "already have explicit `caption`/`captions`. Removes the "
                    "need to hand-time captions. Default false."
                ),
            },
            "caption_model": {
                "type": "string",
                "description": (
                    "Whisper model size for `auto_captions` (tiny|base|small|"
                    "medium|large-v3). Default 'base' — bigger is more accurate "
                    "but slower."
                ),
            },
            "audio_volume": {"type": "number", "description": "Narration volume 0-1 (default 1)."},
            "music_volume": {
                "type": "number",
                "description": (
                    "Music's full level 0-1 (default 0.18) — the level in the "
                    "gaps / when no one is speaking. Under narration the bed "
                    "ducks well below this automatically."
                ),
            },
            "background": {"type": "string", "description": "Background colour behind shots (default #000000)."},
            "transition": {"type": "string", "description": "Default transition between shots (default 'fade')."},
            "transition_duration": {"type": "number", "description": "Default transition length in seconds (default 0.5)."},
            "output_path": {"type": "string", "description": "Optional absolute output path. Defaults to ~/.hermes/generated/videos/."},
        },
        "required": ["shots"],
    },
}


registry.register(
    name="video_compose",
    toolset="video_gen",
    schema=VIDEO_COMPOSE_SCHEMA,
    handler=_handle_video_compose,
    check_fn=check_video_compose_requirements,
    requires_env=[],
    is_async=False,
    emoji="🎬",
)
