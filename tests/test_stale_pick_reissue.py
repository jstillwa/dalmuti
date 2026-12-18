"""A stale-refused taxation pick gets its picker back.

Two seats pick in the same window; the loser's press is refused
`stale_capability`. That refusal is correct — the version it claimed is gone —
but three correct behaviours combined to strand it:

  * FIX 6a strips a pressed prompt's buttons, so the picker is now dead;
  * the seat still OWES, so the window still blocks the whole table;
  * FIX 7B re-prompts only a seat whose remaining count CHANGED, and a stale
    refusal changes nothing — so nobody re-prompted it.

The safety net is the window reminder, whose measured cadence is +24h for the
reminder and +48h for the stall (`app.load_config` defaults). Built for a
sleeping human, useless for a picker that died a second ago. Live: the table
idled four hours, twice in one game.

The re-issue rides the REFUSAL's own delivery. A stale refusal must stay
commit-free — nothing about the game changed — so this adds views, never a
write.

# oft: test -> req~dom.dalmuti4.recovery~1
# oft: test -> req~dom.dalmuti4.taxation~1
# oft: test -> req~q.usability~1
"""

from __future__ import annotations

from random import Random

from dalmuti4 import commands as c
from dalmuti4.contracts import AppConfig, GameCommand, GameRecord, Surface, Variant
from dalmuti4.engine import game as eg


def _config() -> AppConfig:
    return AppConfig(
        database_url="postgresql://unused/none", port=8123,
        enabled_platforms=("mattermost",), reminder_interval_hours=24,
        stall_threshold_hours=48, lobby_expiry_days=7,
        scheduler_tick_seconds=300, deterministic_seed=5)


def _paused() -> dict:
    started = {"variant": "great-dalmuti", "seats": ["p0", "p1", "p2", "p3"],
               "lobby_state": "started", "host_seat": 0, "round_limit": 4,
               "taxation_choice": True, "lesser_roles": True}
    one = eg.deal_new_game(started, Random(7))
    return eg.advance_to_next_round(
        dict(one, finish_order=[2, 0, 3, 1], current_seat=None), Random(11))


class _Repo:
    """Version 100 in the store; a press claiming 99 lost the race."""

    def __init__(self, state: dict, version: int = 100) -> None:
        self.record = GameRecord("G1", version, Variant.GREAT_DALMUTI,
                                 "active", state)
        self.config = _config()
        self.commits = 0
        self.receipts: list = []

    def find_event_receipt(self, platform, event_id):
        return None

    def record_event_receipt(self, receipt):
        self.receipts.append(receipt)

    def load_by_channel(self, channel_id):
        return self.record

    def write_audit(self, event):
        return None

    def clear_deadline(self, game_id):
        return None

    def delete_board_message(self, game_id):
        return None

    def commit_turn(self, record, expected_version, receipt, audits,
                    deadline=None, play=None, retire_board=False):
        self.commits += 1
        self.record = GameRecord(record.game_id, expected_version + 1,
                                 record.variant, record.status, record.state)
        return self.record


def _press(repo, actor: str, rank: int, *, verb: str = "tax",
           claim: int | None = 99, event: str = "E", **extra: str):
    prior = c._repository
    c.bind_repository(repo)  # type: ignore[arg-type]
    try:
        return c.route(
            GameCommand(game_id="", channel_id="C1", actor_id=actor, verb=verb,
                        args={"rank": str(rank), **extra}, event_id=event,
                        platform="mattermost", expected_version=claim),
            now="2026-08-18T00:00:00Z")
    finally:
        c.bind_repository(prior)


def _owing(state: dict) -> list[int]:
    return sorted(int(s) for s in state["taxation_window"])


def _pickers(dispatch) -> list:
    return [v for v in dispatch.views if v.surface is Surface.TURN_PROMPT]


# --- the defect ------------------------------------------------------------


def test_a_stale_refused_pick_gets_its_picker_back() -> None:
    """The whole fix. The seat still owes and its picker is dead, so without
    this the window blocks the table until a 24-hour reminder."""
    state = _paused()
    seat = _owing(state)[0]
    actor = state["seats"][seat]
    repo = _Repo(state)

    dispatch = _press(repo, actor, max(int(r) for r in state["hands"][str(seat)]))

    assert dispatch.denial is not None and "moved on" in dispatch.denial, (
        f"premise: this must be the stale refusal; got {dispatch.denial!r}")
    assert len(_pickers(dispatch)) == 1, (
        f"exactly one picker, back to the refused seat; got "
        f"{[v.audience_id for v in _pickers(dispatch)]}")
    assert _pickers(dispatch)[0].audience_id == actor


def test_the_re_issue_commits_nothing() -> None:
    """A stale refusal means nothing about the game changed. The re-issue adds
    VIEWS; it must not add a write, a version, or a consumed idempotency key
    beyond the refusal's own receipt."""
    state = _paused()
    seat = _owing(state)[0]
    repo = _Repo(state)

    _press(repo, state["seats"][seat],
           max(int(r) for r in state["hands"][str(seat)]))

    assert repo.commits == 0, "a stale refusal never commits"
    assert repo.record.version == 100, "and never moves the version"


def test_the_picker_is_rendered_at_the_version_that_beat_them() -> None:
    """Rendered from the CURRENT record, not the stale one the press named —
    or its buttons would be born carrying the same dead claim and the seat
    would be refused again on the next press."""
    state = _paused()
    seat = _owing(state)[0]
    repo = _Repo(state)

    dispatch = _press(repo, state["seats"][seat],
                      max(int(r) for r in state["hands"][str(seat)]))

    assert _pickers(dispatch)[0].game_version == 100, (
        f"the fresh picker must claim the live version; got "
        f"{_pickers(dispatch)[0].game_version}")


def test_the_re_issue_reaches_nobody_else() -> None:
    """FIX 7B's cadence discipline holds here too: the other choosers' pickers
    are still live and still correct, and replacing them would turn one seat's
    lost press into everybody's interrupted one."""
    state = _paused()
    owing = _owing(state)
    assert len(owing) > 1, "premise: more than one seat owes"
    actor = state["seats"][owing[0]]
    repo = _Repo(state)

    dispatch = _press(repo, actor,
                      max(int(r) for r in state["hands"][str(owing[0])]))

    assert {v.audience_id for v in _pickers(dispatch)} == {actor}


# --- the guards -------------------------------------------------------------


def test_a_seat_that_no_longer_owes_gets_no_picker() -> None:
    """This CAN happen, so the guard is load-bearing rather than defensive: a
    seat that double-presses has its first press land (consuming its last owed
    card and bumping the version) and its second arrive stale. Re-issuing then
    would deliver a picker for an obligation that is already met — a control
    that exists only to be refused."""
    state = _paused()
    seat = _owing(state)[0]
    # The window as it looks once THIS seat has finished: it has left, others
    # remain, which is exactly the state its own late duplicate meets.
    window = {k: v for k, v in state["taxation_window"].items()
              if int(k) != seat}
    assert window, "premise: other seats still owe, so the window is still open"
    repo = _Repo(dict(state, taxation_window=window))

    dispatch = _press(repo, state["seats"][seat],
                      max(int(r) for r in state["hands"][str(seat)]))

    assert dispatch.denial is not None
    assert _pickers(dispatch) == [], (
        f"this seat owes nothing; got "
        f"{[v.audience_id for v in _pickers(dispatch)]}")


def test_a_stale_refused_play_is_unchanged() -> None:
    """Deliberately NOT generalized. A stale press on a turn prompt usually
    means the turn MOVED, so no prompt is owed to that seat and re-delivering
    one would offer controls the router must refuse."""
    state = {"variant": "great-dalmuti", "seats": ["p0", "p1"],
             "hands": {"0": {"5": 2}, "1": {"6": 3}},
             "trick_state": "trick_live", "current_seat": 1,
             "consecutive_passes": 0, "seats_holding_cards": [0, 1],
             "last_seat_to_play": 1, "finish_order": [],
             "pile": {"is_open": False, "rank": 9, "count": 2,
                      "played_by_seat": 1},
             "round_number": 1, "round_limit": 4, "play_sequence": 3,
             "seat_last_sequence": {}, "manual_pass": True}
    repo = _Repo(state)

    dispatch = _press(repo, "p0", 5, verb="play", count="2")

    assert dispatch.denial is not None and "moved on" in dispatch.denial
    assert dispatch.views == (), (
        f"a stale play re-delivers nothing; got "
        f"{[v.surface for v in dispatch.views]}")
    assert repo.commits == 0


def test_a_non_seated_stale_press_gets_no_picker() -> None:
    """The stale check runs BEFORE authorization, so a forwarded button from
    somebody with no seat reaches it. It must not be handed a picker."""
    state = _paused()
    repo = _Repo(state)

    dispatch = _press(repo, "not-a-player", 5)

    assert dispatch.denial is not None
    assert _pickers(dispatch) == []


def test_an_accepted_picks_cadence_is_untouched() -> None:
    """FIX 7B's rule, re-pinned from this side: an accepted pick still
    re-prompts only the acting seat, and this change adds nothing to it."""
    state = _paused()
    window = {int(k): int(v) for k, v in state["taxation_window"].items()}
    # The seat owing TWO, so one accepted pick leaves it still owing and the
    # re-prompt is expected. A seat owing one leaves the window on its pick and
    # is correctly prompted with nothing — a different rule, pinned elsewhere.
    seat = max(window, key=lambda s: (window[s], -s))
    assert window[seat] == 2, f"premise: this seat owes two; got {window[seat]}"
    actor = state["seats"][seat]
    repo = _Repo(state)

    dispatch = _press(repo, actor,
                      max(int(r) for r in state["hands"][str(seat)]),
                      claim=100)

    assert dispatch.denial is None, dispatch.denial
    assert repo.commits == 1
    assert {v.audience_id for v in _pickers(dispatch)} == {actor}


# --- the race, replayed ----------------------------------------------------


def test_the_race_replayed_end_to_end() -> None:
    """Two seats press against the same version. The winner commits; the loser
    is refused AND handed a fresh picker in one delivery, so the table moves on
    instead of idling until a reminder a day later."""
    state = _paused()
    owing = _owing(state)
    assert len(owing) > 1, "premise: two seats can race"
    repo = _Repo(state, version=99)
    first, second = owing[0], owing[1]

    winner = _press(repo, state["seats"][first],
                    max(int(r) for r in state["hands"][str(first)]),
                    claim=99, event="E-winner")
    assert winner.denial is None, winner.denial
    assert repo.record.version == 100, "the winner moved the table"

    loser = _press(repo, state["seats"][second],
                   max(int(r) for r in state["hands"][str(second)]),
                   claim=99, event="E-loser")

    assert loser.denial is not None and "moved on" in loser.denial
    assert repo.commits == 1, "the loser committed nothing"
    assert [v.audience_id for v in _pickers(loser)] == [state["seats"][second]]
    assert _pickers(loser)[0].game_version == 100
