"""The accepted-play acknowledgement: what you played, and what you have left.

A play's ack is the acting player's ONLY feedback in the channel they typed or
clicked in — the hand DM and the board are separate messages that arrive after
it, and on Mattermost the press rewrites the prompt itself, so the spent prompt
is gone. "Your set was played." replaced a message listing the player's cards
with four words naming none of them, and a player who could no longer see their
own last move reported it from live play.

The wording is constrained from two directions at once. It must name the set
and the remainder, and it must NOT read as a hand render: the live harness
(`scripts/mm_demo_game.py`) parses every DM for `Your hand: \\`…\\`` to run its
hand-conservation check, and an ack matching that shape would feed the check a
pre-play snapshot stamped with the wrong timestamp. Both halves are pinned
here.

# oft: test -> req~ux.presentation~1
# oft: test -> req~q.usability~1
"""

from __future__ import annotations

import importlib.util
from pathlib import Path

from dalmuti4 import commands as c
from dalmuti4 import http_api, presentation
from dalmuti4.contracts import AppConfig, GameCommand, GameRecord, Variant
from dalmuti4.store import EventReceipt

_HARNESS = Path(__file__).resolve().parents[1] / "scripts" / "mm_demo_game.py"
_spec = importlib.util.spec_from_file_location("mm_demo_game", _HARNESS)
h = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(h)


def _config() -> AppConfig:
    return AppConfig(
        database_url="postgresql://unused/none", port=8123,
        enabled_platforms=("mattermost",), reminder_interval_hours=24,
        stall_threshold_hours=48, lobby_expiry_days=7,
        scheduler_tick_seconds=300, deterministic_seed=7,
    )


class FakeRepo:
    """The repository surface `route()` touches, in memory."""

    def __init__(self, state: dict[str, object]) -> None:
        self.record = GameRecord("G1", 5, Variant.GREAT_DALMUTI, "active", state)
        self.config = _config()
        self.audits: list[object] = []
        self.plays: list[object] = []
        self.receipts: set[tuple[str, str]] = set()
        self.refused: set[tuple[str, str]] = set()

    def find_event_receipt(self, platform: str, event_id: str):
        """A stored receipt, so a test can drive the REDELIVERY path.

        `refused` marks the ones whose outcome carries route's refusal prefix;
        everything else in `receipts` replays as accepted, which is what every
        ordinary committed turn leaves behind.
        """
        key = (platform, event_id)
        if key not in self.receipts:
            return None
        outcome = ("refused:rejected" if key in self.refused else "accepted")
        return EventReceipt(platform, event_id, self.record.game_id, outcome, "")

    def record_event_receipt(self, receipt) -> None:
        self.receipts.add((receipt.platform, receipt.event_id))

    def load_by_channel(self, channel_id: str) -> GameRecord:
        return self.record

    def commit_turn(self, record, expected_version, receipt, audit_events,
                    deadline=None, play=None, retire_board=False):
        self.audits.extend(audit_events)
        self.receipts.add((receipt.platform, receipt.event_id))
        if play is not None:
            self.plays.append(play)
        self.record = GameRecord(record.game_id, expected_version + 1,
                                 record.variant, record.status, record.state)
        return self.record

    def write_audit(self, event) -> None:
        self.audits.append(event)

    def clear_deadline(self, game_id: str) -> None:
        return None

    def delete_board_message(self, game_id: str) -> None:
        return None


def _state(hand: dict[str, int], *, pile_count: int = 2,
           seats: int = 3) -> dict[str, object]:
    """Seat 0 to act against a standing set of rank 9, holding `hand`.

    Rank 9 and `pile_count` together fix what is legal: Great Dalmuti is
    low-is-strong (GD-028) and a reply matches the pile's size exactly
    (GD-030), so every play below is `pile_count` cards of a rank under 9.

    `seats` decides whether going out ends the ROUND. Three seats leave two
    holding cards after seat 0 goes out, so play continues; two leave one, so
    the round ends and `route` deals the next one into the same commit — the
    two cases the ack has to tell apart.
    """
    roster = [f"p{i}" for i in range(seats)]
    hands = {"0": dict(hand)}
    hands.update({str(i): {"4": 3} for i in range(1, seats)})
    return {
        "variant": "great-dalmuti",
        "seats": roster,
        "hands": hands,
        "trick_state": "trick_live",
        "current_seat": 0,
        "consecutive_passes": 0,
        "seats_holding_cards": list(range(seats)),
        "last_seat_to_play": 1,
        "finish_order": [],
        "pile": {"is_open": False, "rank": 9, "count": pile_count,
                 "played_by_seat": 1},
        "round_number": 1,
        "round_limit": 4,
        "play_sequence": 4,
        "seat_last_sequence": {"1": 4},
        "manual_pass": True,
    }


def _ack(state: dict[str, object], **args: str) -> tuple[str, object, FakeRepo]:
    """Route one play and return the ack the acting player is shown."""
    repo = FakeRepo(state)
    prior = c._repository
    c.bind_repository(repo)  # type: ignore[arg-type]
    try:
        dispatch = c.route(
            GameCommand(game_id="", channel_id="C1", actor_id="p0", verb="play",
                        args=args, event_id="E-play", platform="mattermost"),
            now="2026-08-17T00:00:00Z")
    finally:
        c.bind_repository(prior)
    assert dispatch.denial is None, dispatch.denial
    return (http_api._confirmation(dispatch.command, dispatch.hand_after_play),
            dispatch, repo)


# --- the words the player reads -------------------------------------------


def test_the_play_ack_names_the_set_and_what_is_left() -> None:
    """Both halves in the ack itself. The hand DM that follows can be lost,
    reordered behind the board, or simply scrolled past; the ack is the one
    message the platform puts in front of the actor at the moment they act."""
    ack, _, _ = _ack(_state({"6": 2, "5": 1, "7": 2}), rank="6", count="2")

    assert ack == "You played `6 6`. You have left `5 · 7 7`.", ack


def test_the_play_ack_renders_cards_the_way_every_other_surface_does() -> None:
    """`hand_inline` for both halves, so the ack, the prompt, the pile and the
    hand all read alike — a player never translates between notations."""
    ack, _, _ = _ack(_state({"6": 2, "3": 1, "8": 2}), rank="6", count="2")

    assert presentation.hand_inline({6: 2}) in ack, ack
    assert presentation.hand_inline({3: 1, 8: 2}) in ack, ack


def test_the_play_ack_says_when_that_was_your_last_card() -> None:
    """Going out is the most consequential thing a play can do. "You have left
    `(empty)`" would bury it in a hand rendering; say it in words."""
    ack, _, _ = _ack(_state({"6": 1}, pile_count=1), rank="6", count="1")

    assert ack == "You played `6` — that was your last card.", ack


def test_the_play_ack_pluralizes_a_last_set() -> None:
    ack, _, _ = _ack(_state({"6": 2}), rank="6", count="2")

    assert ack == "You played `6 6` — those were your last cards.", ack


def test_a_round_ending_play_acks_the_hand_it_emptied() -> None:
    """The trap this test exists for: a play that ends the round makes route
    deal the NEXT round in the same commit, so the committed state holds a
    freshly dealt thirteen-card hand. An ack built from committed state would
    tell a player who just went out what they now hold in a round they have
    not seen — the one moment the ack most needs to be about the play."""
    ack, dispatch, repo = _ack(_state({"6": 1}, pile_count=1, seats=2),
                               rank="6", count="1")

    dealt = sum(repo.record.state["hands"]["0"].values())
    assert repo.record.state["round_number"] == 2 and dealt > 1, (
        f"premise: this play must have ended the round and re-dealt, or the "
        f"assertions below prove nothing; got round "
        f"{repo.record.state['round_number']!r} with {dealt} cards")
    assert dispatch.hand_after_play == {}, (
        f"the ack's hand must be the POST-PLAY one, taken before the round "
        f"boundary re-deals; got {dispatch.hand_after_play!r}")
    assert "that was your last card" in ack, ack
    assert "You have left" not in ack, (
        f"a new round's deal must never be reported as what this play left; "
        f"got {ack!r}")


def test_the_pass_ack_and_every_other_ack_are_untouched() -> None:
    """Only the play ack changes. `pass` in particular moves no cards, so it
    has no set and no remainder to name."""
    for verb, expected in (("pass", "You passed."),
                           ("join", "You've taken a seat."),
                           # `tax` is absent: its ack is rendered per
                           # command from what it moved, like `play`'s.
                           ("pick", "Choose how many.")):
        command = GameCommand(game_id="", channel_id="C1", actor_id="p0",
                              verb=verb, args={}, event_id=f"E-{verb}",
                              platform="mattermost")
        assert http_api._confirmation(command) == expected, verb


# --- the constraint the live harness imposes -------------------------------


def test_the_play_ack_never_parses_as_a_hand_render() -> None:
    """The harness reads every DM for a hand render to run its
    hand-conservation check. An ack matching that shape would be fed in as a
    hand observation carrying the ack's timestamp and the PRE-play cards,
    which is a false conservation failure on a correct game — the check that
    proves cards are neither invented nor lost, poisoned by the message that
    reports a play."""
    for ack in ("You played `6 6`. You have left `5 · 7 7`.",
                "You played `6` — that was your last card.",
                "You played `6 6` — those were your last cards.",
                "You played `6 6`."):
        assert h.HAND_RE.search(ack) is None, (
            f"this ack parses as a hand render; got {ack!r}")
        assert h.HAND_EMPTY_RE.search(ack) is None, (
            f"this ack parses as an empty-hand render; got {ack!r}")
        assert h.parse_hand(ack) is None, (
            f"the harness must read no hand out of an ack; got {ack!r}")


def test_the_harness_classifies_the_variable_play_ack_as_ok() -> None:
    """`classify_ack` matched the old ack by exact string. A variable ack has
    to be recognized by shape, or every accepted play in a live run lands as
    "unknown" and the harness reports a clean game as broken."""
    assert h.classify_ack("You played `6 6`. You have left `5 · 7 7`.") == "ok"
    assert h.classify_ack("You played `6` — that was your last card.") == "ok"
    assert h.classify_ack("You played `12 12 12`.") == "ok"


def test_the_harness_still_classifies_everything_else_as_before() -> None:
    """Recognizing the play ack by shape must not widen the net. An ack the
    harness does not know is a violation BY DESIGN, and the classifier is
    what makes that true."""
    assert h.classify_ack("You passed.") == "ok"
    assert h.classify_ack("You sent `9` down.") == "ok"
    assert h.classify_ack("denied: it is not your turn") == "refused"
    assert h.classify_ack(
        "that does not beat the current pile (GD-031)") == "refused"
    assert h.classify_ack("the table has moved; please try again") == "stale"
    assert h.classify_ack("something never seen before") == "unknown"
    assert h.classify_ack("I played `6 6`.") == "unknown", (
        "the marker is the ack's own opening, not any mention of playing")


# --- the renderer ----------------------------------------------------------


def test_a_replayed_play_acks_the_set_without_claiming_a_remainder() -> None:
    """The receipt-replay path, observed live at resume time.

    A redelivered event is answered from its RECEIPT — nothing is re-applied
    and no hand is loaded — so `Dispatch.hand_after_play` is None even though
    the original play did move cards. The ack must then name the set and stop:
    claiming a remainder it did not read would report a hand as current when
    the table has moved on since.
    """
    repo = FakeRepo(_state({"6": 2, "5": 1}))
    repo.receipts.add(("mattermost", "E-play"))
    prior = c._repository
    c.bind_repository(repo)  # type: ignore[arg-type]
    try:
        dispatch = c.route(
            GameCommand(game_id="", channel_id="C1", actor_id="p0",
                        verb="play", args={"rank": "6", "count": "2"},
                        event_id="E-play", platform="mattermost"),
            now="2026-08-17T00:00:00Z")
    finally:
        c.bind_repository(prior)

    assert dispatch.denial is None, dispatch.denial
    assert dispatch.hand_after_play is None, (
        f"a replay reads no hand — it applies nothing; got "
        f"{dispatch.hand_after_play!r}")
    assert http_api._confirmation(dispatch.command,
                                  dispatch.hand_after_play) == \
        "You played `6 6`.", "the replay names the set and claims no remainder"
    assert http_api.outcome_line(dispatch.command, dispatch.denial,
                                 dispatch.hand_after_play) == \
        "✅ You played `6 6`."
    assert h.classify_ack("You played `6 6`.") == "ok", (
        "the live harness must recognize the replayed shape as accepted")


def test_a_replayed_refusal_answers_that_it_was_already_refused() -> None:
    """The other half of the replay path. A refused receipt replays the
    refusal rather than the verb's confirmation, and the harness classifies it
    as a tolerated duplicate rather than a denied control."""
    repo = FakeRepo(_state({"6": 2, "5": 1}))
    repo.receipts.add(("mattermost", "E-play"))
    repo.refused.add(("mattermost", "E-play"))
    prior = c._repository
    c.bind_repository(repo)  # type: ignore[arg-type]
    try:
        dispatch = c.route(
            GameCommand(game_id="", channel_id="C1", actor_id="p0",
                        verb="play", args={"rank": "6", "count": "2"},
                        event_id="E-play", platform="mattermost"),
            now="2026-08-17T00:00:00Z")
    finally:
        c.bind_repository(prior)

    assert dispatch.denial == c.ALREADY_REFUSED
    assert http_api.outcome_line(dispatch.command, dispatch.denial, None) == \
        f"🚫 {c.ALREADY_REFUSED}"
    assert h.classify_ack(c.ALREADY_REFUSED) == "replayed"
    assert h.REPLAY_ACK_MARKER == c.ALREADY_REFUSED, (
        "the harness is stdlib-only and carries its own copy of this literal; "
        "this is the assertion that stops the two drifting apart")


def test_render_play_ack_omits_the_remainder_it_was_not_given() -> None:
    """None and {} are different facts: "nobody told me what is left" must not
    render as "you have nothing left". The empty hand is the headline of a
    play; an unknown one is simply not mentioned — and the replay path above
    is what actually produces None for an accepted play."""
    unknown = presentation.render_play_ack(6, 2, 0, None)
    empty = presentation.render_play_ack(6, 2, 0, {})

    assert unknown == "You played `6 6`.", unknown
    assert empty == "You played `6 6` — those were your last cards.", empty


def test_render_play_ack_names_wild_cards_played_alongside_the_set() -> None:
    """A Jester played as part of a set leaves the hand too (GD-030,
    `engine.trick.apply_play` removes it), so an ack naming only the rank
    would under-report what the player just spent."""
    ack = presentation.render_play_ack(6, 2, 1, {5: 1})

    assert ack == "You played `6 6` plus 1 wild. You have left `5`.", ack
    assert presentation.render_play_ack(6, 2, 2, {5: 1}).startswith(
        "You played `6 6` plus 2 wilds."), presentation.render_play_ack(
            6, 2, 2, {5: 1})
