"""The Slack manifest's autocomplete hint stays consistent with the shipped grammar.

The manifest's `usage_hint` is a player-facing grammar surface that lives outside
the code, so a grammar change must update both — the consistency is pinned rather
than remembered.
"""

import json
from pathlib import Path

from dalmuti4.commands import VERB_ARGUMENTS


def test_the_manifest_play_hint_is_a_prefix_of_the_shipped_grammar() -> None:
    """The hint abbreviates by design (it drops the DM-only [game] token), but
    every token it does teach must match the shipped grammar in order — a
    drifted hint is how a player learns a grammar the parser no longer speaks."""
    manifest = json.loads(
        (Path(__file__).resolve().parent.parent / "slack-manifest.json")
        .read_text())
    hint = next(
        c["usage_hint"] for c in manifest["features"]["slash_commands"])
    hint_clause = next(
        clause for clause in hint.split(" | ") if clause.startswith("play"))
    shipped = VERB_ARGUMENTS["play"]
    assert shipped.startswith(hint_clause.removeprefix("play ")), (
        f"the manifest teaches {hint_clause!r} but the parser speaks "
        f"{shipped!r} — update both when the grammar moves")
