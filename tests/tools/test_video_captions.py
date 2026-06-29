"""Tests for the video-studio auto-caption logic (the pure, render-free parts).

Transcription itself (faster-whisper) is integration-only and not exercised
here; these cover the cue grouping, shot-window math, and per-shot assignment.
"""

from __future__ import annotations

from tools.video_captions import (
    _shot_windows,
    cues_for_window,
    group_words_into_cues,
)


def _w(word, start, end):
    return {"word": word, "start": start, "end": end}


def test_group_breaks_on_sentence_end():
    words = [
        _w("Hello", 0.0, 0.4), _w("there.", 0.5, 0.9),
        _w("How", 1.0, 1.2), _w("are", 1.25, 1.4), _w("you", 1.45, 1.7),
    ]
    cues = group_words_into_cues(words)
    assert [c["text"] for c in cues] == ["Hello there.", "How are you"]
    assert cues[0]["start"] == 0.0 and cues[0]["end"] == 0.9
    assert cues[1]["start"] == 1.0 and cues[1]["end"] == 1.7


def test_group_breaks_on_long_gap():
    words = [_w("one", 0.0, 0.3), _w("two", 0.4, 0.6), _w("three", 3.0, 3.3)]
    cues = group_words_into_cues(words)  # gap 2.4s before "three" > max_gap
    assert [c["text"] for c in cues] == ["one two", "three"]


def test_group_breaks_on_max_words():
    words = [_w("a", 0, 0.1), _w("b", 0.1, 0.2), _w("c", 0.2, 0.3)]
    cues = group_words_into_cues(words, max_words=2)
    assert [c["text"] for c in cues] == ["a b", "c"]


def test_cues_assigned_by_midpoint_and_rebased():
    cues = [
        {"text": "A", "start": 0.0, "end": 1.0},   # midpoint 0.5
        {"text": "B", "start": 2.0, "end": 3.0},   # midpoint 2.5
    ]
    first = cues_for_window(cues, 0.0, 2.0, 30)
    second = cues_for_window(cues, 2.0, 4.0, 30)
    assert [c["text"] for c in first] == ["A"]
    assert first[0] == {"text": "A", "from": 0, "to": 30}
    assert [c["text"] for c in second] == ["B"]
    # B rebased to shot-relative: 2.0..3.0 in a window starting at 2.0 → 0..1s
    assert second[0] == {"text": "B", "from": 0, "to": 30}


def test_cue_clipped_to_window_bounds():
    cues = [{"text": "X", "start": 1.5, "end": 2.5}]  # midpoint 2.0 → second shot
    out = cues_for_window(cues, 2.0, 4.0, 30)
    assert out == [{"text": "X", "from": 0, "to": 15}]  # clipped 2.0..2.5 → 0..0.5s


def test_shot_windows_account_for_transition_overlap():
    shots = [
        {"durationInFrames": 60},
        {"durationInFrames": 60, "transition": {"type": "fade", "durationInFrames": 15}},
    ]
    assert _shot_windows(shots, 30) == [(0.0, 2.0), (1.5, 3.5)]
    # a 'none' transition introduces no overlap
    shots[1]["transition"]["type"] = "none"
    assert _shot_windows(shots, 30) == [(0.0, 2.0), (2.0, 4.0)]
