"""A badge a committed turn earned is told to its earner, privately.

Three seams meet here and each has its own failure mode:

* the FOLD call site — fourteen keyword-only parameters, six of them booleans
  and two of those one word apart, so the pin is on the keywords and on the two
  derived ones (`game_complete`, `exchange_settled`) that route computes rather
  than reads;
* the NOTICE — a `Surface.RULES` view carrying its own text, which
  `presentation.render_rules` delivers verbatim, PRIVATE, addressed to the
  earner and carrying no action to press;
* the TEXT — read by the live Mattermost harness (`scripts/mm_demo_game.py`)
  along with every other post the bot makes, so a badge name or description
  landing on one of its markers would fail a correct game.

# oft: test -> req~dom.dalmuti4.achievements~1
# oft: test -> req~ux.presentation~1
"""

from __future__ import annotations

import importlib.util
from datetime import datetime, timezone
from pathlib import Path
from random import Random

import pytest

from dalmuti4 import achievements, commands as c, http_api, presentation
from dalmuti4.contracts import (
    AppConfig,
    Audience,
    GameCommand,
    GameRecord,
    GameView,
    PlayerStatsDelta,
    Surface,
    Variant,
)
from dalmuti4.engine import game as eg

_HARNESS = Path(__file__).resolve().parents[1] / "scripts" / "mm_demo_game.py"
_spec = importlib.util.spec_from_file_location("mm_demo_game", _HARNESS)
harness = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(harness)

NOW = "2026-08-18T00:00:00Z"


def _config() -> AppConfig:
    return AppConfig(
        database_url="postgresql://unused/none", port=8123,
        enabled_platforms=("mattermost",), reminder_interval_hours=24,
        stall_threshold_hours=48, lobby_expiry_days=7,
        scheduler_tick_seconds=300, deterministic_seed=5)


class _Repo:
    """A repository double WITHOUT `commit_turn_with_stats`.

    The shape ~24 hand-rolled fakes across this suite have: route must probe for
    the stats commit and fall back to this one, or every other test file breaks.
    """

    def __init__(self, state: dict, round_limit: int, version: int = 9) -> None:
        self.record = GameRecord("G1", version, Variant.GREAT_DALMUTI, "active",
                                 dict(state, round_limit=round_limit))
        self.config = _config()
        self.committed: GameRecord | None = None
        self.folded: list[tuple] = []
        """Deltas per commit — `()` for one that took the plain path."""
        self.plain_commits = 0
        self.stats_commits = 0
        self.receipts: dict[tuple[str, str], object] = {}

    def find_event_receipt(self, platform, event_id):
        return self.receipts.get((platform, event_id))

    def load_by_channel(self, channel_id):
        return self.record

    def write_audit(self, event):
        return None

    def clear_deadline(self, game_id):
        return None

    def delete_board_message(self, game_id):
        return None

    def _apply(self, record, expected_version, receipt) -> GameRecord:
        self.receipts[(receipt.platform, receipt.event_id)] = receipt
        self.committed = GameRecord(record.game_id, expected_version + 1,
                                    record.variant, record.status, record.state,
                                    record.game_code)
        self.record = self.committed
        return self.committed

    def commit_turn(self, record, expected_version, receipt, audit_events,
                    deadline=None, play=None, retire_board=False):
        self.plain_commits += 1
        self.folded.append(())
        return self._apply(record, expected_version, receipt)


class _FoldingRepo(_Repo):
    """A repository double that DOES fold, returning the claims it is given."""

    def __init__(self, state: dict, round_limit: int,
                 claims: dict[str, tuple[str, ...]] | None = None,
                 version: int = 9) -> None:
        super().__init__(state, round_limit, version)
        self.claims = dict(claims or {})

    def commit_turn_with_stats(self, record, expected_version, receipt,
                               audit_events, deadline=None, play=None,
                               deltas=(), retire_board=False):
        self.stats_commits += 1
        self.folded.append(tuple(deltas))
        return (self._apply(record, expected_version, receipt),
                dict(self.claims))


def _route(repo: object, command: GameCommand, now: str = NOW):
    prior = c._repository
    c.bind_repository(repo)  # type: ignore[arg-type]
    try:
        return c.route(command, now=now)
    finally:
        c.bind_repository(prior)


def _play_command(actor: str, rank: int, count: int = 1,
                  event: str = "E1") -> GameCommand:
    return GameCommand(game_id="", channel_id="C1", actor_id=actor,
                       verb="play", args={"rank": str(rank),
                                          "count": str(count)},
                       event_id=event, platform="mattermost")


def _round_two_state() -> dict:
    """A playable round 2 dealt by the production dealer.

    Round TWO, so the advance that produced it also ran its taxation exchange —
    which is what lets the `exchange_settled` pin below distinguish the fact
    route reads from the engine (`exchange_settled`) from the one it derives at
    the round boundary (`settled_this_commit`).
    """
    started = {"variant": "great-dalmuti", "seats": ["p0", "p1", "p2", "p3"],
               "lobby_state": "started", "host_seat": 0, "round_limit": 4}
    one = eg.deal_new_game(started, Random(7))
    state = eg.advance_to_next_round(
        dict(one, finish_order=[2, 0, 3, 1], current_seat=None), Random(11))
    assert state.get("taxation_result"), (
        "premise: this advance must have settled an exchange")
    return state


def _one_card_from_going_out(state: dict, round_limit: int,
                             *, manual_pass: bool = True) -> tuple:
    """That state reduced so the seat on turn ends the round with one play.

    Only the acting seat and one other hold cards, and the actor holds a single
    card: playing it empties its hand, leaving one holder, which ends the round
    (GD-045). At `round_limit` equal to the round number the same commit ends
    the GAME, which is the commit the biggest fold happens on.
    """
    seat = int(state["current_seat"])
    hand = {int(r): int(n) for r, n in state["hands"][str(seat)].items()}
    rank = max(hand)
    other = next(s for s in range(len(state["seats"])) if s != seat)
    reduced = dict(
        state,
        hands={**{str(s): {} for s in range(len(state["seats"]))},
               str(seat): {str(rank): 1}, str(other): {"4": 2}},
        seats_holding_cards=[seat, other],
        finish_order=[s for s in range(len(state["seats"]))
                      if s not in (seat, other)],
        pile={"is_open": True, "rank": 0, "count": 0, "played_by_seat": -1},
        trick_state="trick_open", manual_pass=manual_pass,
        round_limit=round_limit,
    )
    return reduced, seat, rank


def _game_over_repo(claims: dict[str, tuple[str, ...]] | None = None) -> tuple:
    """A folding repo one play away from GAME over, plus that play's command."""
    state, seat, rank = _one_card_from_going_out(_round_two_state(),
                                                 round_limit=2)
    repo = _FoldingRepo(state, round_limit=2, claims=claims)
    return repo, _play_command(state["seats"][seat], rank), seat


def _unlock_views(dispatch) -> list:
    return [v for v in dispatch.views if v.surface is Surface.RULES]


# --- the fold call site ----------------------------------------------------


def test_the_fold_is_called_with_keywords_and_the_facts_route_derives(
        monkeypatch) -> None:
    """`achievements.fold` takes fourteen keyword-only arguments, so the pin is
    that route passes NO positional and that the two facts route DERIVES rather
    than reads — `game_complete` and `exchange_settled` — are what the commit
    actually was.

    This commit ends the game, so `game_complete` is True; its state carries the
    previous advance's exchange, which is old news, so `exchange_settled` is
    False — the engine announced no settlement on this turn and this boundary
    does not advance.
    """
    seen: list[tuple[tuple, dict]] = []

    def spy(*args, **kwargs):
        seen.append((args, kwargs))
        return ()

    monkeypatch.setattr(achievements, "fold", spy)
    repo, command, seat = _game_over_repo()

    dispatch = _route(repo, command)

    assert dispatch.denial is None, dispatch.denial
    assert repo.committed.status == "complete", (
        f"premise: this must be the game-over commit; got "
        f"{repo.committed.status!r}")
    assert len(seen) == 1, f"one commit, one fold; got {len(seen)}"
    args, kwargs = seen[0]
    assert args == (), "every fold parameter is keyword-only"
    assert kwargs["verb"] == "play"
    assert kwargs["actor_id"] == command.actor_id
    assert kwargs["committed_status"] == "complete"
    assert kwargs["round_over"] is True
    assert kwargs["game_complete"] is True
    assert kwargs["declared_revolution"] is False
    assert kwargs["greater_revolution"] is False
    assert kwargs["auto_passed"] is False
    assert kwargs["exchange_settled"] is False, (
        "the exchange in this state was settled by an earlier commit")
    assert kwargs["play"].action == "lead"
    assert kwargs["play"].seat_index == seat
    assert kwargs["now"] == datetime(2026, 8, 18, tzinfo=timezone.utc)
    assert kwargs["pre_state"]["current_seat"] == seat, (
        "the pre-state is the aggregate the command was applied to")
    assert kwargs["post_state"] is repo.committed.state


def test_an_advancing_boundary_folds_the_exchange_it_just_settled(
        monkeypatch) -> None:
    """The other half of `exchange_settled`: an ADVANCING boundary re-deals and
    runs the next round's taxation in the same commit, so that commit is the one
    that settled it. Route derives this as `settled_this_commit`; the engine's
    own announcement covers only the chosen-taxation path.
    """
    seen: list[dict] = []

    def spy(**kwargs):
        seen.append(kwargs)
        return ()

    monkeypatch.setattr(achievements, "fold", spy)
    state, seat, rank = _one_card_from_going_out(_round_two_state(),
                                                 round_limit=4)
    repo = _FoldingRepo(state, round_limit=4)

    dispatch = _route(repo, _play_command(state["seats"][seat], rank))

    assert dispatch.denial is None, dispatch.denial
    assert repo.committed.status == "active", "premise: this must ADVANCE"
    assert seen[0]["round_over"] is True
    assert seen[0]["game_complete"] is False
    assert seen[0]["exchange_settled"] is True, (
        "the advance ran the next round's exchange in this very commit")


def test_a_repository_without_the_stats_commit_awards_nothing(
        monkeypatch) -> None:
    """The probe. Two dozen hand-rolled fakes in this suite have no
    `commit_turn_with_stats`, and a route that called it unconditionally would
    break all of them — so an absent method means the turn commits through the
    plain path and no badge is awarded or announced.
    """
    monkeypatch.setattr(
        achievements, "fold",
        lambda **kwargs: (PlayerStatsDelta("p0", adds={"wins": 1}),))
    state, seat, rank = _one_card_from_going_out(_round_two_state(),
                                                 round_limit=2)
    repo = _Repo(state, round_limit=2)
    assert not hasattr(repo, "commit_turn_with_stats"), "premise"

    dispatch = _route(repo, _play_command(state["seats"][seat], rank))

    assert dispatch.denial is None, dispatch.denial
    assert repo.committed.status == "complete"
    assert dispatch.achievement_views == ()
    assert _unlock_views(dispatch) == []


def test_a_commit_the_fold_credits_nothing_stays_on_the_plain_path(
        monkeypatch) -> None:
    """`deltas == ()` routes through `commit_turn`.

    Which commits those are is the catalog's business and changes with it — join,
    leave, cancel and a daytime pass credit nothing today — so the rule is pinned
    on the empty fold rather than on a verb that happens to produce one.
    """
    monkeypatch.setattr(achievements, "fold", lambda **kwargs: ())
    state, seat, rank = _one_card_from_going_out(_round_two_state(),
                                                 round_limit=2)
    repo = _FoldingRepo(state, round_limit=2, claims={"p0": ("first_crown",)})

    dispatch = _route(repo, _play_command(state["seats"][seat], rank))

    assert dispatch.denial is None, dispatch.denial
    assert (repo.plain_commits, repo.stats_commits) == (1, 0), (
        "no deltas, so no claim transaction was opened")
    assert dispatch.achievement_views == (), (
        "and the claims the folding path would have returned are never asked for")


# --- the notice ------------------------------------------------------------


def test_a_new_claim_is_told_to_its_earner_alone(monkeypatch) -> None:
    """One view per earner, on the RULES surface, addressed to that player.

    RULES rather than HAND: `render_hand` appends the seat's cards under the
    view's text, which is noise on an unlock, false at game over, and exactly
    the shape the live harness parses out of every DM for its deck-conservation
    check.
    """
    repo, command, _ = _game_over_repo(
        claims={"p1": ("pull_up_a_chair",),
                "p0": ("pull_up_a_chair", "first_crown")})

    dispatch = _route(repo, command)

    assert dispatch.denial is None, dispatch.denial
    unlocks = _unlock_views(dispatch)
    assert (repo.plain_commits, repo.stats_commits) == (0, 1), (
        "an ordinary play does credit counters, so the claim transaction ran")
    assert [v.audience_id for v in unlocks] == ["p0", "p1"], (
        "one notice per earner, in a stable order")
    assert dispatch.achievement_views == tuple(unlocks)
    assert all(v.game_id == "G1" for v in unlocks)
    p0 = next(v for v in unlocks if v.audience_id == "p0")
    assert p0.text == presentation.render_achievement_unlocks(
        [achievements.CATALOG_BY_KEY["pull_up_a_chair"],
         achievements.CATALOG_BY_KEY["first_crown"]])
    assert "channel" not in [v.audience_id for v in unlocks]


def test_the_notice_renders_private_verbatim_and_unpressable() -> None:
    """Through the real render seam, which is the only thing that decides an
    intent's audience: `Surface.RULES` hands `view.text` to
    `presentation.render_rules`, which hardcodes PRIVATE, addresses the view's
    own audience, and carries no actions.

    The notice's own words arrive unedited, under the one line the seam adds to
    every private message to name the game it came from
    (req~dom.dalmuti4.game-codes~1). This record carries no code, so the hex id
    is the name it has."""
    badge = achievements.CATALOG_BY_KEY["first_crown"]
    text = presentation.render_achievement_unlocks([badge])
    view = GameView("G1", 12, "p3", Surface.RULES, text=text)
    record = GameRecord("G1", 12, Variant.GREAT_DALMUTI, "complete",
                        _round_two_state())

    intent = http_api.render_view(view, "C_REAL", record)

    assert intent.audience is Audience.PRIVATE
    assert intent.recipient_id == "p3"
    assert intent.channel_id == "C_REAL"
    assert intent.actions == (), (
        "a button-less notice is inert to the live harness's press loop")
    assert intent.text == f"🃏 Game `G1`\n{text}", (
        "the notice is delivered verbatim under the game line")
    assert presentation.audience_of(view) is Audience.PRIVATE


def test_a_redelivered_turn_announces_nothing_again(monkeypatch) -> None:
    """Exactly-once by construction: the receipt short-circuit returns before
    any fold, and the claims rode the same transaction as that receipt, so a
    redelivery can neither re-count nor re-announce."""
    repo, command, _ = _game_over_repo(claims={"p0": ("first_crown",)})

    first = _route(repo, command)
    assert _unlock_views(first), "premise: the first delivery unlocked a badge"
    folds_after_first = len(repo.folded)

    again = _route(repo, command)

    assert again.denial is None
    assert again.achievement_views == ()
    assert _unlock_views(again) == []
    assert len(repo.folded) == folds_after_first, (
        "the replay committed nothing, so it folded nothing")


def test_an_unlock_earned_by_a_cascaded_pass_survives_the_view_discard(
        monkeypatch) -> None:
    """The auto-pass cascade discards the nested dispatch's views on purpose
    (D-022) — a forced pass is instant and deterministic, so a per-skip post
    would make a fast trick noisier than the manual one it replaced. Unlock
    notices are the one thing in that dispatch nobody chose to suppress, so they
    are harvested out by their own field.

    Today's fold credits nothing to an auto-pass (the cascade only passes seats
    with no legal reply, and `apply_play` is the only thing that can end a
    round), so this is the guard that keeps "a cascaded commit announces
    nothing" a property of the CATALOG rather than of the plumbing.
    """
    monkeypatch.setattr(
        achievements, "fold",
        lambda **kwargs: (PlayerStatsDelta("p1", adds={"leads": 1}),))
    state = _round_two_state()
    seat = int(state["current_seat"])
    hand = {int(r): int(n) for r, n in state["hands"][str(seat)].items()}
    rank = max(hand)
    # Every other seat holds a single 1 — the strongest card in the deck, which
    # can beat nothing this lead puts down, so each is forced to pass.
    others = [s for s in range(len(state["seats"])) if s != seat]
    reduced = dict(
        state,
        hands={**{str(s): {"1": 1} for s in others},
               str(seat): {str(rank): 2}},
        seats_holding_cards=list(range(len(state["seats"]))),
        finish_order=[],
        pile={"is_open": True, "rank": 0, "count": 0, "played_by_seat": -1},
        trick_state="trick_open", manual_pass=False, round_limit=4)
    repo = _FoldingRepo(reduced, round_limit=4,
                        claims={"p1": ("pull_up_a_chair",)})

    dispatch = _route(repo, _play_command(state["seats"][seat], rank, count=2))

    assert dispatch.denial is None, dispatch.denial
    assert len(repo.folded) > 1, (
        "premise: the cascade must have committed at least one forced pass")
    unlocks = _unlock_views(dispatch)
    assert len(unlocks) == len(repo.folded), (
        f"every commit's notice must reach the outer dispatch; "
        f"{len(repo.folded)} commits produced {len(unlocks)} notices")


# --- an achievements fault costs a badge, never the turn -------------------


def test_a_fold_that_raises_leaves_the_turn_committed_and_unannounced(
        monkeypatch) -> None:
    """The catalog is an adornment and the game is the product (D-030).

    A counter reading a state shape nobody anticipated would otherwise refuse
    that player's every retry — the same play, the same state, the same raise —
    and brick a live game for a badge.
    """
    def boom(**kwargs):
        raise ValueError("a counter met a state it did not expect")

    monkeypatch.setattr(achievements, "fold", boom)
    repo, command, _ = _game_over_repo(claims={"p0": ("first_crown",)})

    dispatch = _route(repo, command)

    assert dispatch.denial is None, "the turn must commit"
    assert repo.committed.status == "complete"
    assert (repo.plain_commits, repo.stats_commits) == (1, 0), (
        "the turn took the plain commit path, so no stats moved")
    assert dispatch.achievement_views == ()
    assert _unlock_views(dispatch) == []


# --- the text the live harness reads --------------------------------------


def _unlock_lines(badge) -> str:
    return presentation.render_achievement_unlocks([badge])


def test_no_badge_notice_trips_a_check_the_live_harness_runs() -> None:
    """Every badge in the catalog, against the harness's OWN patterns.

    The harness reads every post the bot makes during a 30-minute live game and
    fails the run on any of these. A badge whose name or description landed on
    one would fail a game that was correct — and the cost is a live re-run per
    debug cycle, which is why this is pinned at unit speed against the harness
    module itself rather than against copies of its regexes.
    """
    patterns = {
        "ERROR_TEXT": harness.ERROR_TEXT,
        "HAND_RE": harness.HAND_RE,
        "HAND_EMPTY_RE": harness.HAND_EMPTY_RE,
        "TAX_SENT_RE": harness.TAX_SENT_RE,
        "TAX_GOT_RE": harness.TAX_GOT_RE,
        "STANDINGS_ROW_RE": harness.STANDINGS_ROW_RE,
        "GAME_OVER_RE": harness.GAME_OVER_RE,
        "DECLARATION_RE": harness.DECLARATION_RE,
        "HIERARCHY_ENTRY_RE": harness.HIERARCHY_ENTRY_RE,
    }
    literals = {
        "ROUND_OVER_MARKER": harness.ROUND_OVER_MARKER,
        "TAX_NOTICE_MARKER": harness.TAX_NOTICE_MARKER,
        "TAX_PICKER_MARKER": harness.TAX_PICKER_MARKER,
        "AUTO_PASS_MARKER": harness.AUTO_PASS_MARKER,
        "PLAY_ACK_MARKER": harness.PLAY_ACK_MARKER,
        "TAX_ACK_MARKER": harness.TAX_ACK_MARKER,
        # The board snapshot the revolution check reads back out of the channel.
        "Seats": "Seats",
        "Final standings": "Final standings",
    }
    offenders: list[str] = []
    for badge in achievements.CATALOG:
        text = _unlock_lines(badge)
        for name, pattern in patterns.items():
            if pattern.search(text):
                offenders.append(f"{badge.key} matches {name}")
        for name, literal in literals.items():
            if literal in text:
                offenders.append(f"{badge.key} contains {name}")
    assert offenders == [], (
        "these badges would break the live harness's own checks: "
        + "; ".join(offenders))


def test_only_the_two_jester_badges_carry_the_revolution_prompt_marker() -> None:
    """The one harness marker the catalog DOES land on, held to a known set.

    `REVOLUTION_PROMPT_MARKER` is "both Jesters", and the harness violates on a
    DM carrying it only in a variant that HAS no revolution. Both badges below
    read Great-Dalmuti-only counters (`revolutions`, `jester_set_max`), so
    neither claim can be inserted by a President commit and neither notice can
    reach a President run. A third name on this list would need that argument
    made again, which is why the set is pinned rather than the property.
    """
    carriers = sorted(badge.key for badge in achievements.CATALOG
                      if harness.REVOLUTION_PROMPT_MARKER in _unlock_lines(badge))
    assert carriers == ["fools_parade", "viva_la_revolucion"]


def test_the_notice_names_every_badge_it_can_and_points_at_the_rest() -> None:
    """A game-ending commit can cross several bars at once, so the notice caps
    its list and sends the reader to the browse command for the remainder
    rather than growing without bound."""
    text = presentation.render_achievement_unlocks(list(achievements.CATALOG))

    lines = text.splitlines()
    assert lines[0] == "🏆 Achievement unlocked!"
    assert len(lines) == 1 + presentation.MAX_UNLOCKS_LISTED + 1
    named = achievements.CATALOG[:presentation.MAX_UNLOCKS_LISTED]
    for badge, line in zip(named, lines[1:-1], strict=True):
        assert line == f"{badge.emoji} **{badge.name}** — {badge.description}"
    assert lines[-1] == (
        f"…and {len(achievements.CATALOG) - presentation.MAX_UNLOCKS_LISTED} "
        f"more — `/dalmuti achievements`")
    assert len(text) <= presentation.MAX_MESSAGE_CHARS, (
        "the widest possible notice still fits a single message")


def test_a_notice_at_the_cap_carries_no_overflow_line() -> None:
    exactly = list(achievements.CATALOG)[:presentation.MAX_UNLOCKS_LISTED]

    text = presentation.render_achievement_unlocks(exactly)

    assert len(text.splitlines()) == 1 + presentation.MAX_UNLOCKS_LISTED
    assert "more" not in text.splitlines()[-1]


def test_one_badge_reads_as_one_line_under_the_header() -> None:
    badge = achievements.CATALOG_BY_KEY["pull_up_a_chair"]

    assert presentation.render_achievement_unlocks([badge]) == (
        f"🏆 Achievement unlocked!\n"
        f"{badge.emoji} **{badge.name}** — {badge.description}")


def test_an_empty_unlock_list_renders_the_header_alone() -> None:
    """A total function: route never emits a notice for no badges, but a
    renderer that raised on the empty list would make that a precondition
    nothing states."""
    assert presentation.render_achievement_unlocks([]) == (
        "🏆 Achievement unlocked!")


@pytest.mark.parametrize("surface", [Surface.HAND, Surface.TURN_PROMPT])
def test_the_notice_is_not_carried_on_a_hand_surface(surface: Surface) -> None:
    """Why RULES and not the other private surfaces: both render the seat's
    cards under the view's text, and `Your hand: ` is the pattern the live
    harness parses out of DMs for deck conservation. An unlock notice in that
    shape would enter the check as a hand snapshot stamped with its own time.
    """
    record = GameRecord("G1", 12, Variant.GREAT_DALMUTI, "active",
                        _round_two_state())
    view = GameView("G1", 12, record.state["seats"][0], surface,
                      text=presentation.render_achievement_unlocks(
                          [achievements.CATALOG_BY_KEY["first_crown"]]))

    intent = http_api.render_view(view, "C_REAL", record)

    assert harness.HAND_RE.search(intent.text) or harness.HAND_EMPTY_RE.search(
        intent.text), (
        f"premise: {surface.value} renders a hand line, which is why the "
        f"notice does not ride it")
