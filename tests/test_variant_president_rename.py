"""The 52-card variant is called `president`, everywhere a player can see it.

The name it shipped under is not one the product says out loud, so it leaves
the vocabulary entirely: the enum value, the create grammar, the board
headline, the rules digest. There is no alias — typing the old word is an
unknown variant like any other typo, which is the difference between renaming
a thing and keeping a second name for it.

Games already in the database carry the old string in two places a rename
cannot reach on its own — `games.variant` and `games.state->>'variant'` — and
`Variant(...)` raises on an unknown value, so every read path for those rows
would fail. Migration 0008 rewrites both, and the postgres-lane test below
drives a pre-rename row through it and out the repository's own reader.

# oft: test -> req~dom.dalmuti4.variant-registry~1
# oft: test -> req~ux.presentation~1
"""

from __future__ import annotations

import json
import os
from pathlib import Path
from uuid import uuid4

import pytest

from dalmuti4 import commands as c
from dalmuti4 import presentation
from dalmuti4.contracts import AppConfig, GameCommand, GameRecord, GameView, Surface, Variant
from dalmuti4.engine import game as engine_game
from dalmuti4.engine import variants

OLD_NAME = "ass" + "hole"
"""Split so this file can assert the word's absence without planting a copy
of it in the very surfaces the assertions sweep."""


def _config() -> AppConfig:
    return AppConfig(
        database_url="postgresql://unused/none", port=8123,
        enabled_platforms=("mattermost",), reminder_interval_hours=24,
        stall_threshold_hours=48, lobby_expiry_days=7,
        scheduler_tick_seconds=300, deterministic_seed=5)


class _Repo:
    """The repository surface a `create` touches."""

    def __init__(self) -> None:
        self.config = _config()
        self.created: list[GameRecord] = []
        self.audits: list[object] = []

    def find_event_receipt(self, platform, event_id):
        return None

    def record_event_receipt(self, receipt):
        return None

    def load_by_channel(self, channel_id):
        return None

    def load_live_game(self, token, installation_id=None):
        return None

    def resolve_installation(self, platform, workspace_id):
        return "I1"

    def create_game(self, record, installation_id, channel_id, receipt,
                    audit_events, deadline=None):
        self.created.append(record)
        return record

    def write_audit(self, event):
        self.audits.append(event)


def _create(text_variant: str):
    repo = _Repo()
    prior = c._repository
    c.bind_repository(repo)
    try:
        dispatch = c.route(
            GameCommand(game_id="", channel_id="C1", actor_id="p0",
                        verb="create", args={"variant": text_variant,
                                             "workspace_id": "W1"},
                        event_id=f"E-{text_variant}", platform="mattermost"),
            now="2026-08-18T00:00:00Z")
    finally:
        c.bind_repository(prior)
    return dispatch, repo


# --- the name players type -------------------------------------------------


def test_creating_a_president_game_works_end_to_end() -> None:
    dispatch, repo = _create("president")

    assert dispatch.denial is None, dispatch.denial
    assert repo.created and repo.created[0].variant is Variant.PRESIDENT
    assert repo.created[0].state["variant"] == "president", repo.created[0].state


def test_the_old_name_is_refused_as_an_unknown_variant() -> None:
    """No alias. The word leaves the input vocabulary with everything else, so
    it is refused exactly as `create dalmooti` is — and the refusal names what
    IS supported rather than correcting toward the name being retired."""
    dispatch, repo = _create(OLD_NAME)

    assert dispatch.denial is not None
    assert "unknown variant" in dispatch.denial, dispatch.denial
    assert "president" in dispatch.denial, dispatch.denial
    assert not repo.created


def test_the_registry_knows_the_variant_by_its_new_name() -> None:
    assert "president" in variants.supported_variants()
    assert OLD_NAME not in variants.supported_variants()
    rules = variants.resolve("president")
    assert rules.variant is Variant.PRESIDENT
    assert rules.min_players == 4 and rules.max_players == 7
    assert rules.low_is_strong is False


def test_the_create_grammar_offers_the_new_name() -> None:
    """The one line a player reads to learn what they may type."""
    grammar = c.VERB_ARGUMENTS["create"]

    assert "president" in grammar, grammar
    assert OLD_NAME not in grammar.lower(), grammar


# --- the surfaces ----------------------------------------------------------


def _president_state() -> dict[str, object]:
    return {
        "variant": "president",
        "seats": ["u0", "u1", "u2", "u3"],
        "current_seat": 0,
        "hands": {"0": {"11": 1}, "1": {"4": 1}, "2": {"6": 1}, "3": {"7": 1}},
        "pile": {"is_open": True, "rank": 0, "count": 0, "played_by_seat": -1},
        "finish_order": [],
        "round_number": 2,
        "round_limit": 3,
        "roles": [],
    }


def test_the_board_headline_names_the_variant() -> None:
    view = GameView(game_id="G1", game_version=3, audience_id="channel",
                    surface=Surface.BOARD)
    intent = presentation.render_board(
        view, engine_game.public_projection(_president_state()),
        game_token="lad928")

    assert intent.text.splitlines()[0] == "🃏 *president* — round 2 · `lad928`", (
        intent.text)


def test_the_rules_a_player_is_served_never_say_the_old_word() -> None:
    """The vendored digest is the oracle and stays faithful to its sources, so
    the word is removed there by quoting the sources' own alternate names —
    which means this assertion covers the digest, not just the summary."""
    served = [variants.player_rules(Variant.PRESIDENT),
              variants.render_digest(Variant.PRESIDENT),
              variants.render_digest(Variant.GREAT_DALMUTI)]

    for text in served:
        assert OLD_NAME not in text.lower(), [
            line for line in text.splitlines() if OLD_NAME in line.lower()]


# --- games already in the database -----------------------------------------


_MIGRATIONS = Path(__file__).resolve().parents[1] / "src" / "dalmuti4" / "migrations"


def _rename_migration() -> str:
    matches = sorted(_MIGRATIONS.glob("0008_*.sql"))
    assert len(matches) == 1, f"expected one 0008 migration; got {matches}"
    return matches[0].read_text(encoding="utf-8")


@pytest.mark.skipif(not os.environ.get("DATABASE_URL"),
                    reason="requires DATABASE_URL (real PostgreSQL, D-002)")
def test_a_pre_rename_game_reads_back_as_president(postgres) -> None:
    """The half a find-and-replace cannot do.

    A row written before the rename carries the old string in the `variant`
    COLUMN and again inside the state JSON. `Repository._record_from_row` calls
    `Variant(row[2])`, which raises on an unknown value, so without this
    migration every read path for those rows — resurrection, audit, the
    scheduler's scan — fails on a game that was perfectly valid when written.

    Applied twice on purpose: a migration that only works against rows it has
    not already seen is one a re-run breaks.
    """
    game_id = uuid4().hex
    state = {"variant": OLD_NAME, "seats": ["u0"], "round_number": 1}
    with postgres.connection() as conn:
        conn.execute(
            "INSERT INTO installations (installation_id, platform, "
            "workspace_id, bot_token_ref) VALUES ('I8', 'slack', 'W8', 'ref')")
        conn.execute(
            "INSERT INTO games (game_id, installation_id, channel_id, variant, "
            "status, version, round_limit, state) "
            "VALUES (%s, 'I8', 'C8', %s, 'active', 1, 3, %s)",
            (game_id, OLD_NAME, json.dumps(state)))

    sql = _rename_migration()
    with postgres.connection() as conn:
        conn.execute(sql)
        conn.execute(sql)

    record = postgres.load_game(game_id)
    assert record is not None
    assert record.variant is Variant.PRESIDENT, record.variant
    assert record.state["variant"] == "president", record.state
    assert presentation.variant_of(
        engine_game.public_projection(record.state)) is Variant.PRESIDENT
