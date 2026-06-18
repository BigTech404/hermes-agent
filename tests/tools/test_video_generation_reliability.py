"""Tests for video-generation reliability: the pre-flight readiness check and
the shot-splitting helper (both in ``tools/video_generation_tool.py``).

These don't hit the network — the pre-flight tests register a fake provider in
the registry and stub plugin discovery, mirroring test_video_generation_dispatch.
"""

from __future__ import annotations

from typing import Any, Dict, List, Optional

import pytest

from agent import video_gen_registry
from agent.video_gen_provider import VideoGenProvider
from tools.video_generation_tool import plan_shots, preflight_video_generation


@pytest.fixture(autouse=True)
def _reset_registry():
    video_gen_registry._reset_for_tests()
    yield
    video_gen_registry._reset_for_tests()


@pytest.fixture
def _no_discovery(monkeypatch):
    """Stub plugin discovery + config provider so resolution is deterministic."""
    import hermes_cli.plugins as plugins_module
    from tools import video_generation_tool as vgt

    monkeypatch.setattr(plugins_module, "_ensure_plugins_discovered", lambda *a, **k: None)
    monkeypatch.setattr(vgt, "_read_configured_video_provider", lambda: None)


class _Provider(VideoGenProvider):
    def __init__(self, name: str = "fake", available: bool = True):
        self._name = name
        self._available = available

    @property
    def name(self) -> str:
        return self._name

    @property
    def display_name(self) -> str:
        return self._name.upper()

    def is_available(self) -> bool:
        return self._available

    def list_models(self) -> List[Dict[str, Any]]:
        return [{"id": "m"}]

    def default_model(self) -> Optional[str]:
        return "m"

    def generate(self, prompt: str, **kwargs: Any) -> Dict[str, Any]:
        return {"success": True, "video": "x"}


# --- pre-flight ------------------------------------------------------------

class TestPreflight:
    def test_no_provider_enabled_is_not_ready(self, _no_discovery):
        pf = preflight_video_generation()
        assert pf["ready"] is False
        assert "enable" in pf["reason"].lower()

    def test_provider_without_credentials_is_not_ready(self, _no_discovery):
        video_gen_registry.register_provider(_Provider("xai", available=False))
        pf = preflight_video_generation()
        assert pf["ready"] is False
        assert pf["provider"] == "xai"
        assert "not set up" in pf["reason"].lower()
        # xAI-specific sign-in hint is surfaced
        assert "xai-oauth" in pf["reason"] or "XAI_API_KEY" in pf["reason"]

    def test_signed_in_provider_is_ready(self, _no_discovery):
        video_gen_registry.register_provider(_Provider("xai", available=True))
        pf = preflight_video_generation()
        assert pf["ready"] is True
        assert pf["provider"] == "xai"
        assert pf["reason"] == ""

    def test_flaky_is_available_reads_as_not_ready(self, _no_discovery):
        class _Flaky(_Provider):
            def is_available(self) -> bool:
                raise RuntimeError("creds backend down")

        video_gen_registry.register_provider(_Flaky("xai"))
        pf = preflight_video_generation()
        assert pf["ready"] is False


# --- shot planning ---------------------------------------------------------

class TestPlanShots:
    def test_within_cap_is_single_shot(self):
        assert plan_shots(10) == [10.0]
        assert plan_shots(15) == [15.0]

    def test_just_over_cap_splits_evenly(self):
        shots = plan_shots(16)
        assert len(shots) == 2
        assert all(s <= 15 for s in shots)
        assert abs(sum(shots) - 16) < 0.2

    def test_long_target_splits_into_capped_even_shots(self):
        shots = plan_shots(40)
        assert len(shots) == 3  # ceil(40/15)
        assert all(s <= 15 for s in shots)
        assert abs(sum(shots) - 40) < 0.2
        # evenly distributed, not [15, 15, 10]
        assert max(shots) - min(shots) <= 0.2

    def test_custom_cap(self):
        shots = plan_shots(30, max_seconds=10)
        assert len(shots) == 3
        assert all(s <= 10 for s in shots)
        assert abs(sum(shots) - 30) < 0.2

    def test_non_positive_raises(self):
        with pytest.raises(ValueError):
            plan_shots(0)
        with pytest.raises(ValueError):
            plan_shots(-5)
