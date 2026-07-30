"""Regression tests for ``redact_debug_field`` — the debug-log write boundary.

Context (2026-07-30): ``~/.hermes/interrupt_debug.log`` was found holding a
complete Telegram bot token. ``agent.log`` had masked the *same message in the
same millisecond* to ``<id>:***``; the debug log wrote ``str(payload)[:60]!r``
with no redaction at all. The value had been on disk since 2026-05-28, put
there by the user typing a token into the Hermes prompt during setup.

Two states were collapsed into one: "this text was scrubbed" and "this text
was merely shortened" both produced a plausible-looking truncated log line.
The tests below keep them distinguishable.
"""

import importlib

import pytest

from agent.redact import redact_debug_field

# Shaped like a real Telegram bot token (<8-10 digits>:<35 chars>) but not one.
FAKE_TELEGRAM = "1234567890:" + "A" * 35


def test_telegram_token_is_masked():
    out = redact_debug_field(FAKE_TELEGRAM)
    assert "A" * 35 not in out
    assert "1234567890:***" in out


def test_masks_even_when_global_redaction_is_disabled():
    """force=True: a durable file must not depend on a display preference.

    ``security.redact_secrets: false`` governs what the user sees on screen.
    A debug log outlives the session, so the boundary is unconditional.
    """
    import agent.redact as redact_mod

    original = redact_mod._REDACT_ENABLED
    try:
        redact_mod._REDACT_ENABLED = False
        out = redact_mod.redact_debug_field(FAKE_TELEGRAM)
        assert "A" * 35 not in out, "redaction skipped when globally disabled"
        assert "1234567890:***" in out
    finally:
        redact_mod._REDACT_ENABLED = original


def test_redaction_precedes_truncation():
    """The ordering bug: truncate-then-redact leaves a usable secret prefix.

    A credential positioned so the truncation boundary falls inside it must
    still be masked. Cutting first would both break the pattern match (the
    regexes require a whole token shape) and strand a partial secret on disk.
    """
    prefix = "x" * 40          # pushes the token across the default 60-char cut
    out = redact_debug_field(prefix + FAKE_TELEGRAM)

    # Redact-first: the token is masked to <id>:*** (54 chars, never truncated).
    # Truncate-first: the cut lands mid-token, leaving "1234567890:AAAAAAAAA" —
    # too short for the pattern to match, so the fragment reaches disk intact.
    # Assert on ANY surviving secret character: a threshold like "A" * 10 is
    # vacuous, because the fragment left behind is exactly 9 chars long.
    assert "A" not in out, "a fragment of the token survived truncation"
    assert "1234567890:***" in out


def test_long_value_is_truncated_with_a_marker():
    out = redact_debug_field("y" * 500)
    assert out.endswith("...'") or out.endswith('..."')
    assert len(out) < 120


def test_short_value_passes_through_unchanged():
    assert redact_debug_field("hello") == repr("hello")


def test_returns_a_repr_so_callers_can_interpolate_directly():
    out = redact_debug_field("a\nb")
    assert "\\n" in out, "newline should be escaped by repr(), not written raw"
    assert "\n" not in out, "a raw newline would corrupt the one-line log format"


@pytest.mark.parametrize("value", [None, 0, False, [], {"k": "v"}])
def test_non_string_values_do_not_raise(value):
    """The call sites pass whatever the user typed — including non-strings."""
    assert isinstance(redact_debug_field(value), str)


def test_other_credential_shapes_are_covered_too():
    """Not Telegram-specific — it delegates to the full pattern set."""
    out = redact_debug_field("sk-ant-" + "B" * 40)
    assert "B" * 40 not in out


def test_call_sites_do_not_write_the_raw_value():
    """cli.py must route both interrupt_debug.log writes through the helper.

    Guards against a future edit reintroducing ``str(payload)[:60]!r``. Reads
    the source rather than importing cli (which pulls in the whole TUI).
    """
    import pathlib

    cli = pathlib.Path(__file__).resolve().parents[2] / "cli.py"
    src = cli.read_text(encoding="utf-8")

    writes = [
        line for line in src.splitlines()
        if "interrupt fired: msg=" in line or "ENTER: queued interrupt msg=" in line
    ]
    assert len(writes) == 2, f"expected 2 debug writes, found {len(writes)}"
    for line in writes:
        assert "redact_debug_field(" in line, f"unredacted debug write: {line.strip()}"
        assert "[:60]!r" not in line, f"raw truncation reintroduced: {line.strip()}"
