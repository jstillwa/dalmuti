"""A wild-carrying set is one set, and every surface must account for it.

Two live reports, two opposite misreads, one cause. First: a player led five
12s, the next seat answered with four 9s plus a Jester, and the recap rendered
`9 9 9 9` — four cards against a pile of five, read as an illegal play. Then:
folding the wild into the count to fix that made the deck's single `1` plus a
Jester render as `1 1` — a hand the deck cannot hold, read as a deck bug.

A row that names fewer cards than the pile says, and a row that names cards
the deck does not have, are the same failure: a recap that describes an event
that cannot have happened. So the log records the wilds alongside the
naturals, and the recap NAMES them beside the set — `` `9 9 9 9` plus 1
wild`` — in `render_play_ack`'s own phrasing, so the actor's DM and every
later reader of the log describe one event in the same words. The pile and
the board report the folded size, which is all they can do: the engine folds
the wild into the pile's count and keeps no composition there
(`engine.trick.apply_play`), and for the pile to beat the composition does
not matter — the size does. Both surfaces account for every card; they differ
only in whether the wild is named.

# oft: test -> req~dom.dalmuti4.rendering~1
# oft: test -> req~ux.presentation~1
"""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

from dalmuti4 import commands as c
from dalmuti4 import presentation
from dalmuti4.contracts import AppConfig, GameCommand, GameRecord, GameView, Surface, Variant

TABLE = {"seats": ["d1", "d2", "d3", "d4"],
         "cards_remaining": {"0": 4, "1": 3, "2": 5, "3": 2},
         "current_seat": 0, "round_number": 1, "round_limit": 3}


def _row(seat: int, action: str, rank: int | None = None, count: int = 0,
         wilds: int | None = None) -> SimpleNamespace:
    """A play-log row. `wilds=None` is a row written before the field existed."""
    return SimpleNamespace(seat_index=seat, action=action, rank=rank,
                           count=count, wilds=wilds)


def _view(audience: str = "d1") -> GameView:
    return GameView(game_id="G1", game_version=9, audience_id=audience,
                    surface=Surface.RECAP)


def _prompt(*, pile: dict | None = None) -> str:
    return presentation.render_turn_prompt(
        GameView(game_id="G1", game_version=9, audience_id="d1",
                 surface=Surface.TURN_PROMPT),
        {5: 1}, (),
        pile=pile if pile is not None else {
            "is_open": False, "rank": 9, "count": 5, "played_by_seat": 3},
        trick_number=2, table=TABLE).text


def _recap(*, recent: tuple = (), trick_number: int | None = None) -> str:
    # The recap numbers tricks by bisecting the lead basis over each group's
    # first row's sequence: restamp the fixture rows ascending (they carry no
    # sequences of their own) and synthesize the basis so the window's newest
    # group renders as Trick `trick_number`.
    if recent:
        recent = tuple(SimpleNamespace(**{**vars(p), "sequence": i + 1})
                       for i, p in enumerate(recent))
    lead_sequences = None
    if trick_number is not None:
        leads = [int(p.sequence) for p in recent if p.action == "lead"]
        pad = trick_number - len(leads)
        lead_sequences = (tuple(range(-pad, 0)) if pad > 0 else ()) + tuple(leads)
    return presentation.render_recap(
        _view(), recent, TABLE, recipient="d1",
        lead_sequences=lead_sequences).text


# --- the reported defect ---------------------------------------------------


def test_the_recap_names_the_wild_a_set_was_completed_with() -> None:
    """The live sample: five 12s led, answered by four 9s plus a Jester. The
    row must account for all five cards — the four naturals and the wild —
    because a row that names fewer than the pile says reads as a play that
    could not have been legal."""
    text = _recap(recent=(
        _row(0, "lead", rank=12, count=5, wilds=0),
        _row(3, "play", rank=9, count=4, wilds=1),
    ), trick_number=2)

    assert "d4 `9 9 9 9` plus 1 wild" in text, (
        f"four naturals and a wild is a set of FIVE, and the row must account "
        f"for every card of it; got {text!r}")
    assert "9 9 9 9 9" not in text, (
        "five tokens name five natural 9s — a hand the deck cannot hold")


def test_the_recap_and_the_pile_account_for_the_same_cards() -> None:
    """The relation that makes the whole thing one story: the prompt's pile
    line and the recap's newest set describe the same cards. The pile stores
    the folded size and no composition, so it names five 9s; the recap names
    the four naturals and the wild. Both must account for every card — the
    PAIR must never disagree on the set's size."""
    prompt = _prompt(pile={"is_open": False, "rank": 9, "count": 5,
                          "played_by_seat": 3})
    recap = _recap(recent=(_row(3, "play", rank=9, count=4, wilds=1),),
                   trick_number=2)

    assert "to beat: `9 9 9 9 9`" in prompt, prompt
    assert "d4 `9 9 9 9` plus 1 wild" in recap, recap


def test_the_merged_trick_header_folds_wilds_too() -> None:
    """The pile's count is the engine-folded size, so the merged header shows
    the wild-assisted set at its real five cards — one header, one count,
    nothing else on the prompt to disagree with."""
    text = _prompt(pile={"is_open": False, "rank": 9,
                        "count": 5, "played_by_seat": 3})

    assert "Current Trick (2) to beat: `9 9 9 9 9` — played by d4" in text, text


def test_a_lead_made_with_a_wild_names_it_as_well() -> None:
    """Nothing about the lead position changes the arithmetic."""
    text = _recap(recent=(
        _row(1, "play", rank=3, count=2, wilds=0),
        _row(2, "lead", rank=7, count=2, wilds=1),
    ), trick_number=2)

    assert "**Trick 2**\nd3 `7 7` plus 1 wild" in text, text


def test_rows_written_before_the_field_existed_render_exactly_as_today() -> None:
    """The production play log is full of rows with no wilds recorded at all.
    They must render at their natural count — which is what they have always
    rendered — rather than crashing or inventing a card."""
    absent = _recap(recent=(_row(1, "play", rank=7, count=2, wilds=None),),
                    trick_number=1)
    zero = _recap(recent=(_row(1, "play", rank=7, count=2, wilds=0),),
                  trick_number=1)

    assert "d2 `7 7`" in absent, absent
    assert absent == zero, "an absent wild count and a zero one are one thing"


def test_a_row_missing_the_attribute_entirely_still_renders() -> None:
    """Total over the row shape, like every other reader here: a double or an
    older row object without the attribute degrades to its natural count."""
    bare = SimpleNamespace(seat_index=1, action="play", rank=7, count=2)

    assert "d2 `7 7`" in _recap(recent=(bare,), trick_number=1)


# --- what the log records --------------------------------------------------


def _config() -> AppConfig:
    return AppConfig(
        database_url="postgresql://unused/none", port=8123,
        enabled_platforms=("mattermost",), reminder_interval_hours=24,
        stall_threshold_hours=48, lobby_expiry_days=7,
        scheduler_tick_seconds=300, deterministic_seed=5)


class _Repo:
    def __init__(self, state: dict) -> None:
        self.record = GameRecord("G1", 3, Variant.GREAT_DALMUTI, "active", state)
        self.config = _config()
        self.plays: list = []

    def find_event_receipt(self, platform, event_id):
        return None

    def load_by_channel(self, channel_id):
        return self.record

    def write_audit(self, event):
        return None

    def clear_deadline(self, game_id):
        return None

    def delete_board_message(self, game_id):
        return None

    def commit_turn(self, record, expected_version, receipt, audit_events,
                    deadline=None, play=None, retire_board=False):
        if play is not None:
            self.plays.append(play)
        self.record = GameRecord(record.game_id, expected_version + 1,
                                 record.variant, record.status, record.state)
        return self.record


def test_the_log_records_the_wilds_a_play_spent() -> None:
    """The dispute record keeps the distinction the renderers fold away: "four
    nines and a Jester" and "five nines" are different events, and only one of
    them actually happened."""
    state = {
        "variant": "great-dalmuti", "seats": ["p0", "p1"],
        "hands": {"0": {"9": 4, "13": 1, "2": 1}, "1": {"4": 3}},
        "trick_state": "trick_live", "current_seat": 0,
        "consecutive_passes": 0, "seats_holding_cards": [0, 1],
        "last_seat_to_play": 1, "finish_order": [],
        "pile": {"is_open": False, "rank": 12, "count": 5,
                 "played_by_seat": 1},
        "round_number": 1, "round_limit": 4, "play_sequence": 2,
        "seat_last_sequence": {}, "manual_pass": True,
    }
    repo = _Repo(state)
    prior = c._repository
    c.bind_repository(repo)  # type: ignore[arg-type]
    try:
        dispatch = c.route(
            GameCommand(game_id="", channel_id="C1", actor_id="p0",
                        verb="play",
                        args={"rank": "9", "count": "4", "wilds": "1"},
                        event_id="E", platform="mattermost"),
            now="2026-08-17T00:00:00Z")
    finally:
        c.bind_repository(prior)

    assert dispatch.denial is None, dispatch.denial
    assert len(repo.plays) == 1
    row = repo.plays[0]
    assert (row.rank, row.count, row.wilds) == (9, 4, 1), (
        f"the log keeps naturals and wilds apart; got {row!r}")
    assert repo.record.state["pile"]["count"] == 5, (
        "premise: the engine folds them into the pile, which is why the "
        "renderers must fold too")


def test_a_play_with_no_wilds_records_zero() -> None:
    state = {
        "variant": "great-dalmuti", "seats": ["p0", "p1"],
        "hands": {"0": {"5": 2, "2": 1}, "1": {"4": 3}},
        "trick_state": "trick_live", "current_seat": 0,
        "consecutive_passes": 0, "seats_holding_cards": [0, 1],
        "last_seat_to_play": 1, "finish_order": [],
        "pile": {"is_open": False, "rank": 9, "count": 2,
                 "played_by_seat": 1},
        "round_number": 1, "round_limit": 4, "play_sequence": 2,
        "seat_last_sequence": {}, "manual_pass": True,
    }
    repo = _Repo(state)
    prior = c._repository
    c.bind_repository(repo)  # type: ignore[arg-type]
    try:
        c.route(GameCommand(game_id="", channel_id="C1", actor_id="p0",
                            verb="play", args={"rank": "5", "count": "2"},
                            event_id="E", platform="mattermost"),
                now="2026-08-17T00:00:00Z")
    finally:
        c.bind_repository(prior)

    assert repo.plays[0].wilds == 0


# --- the migration ---------------------------------------------------------


_MIGRATIONS = Path(__file__).resolve().parents[1] / "src" / "dalmuti4" / "migrations"


def test_the_migration_adds_a_nullable_wilds_column() -> None:
    """Nullable with no default, so every existing row keeps saying what it has
    always said: nothing about wilds, which the renderers read as none."""
    matches = sorted(_MIGRATIONS.glob("*_play_wilds.sql"))
    assert len(matches) == 1, f"expected one wilds migration; got {matches}"
    # Statements only: this file's own commentary explains why the column is
    # nullable, so reading the raw text would let the prose fail the check the
    # DDL passes.
    sql = " ".join(
        " ".join(line.split("--", 1)[0]
                 for line in matches[0].read_text(encoding="utf-8")
                 .lower().splitlines()).split())

    assert "alter table plays add column wilds" in sql, sql
    assert "not null" not in sql, (
        "a NOT NULL column would need a default and would rewrite the whole "
        "append-only log to assert something about rows nobody measured")
