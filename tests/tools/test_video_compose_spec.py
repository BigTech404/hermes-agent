"""Tests for the ``video_compose`` edit-spec builder (the render-free logic).

These exercise the seconds→frames conversion, type inference, motion/transition
defaulting, and validation — without invoking Remotion (no Node, no render).
"""

from __future__ import annotations

from pathlib import Path

import pytest

from tools.video_compose_tool import (
    _build_spec,
    _dims,
    _duck_keyframes,
    _guess_type,
    _merge_intervals,
    _speech_intervals,
)


def _img(tmp_path: Path, name: str = "a.png") -> str:
    p = tmp_path / name
    p.write_bytes(b"\x89PNG\r\n\x1a\n")  # enough to exist
    return str(p)


def test_dims_from_aspect_and_resolution():
    assert _dims({"aspect_ratio": "16:9", "resolution": "1080p"}) == (1920, 1080)
    assert _dims({"aspect_ratio": "9:16", "resolution": "1080p"}) == (1080, 1920)
    # explicit overrides win
    assert _dims({"width": 800, "height": 600}) == (800, 600)


def test_guess_type_by_extension():
    assert _guess_type("/x/y.png", None) == "image"
    assert _guess_type("/x/y.mp4", None) == "video"
    # declared wins; unknown extension defaults to video
    assert _guess_type("/x/y.png", "video") == "video"
    assert _guess_type("https://cdn/x", None) == "video"


def test_missing_source_is_a_clear_error():
    spec, err = _build_spec({"shots": [{"src": "/no/such/file.mp4"}]})
    assert spec is None
    assert "not found" in err


def test_seconds_to_frames_and_defaults(tmp_path):
    img = _img(tmp_path)
    spec, err = _build_spec(
        {
            "fps": 30,
            "aspect_ratio": "16:9",
            "shots": [
                {"src": img, "duration": 2, "motion": "push-in", "title": "Hi"},
                {"src": img, "duration": 3, "caption": "two"},
            ],
        }
    )
    assert err is None
    assert (spec["width"], spec["height"]) == (1920, 1080)
    s0, s1 = spec["shots"]
    # 2s @ 30fps = 60 frames
    assert s0["durationInFrames"] == 60
    assert s0["motion"]["zoomTo"] == 1.10  # push-in preset
    assert s0["title"]["text"] == "Hi"
    # first shot never gets an incoming transition; second does (default fade)
    assert "transition" not in s0
    assert s1["transition"]["type"] == "fade"
    # bare string caption spans the shot
    assert s1["captions"][0]["text"] == "two"
    assert s1["captions"][0]["to"] == s1["durationInFrames"]


def test_image_gets_auto_motion_video_does_not(tmp_path):
    img = _img(tmp_path, "i.png")
    vid = _img(tmp_path, "v.mp4")  # exists; type inferred from extension
    spec, err = _build_spec({"shots": [{"src": img}, {"src": vid}]})
    assert err is None
    assert "motion" in spec["shots"][0]  # image → auto Ken Burns
    assert "motion" not in spec["shots"][1]  # video → none by default


def test_transition_clamped_to_shot_length(tmp_path):
    img = _img(tmp_path)
    spec, err = _build_spec(
        {
            "fps": 30,
            "shots": [
                {"src": img, "duration": 1},
                # 5s transition into a 1s (30-frame) shot must clamp below it
                {"src": img, "duration": 1, "transition_duration": 5},
            ],
        }
    )
    assert err is None
    assert spec["shots"][1]["transition"]["durationInFrames"] <= 29


def test_empty_shots_rejected():
    spec, err = _build_spec({"shots": []})
    assert spec is None
    assert "non-empty" in err


# --- music ducking -------------------------------------------------------


def test_speech_intervals_is_silence_complement():
    # silence at the head and in the middle → speech is everything else
    assert _speech_intervals([(0.0, 1.0), (3.0, 4.0)], 6.0) == [(1.0, 3.0), (4.0, 6.0)]
    # no silence → the whole track is speech
    assert _speech_intervals([], 5.0) == [(0.0, 5.0)]
    # a trailing silence that runs to EOF (end=inf) is clamped to total
    assert _speech_intervals([(5.0, float("inf"))], 6.0) == [(0.0, 5.0)]


def test_merge_intervals_collapses_small_gaps():
    # gap 0.2 < min_gap 0.5 → merged; gap 1.0 ≥ 0.5 → kept apart
    assert _merge_intervals([(0.0, 1.0), (1.2, 2.0)], 0.5) == [(0.0, 2.0)]
    assert _merge_intervals([(0.0, 1.0), (2.0, 3.0)], 0.5) == [(0.0, 1.0), (2.0, 3.0)]


def test_duck_keyframes_dips_under_speech_and_recovers():
    kf = _duck_keyframes(
        [(2.0, 4.0)], total_seconds=8.0, fps=30, full=0.2,
        duck_to=0.5, attack=0.5, release=0.5,
    )
    frames = [k["frame"] for k in kf]
    vols = [k["volume"] for k in kf]
    # strictly increasing frames (the renderer interpolates and requires it)
    assert frames == sorted(set(frames))
    # bed is at full at the very start and ducked at its lowest under speech
    assert kf[0] == {"frame": 0, "volume": 0.2}
    assert min(vols) == 0.1  # 0.2 * 0.5
    assert max(vols) == 0.2
    # the duck region brackets the speech (2.0s..4.0s → frames 60..120)
    ducked = {k["frame"] for k in kf if k["volume"] == 0.1}
    assert 60 in ducked and 120 in ducked


def test_duck_keyframes_flat_when_no_speech():
    assert _duck_keyframes([], 5.0, 30, 0.2) == [{"frame": 0, "volume": 0.2}]
