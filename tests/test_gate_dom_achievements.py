"""Gate for dom.dalmuti4.achievements.

Verify method: catalog integrity, fold arithmetic, and claim atomicity.

# oft: test -> req~dom.dalmuti4.achievements~1
"""

from __future__ import annotations

import dataclasses
import os
from datetime import datetime, timezone

import pytest

from dalmuti4 import achievements
from dalmuti4.contracts import AchievementRow, PlayerStatsDelta, Variant
from dalmuti4.engine.deck import JESTER_RANK, build_deck

# ---------------------------------------------------------------- fixtures --

MIDDAY = datetime(2026, 3, 2, 12, 30, tzinfo=timezone.utc)
"""A commit clock that earns neither time-based badge: not before 04:00, not
July 14. Every fold case that is not ABOUT the clock uses this one, so a
counter that accidentally read `now` shows up as a surprise key."""


class _Play:
    """One append-only play row, as `store.Play` presents itself to `fold`.

    Hand-rolled rather than imported: the pure lane must not need the psycopg
    import `dalmuti4.store` pulls in, and `fold` reads this shape
    structurally (`achievements.PlayRow`) precisely so it never has to.
    """

    def __init__(self, action: str, *, seat_index: int = 0,
                 rank: int | None = None, count: int = 0,
                 wilds: int = 0) -> None:
        self.action = action
        self.seat_index = seat_index
        self.rank = rank
        self.count = count
        self.wilds = wilds


def _state(variant: str = "great-dalmuti", **over: object) -> dict[str, object]:
    """A playing state with four seats, enough of the flat state dict for the
    counters that read one."""
    state: dict[str, object] = {
        "variant": variant,
        "seats": ["p0", "p1", "p2", "p3"],
        "hands": {"0": {"5": 3, "6": 2}, "1": {"7": 2},
                  "2": {"8": 2}, "3": {"9": 2}},
        "pile": {"is_open": True, "rank": 0, "count": 0, "played_by_seat": -1},
        "current_seat": 0,
        "round_number": 2,
        "roles": [],
        "standings": [],
    }
    state.update(over)
    return state


def _standings(*rows: tuple[str, tuple[int, ...], int]) -> list[dict[str, object]]:
    """`state["standings"]` from (player_id, finishes, points) triples."""
    return [{"player_id": player, "rounds_played": len(finishes),
             "finishes": list(finishes), "points": points}
            for player, finishes, points in rows]


def _fold(**over: object) -> tuple[PlayerStatsDelta, ...]:
    """`fold` with every flag off and one GD state, overridden per case."""
    call: dict[str, object] = {
        "verb": "play",
        "actor_id": "p0",
        "pre_state": _state(),
        "post_state": _state(),
        "committed_status": "active",
        "round_over": False,
        "game_complete": False,
        "declared_revolution": False,
        "greater_revolution": False,
        "auto_passed": False,
        "exchange_settled": False,
        "play": None,
        "now": MIDDAY,
    }
    call.update(over)
    return achievements.fold(**call)  # type: ignore[arg-type]


def _for(deltas: tuple[PlayerStatsDelta, ...], player: str) -> PlayerStatsDelta:
    matching = [d for d in deltas if d.player_id == player]
    assert len(matching) == 1, (
        f"expected exactly one delta for {player!r}, got "
        f"{[d.player_id for d in deltas]}")
    return matching[0]


# ------------------------------------------------------- catalog integrity --


def test_the_catalog_is_fifty_nine_badges_with_unique_keys() -> None:
    """Fifty-nine badges, no key twice. The count is pinned because the browse
    page prints it and the plan sized every category against it."""
    assert len(achievements.CATALOG) == 59
    keys = [badge.key for badge in achievements.CATALOG]
    assert len(set(keys)) == 59, "a duplicate key would shadow a badge's claim"
    assert achievements.CATALOG_BY_KEY.keys() == set(keys)


def test_the_six_categories_are_ordered_and_hold_their_declared_counts() -> None:
    """`CATEGORIES` is the browse listing order, and every badge belongs to one
    of them."""
    assert achievements.CATEGORIES == (
        "Milestones", "The Shedding Ladder", "Climbing the Ladder",
        "Court & Taxation", "Table Play", "Wall of Shame")
    counts = {name: 0 for name in achievements.CATEGORIES}
    for badge in achievements.CATALOG:
        assert badge.category in counts, (
            f"{badge.key} is in category {badge.category!r}, which is not one "
            f"of the six the browse page lists")
        counts[badge.category] += 1
    assert counts == {"Milestones": 10, "The Shedding Ladder": 8,
                      "Climbing the Ladder": 8, "Court & Taxation": 7,
                      "Table Play": 18, "Wall of Shame": 8}


def test_every_secret_badge_carries_a_hint_and_nothing_else_does() -> None:
    """Twelve secrets, each with the hint that is all a player sees while it is
    locked. A secret with no hint renders as a bare lock with no way in."""
    secrets = [badge for badge in achievements.CATALOG if badge.secret]
    assert len(secrets) == 12
    for badge in secrets:
        assert badge.hint.strip(), f"secret {badge.key} has no hint"
    for badge in achievements.CATALOG:
        if not badge.secret:
            assert badge.hint == "", (
                f"{badge.key} is not secret, so its hint is never rendered")


def test_every_badge_has_a_positive_goal_and_a_description() -> None:
    """A non-positive goal is earned by a player who has never played, which
    would announce badges on the first commit of a fresh installation."""
    for badge in achievements.CATALOG:
        assert badge.goal > 0, f"{badge.key} has goal {badge.goal!r}"
        assert badge.description.strip(), f"{badge.key} has no description"
        assert badge.name.strip() and badge.emoji.strip(), badge.key


def test_the_catalog_reaches_no_storage_and_no_platform() -> None:
    """The module is pure: it is imported INSIDE the claim transaction, so a
    driver or SDK import here would put a platform call under a row lock."""
    from pathlib import Path

    source = achievements.__file__
    assert source is not None
    text = Path(source).read_text(encoding="utf-8")
    for forbidden in ("import psycopg", "from .store", "from . import store",
                      "from .commands", "from . import commands",
                      "urllib", "http.client"):
        assert forbidden not in text, (
            f"achievements.py must not reach {forbidden!r}")


# ------------------------------------------------------------- anti-drift --


class _RecordingStats(dict):
    """A stats dict that remembers which counters were asked for.

    Unknown keys answer 1 rather than the caller's default so a ratio badge
    cannot raise ZeroDivisionError and hide the assertion behind an error.
    """

    def __init__(self, source: dict[str, int]) -> None:
        super().__init__(source)
        self.read: set[str] = set()

    def get(self, key, default=None):  # type: ignore[override]
        self.read.add(str(key))
        return super().get(key, 1)

    def __getitem__(self, key):  # type: ignore[override]
        return self.get(key)


def _producible_counters() -> set[str]:
    """Every counter name the fold and the merge can actually put on a row.

    Derived from `fold`/`apply_delta` themselves — never from the catalog —
    because the drift this guards against is exactly a badge reading a key the
    fold stopped producing (or never did).
    """
    produced: set[str] = set()
    for deltas in _fold_battery():
        for delta in deltas:
            produced |= set(delta.adds) | set(delta.maxes)
            produced |= set(achievements.apply_delta({}, delta))
    return produced


def _fold_battery() -> list[tuple[PlayerStatsDelta, ...]]:
    """One fold call per branch of the fold, so the vocabulary above is the
    whole vocabulary and not the subset one commit happens to touch."""
    gd_pile_of_five = {"is_open": False, "rank": 12, "count": 5,
                       "played_by_seat": 3}
    finished = _standings(("p0", (1, 1, 1), 9), ("p1", (2, 2, 3), 4),
                          ("p2", (3, 3, 2), 3), ("p3", (4, 4, 4), 0))
    return [
        # A lead carrying wilds, big enough for the set-size maxes.
        _fold(play=_Play("lead", rank=9, count=4, wilds=1)),
        # A reply that leans on a wild over a five-card pile.
        _fold(pre_state=_state(pile=gd_pile_of_five),
              play=_Play("play", rank=8, count=3, wilds=1)),
        # The singleton 1 escorted by a Jester.
        _fold(play=_Play("lead", rank=1, count=1, wilds=1)),
        # A bare Jester pair.
        _fold(play=_Play("lead", rank=13, count=2)),
        # Leading the last cards in hand.
        _fold(pre_state=_state(hands={"0": {"5": 2}}),
              play=_Play("lead", rank=5, count=2)),
        # President's own set shapes.
        _fold(pre_state=_state("president"), post_state=_state("president"),
              play=_Play("play", rank=15, count=2)),
        _fold(pre_state=_state("president"), post_state=_state("president"),
              play=_Play("play", rank=12, count=3)),
        # President four of a kind — the deck's every copy of a rank.
        _fold(pre_state=_state("president"), post_state=_state("president"),
              play=_Play("play", rank=10, count=4)),
        # The complete natural sweeps of ranks 5-7.
        *[_fold(play=_Play("lead", rank=r, count=r)) for r in (5, 6, 7)],
        # Exact natural sets of 8..12 of a kind, any rank that holds enough.
        *[_fold(play=_Play("lead", rank=12, count=n)) for n in range(8, 13)],
        # A stall auto-pass over a seat that held a legal reply.
        _fold(verb="auto_pass", auto_passed=True,
              pre_state=_state(pile=gd_pile_of_five,
                               hands={"0": {"5": 5}}),
              play=_Play("auto_pass")),
        # Both clock reads.
        _fold(play=_Play("lead", rank=5, count=1),
              now=datetime(2026, 3, 2, 2, 15, tzinfo=timezone.utc)),
        _fold(play=_Play("lead", rank=5, count=1),
              now=datetime(2026, 7, 14, 12, 0, tzinfo=timezone.utc)),
        # A revolution, cancelling tribute owed to the top of the order.
        _fold(verb="declare_revolution", declared_revolution=True,
              greater_revolution=True,
              pre_state=_state(roles=[
                  {"seat_index": 1, "role_name": "Greater Dalmuti",
                   "rank_in_hierarchy": 0, "tax_cards": 2},
                  {"seat_index": 0, "role_name": "Greater Peon",
                   "rank_in_hierarchy": 3, "tax_cards": -2}])),
        # A chosen exchange settling on the actor's own tax commit.
        _fold(verb="tax", exchange_settled=True,
              post_state=_state(
                  roles=[{"seat_index": 0, "role_name": "Greater Dalmuti",
                          "rank_in_hierarchy": 0, "tax_cards": 2},
                         {"seat_index": 3, "role_name": "Greater Peon",
                          "rank_in_hierarchy": 3, "tax_cards": -2}],
                  taxation_result={
                      "0": {"gave": {"11": 1, "12": 1}, "got": {"1": 1, "2": 1}},
                      "3": {"gave": {"1": 1, "2": 1}, "got": {"11": 1, "12": 1}}})),
        # A round boundary, fanning out over every seat.
        _fold(round_over=True,
              post_state=_state(standings=_standings(
                  ("p0", (1,), 3), ("p1", (2,), 2), ("p2", (3,), 1),
                  ("p3", (4,), 0))),
              play=_Play("play", rank=5, count=1)),
        # A completed game: a perfect winner, a rags-to-riches climb, a player
        # who never left the middle, and a two-copper finish.
        _fold(round_over=True, game_complete=True, committed_status="complete",
              post_state=_state(standings=finished),
              play=_Play("play", rank=5, count=1)),
        _fold(round_over=True, game_complete=True, committed_status="complete",
              post_state=_state(standings=_standings(
                  ("p0", (4, 1, 2), 5), ("p1", (1, 2, 3), 5),
                  ("p2", (2, 3, 1), 5), ("p3", (3, 4, 4), 2)))),
        # The scheduler escalating a stalled table's host controls away.
        _fold(verb="escalate_host", actor_id="system",
              pre_state=_state(host_seat=0)),
        # Every rank of both decks, so the per-rank shed record the ladder's
        # capstone counts is part of the producible vocabulary.
        *[_fold(play=_Play("lead", rank=rank, count=1))
          for rank in sorted(build_deck(Variant.GREAT_DALMUTI))],
        *[_fold(pre_state=_state("president"),
                post_state=_state("president"),
                play=_Play("lead", rank=rank, count=1))
          for rank in sorted(build_deck(Variant.PRESIDENT))],
    ]


def test_every_badge_reads_only_counters_the_fold_can_produce() -> None:
    """The catalog and the fold are two halves of one vocabulary.

    A badge whose value_fn reads a counter nothing writes is permanently
    unearnable and silently so — no test fails, no error is logged, the badge
    just never fires. This is the drift the plan named as risk #1, so the
    producible set is built from the fold's own output and the catalog is held
    against it.
    """
    producible = _producible_counters()
    read: set[str] = set()
    for badge in achievements.CATALOG:
        stats = _RecordingStats({name: 1 for name in producible})
        current = badge.value_fn(stats)
        if badge.gate_fn is not None:
            badge.gate_fn(stats)
        if badge.progress_fn is not None:
            badge.progress_fn(current, badge.goal, stats)
        read |= stats.read
    unknown = sorted(read - producible)
    assert unknown == [], (
        f"these badges read counters no fold produces: {unknown}")
    assert len(producible) == 69, (
        f"the catalog is sized against 69 counters; the fold produces "
        f"{len(producible)}: {sorted(producible)}")
    unread = sorted(producible - read)
    assert unread == ["last_streak_current", "win_streak_current"], (
        f"a counter the fold writes that no badge reads is dead weight on "
        f"every row; only the two streak-running halves are expected: {unread}")


# --------------------------------------------------------- apply_delta ------


def test_apply_delta_sums_adds_and_takes_the_greater_max() -> None:
    stats = {"games": 3, "biggest_set": 6}
    merged = achievements.apply_delta(
        stats, PlayerStatsDelta("p0", adds={"games": 1, "wins": 1},
                                maxes={"biggest_set": 4, "jester_set_max": 2}))
    assert merged["games"] == 4
    assert merged["wins"] == 1, "a counter absent from the row starts at zero"
    assert merged["biggest_set"] == 6, "a smaller max never lowers the record"
    assert merged["jester_set_max"] == 2
    assert stats == {"games": 3, "biggest_set": 6}, "the input row is untouched"


def test_apply_delta_extends_and_resets_streaks_through_events() -> None:
    """A streak event carries the RUN, not the total: extending bumps current
    and lifts best, resetting drops current and leaves best standing."""
    first = achievements.apply_delta({}, PlayerStatsDelta(
        "p0", events={"streak.win": 1}))
    assert (first["win_streak_current"], first["win_streak_best"]) == (1, 1)
    second = achievements.apply_delta(first, PlayerStatsDelta(
        "p0", events={"streak.win": 1}))
    assert (second["win_streak_current"], second["win_streak_best"]) == (2, 2)
    reset = achievements.apply_delta(second, PlayerStatsDelta(
        "p0", events={"streak.win": 0}))
    assert reset["win_streak_current"] == 0
    assert reset["win_streak_best"] == 2, (
        "a broken streak must not erase the best run — two badges read it")


def test_apply_delta_refuses_an_event_it_does_not_understand() -> None:
    """The events dict is a vocabulary, not a free-text channel: a typo that
    merged silently would be a counter that never moves and never complains."""
    with pytest.raises(ValueError, match="streak"):
        achievements.apply_delta({}, PlayerStatsDelta(
            "p0", events={"tally.wins": 1}))


def test_apply_delta_of_an_empty_delta_changes_nothing() -> None:
    assert achievements.apply_delta({"games": 2},
                                    PlayerStatsDelta("p0")) == {"games": 2}
    assert achievements.apply_delta(None, PlayerStatsDelta("p0")) == {}


# ------------------------------------------------------------- evaluate -----


def test_evaluate_earns_at_the_goal_and_reports_progress_below_it() -> None:
    rows = {row.key: row for row in achievements.evaluate({"games": 10})}
    assert rows["village_regular"].earned is True
    assert rows["fixture_at_court"].earned is False
    assert rows["fixture_at_court"].progress_label == "10/25"
    assert rows["village_regular"].progress_label == "10/10", (
        "an earned meter reads full rather than over-counting")


def test_evaluate_honours_a_gate_that_has_not_opened() -> None:
    """Habitual Ruler is a RATIO, so a single lucky round would clear the bar;
    its gate is what makes it a claim about a career."""
    early = {row.key: row
             for row in achievements.evaluate({"round_firsts": 2,
                                               "rounds_played": 2})}
    assert early["habitual_ruler"].earned is False
    assert early["habitual_ruler"].progress_label == "2 firsts over 2 rounds"
    later = {row.key: row
             for row in achievements.evaluate({"round_firsts": 12,
                                               "rounds_played": 30})}
    assert later["habitual_ruler"].earned is True


def test_evaluate_keeps_a_persisted_claim_earned() -> None:
    """Stickiness: the claim row is the authority once inserted, so a counter
    that a later catalog revision re-bars cannot un-earn a badge a player has
    already been told about."""
    rows = {row.key: row
            for row in achievements.evaluate({}, {"first_crown"})}
    assert rows["first_crown"].earned is True
    assert rows["dynasty"].earned is False
    assert achievements.earned_count({}, {"first_crown"}) == (1, 59)


def test_evaluate_of_a_player_with_no_history_earns_nothing() -> None:
    for stats in ({}, None):
        rows = achievements.evaluate(stats)
        assert len(rows) == 59
        assert [row.key for row in rows] == [
            badge.key for badge in achievements.CATALOG], "catalog order"
        assert not any(row.earned for row in rows)


def test_the_first_shedding_rungs_earn_on_their_exact_boundaries() -> None:
    """No test pins any rung's threshold — which is why the One of Everything
    copy bug survived a green suite. Rung 1 is pinned exactly; the shared
    counter means the higher rungs inherit the same `>=` comparison
    (2026-08-22 audit)."""
    def _earned(key: str, stats: dict) -> bool:
        return next(r for r in achievements.evaluate(stats)
                    if r.key == key).earned

    assert _earned("one_of_everything", {"cards_shed": 13})
    assert not _earned("one_of_everything", {"cards_shed": 12})
    assert _earned("fifty_two_pickup", {"cards_shed": 52})


def test_habitual_ruler_earns_at_exactly_one_third() -> None:
    """`10/30` and the literal `1/3` are the identical double, so the
    comparison is inclusive — pinned against a future rounding refactor
    (2026-08-22 audit)."""
    def _earned(stats: dict) -> bool:
        return next(r for r in achievements.evaluate(stats)
                    if r.key == "habitual_ruler").earned

    assert _earned({"round_firsts": 10, "rounds_played": 30})
    assert not _earned({"round_firsts": 9, "rounds_played": 30})


def test_the_biggest_set_rungs_earn_on_their_goals() -> None:
    def _earned(key: str, stats: dict) -> bool:
        return next(r for r in achievements.evaluate(stats)
                    if r.key == key).earned

    assert _earned("six_of_the_best", {"biggest_set": 6})
    assert _earned("peasant_army", {"biggest_set": 8})


def test_gang_of_four_earns_on_president_quads_and_nothing_else() -> None:
    """`gang_of_four` is President-only: it reads the President-fed
    `president_quads` counter, so a Great-Dalmuti four-set — which still
    feeds `biggest_set` — no longer earns it."""
    def _earned(stats: dict) -> bool:
        return next(r for r in achievements.evaluate(stats)
                    if r.key == "gang_of_four").earned

    quad = _for(_fold(pre_state=_state("president"),
                      post_state=_state("president"),
                      play=_Play("play", rank=10, count=4)), "p0")
    assert quad.adds["president_quads"] == 1
    gd_four = _for(_fold(play=_Play("lead", rank=4, count=4)), "p0")
    assert "president_quads" not in gd_four.adds, (
        "a Great-Dalmuti set never reaches the President fold")
    assert _earned({"president_quads": 1})
    assert not _earned({"biggest_set": 4}), (
        "a mere set-size four must not earn the President-only badge")


def test_the_rank_sweeps_earn_only_on_complete_natural_sets() -> None:
    """Take Five, Deep Six and The Magnificent Seven fire on the rank's every
    natural copy — `count == rank, wilds == 0` — and nothing else: a padded
    or short set marks nothing."""
    for rank, key in ((5, "take_five"), (6, "deep_six"),
                      (7, "magnificent_seven")):
        swept = _for(_fold(play=_Play("lead", rank=rank, count=rank)), "p0")
        assert swept.adds[f"swept_rank_{rank}"] == 1, key
        padded = _for(_fold(play=_Play("lead", rank=rank, count=rank - 1,
                                       wilds=1)), "p0")
        assert f"swept_rank_{rank}" not in padded.adds, (
            f"{key}: a Jester-padded set is not the rank's every copy")
        short = _for(_fold(play=_Play("lead", rank=rank, count=rank - 1)), "p0")
        assert f"swept_rank_{rank}" not in short.adds, key


def test_natural_sets_match_their_exact_size_any_rank() -> None:
    """Pieces of Eight through The Dirty Dozen fire on exactly N naturals of
    ONE rank, any rank that holds enough copies — never on a padded set, and
    never two sizes at once (a twelve-card play is a Dirty Dozen, not also an
    eight-set)."""
    def _earned(key: str, stats: dict) -> bool:
        return next(r for r in achievements.evaluate(stats)
                    if r.key == key).earned

    eight_nines = _for(_fold(play=_Play("lead", rank=9, count=8)), "p0")
    assert eight_nines.adds["natural_set_8"] == 1
    assert "natural_set_9" not in eight_nines.adds, (
        "eight of a kind is an eight-set, not a nine-set")
    assert "swept_rank_9" not in eight_nines.adds, (
        "eight 9s is not all the 9s")
    padded = _for(_fold(play=_Play("lead", rank=12, count=6, wilds=2)), "p0")
    assert not any(name.startswith("natural_set_") for name in padded.adds), (
        "a Jester-padded set claims no natural size")
    dozen = _for(_fold(play=_Play("lead", rank=12, count=12)), "p0")
    assert dozen.adds["natural_set_12"] == 1
    assert [n for n in dozen.adds if n.startswith("natural_set_")] == [
        "natural_set_12"], "exactly one size fires per set"
    assert _earned("pieces_of_eight", {"natural_set_8": 1})
    assert not _earned("pieces_of_eight", {"biggest_set": 8}), (
        "a wild-padded eight-set feeds peasant_army, never Pieces of Eight")
    assert _earned("dirty_dozen", {"natural_set_12": 1})


def test_evaluate_carries_every_field_the_browse_page_renders() -> None:
    """The eleven fields `03_components.md` declares for `ct.achievement-row`.

    Pinned against the contract class rather than a hand-listed set of keys:
    the row crosses the `http -> achievements` seam as `AchievementRow`, so a
    field the evaluator stops filling in is a construction error at the seam
    rather than a missing key a renderer discovers.
    """
    row = achievements.evaluate({})[0]
    assert isinstance(row, AchievementRow)
    assert {f.name for f in dataclasses.fields(row)} == {
        "key", "name", "emoji", "description", "category", "secret", "hint",
        "earned", "current", "goal", "progress_label"}


@pytest.mark.parametrize("badge", [b for b in achievements.CATALOG if b.secret],
                         ids=lambda badge: badge.key)
def test_a_locked_secrets_row_carries_the_hint_and_nothing_else(badge) -> None:
    """The leak is closed HERE, not in the renderer.

    A secret badge's whole point is that the way in is not published, and the
    hint is the published half. Blanking the display fields in `evaluate` means
    no reader can print them by mistake: a renderer that reached for
    `row.description` on a locked secret gets an empty string, not the
    solution. The row keeps its category (which page it sits on) and its key
    (what a claim is written against), because neither is human-readable prose.
    """
    row = next(r for r in achievements.evaluate({}) if r.key == badge.key)

    assert row.earned is False, f"premise: {badge.key} is unearned here"
    assert row.hint == badge.hint and row.hint.strip()
    assert (row.name, row.emoji, row.description) == ("", "", "")
    assert row.category == badge.category


@pytest.mark.parametrize("badge", [b for b in achievements.CATALOG if b.secret],
                         ids=lambda badge: badge.key)
def test_an_earned_secret_is_named_in_full(badge) -> None:
    """Earning it is what publishes it — including through a persisted claim,
    which is the path a notice and a browse page both read."""
    row = next(r for r in achievements.evaluate({}, {badge.key})
               if r.key == badge.key)

    assert row.earned is True
    assert (row.name, row.emoji, row.description) == (
        badge.name, badge.emoji, badge.description)


# ----------------------------------------------------------------- fold -----


def test_a_verb_no_badge_counts_folds_nothing() -> None:
    """`fold` is called on every accepted commit, so the verbs that cannot earn
    anything must cost an empty tuple and no row lock."""
    for verb in ("create", "join", "leave", "start", "cancel",
                 "decline_revolution"):
        assert _fold(verb=verb) == (), verb


def test_a_played_set_sheds_its_cards_and_records_its_size() -> None:
    delta = _for(_fold(play=_Play("lead", rank=9, count=4, wilds=1)), "p0")
    assert delta.adds["cards_shed"] == 5, "wilds are cards too"
    assert delta.adds["leads"] == 1
    assert delta.adds["wilds_played"] == 1
    assert delta.maxes["biggest_set"] == 5


def test_a_reply_is_not_a_lead() -> None:
    delta = _for(_fold(play=_Play("play", rank=9, count=2)), "p0")
    assert delta.adds["cards_shed"] == 2
    assert "leads" not in delta.adds
    assert delta.maxes["biggest_set"] == 2


def test_a_set_marks_its_own_rank_in_the_shed_record() -> None:
    """The ladder's capstone counts DISTINCT RANKS shed per variant, and a
    set marks its own rank only: a Jester spent as a wild beside numbered
    cards marks nothing, and a typed Jester-plus-wild spelling of a rank-13
    set marks 13 exactly once."""
    wild = _for(_fold(play=_Play("lead", rank=5, count=1, wilds=1)), "p0")
    assert wild.adds["shed_gd_rank_5"] == 1
    assert "shed_gd_rank_13" not in wild.adds
    typed_jesters = _for(_fold(play=_Play("lead", rank=13, count=1,
                                           wilds=1)), "p0")
    assert typed_jesters.adds["shed_gd_rank_13"] == 1


def test_the_per_rank_record_is_kept_per_variant() -> None:
    """Rank 13 is a Jester in Great Dalmuti and a King in President, so the
    two decks' shed records are namespaced and a President play never marks
    the Great Dalmuti column."""
    king = _for(_fold(pre_state=_state("president"),
                      post_state=_state("president"),
                      play=_Play("lead", rank=13, count=3)), "p0")
    assert king.adds["shed_pr_rank_13"] == 1
    assert not any(name.startswith("shed_gd_") for name in king.adds)


def test_one_of_every_rank_needs_one_whole_deck() -> None:
    """The capstone earns only when ONE variant's rank set is exhausted: a
    mix across variants — Great Dalmuti's 1..12 plus President's rank 13,
    the collision the namespacing exists for — counts 12 of one deck and 1
    of the other and earns nothing."""
    def _row(stats: dict) -> AchievementRow:
        return next(r for r in achievements.evaluate(stats)
                    if r.key == "one_of_every_rank")

    gd = {f"shed_gd_rank_{rank}": 1
          for rank in build_deck(Variant.GREAT_DALMUTI)}
    assert _row(gd).earned, "all thirteen Great Dalmuti ranks"
    pr = {f"shed_pr_rank_{rank}": 1
          for rank in build_deck(Variant.PRESIDENT)}
    assert _row(pr).earned, "all thirteen President ranks"
    mixed = {f"shed_gd_rank_{rank}": 1
             for rank in build_deck(Variant.GREAT_DALMUTI)
             if rank != JESTER_RANK}
    mixed["shed_pr_rank_13"] = 1
    assert not _row(mixed).earned, "a mix across decks is not a deck"
    assert _row({**mixed, "shed_gd_rank_13": 1}).earned, (
        "the missing Jester completes the Great Dalmuti deck")


def test_a_pass_sheds_nothing() -> None:
    """No cards moved, so at an hour that earns neither clock badge a pass
    costs the claim fold no row lock at all."""
    assert _fold(verb="pass", play=_Play("pass")) == ()


def test_a_jester_only_set_is_counted_as_jesters_not_as_wilds() -> None:
    """A bare rank-13 set is the weakest play in the game (GD-035a), not a wild
    used to strengthen another rank — the two feed different badges."""
    delta = _for(_fold(play=_Play("lead", rank=13, count=2)), "p0")
    assert delta.maxes["jester_set_max"] == 2
    assert "wilds_played" not in delta.adds


def test_a_typed_jester_plus_wild_spelling_is_the_set_it_spells() -> None:
    """`play 13 1 1` — one Jester plus one wild — is a legal typed spelling
    of the bare two-Jester lead (`hand.holds` accepts `count + wilds` Jesters
    for rank 13), so the fold peaks 2, not 1; button players were never
    affected (`enumerate_legal_plays` emits only `(13, N, wilds=0)` for
    Jester-only sets) — the typed path silently missed (2026-08-22 audit)."""
    delta = _for(_fold(play=_Play("lead", rank=13, count=1, wilds=1)), "p0")
    assert delta.maxes["jester_set_max"] == 2


def test_president_has_no_jesters_to_count() -> None:
    """Rank 13 is a King in President, so the Jester counters must not fire on
    it (PR-003)."""
    delta = _for(_fold(pre_state=_state("president"),
                       post_state=_state("president"),
                       play=_Play("lead", rank=13, count=3)), "p0")
    assert "jester_set_max" not in delta.maxes
    assert delta.adds["face_trios"] == 1


def test_the_variant_specific_set_shapes_only_fire_in_their_own_variant() -> None:
    royal = _for(_fold(play=_Play("lead", rank=1, count=1, wilds=1)), "p0")
    assert royal.adds["royal_pairs"] == 1
    deuces = _for(_fold(pre_state=_state("president"),
                        post_state=_state("president"),
                        play=_Play("play", rank=15, count=2)), "p0")
    assert deuces.adds["deuce_pairs"] == 1
    assert "royal_pairs" not in deuces.adds
    assert "deuce_pairs" not in royal.adds
    assert "face_trios" not in royal.adds


def test_a_wild_carrying_answer_to_a_big_pile_is_its_own_feat() -> None:
    over_five = _for(_fold(
        pre_state=_state(pile={"is_open": False, "rank": 12, "count": 5,
                               "played_by_seat": 3}),
        play=_Play("play", rank=9, count=3, wilds=1)), "p0")
    assert over_five.adds["big_reply_wilds"] == 1
    over_four = _for(_fold(
        pre_state=_state(pile={"is_open": False, "rank": 12, "count": 4,
                               "played_by_seat": 3}),
        play=_Play("play", rank=9, count=3, wilds=1)), "p0")
    assert "big_reply_wilds" not in over_four.adds


def test_going_out_on_a_lead_is_read_from_the_hand_the_lead_emptied() -> None:
    """Derived from the PRE-state hand and the play, never from the committed
    state: a lead that ends the round is committed with the NEXT round already
    dealt, so a post-state hand would be a fresh one and never empty."""
    out = _for(_fold(pre_state=_state(hands={"0": {"5": 2}}),
                     play=_Play("lead", rank=5, count=2)), "p0")
    assert out.adds["led_out"] == 1
    holding = _for(_fold(pre_state=_state(hands={"0": {"5": 2, "6": 1}}),
                         play=_Play("lead", rank=5, count=2)), "p0")
    assert "led_out" not in holding.adds


def test_a_stall_pass_is_distinguished_from_a_forced_skip() -> None:
    """The badge is for being asleep, not for having no legal reply: the
    forced-skip cascade only fires on seats that must pass, so the pre-state
    legal set is what tells the two apart."""
    asleep = _for(_fold(
        verb="auto_pass", auto_passed=True,
        pre_state=_state(pile={"is_open": False, "rank": 12, "count": 1,
                              "played_by_seat": 3},
                         hands={"0": {"5": 3}}),
        play=_Play("auto_pass")), "p0")
    assert asleep.adds["stall_passes"] == 1
    forced = _fold(
        verb="auto_pass", auto_passed=True,
        pre_state=_state(pile={"is_open": False, "rank": 3, "count": 3,
                              "played_by_seat": 3},
                         hands={"0": {"9": 1}}),
        play=_Play("auto_pass"))
    assert forced == (), "a seat with no legal reply had nothing to sleep through"


def test_the_stall_discrimination_agrees_with_the_routers_own_predicate() -> None:
    """`commands._seat_must_pass` decides which seats the cascade may
    auto-pass; this module re-derives the same question from the same engine
    helper. Two copies of one rule, so they are held against each other."""
    from dalmuti4.commands import _seat_must_pass
    from dalmuti4.contracts import Variant

    high = {"is_open": False, "rank": 12, "count": 1, "played_by_seat": 3}
    low = {"is_open": False, "rank": 3, "count": 3, "played_by_seat": 3}
    fresh = {"is_open": True, "rank": 0, "count": 0, "played_by_seat": -1}
    for hand, pile in (({"5": 3}, high), ({"9": 1}, low), ({"9": 1}, high),
                       ({"5": 3}, fresh)):
        state = _state(hands={"0": hand}, pile=pile)
        int_hand = {int(rank): count for rank, count in hand.items()}
        assert achievements.seat_holds_a_legal_reply(state, 0) == (
            not _seat_must_pass(Variant.GREAT_DALMUTI, int_hand, pile, 0)), (
            f"the two predicates disagree on hand={hand} pile={pile}")
    # A seat holding nothing has gone out and can no longer be auto-passed. The
    # router's predicate short-circuits that case to "not forced", which read as
    # "held a legal reply" would credit the badge to an empty hand.
    assert achievements.seat_holds_a_legal_reply(
        _state(hands={"0": {}}, pile=high), 0) is False


def test_the_clock_is_read_by_the_two_time_based_counters_only() -> None:
    night = _for(_fold(play=_Play("lead", rank=5, count=1),
                       now=datetime(2026, 3, 2, 3, 59, tzinfo=timezone.utc)),
                 "p0")
    assert night.adds["night_turns"] == 1
    assert "bastille_turns" not in night.adds
    dawn = _for(_fold(play=_Play("lead", rank=5, count=1),
                      now=datetime(2026, 3, 2, 4, 0, tzinfo=timezone.utc)), "p0")
    assert "night_turns" not in dawn.adds
    bastille = _for(_fold(play=_Play("lead", rank=5, count=1),
                          now=datetime(2026, 7, 14, 23, 59,
                                       tzinfo=timezone.utc)), "p0")
    assert bastille.adds["bastille_turns"] == 1
    assert "night_turns" not in bastille.adds
    both = _for(_fold(play=_Play("lead", rank=5, count=1),
                      now=datetime(2026, 7, 14, 1, 0, tzinfo=timezone.utc)), "p0")
    assert both.adds["night_turns"] == 1 and both.adds["bastille_turns"] == 1


def test_a_scheduler_auto_pass_is_not_a_turn_the_player_took() -> None:
    """The stall scheduler commits its auto-pass with the AWAITED player in
    `actor_id`, so an unguarded clock read would hand The Night Watch to a player
    for being asleep at 2am — on the very commit that is recording them as
    asleep. Both time badges say "take a turn"; nobody took this one."""
    delta = _for(_fold(
        verb="auto_pass", auto_passed=True,
        pre_state=_state(pile={"is_open": False, "rank": 12, "count": 1,
                               "played_by_seat": 3},
                         hands={"0": {"5": 3}}),
        play=_Play("auto_pass"),
        now=datetime(2026, 7, 14, 2, 0, tzinfo=timezone.utc)), "p0")
    assert delta.adds["stall_passes"] == 1
    assert "night_turns" not in delta.adds
    assert "bastille_turns" not in delta.adds


def test_a_turn_that_moved_no_cards_still_reads_the_clock() -> None:
    """The badge is for taking a turn at that hour, not for playing cards, so a
    pass at 2am counts."""
    delta = _for(_fold(verb="pass", play=_Play("pass"),
                       now=datetime(2026, 3, 2, 2, 0, tzinfo=timezone.utc)),
                 "p0")
    assert delta.adds["night_turns"] == 1


def test_a_commit_with_no_play_row_reads_no_clock() -> None:
    """Only a play, pass or auto-pass is a TURN; a taxation choice at 2am is
    not one."""
    delta = _for(_fold(verb="tax", exchange_settled=True,
                       now=datetime(2026, 7, 14, 2, 0, tzinfo=timezone.utc),
                       post_state=_state(
                           roles=[{"seat_index": 0, "tax_cards": 2,
                                   "role_name": "Greater Dalmuti",
                                   "rank_in_hierarchy": 0}],
                           taxation_result={
                               "0": {"gave": {"11": 1}, "got": {"2": 1}}})),
                 "p0")
    assert "night_turns" not in delta.adds
    assert "bastille_turns" not in delta.adds


def test_a_revolution_credits_the_declarer_and_debits_the_owed_seats() -> None:
    roles = [{"seat_index": 1, "role_name": "Greater Dalmuti",
              "rank_in_hierarchy": 0, "tax_cards": 2},
             {"seat_index": 2, "role_name": "Lesser Dalmuti",
              "rank_in_hierarchy": 1, "tax_cards": 1},
             {"seat_index": 0, "role_name": "Greater Peon",
              "rank_in_hierarchy": 3, "tax_cards": -2}]
    deltas = _fold(verb="declare_revolution", declared_revolution=True,
                   pre_state=_state(roles=roles))
    declarer = _for(deltas, "p0")
    assert declarer.adds["revolutions"] == 1
    assert "greater_revolutions" not in declarer.adds
    assert "tribute_cancelled" not in declarer.adds, (
        "the declarer cancelled their own exchange; nobody owed them tribute")
    assert _for(deltas, "p1").adds["tribute_cancelled"] == 1
    assert _for(deltas, "p2").adds["tribute_cancelled"] == 1
    assert [d.player_id for d in deltas] == ["p0", "p1", "p2"], (
        "sorted by player id, which is also the order the claim fold locks in")


def test_a_greater_revolution_is_also_a_revolution() -> None:
    delta = _for(_fold(verb="declare_revolution", declared_revolution=True,
                       greater_revolution=True), "p0")
    assert delta.adds["revolutions"] == 1
    assert delta.adds["greater_revolutions"] == 1


def test_a_settled_exchange_credits_tribute_up_and_charges_it_down() -> None:
    """Both sides of an exchange gave AND got, so the direction comes from the
    seat's own tax_cards sign, never from the cards that moved."""
    deltas = _fold(
        verb="tax", exchange_settled=True,
        post_state=_state(
            roles=[{"seat_index": 0, "role_name": "Greater Dalmuti",
                    "rank_in_hierarchy": 0, "tax_cards": 2},
                   {"seat_index": 2, "role_name": "Merchant",
                    "rank_in_hierarchy": 2, "tax_cards": 0},
                   {"seat_index": 3, "role_name": "Greater Peon",
                    "rank_in_hierarchy": 3, "tax_cards": -2}],
            taxation_result={
                "0": {"gave": {"11": 1, "12": 1}, "got": {"1": 1, "3": 1}},
                "3": {"gave": {"1": 1, "3": 1}, "got": {"11": 1, "12": 1}}}))
    top = _for(deltas, "p0")
    assert top.adds["tax_received"] == 2
    assert "tax_paid" not in top.adds
    assert top.adds["tax_choices"] == 1, "the actor picked the cards"
    bottom = _for(deltas, "p3")
    assert bottom.adds["tax_paid"] == 2
    assert "tax_received" not in bottom.adds
    assert bottom.adds["strongest_taxed"] == 1, "rank 1 left the Peon's hand"
    assert [d.player_id for d in deltas] == ["p0", "p3"], (
        "a seat that exchanged nothing gets no delta and no row lock")


def test_the_strongest_card_taken_is_named_per_variant() -> None:
    president = _fold(
        verb="pass", exchange_settled=True, round_over=True,
        pre_state=_state("president"),
        post_state=_state(
            "president",
            standings=_standings(("p0", (1,), 3), ("p1", (2,), 2),
                                 ("p2", (3,), 1), ("p3", (4,), 0)),
            roles=[{"seat_index": 3, "role_name": "Scum",
                    "rank_in_hierarchy": 3, "tax_cards": -2}],
            taxation_result={"3": {"gave": {"15": 1, "14": 1}, "got": {}}}),
        play=_Play("pass"))
    assert _for(president, "p3").adds["strongest_taxed"] == 1
    spared = _fold(
        verb="tax", exchange_settled=True,
        post_state=_state(
            "president",
            roles=[{"seat_index": 3, "role_name": "Scum",
                    "rank_in_hierarchy": 3, "tax_cards": -2}],
            taxation_result={"3": {"gave": {"14": 1, "13": 1}, "got": {}}}))
    assert _for(spared, "p3").adds["strongest_taxed"] == 0


def test_a_chosen_exchange_credits_the_choice_only_to_the_chooser() -> None:
    """A round-boundary settle with nobody choosing credits no one — the
    badge credits every hand-picker at settlement, and this shape has none."""
    defaulted = _fold(
        verb="pass", round_over=True, exchange_settled=True,
        post_state=_state(
            standings=_standings(("p0", (1,), 3), ("p1", (2,), 2),
                                 ("p2", (3,), 1), ("p3", (4,), 0)),
            roles=[{"seat_index": 0, "role_name": "Greater Dalmuti",
                    "rank_in_hierarchy": 0, "tax_cards": 2}],
            taxation_result={"0": {"gave": {"11": 1}, "got": {"2": 1}}}),
        play=_Play("pass"))
    assert "tax_choices" not in _for(defaulted, "p0").adds


def test_a_partial_pick_settle_credits_every_hand_picker() -> None:
    """A scheduler settle after SOME seats picked keeps those picks and fills
    the remainder — so the seats whose picks sit in `taxation_chosen` at the
    pre-state ARE choosers, and the badge credits them when the exchange
    settles. The defaulted seat is absent from the map and earns nothing
    (codex F48-02 / qwen v48 #2)."""
    settled = _fold(
        verb="taxation_default", actor_id="system", round_over=False,
        exchange_settled=True,
        pre_state=_state(taxation_chosen={"0": {"11": 1}}),
        post_state=_state(
            standings=_standings(("p0", (1,), 3), ("p1", (2,), 2),
                                 ("p2", (3,), 1), ("p3", (4,), 0)),
            roles=[{"seat_index": 0, "role_name": "Greater Dalmuti",
                    "rank_in_hierarchy": 0, "tax_cards": 1}],
            taxation_result={"0": {"gave": {"11": 1}, "got": {"2": 1}},
                             "1": {"gave": {"7": 1}, "got": {"11": 1}}}),
        play=None)
    assert _for(settled, "p0").adds["tax_choices"] == 1, (
        "the seat that hand-picked is a chooser, whichever commit settles")
    assert all("tax_choices" not in d.adds for d in settled
               if d.player_id == "p1"), (
        "a defaulted seat earned nothing — nobody chose for it")


def test_a_typed_settle_credits_the_settler_and_every_earlier_picker() -> None:
    """The typed `tax` commit that empties the window credits its own actor
    AND every seat whose earlier picks sit in `taxation_chosen` — one
    settlement, every hand-picker credited in it."""
    settled = _fold(
        verb="tax", actor_id="p2", round_over=True, exchange_settled=True,
        pre_state=_state(taxation_chosen={"0": {"11": 1}}),
        post_state=_state(
            standings=_standings(("p0", (1,), 3), ("p1", (2,), 2),
                                 ("p2", (3,), 1), ("p3", (4,), 0)),
            roles=[{"seat_index": 0, "role_name": "Greater Dalmuti",
                    "rank_in_hierarchy": 0, "tax_cards": 1}],
            taxation_result={"0": {"gave": {"11": 1}, "got": {"2": 1}}}),
        play=None)
    assert _for(settled, "p0").adds["tax_choices"] == 1
    assert _for(settled, "p2").adds["tax_choices"] == 1, (
        "the settling actor's own pick is not in the pre-state map — the "
        "verb brings it")

def test_a_round_boundary_fans_out_over_every_seat() -> None:
    deltas = _fold(round_over=True, play=_Play("play", rank=5, count=1),
                   post_state=_state(standings=_standings(
                       ("p0", (2, 1), 5), ("p1", (1, 2), 5),
                       ("p2", (3, 3), 2), ("p3", (4, 4), 0))))
    assert [d.player_id for d in deltas] == ["p0", "p1", "p2", "p3"]
    for delta in deltas:
        assert delta.adds["rounds_played"] == 1
    assert _for(deltas, "p0").adds["round_firsts"] == 1
    assert _for(deltas, "p1").adds["round_firsts"] == 0
    assert _for(deltas, "p3").events == {"streak.last": 1}
    assert _for(deltas, "p0").events == {"streak.last": 0}, (
        "anyone who was not last has their run of lasts broken")


def test_a_completed_game_records_the_lifetime_totals_for_every_seat() -> None:
    deltas = _fold(
        round_over=True, game_complete=True, committed_status="complete",
        play=_Play("play", rank=5, count=1),
        post_state=_state(standings=_standings(
            ("p0", (1, 1, 1), 9), ("p1", (2, 2, 2), 6),
            ("p2", (3, 3, 3), 3), ("p3", (4, 4, 4), 0))))
    winner = _for(deltas, "p0")
    assert winner.adds["games"] == 1
    assert winner.adds["wins"] == 1
    assert winner.adds["perfect_games"] == 1, "first in every round of three"
    assert winner.maxes["best_win_margin"] == 3
    assert winner.events["streak.win"] == 1
    loser = _for(deltas, "p3")
    assert loser.adds["games"] == 1
    assert loser.adds["wins"] == 0
    assert loser.adds["perfect_games"] == 0
    assert loser.events["streak.win"] == 0
    assert "best_win_margin" not in loser.maxes, (
        "a margin is a property of a win; a loser has none to better")
    assert loser.adds["two_copper_games"] == 1, "no points in three rounds"
    assert _for(deltas, "p1").adds["middle_games"] == 1
    assert _for(deltas, "p2").adds["middle_games"] == 1


def test_a_two_round_game_earns_none_of_the_three_round_flags() -> None:
    """Perfect, middle and two-copper all ask for a game long enough to be a
    reign rather than an accident."""
    deltas = _fold(
        round_over=True, game_complete=True, committed_status="complete",
        play=_Play("play", rank=5, count=1),
        post_state=_state(standings=_standings(
            ("p0", (1, 1), 6), ("p1", (2, 2), 4), ("p2", (3, 3), 2),
            ("p3", (4, 4), 0))))
    assert _for(deltas, "p0").adds["perfect_games"] == 0
    assert _for(deltas, "p1").adds["middle_games"] == 0
    assert _for(deltas, "p3").adds["two_copper_games"] == 0
    assert _for(deltas, "p0").adds["wins"] == 1, "the game was still won"


def test_last_then_first_in_one_game_is_rags_to_riches() -> None:
    deltas = _fold(
        round_over=True, game_complete=True, committed_status="complete",
        play=_Play("play", rank=5, count=1),
        post_state=_state(standings=_standings(
            ("p0", (4, 2, 1), 4), ("p1", (1, 1, 2), 7),
            ("p2", (2, 3, 3), 4), ("p3", (3, 4, 4), 3))))
    assert _for(deltas, "p0").adds["rags_games"] == 1
    assert _for(deltas, "p1").adds["rags_games"] == 0, "first then last is not"


def test_a_first_that_came_before_the_last_is_not_a_climb() -> None:
    deltas = _fold(
        round_over=True, game_complete=True, committed_status="complete",
        play=_Play("play", rank=5, count=1),
        post_state=_state(standings=_standings(
            ("p0", (1, 4), 3), ("p1", (2, 1), 4), ("p2", (3, 2), 3),
            ("p3", (4, 3), 2))))
    assert _for(deltas, "p0").adds["rags_games"] == 0


def test_the_win_margin_is_measured_against_the_runner_up() -> None:
    deltas = _fold(
        round_over=True, game_complete=True, committed_status="complete",
        play=_Play("play", rank=5, count=1),
        post_state=_state(standings=_standings(
            ("p0", (1, 1, 1, 1), 12), ("p1", (2, 2, 2, 2), 8),
            ("p2", (3, 3, 3, 3), 4), ("p3", (4, 4, 4, 4), 0))))
    assert _for(deltas, "p0").maxes["best_win_margin"] == 4


def test_a_tied_game_is_won_by_the_lower_player_id_with_no_margin() -> None:
    """`commands._overall_winner` breaks a points tie on player id ascending;
    the fold must name the same winner or a badge would credit the wrong seat."""
    deltas = _fold(
        round_over=True, game_complete=True, committed_status="complete",
        play=_Play("play", rank=5, count=1),
        post_state=_state(standings=_standings(
            ("p1", (1, 2), 4), ("p0", (2, 1), 4), ("p2", (3, 3), 2),
            ("p3", (4, 4), 0))))
    assert _for(deltas, "p0").adds["wins"] == 1
    assert _for(deltas, "p1").adds["wins"] == 0
    assert _for(deltas, "p0").maxes["best_win_margin"] == 0


def test_a_game_complete_claim_needs_the_committed_status_to_agree() -> None:
    """Lifetime games and wins are monotonic and irreversible, so the fold
    folds them only when the record it was handed actually says complete."""
    deltas = _fold(
        round_over=True, game_complete=True, committed_status="active",
        play=_Play("play", rank=5, count=1),
        post_state=_state(standings=_standings(
            ("p0", (1,), 3), ("p1", (2,), 2), ("p2", (3,), 1),
            ("p3", (4,), 0))))
    assert "games" not in _for(deltas, "p0").adds
    assert _for(deltas, "p0").adds["rounds_played"] == 1, (
        "the round still ended, whatever the game did")


def test_an_escalation_takes_the_host_controls_off_the_seated_host() -> None:
    """`host_losses` fires on the ESCALATION commit, the one reachable path:
    the engine refuses `claim_host` while a host is seated, so a claim can
    never take the controls off anyone (2026-08-22 audit). The actor is the
    system, so there is no self-claim case to exclude."""
    lost = _fold(verb="escalate_host", actor_id="system",
                 pre_state=_state(host_seat=0))
    assert _for(lost, "p0").adds["host_losses"] == 1
    assert [d.player_id for d in lost] == ["p0"]
    vacant = _fold(verb="escalate_host", actor_id="system",
                   pre_state=_state(host_seat=None))
    assert vacant == (), "an already-escalated game has no host to credit"


def test_one_commit_yields_at_most_one_delta_per_player() -> None:
    """The claim fold locks one row per delta in player order, so two deltas
    for one player would take the same lock twice and could interleave."""
    deltas = _fold(
        round_over=True, game_complete=True, committed_status="complete",
        exchange_settled=True,
        play=_Play("lead", rank=1, count=1, wilds=1),
        pre_state=_state(hands={"0": {"1": 1, "13": 1}}),
        post_state=_state(
            standings=_standings(("p0", (1, 1, 1), 9), ("p1", (2, 2, 2), 6),
                                 ("p2", (3, 3, 3), 3), ("p3", (4, 4, 4), 0)),
            roles=[{"seat_index": 0, "role_name": "Greater Dalmuti",
                    "rank_in_hierarchy": 0, "tax_cards": 2}],
            taxation_result={"0": {"gave": {"11": 1}, "got": {"2": 1}}}))
    ids = [delta.player_id for delta in deltas]
    assert ids == sorted(set(ids)) == ["p0", "p1", "p2", "p3"]
    merged = _for(deltas, "p0")
    assert merged.adds["cards_shed"] == 2
    assert merged.adds["royal_pairs"] == 1
    assert merged.adds["led_out"] == 1
    assert merged.adds["rounds_played"] == 1
    assert merged.adds["games"] == 1
    assert merged.adds["tax_received"] == 1


def test_fold_never_mutates_the_states_it_is_handed() -> None:
    pre = _state()
    post = _state(standings=_standings(("p0", (1,), 3), ("p1", (2,), 2),
                                       ("p2", (3,), 1), ("p3", (4,), 0)))
    before = (repr(pre), repr(post))
    _fold(round_over=True, pre_state=pre, post_state=post,
          play=_Play("lead", rank=5, count=1))
    assert (repr(pre), repr(post)) == before


# ------------------------------------------------- postgres: the substrate --
#
# The claim, not the notice, is the thing that must be exactly-once: a lost DM
# is recoverable by browsing and a double award is not. Every test below is
# about that transaction.

needs_db = pytest.mark.skipif(
    not os.environ.get("DATABASE_URL"),
    reason="requires DATABASE_URL (real PostgreSQL, D-002); skipped on the pure lane",
)

FIRST_GAME = "pull_up_a_chair"
FIRST_WIN = "first_crown"


def _seed(postgres: object, game_id: str, workspace: str = "W-ach") -> tuple[str, object]:
    """An installation and one active game in it, ready to commit against."""
    from dalmuti4.contracts import GameRecord, Variant
    from dalmuti4.store import EventReceipt

    postgres.upsert_installation("slack", workspace, "ref")  # type: ignore[attr-defined]
    installation = postgres.resolve_installation("slack", workspace)  # type: ignore[attr-defined]
    record = GameRecord(game_id, 1, Variant.GREAT_DALMUTI, "active",
                        {"variant": "great-dalmuti", "seats": ["pa", "pb"],
                         "current_seat": 0})
    postgres.create_game(  # type: ignore[attr-defined]
        record, installation, f"C-{game_id}",
        EventReceipt("slack", f"seed-{game_id}", game_id, "created", ""), ())
    return str(installation), postgres.load_game(game_id)  # type: ignore[attr-defined]


def _commit(postgres: object, record: object, event_id: str,
            *deltas: PlayerStatsDelta) -> tuple[object, dict[str, tuple[str, ...]]]:
    from dalmuti4.store import EventReceipt

    return postgres.commit_turn_with_stats(  # type: ignore[attr-defined]
        record, record.version,  # type: ignore[attr-defined]
        EventReceipt("slack", event_id, record.game_id, "accepted", ""),  # type: ignore[attr-defined]
        (), deltas=deltas)


@needs_db
def test_migration_0009_creates_the_stats_and_claims_tables(postgres) -> None:
    """Both tables are keyed on (installation, player) — D-025 warns that a bare
    player id assumes one credential set per platform — and both cascade from
    the installation, which is what makes uninstalling an erasure."""
    with postgres.connection() as conn:
        columns = dict(conn.execute(
            "SELECT column_name, data_type FROM information_schema.columns "
            "WHERE table_name = 'player_stats'").fetchall())
        assert columns == {"installation_id": "text", "player_id": "text",
                           "stats": "jsonb",
                           "updated_at": "timestamp with time zone"}
        for table, expected in (("player_stats", ["installation_id", "player_id"]),
                                ("player_achievements",
                                 ["installation_id", "player_id", "key"])):
            key = [row[0] for row in conn.execute(
                "SELECT a.attname FROM pg_index i "
                "JOIN pg_attribute a ON a.attrelid = i.indrelid "
                " AND a.attnum = ANY(i.indkey) "
                "WHERE i.indrelid = %s::regclass AND i.indisprimary "
                "ORDER BY array_position(i.indkey, a.attnum)",
                (table,)).fetchall()]
            assert key == expected, f"{table} primary key is {key}"
            cascades = conn.execute(
                "SELECT confdeltype FROM pg_constraint "
                "WHERE conrelid = %s::regclass AND contype = 'f'",
                (table,)).fetchall()
            assert cascades == [("c",)], (
                f"{table} must cascade from installations, got {cascades}")
        # claim_seq, not earned_at, is what orders "latest unlock": a
        # multi-badge claim writes every row with one transaction timestamp, so
        # earned_at ties and cannot say which came last.
        seq = conn.execute(
            "SELECT column_default FROM information_schema.columns "
            "WHERE table_name = 'player_achievements' "
            "AND column_name = 'claim_seq'").fetchone()
        assert seq is not None and "nextval" in str(seq[0])


@needs_db
def test_the_new_tables_are_emptied_by_the_test_truncation(postgres) -> None:
    """`truncate_all` hardcodes its table list, so a table missing from it
    leaks rows between postgres-lane tests instead of failing loudly."""
    _, record = _seed(postgres, "g-truncate")
    _commit(postgres, record, "e-truncate",
            PlayerStatsDelta("pa", adds={"games": 1}))
    with postgres.connection() as conn:
        assert conn.execute("SELECT count(*) FROM player_stats").fetchone()[0] == 1
        assert conn.execute(
            "SELECT count(*) FROM player_achievements").fetchone()[0] >= 1
    postgres.truncate_all()
    with postgres.connection() as conn:
        assert conn.execute("SELECT count(*) FROM player_stats").fetchone()[0] == 0
        assert conn.execute(
            "SELECT count(*) FROM player_achievements").fetchone()[0] == 0


@needs_db
def test_a_commit_folds_every_delta_and_returns_only_the_new_claims(postgres) -> None:
    installation, record = _seed(postgres, "g-fold")
    committed, claims = _commit(
        postgres, record, "e-fold",
        PlayerStatsDelta("pb", adds={"games": 1}),
        PlayerStatsDelta("pa", adds={"games": 1, "wins": 1,
                                    "president_quads": 1},
                         maxes={"biggest_set": 5}))
    assert committed.version == record.version + 1
    assert set(claims) == {"pa", "pb"}
    assert set(claims["pa"]) == {FIRST_GAME, FIRST_WIN, "gang_of_four"}
    assert claims["pb"] == (FIRST_GAME,)
    stats, earned = postgres.load_achievement_state(installation, "pa")
    assert stats == {"games": 1, "wins": 1, "biggest_set": 5,
                     "president_quads": 1}
    assert set(earned) == {FIRST_GAME, FIRST_WIN, "gang_of_four"}
    assert len(set(earned.values())) == 3, "each claim takes its own sequence"


@needs_db
def test_a_second_qualifying_commit_announces_nothing_again(postgres) -> None:
    """The claim row is the announcement gate. A badge already held must come
    back out of the fold silent, however many more times its counter clears the
    bar."""
    installation, record = _seed(postgres, "g-again")
    committed, first = _commit(postgres, record, "e-1",
                               PlayerStatsDelta("pa", adds={"games": 1}))
    assert first["pa"] == (FIRST_GAME,)
    _, second = _commit(postgres, committed, "e-2",
                        PlayerStatsDelta("pa", adds={"games": 1}))
    assert second == {}, f"nothing new to announce, got {second}"
    stats, earned = postgres.load_achievement_state(installation, "pa")
    assert stats["games"] == 2, "the counter still moved"
    assert list(earned) == [FIRST_GAME]


@needs_db
def test_a_player_with_no_history_has_no_stats_and_no_claims(postgres) -> None:
    """The browse page's zero state is a real read, not an error: a player who
    has never committed a turn has no row at all."""
    installation, _ = _seed(postgres, "g-empty")
    assert postgres.load_achievement_state(installation, "nobody") == ({}, {})


@needs_db
def test_two_concurrent_commits_produce_exactly_one_announcer(postgres) -> None:
    """Two turns in two games qualify one player for one badge at once.

    The primary key is the arbiter and the RETURNING clause is the announcement
    licence: whichever transaction inserts the row announces, and the other
    sees no row and says nothing. Without that, both players' channels would be
    told, or the same DM would arrive twice.
    """
    import threading

    installation, left = _seed(postgres, "g-race-a")
    _, right = _seed(postgres, "g-race-b")
    start = threading.Barrier(2)
    results: list[dict[str, tuple[str, ...]]] = []
    errors: list[BaseException] = []

    def commit(record: object, event_id: str) -> None:
        try:
            start.wait(timeout=10)
            results.append(_commit(postgres, record, event_id,
                                   PlayerStatsDelta("pa", adds={"wins": 1}))[1])
        except Exception as exc:  # noqa: BLE001 - recorded, then asserted on
            errors.append(exc)

    threads = [threading.Thread(target=commit, args=(left, "e-race-a")),
               threading.Thread(target=commit, args=(right, "e-race-b"))]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=30)

    assert errors == [], f"neither commit may fail, got {errors!r}"
    announcers = [claims for claims in results if FIRST_WIN in claims.get("pa", ())]
    assert len(announcers) == 1, (
        f"exactly one transaction may claim {FIRST_WIN}, got {results!r}")
    stats, _ = postgres.load_achievement_state(installation, "pa")
    assert stats["wins"] == 2, "both commits still counted"
    with postgres.connection() as conn:
        assert conn.execute(
            "SELECT count(*) FROM player_achievements WHERE key = %s",
            (FIRST_WIN,)).fetchone()[0] == 1


@needs_db
def test_the_fold_takes_its_row_locks_in_player_order(postgres) -> None:
    """Two games sharing two players commit concurrently; without one lock
    order they can each hold the row the other wants and deadlock.

    Observed rather than asserted about the code: a third connection holds the
    row that sorts LAST, and while the fold is blocked on it the row that sorts
    FIRST must already be locked by the same transaction. A fold that took the
    deltas as given would still be waiting on the last row without ever having
    touched the first, and the NOWAIT probe below would succeed.
    """
    import threading

    import psycopg

    installation, record = _seed(postgres, "g-locks")
    # Both rows must exist before they can be locked.
    committed, _ = _commit(postgres, record, "e-locks-seed",
                           PlayerStatsDelta("pa", adds={"games": 1}),
                           PlayerStatsDelta("pb", adds={"games": 1}))
    done: list[str] = []
    errors: list[BaseException] = []

    def commit_in_reverse() -> None:
        try:
            _commit(postgres, committed, "e-locks",
                    PlayerStatsDelta("pb", adds={"wins": 1}),
                    PlayerStatsDelta("pa", adds={"wins": 1}))
            done.append("committed")
        except Exception as exc:  # noqa: BLE001 - recorded, then asserted on
            errors.append(exc)

    with postgres.connection() as holder:
        holder.execute("BEGIN")
        holder.execute(
            "SELECT 1 FROM player_stats WHERE installation_id = %s "
            "AND player_id = 'pb' FOR UPDATE", (installation,))
        worker = threading.Thread(target=commit_in_reverse)
        worker.start()
        first_row_taken = False
        for _ in range(100):
            if errors:
                break
            with postgres.connection() as probe:
                try:
                    probe.execute("BEGIN")
                    probe.execute(
                        "SELECT 1 FROM player_stats WHERE installation_id = %s "
                        "AND player_id = 'pa' FOR UPDATE NOWAIT",
                        (installation,))
                except psycopg.errors.LockNotAvailable:
                    first_row_taken = True
                finally:
                    probe.execute("ROLLBACK")
            if first_row_taken:
                break
            _pause()
        holder.execute("ROLLBACK")
        worker.join(timeout=30)

    assert errors == [], f"the fold must not fail or deadlock, got {errors!r}"
    assert done == ["committed"]
    assert first_row_taken, (
        "while blocked on 'pb' the fold had not taken 'pa', so it did not "
        "order its locks by player id")


def _pause() -> None:
    import time

    time.sleep(0.05)


@needs_db
def test_a_fold_fault_costs_every_badge_in_it_and_never_the_turn(
        postgres) -> None:
    """An achievements fault degrades to "no badge this turn" (D-030).

    The fold is broken in the MIDDLE — the second delta's event name is outside
    the vocabulary, so `apply_delta` raises after the first player's stats row
    and claim rows are already written — which is what makes this test say two
    things at once.

    Nothing survives: `pa`'s rows are gone, and they can only be gone because
    the fold wrote them inside the turn's own transaction, where the SAVEPOINT
    rollback can reach them. A fold on its own pooled connection would have
    committed them. The whole fold is the unit, not the player it failed on: a
    half-applied fold would credit one player for a turn the rest of the table
    was not.

    The TURN stands. Badges are an adornment and the game is the product — a
    counter that met a state shape nobody anticipated would otherwise refuse
    this player's every retry, because the state and the command are the same
    each time. The player loses the badge until their next qualifying commit,
    and `/dalmuti achievements` shows the truth meanwhile.
    """
    installation, record = _seed(postgres, "g-atomic")
    committed, claims = _commit(
        postgres, record, "e-atomic",
        PlayerStatsDelta("pa", adds={"games": 1, "wins": 1}),
        PlayerStatsDelta("pb", events={"tally.wins": 1}))
    assert claims == {}, "a fold that faulted has nothing to announce"
    assert postgres.load_achievement_state(installation, "pa") == ({}, {}), (
        "pa's row and claims were written before the fault and must be gone")
    assert postgres.load_achievement_state(installation, "pb") == ({}, {})
    assert committed.version == record.version + 1
    assert postgres.load_game(record.game_id).version == record.version + 1, (
        "the turn is not refused for a badge")
    assert postgres.find_event_receipt("slack", "e-atomic") is not None, (
        "and its receipt stands, so a redelivery replays the acceptance rather "
        "than re-running a fold that would fault again")


@needs_db
def test_a_database_fault_inside_the_fold_still_takes_the_turn_back(
        postgres) -> None:
    """The other side of the SAVEPOINT: a `psycopg.Error` is not an achievements
    bug, it is the datastore failing, and D-010's no-half-commit rule owns it.

    Provoked rather than mocked: Postgres refuses a NUL byte in a text field, so
    a player id carrying one fails the fold's first write with a real driver
    error. Nothing may be left behind — a receipt without its turn is the one
    hole a redelivery cannot heal.
    """
    import psycopg

    _, record = _seed(postgres, "g-dbfault")
    with pytest.raises(psycopg.Error):
        _commit(postgres, record, "e-dbfault",
                PlayerStatsDelta("pa\x00bad", adds={"games": 1}))
    assert postgres.load_game(record.game_id).version == record.version
    assert postgres.find_event_receipt("slack", "e-dbfault") is None


@needs_db
def test_both_commit_paths_persist_the_same_turn(postgres) -> None:
    """`commit_turn` and `commit_turn_with_stats` share one write body.

    Both are live from the moment route probes for the stats variant, and the
    only difference between them is the fold that follows. Nothing but this
    holds them together: a write added to one and forgotten in the other would
    be a turn that persists differently depending on whether a player happened
    to earn a badge on it.
    """
    from dataclasses import replace

    from dalmuti4.contracts import AuditEvent
    from dalmuti4.contracts import Deadline
    from dalmuti4.store import EventReceipt, Play

    _, plain = _seed(postgres, "g-plain")
    _, folding = _seed(postgres, "g-folding")

    def deadline_for(game_id: str) -> Deadline:
        return Deadline(game_id, 2, 0, "2026-08-19T00:00:00Z",
                        "2026-08-20T00:00:00Z", 1)

    def play_for(game_id: str) -> Play:
        return Play(game_id=game_id, round_number=1, sequence=1, seat_index=0,
                    action="lead", rank=7, count=2, wilds=0, played_at="")

    def audits_for(game_id: str) -> tuple[AuditEvent, ...]:
        return (AuditEvent("command.accepted", game_id, "pa", "accepted",
                           {"verb": "play"}),)

    committed_plain = postgres.commit_turn(
        plain, plain.version,
        EventReceipt("slack", "e-plain", plain.game_id, "accepted", ""),
        audits_for(plain.game_id),
        deadline=deadline_for(plain.game_id), play=play_for(plain.game_id))
    committed_folding, claims = postgres.commit_turn_with_stats(
        folding, folding.version,
        EventReceipt("slack", "e-folding", folding.game_id, "accepted", ""),
        audits_for(folding.game_id),
        deadline=deadline_for(folding.game_id),
        play=play_for(folding.game_id))

    assert claims == {}, "no deltas, so the fold is the only difference and it did nothing"
    assert committed_plain.version == committed_folding.version
    assert (postgres.load_game(plain.game_id).state
            == postgres.load_game(folding.game_id).state)
    for game_id, event_id in ((plain.game_id, "e-plain"),
                              (folding.game_id, "e-folding")):
        assert postgres.find_event_receipt("slack", event_id) is not None
        assert postgres.load_deadline(game_id) == deadline_for(game_id)
        logged, _cut = postgres.plays_from(game_id, 1, 0)
        assert len(logged) == 1
        # `played_at` is stamped by the server, so it is the one field the two
        # commits cannot agree on to the character.
        assert replace(logged[0], played_at="") == play_for(game_id)
    with postgres.connection() as conn:
        written = dict(conn.execute(
            "SELECT game_id, count(*) FROM audit_log "
            "WHERE game_id IN (%s, %s) GROUP BY game_id",
            (plain.game_id, folding.game_id)).fetchall())
    assert written == {plain.game_id: 1, folding.game_id: 1}


@needs_db
def test_a_lost_commit_never_reaches_the_fold(postgres) -> None:
    """The version check runs before `_fold_stats_sql`, so a commit that loses
    the race never even takes a player row's lock.

    Read off `updated_at`, which the fold's upsert touches on every row it
    locks: without that, a fold that ran and rolled back would look exactly like
    one that never ran, and this test would be about what the two tests above
    cover — the SAVEPOINT's reach and the driver's error — rather than about the
    version check preceding the fold at all.
    """
    from dalmuti4.store import VersionConflict

    installation, record = _seed(postgres, "g-conflict")
    _commit(postgres, record, "e-win",
            PlayerStatsDelta("pa", adds={"games": 1}))

    def touched_at() -> object:
        with postgres.connection() as conn:
            return conn.execute(
                "SELECT updated_at FROM player_stats "
                "WHERE installation_id = %s AND player_id = 'pa'",
                (installation,)).fetchone()[0]

    before = touched_at()
    with pytest.raises(VersionConflict):
        _commit(postgres, record, "e-lose",
                PlayerStatsDelta("pa", adds={"games": 40, "wins": 1}))
    assert touched_at() == before, (
        "the loser's fold never ran, so it never locked pa's row")
    stats, earned = postgres.load_achievement_state(installation, "pa")
    assert stats == {"games": 1}
    assert list(earned) == [FIRST_GAME], (
        "and a rolled-back win left no First Crown behind")


@needs_db
def test_erasing_a_player_deletes_their_stats_and_claims(postgres) -> None:
    """`anonymize_player` anonymizes seats and DELETES the per-player tables:
    lifetime counters are the one surface that outlives every game, so leaving
    them would keep an erased player's record readable forever."""
    installation, record = _seed(postgres, "g-erase")
    _commit(postgres, record, "e-erase",
            PlayerStatsDelta("pa", adds={"games": 1}),
            PlayerStatsDelta("pb", adds={"games": 1}))
    postgres.anonymize_player("pa", installation)
    assert postgres.load_achievement_state(installation, "pa") == ({}, {})
    kept, earned = postgres.load_achievement_state(installation, "pb")
    assert kept == {"games": 1}, "another player's record survives intact"
    assert list(earned) == [FIRST_GAME]


@needs_db
def test_deleting_an_installation_cascades_through_both_tables(postgres) -> None:
    installation, record = _seed(postgres, "g-cascade")
    _commit(postgres, record, "e-cascade",
            PlayerStatsDelta("pa", adds={"games": 1}))
    postgres.delete_installation(installation)
    with postgres.connection() as conn:
        assert conn.execute("SELECT count(*) FROM player_stats").fetchone()[0] == 0
        assert conn.execute(
            "SELECT count(*) FROM player_achievements").fetchone()[0] == 0
