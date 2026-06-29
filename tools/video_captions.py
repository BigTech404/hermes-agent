#!/usr/bin/env python3
"""
Auto-captions for the video studio
==================================

Turn a narration track into burned, time-synced caption cues so the model
never has to hand-time captions. Three steps, kept separate so the timing
logic is pure and unit-testable:

  1. ``transcribe_words``        — faster-whisper with word-level timestamps
     → ``[{word, start, end}, …]`` (seconds). The only step that touches the
     ML dependency; returns None on any failure so the caller degrades to
     "no auto-captions" instead of erroring a render.
  2. ``group_words_into_cues``   — pure. Pack words into short, legible phrase
     cues, breaking on sentence punctuation, length, long gaps, or duration.
  3. ``cues_for_window``         — pure. Assign each cue to the ONE shot whose
     time window contains the cue's midpoint, rebased to shot-relative frames
     in the ``{text, from, to}`` shape the Remotion ``Captions`` component
     already renders.

This deliberately reuses the existing caption renderer (phrase cues), rather
than adding a karaoke word-highlight mode — that's a follow-up that can build
on the same word timings.
"""

from __future__ import annotations

import logging
from pathlib import Path
from typing import Any, Dict, List, Optional

logger = logging.getLogger(__name__)

# Default cue shaping — tuned for a readable lower-third line.
_MAX_CHARS = 42
_MAX_WORDS = 8
_MAX_GAP = 0.7      # seconds of silence between words that forces a new cue
_MAX_DUR = 3.5      # seconds — a single cue never lingers longer than this
_SENTENCE_ENDERS = (".", "?", "!", "…")


def transcribe_words(
    audio_path: str,
    model: str = "base",
    language: Optional[str] = "en",
) -> Optional[List[Dict[str, Any]]]:
    """Return word-level timings ``[{word, start, end}, …]`` (seconds), or None.

    Uses faster-whisper with ``word_timestamps=True``. Loads the model on a
    CPU/int8 device (deterministic, no GPU assumptions for a batch render) and
    swallows every failure into a None so auto-captioning is always best-effort.
    """
    p = Path(audio_path).expanduser()
    if not p.exists():
        return None
    try:
        from faster_whisper import WhisperModel
    except Exception as exc:  # dependency missing / broken
        logger.debug("faster-whisper unavailable for auto-captions: %s", exc)
        return None
    try:
        wm = WhisperModel(model, device="cpu", compute_type="int8")
        segments, _info = wm.transcribe(
            str(p),
            language=language or None,
            word_timestamps=True,
            beam_size=5,
        )
        words: List[Dict[str, Any]] = []
        for seg in segments:
            for w in (seg.words or []):
                text = (w.word or "").strip()
                if not text or w.start is None or w.end is None:
                    continue
                words.append({"word": text, "start": float(w.start), "end": float(w.end)})
        return words or None
    except Exception as exc:
        logger.warning("Auto-caption transcription failed: %s", exc)
        return None


def group_words_into_cues(
    words: List[Dict[str, Any]],
    max_chars: int = _MAX_CHARS,
    max_words: int = _MAX_WORDS,
    max_gap: float = _MAX_GAP,
    max_dur: float = _MAX_DUR,
) -> List[Dict[str, Any]]:
    """Pack words into short phrase cues. Pure → unit-testable.

    A cue is flushed when the NEXT word would overflow the line (chars/words),
    sit past a long silence (``max_gap``), or push the cue past ``max_dur`` —
    and always right after a word that ends a sentence. Returns
    ``[{text, start, end}, …]`` with seconds.
    """
    cues: List[Dict[str, Any]] = []
    cur: List[Dict[str, Any]] = []

    def flush() -> None:
        if not cur:
            return
        text = " ".join(w["word"] for w in cur).strip()
        cues.append({"text": text, "start": cur[0]["start"], "end": cur[-1]["end"]})
        cur.clear()

    for w in words:
        if cur:
            prospective = " ".join(x["word"] for x in cur) + " " + w["word"]
            gap = w["start"] - cur[-1]["end"]
            dur = w["end"] - cur[0]["start"]
            if (
                len(prospective) > max_chars
                or len(cur) >= max_words
                or gap > max_gap
                or dur > max_dur
            ):
                flush()
        cur.append(w)
        if w["word"].endswith(_SENTENCE_ENDERS):
            flush()
    flush()
    return cues


def _shot_windows(shots: List[Dict[str, Any]], fps: int) -> List[tuple[float, float]]:
    """Absolute [start, end] of each shot in the FINAL timeline (seconds).

    A TransitionSeries overlaps adjacent sequences by the transition length, so
    a shot's start is pulled earlier by that overlap. Mirrors the composition's
    own duration math.
    """
    windows: List[tuple[float, float]] = []
    cum_end = 0
    for i, s in enumerate(shots):
        overlap = 0
        if i > 0:
            t = s.get("transition") or {}
            if t.get("type") not in (None, "none"):
                overlap = min(
                    int(t.get("durationInFrames", 0)),
                    int(s["durationInFrames"]) - 1,
                    int(shots[i - 1]["durationInFrames"]) - 1,
                )
        start_f = cum_end - overlap
        end_f = start_f + int(s["durationInFrames"])
        windows.append((start_f / fps, end_f / fps))
        cum_end = end_f
    return windows


def cues_for_window(
    cues: List[Dict[str, Any]],
    start_s: float,
    end_s: float,
    fps: int,
) -> List[Dict[str, Any]]:
    """Cues whose MIDPOINT falls in [start_s, end_s), rebased to shot-relative
    frames as ``{text, from, to}``. Pure.

    Midpoint assignment gives each cue to exactly one shot, so a phrase that
    straddles a cut isn't shown twice.
    """
    span = end_s - start_s
    out: List[Dict[str, Any]] = []
    for c in cues:
        mid = (c["start"] + c["end"]) / 2.0
        if not (start_s <= mid < end_s):
            continue
        rel_start = max(0.0, c["start"] - start_s)
        rel_end = min(span, c["end"] - start_s)
        frm = max(0, round(rel_start * fps))
        to = round(rel_end * fps)
        if to <= frm:
            to = frm + 1
        out.append({"text": c["text"], "from": frm, "to": to})
    return out


def auto_caption_shots(
    shots: List[Dict[str, Any]],
    narration_path: str,
    fps: int,
    model: str = "base",
    language: Optional[str] = "en",
) -> int:
    """Fill ``captions`` on shots that don't already have them, from the
    narration. Mutates ``shots`` in place; returns the number of cues placed.

    Best-effort: transcription failure leaves every shot untouched.
    """
    words = transcribe_words(narration_path, model=model, language=language)
    if not words:
        return 0
    cues = group_words_into_cues(words)
    if not cues:
        return 0
    windows = _shot_windows(shots, fps)
    placed = 0
    for s, (start_s, end_s) in zip(shots, windows):
        if s.get("captions"):  # respect explicit captions
            continue
        win_caps = cues_for_window(cues, start_s, end_s, fps)
        if win_caps:
            s["captions"] = win_caps
            placed += len(win_caps)
    return placed
