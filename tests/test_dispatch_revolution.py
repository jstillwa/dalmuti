"""Revolution: declarable through the real command stack.

Every test here enters through `commands.route` — the same seam a Slack or
Mattermost click enters through — so the verb, its authorization, the
declaration window, and the persisted state transition are all exercised
together. That is deliberate and is the whole point of this suite: the
revolution PRIMITIVES (`round.detect_revolution`, `round.apply_revolution`)
were already correct while having no production caller anywhere in `src/`, so
a test calling either one directly could not have caught the gap. The
engine-level pins for those primitives live in
tests/test_gate_dom_revolution.py; this file only ever asks the router — or, for
the stall path at the bottom, the scheduler tick that drives the router.

The states under test are produced by PRODUCTION code
(`engine.game.deal_next_round`, `route()` itself driving a round boundary),
never hand-built to the shape the assertion wants — a hand-built window is
exactly how a wiring gap stays invisible. The stall tests hold to that too: the
paused round AND the pacing deadline the tick reads both come out of a real
`route()` commit, so a deadline the router fails to write fails a test here
rather than quietly meaning no tick ever fires.

# oft: test -> req~dom.dalmuti4.revolution~1
# oft: test -> req~dom.dalmuti4.command-router~1
# oft: test -> req~dom.dalmuti4.stall-handling~1
# oft: test -> req~sec.access-control~1
"""

from __future__ import annotations

from dataclasses import replace
from random import Random

from dalmuti4 import commands as c
from dalmuti4 import http_api
from dalmuti4 import pacing
from dalmuti4 import presentation
from dalmuti4.contracts import (
    Audience, AppConfig, Deadline, GameCommand, GameRecord, Surface, Variant,
)
from dalmuti4.engine import game as g
from dalmuti4.engine.deck import JESTER_RANK

# Because the deal starts at the Greater Dalmuti and proceeds down the
# hierarchy (GD-007), the dealt POSITION that receives both Jesters fixes the
# holder's RANK, and the finish order then fixes which seat holds that rank. So
# the two scenarios below need two seeds, not two finish orders:
#
#   Random(17) gives both Jesters to dealt position 3 — the last of four, the
#   Greater Peon — and GREATER_FINISH_ORDER's last entry is seat 0, so the
#   holder is seat 0 and a declaration is GD-024's *greater* revolution.
#
#   Random(7) gives both Jesters to dealt position 0 — the Greater Dalmuti —
#   and ORDINARY_FINISH_ORDER's first entry is seat 0, so the holder is again
#   seat 0 but is NOT the Greater Peon, and declares an ordinary GD-023
#   revolution with no reversal.
#
# Both land on seat 0 deliberately, so one holder constant serves both. Every
# use is guarded by an assertion below rather than assumed, so a change to the
# deal order fails loudly here instead of silently deciding no window ever
# opens.
REVOLUTION_SEED = 17
ORDINARY_REVOLUTION_SEED = 7
REVOLUTION_SEED_HOLDER = 0

GREATER_FINISH_ORDER = (2, 1, 3, 0)
ORDINARY_FINISH_ORDER = (0, 1, 2, 3)

PLAYERS = ["p0", "p1", "p2", "p3"]


def _config(seed: int | None = REVOLUTION_SEED) -> AppConfig:
    """A minimal AppConfig whose `deterministic_seed` pins the deal, so the
    round `route()` advances into is the one this suite reasons about."""
    return AppConfig(
        database_url="postgresql://unused/none", port=8123,
        enabled_platforms=("slack",), reminder_interval_hours=24,
        stall_threshold_hours=48, lobby_expiry_days=7,
        scheduler_tick_seconds=300, deterministic_seed=seed,
    )


class FakeRepo:
    """The minimal repository surface `route()` touches, in memory.

    Modelled on tests/test_gate_dom_command_router.py's fakes: this suite is
    about the ROUTER's behaviour, and a real Postgres would add nothing to any
    assertion below (the persistence round-trip of these same fields is
    tests/test_gate_dom_repository.py's job). Keeping it in-memory is what lets
    the whole suite run in the pure lane.

    It carries the whole surface a SCHEDULER TICK needs as well as the router's,
    because the stall tests at the bottom drive `Scheduler.tick_once` against
    this same fake: the deadline table (one row, as in Postgres — the real PK is
    game_id), the event-receipt table that makes a re-tick idempotent, and a
    `record` that ADVANCES on every commit so a second tick reads what the first
    one wrote rather than a stale version.
    """

    def __init__(self, state: dict[str, object], variant: Variant,
                 seed: int | None = REVOLUTION_SEED) -> None:
        self.record = GameRecord("G1", 1, variant, "active", state)
        self.config = _config(seed)
        self.audits: list[object] = []
        self.committed: GameRecord | None = None
        self.deadlines_cleared = 0
        self.deadline: Deadline | None = None
        self.deadlines_written: list[Deadline] = []
        self.receipts: set[tuple[str, str]] = set()
        # What the router asked commit_turn_with_stats to fold, newest commit
        # appended — the route-level badge pins read this rather than a
        # hand-built fold call.
        self.stats_deltas: list = []
        # Set to (record, deadline) to make the NEXT tick's scan return a stale
        # read while every later load still returns the live row — the shape a
        # genuinely overlapping tick has. `tick_once` snapshots the game and its
        # deadline in the scan, but `route()` and the announce step load again
        # against the live table, so the two must be able to disagree. A fake
        # that answered both from one field would hide anything that depends on
        # re-reading after the commit.
        self.stale_scan: "tuple[GameRecord, Deadline] | None" = None

    def find_event_receipt(self, platform: str, event_id: str):
        return (platform, event_id) if (platform, event_id) in self.receipts else None

    def load_by_channel(self, channel_id: str) -> GameRecord:
        return self.record

    def delete_board_message(self, game_id: str) -> None:
        self.deleted_boards = getattr(self, "deleted_boards", [])
        self.deleted_boards.append(game_id)

    def commit_turn(self, record, expected_version, receipt, audit_events,
                    deadline=None, play=None, retire_board=False):
        if retire_board:
            self.delete_board_message(record.game_id)
        self.audits.extend(audit_events)
        self.receipts.add((receipt.platform, receipt.event_id))
        self.committed = GameRecord(record.game_id, expected_version + 1,
                                    record.variant, record.status, record.state)
        # The next load sees the committed version, exactly as Postgres would.
        self.record = self.committed
        if deadline is not None:
            self.deadline = deadline
            self.deadlines_written.append(deadline)
        return self.committed

    def commit_turn_with_stats(self, record, expected_version, receipt,
                               audit_events, deadline=None, play=None,
                               deltas=(), retire_board=False):
        # The real store folds each delta and claims its badges inside the
        # transaction (pinned by its own PostgreSQL tests); this fake records
        # what the router asked it to fold and claims nothing, which is the
        # exactly-no-badges degradation a repository without the stats
        # variant is contracted to produce.
        self.stats_deltas.extend(deltas)
        return self.commit_turn(record, expected_version, receipt,
                                audit_events, deadline=deadline,
                                play=play,
                                retire_board=retire_board), {}

    def write_audit(self, event) -> None:
        self.audits.append(event)

    def clear_deadline(self, game_id: str) -> None:
        self.deadlines_cleared += 1
        self.deadline = None

    # --- the tick's surface -------------------------------------------------

    def channel_of(self, game_id: str) -> str | None:
        return "C1"

    def games_with_due_deadlines(self, now: str) -> tuple[GameRecord, ...]:
        # Deliberately WIDER than Postgres's `now`-filtered query: this hands the
        # game to `pacing.scan_due` whenever a deadline row exists and lets the
        # PRODUCTION classifier decide due-ness. A fake that pre-filtered would
        # be deciding the thing under test.
        if self.stale_scan is not None:
            return (self.stale_scan[0],)
        return (self.record,) if self.deadline is not None else ()

    def load_deadline(self, game_id: str) -> Deadline | None:
        return self.stale_scan[1] if self.stale_scan is not None else self.deadline

    def upsert_deadline(self, deadline: Deadline) -> None:
        self.deadline = deadline

    def bump_reminder(self, deadline: Deadline) -> bool:
        # Mirrors the real store's UPDATE: version-matched AND an exclusive
        # slot claim (the stored count must still be one behind the bump), so
        # a bump built from a superseded scan — or a second claimer of the
        # same slot — writes nothing and says so.
        current = self.stale_scan[1] if self.stale_scan is not None else self.deadline
        if current is None or current.game_version != deadline.game_version \
                or current.reminders_sent != deadline.reminders_sent - 1:
            return False
        if self.stale_scan is None:
            self.deadline = deadline
        return True


def _command(verb: str, actor: str, **args: str) -> GameCommand:
    return GameCommand(game_id="G1", channel_id="C1", actor_id=actor, verb=verb,
                       args=args, event_id=f"E-{verb}-{actor}", platform="slack")


def _completed_round(finish_order: tuple[int, ...],
                     variant: str = "great-dalmuti") -> dict[str, object]:
    """A four-seat state one play from ending round one with `finish_order`.

    Seats other than the last two are already out; the current seat plays its
    final card, which ends the round and hands `route()` a round boundary — the
    real path a revolution window opens on.
    """
    out_already = list(finish_order[:-2])
    penultimate, last = finish_order[-2], finish_order[-1]
    hands = {str(seat): {} for seat in range(4)}
    hands[str(penultimate)] = {"5": 1}
    hands[str(last)] = {"9": 2}
    return {
        "variant": variant,
        "seats": list(PLAYERS),
        "hands": hands,
        "trick_state": "trick_open",
        "current_seat": penultimate,
        "consecutive_passes": 0,
        "seats_holding_cards": [penultimate, last],
        "last_seat_to_play": None,
        "finish_order": out_already,
        "pile": {"is_open": True, "rank": 0, "count": 0, "played_by_seat": -1},
        "roles": [],
        "host_seat": 0,
        "round_limit": 4,
        "round_number": 1,
        "standings": [],
    }


def _advance_into_a_dealt_round(finish_order: tuple[int, ...],
                                variant: str = "great-dalmuti",
                                seed: int | None = REVOLUTION_SEED
                                ) -> tuple[FakeRepo, c.Dispatch]:
    """Drive a real round boundary through `route()` and return the committed
    next round. The round-ending play is an ordinary routed `play`."""
    repo = FakeRepo(_completed_round(finish_order, variant),
                    Variant(variant), seed)
    c.bind_repository(repo)  # type: ignore[arg-type]
    penultimate = finish_order[-2]
    dispatch = c.route(_command("play", PLAYERS[penultimate],
                                seat=str(penultimate), rank="5", count="1"),
                       now="2026-07-28T00:00:00Z")
    assert dispatch.denial is None, dispatch.denial
    return repo, dispatch


def _window_open_state(finish_order: tuple[int, ...],
                       seed: int = REVOLUTION_SEED) -> dict[str, object]:
    """A next-round state with the declaration window open, built by the
    production dealer rather than by hand.

    `seed` selects the holder's RANK (see the seed constants above), so the
    ordinary-revolution fixture must pass its own rather than reuse the
    greater-revolution default.
    """
    dealt = g.deal_next_round({
        "variant": "great-dalmuti",
        "seats": list(PLAYERS),
        "finish_order": list(finish_order),
        "round_number": 1,
        "host_seat": 0,
        "round_limit": 4,
        "standings": [],
        "lesser_roles": True,
    }, Random(seed))
    assert g.revolution_window_is_open(dealt), (
        "the pinned seed no longer deals a qualifying hand; this suite's "
        "premise is gone — pick a seed whose deal gives one seat both Jesters"
    )
    return dealt


# --- the verb exists at all -------------------------------------------------

def test_the_declaration_verbs_are_routable_and_seat_gated() -> None:
    """GD-023's choice is reachable: both halves of it resolve to a handler,
    and each requires a seated player — a channel bystander has no standing to
    cancel the table's taxation (req~sec.access-control~1). The engine refuses
    on state grounds separately (see the refusal tests below), the same
    division of labour `claim_host` documents."""
    for verb in ("declare_revolution", "decline_revolution"):
        handler = c.resolve_handler(verb)
        assert handler is not None, f"{verb!r} must be routable"
        assert handler.required_role is c.Role.SEATED_PLAYER, (
            f"{verb!r} must be gated to a seated player"
        )


# --- the window opens, privately ------------------------------------------

def test_a_qualifying_deal_opens_the_window_and_defers_taxation() -> None:
    """GD-025a: the holder declares "immediately after the deal and before
    taxation begins", so the round boundary must STOP after dealing when a
    hand qualifies. The committed round carries the untaxed deal, no seat to
    act, and the window naming the holder.

    Taxation being deferred is the load-bearing half: GD-025a also rules out
    "declaring after seeing tax cards", which a round that taxed first would
    have made unavoidable.
    """
    repo, _dispatch = _advance_into_a_dealt_round(GREATER_FINISH_ORDER)
    committed = repo.committed
    assert committed is not None
    state = committed.state

    window = g.revolution_window(state)
    assert window.get("window") == "open", f"no window opened: {window!r}"
    assert window.get("seat") == str(REVOLUTION_SEED_HOLDER)
    holder_hand = state["hands"][str(REVOLUTION_SEED_HOLDER)]  # type: ignore[index]
    assert int(holder_hand[str(JESTER_RANK)]) == 2, (  # type: ignore[index]
        "the window must name a seat that actually holds both Jesters"
    )

    assert state["current_seat"] is None, (
        "no seat may act while the declaration window is open — a seat that "
        "could lead would be playing before taxation resolved"
    )
    # The untaxed deal: every hand is exactly `round.deal`'s output, so no
    # card has moved between a Peon and a Dalmuti yet.
    expected = g.deal_next_round(
        {"variant": "great-dalmuti", "seats": list(PLAYERS),
         "finish_order": list(GREATER_FINISH_ORDER), "round_number": 1,
         "host_seat": 0, "round_limit": 4, "standings": []},
        Random(REVOLUTION_SEED))
    assert state["hands"] == expected["hands"], "taxation must not have run yet"


def test_the_holder_is_prompted_privately_with_both_choices() -> None:
    """GD-023 grants a choice, so the prompt must offer BOTH halves of it — a
    prompt that only offers "declare" makes a permissive rule mandatory.

    It is addressed to the holder alone: which player holds both Jesters is
    hidden information, and a public prompt would publish it to the channel
    (req~q.security~1). Nothing at all is announced to the table while the
    window is open, for the same reason.
    """
    repo, dispatch = _advance_into_a_dealt_round(GREATER_FINISH_ORDER)
    committed = repo.committed
    assert committed is not None
    holder = PLAYERS[REVOLUTION_SEED_HOLDER]

    prompts = [v for v in dispatch.views
               if v.surface is Surface.TURN_PROMPT]
    assert [v.audience_id for v in prompts] == [holder], (
        f"exactly one private prompt, to the holder; got "
        f"{[v.audience_id for v in prompts]}"
    )
    assert presentation.audience_of(prompts[0]) is Audience.PRIVATE

    # And it renders as a real two-choice prompt through the ordinary
    # surface-dispatching renderer the adapters call.
    from dalmuti4.http_api import render_view
    intent = render_view(prompts[0], "C1", committed)
    assert intent.audience is Audience.PRIVATE
    assert intent.recipient_id == holder
    assert set(intent.actions) == {"declare_revolution", "decline_revolution"}, (
        f"the prompt must offer both choices; got {intent.actions!r}"
    )
    # Every control carries a human label (req~ux.accessibility~1) — never the
    # bare machine token.
    plain = presentation.as_plain_text(intent)
    for token in intent.actions:
        assert token not in plain.split("- ")[1:], (
            f"{token!r} reached the accessible rendering unlabelled"
        )

    announcements = [v for v in dispatch.views
                     if v.surface is Surface.ANNOUNCEMENT]
    assert not any(v.text and "revolution" in v.text.lower()
                   for v in announcements), (
        "a pending window must not be announced — it would publish that a "
        "player holds both Jesters"
    )


# --- declaring ------------------------------------------------------------

def test_a_greater_peons_declaration_makes_the_former_greater_peon_lead() -> None:
    """GD-024 + GD-026, end to end through `route()`.

    GD-024: a declaration by specifically the Greater Peon reverses the whole
    social order for the deal. GD-026: "The Greater Dalmuti leads the first
    trick of every deal… (After a greater revolution, this is the player who
    was the Greater Peon before the reversal — see GD-024.)"

    Reversing the hierarchy tuple does not by itself move the leader —
    `current_seat` is what production reads — so this asserts the SEAT THAT
    LEADS is the one that was the Greater Peon, and that the persisted `roles`
    the board renders from carry the reversed order too.
    """
    state = _window_open_state(GREATER_FINISH_ORDER)
    before = {int(r["seat_index"]): int(r["rank_in_hierarchy"])
              for r in state["roles"]}  # type: ignore[union-attr,index]
    greater_peon = max(before, key=lambda seat: before[seat])
    greater_dalmuti = min(before, key=lambda seat: before[seat])
    assert greater_peon == REVOLUTION_SEED_HOLDER, (
        "this fixture's premise: the Jester holder IS the Greater Peon"
    )

    repo = FakeRepo(state, Variant.GREAT_DALMUTI)
    c.bind_repository(repo)  # type: ignore[arg-type]
    dispatch = c.route(_command("declare_revolution", PLAYERS[greater_peon]),
                       now="2026-07-28T00:00:00Z")

    assert dispatch.denial is None, dispatch.denial
    committed = repo.committed
    assert committed is not None
    after = committed.state

    assert after["current_seat"] == greater_peon, (
        f"GD-026: after a greater revolution the former Greater Peon (seat "
        f"{greater_peon}) leads the first trick; got seat "
        f"{after['current_seat']}"
    )
    ranks = {int(r["seat_index"]): int(r["rank_in_hierarchy"])
             for r in after["roles"]}  # type: ignore[union-attr,index]
    assert ranks[greater_peon] == 0 and ranks[greater_dalmuti] == max(
        ranks.values()), (
        "GD-024: every player exchanges places with their opposite, so the "
        "persisted hierarchy the board renders must be reversed too"
    )
    names = {int(r["seat_index"]): str(r["role_name"])
             for r in after["roles"]}  # type: ignore[union-attr,index]
    assert names[greater_peon] == "Greater Dalmuti", (
        "the former Greater Peon BECOMES the Greater Dalmuti"
    )

    # Taxation is cancelled, not merely postponed (GD-023): the hands are the
    # untaxed deal, unchanged.
    assert after["hands"] == state["hands"], (
        "GD-023: a revolution cancels taxation entirely — no cards change "
        "hands between any Peon and any Dalmuti"
    )
    assert g.revolution_window(after).get("window") == "declared"

    # The table is told: a cancelled exchange and a reversed order affect
    # everyone, so it cannot be a private outcome.
    said = [v.text for v in dispatch.views
            if v.surface is Surface.ANNOUNCEMENT and v.text]
    assert any("revolution" in text.lower() for text in said), (
        f"a declared revolution must be announced publicly; got {said!r}"
    )


def test_an_ordinary_declaration_cancels_taxation_without_moving_the_lead() -> None:
    """GD-023 in full: "A revolution does not change seating, roles, or who
    leads." Only the Greater Peon's declaration escalates (GD-024), so a
    declaration by anyone else must cancel taxation and change nothing else —
    the Greater Dalmuti still leads (GD-026)."""
    state = _window_open_state(ORDINARY_FINISH_ORDER,
                               seed=ORDINARY_REVOLUTION_SEED)
    ranks_before = {int(r["seat_index"]): int(r["rank_in_hierarchy"])
                    for r in state["roles"]}  # type: ignore[union-attr,index]
    greater_dalmuti = min(ranks_before, key=lambda s: ranks_before[s])
    assert ranks_before[REVOLUTION_SEED_HOLDER] != max(ranks_before.values()), (
        "this fixture's premise: the Jester holder is NOT the Greater Peon"
    )

    repo = FakeRepo(state, Variant.GREAT_DALMUTI)
    c.bind_repository(repo)  # type: ignore[arg-type]
    dispatch = c.route(
        _command("declare_revolution", PLAYERS[REVOLUTION_SEED_HOLDER]),
        now="2026-07-28T00:00:00Z")

    assert dispatch.denial is None, dispatch.denial
    committed = repo.committed
    assert committed is not None
    after = committed.state
    assert after["current_seat"] == greater_dalmuti, (
        "GD-023 withholds GD-024's reversal, so GD-026's ordinary leader — "
        "the Greater Dalmuti — still leads"
    )
    assert after["roles"] == state["roles"], (
        "GD-023: a revolution does not change seating or roles"
    )
    assert after["hands"] == state["hands"], "taxation is cancelled (GD-023)"


def test_a_routed_declaration_folds_the_revolution_badges() -> None:
    """The revolution counters reach the fold through the real route: the
    wiring reads the engine's announcement strings, so a rewording there
    breaks the badges one step removed from anything that pins them — this is
    the pin (2026-08-22 audit)."""
    state = _window_open_state(ORDINARY_FINISH_ORDER,
                               seed=ORDINARY_REVOLUTION_SEED)
    holder = PLAYERS[REVOLUTION_SEED_HOLDER]
    repo = FakeRepo(state, Variant.GREAT_DALMUTI)
    c.bind_repository(repo)  # type: ignore[arg-type]
    dispatch = c.route(_command("declare_revolution", holder),
                       now="2026-07-28T00:00:00Z")

    assert dispatch.denial is None, dispatch.denial
    declarer = next(d for d in repo.stats_deltas if d.player_id == holder)
    assert declarer.adds["revolutions"] == 1
    assert "greater_revolutions" not in declarer.adds, (
        "this fixture's holder is NOT the Greater Peon, so GD-024 withholds "
        "the greater flag")
    owed = [PLAYERS[int(r["seat_index"])] for r in state["roles"]
            if int(r["tax_cards"]) > 0 and PLAYERS[int(r["seat_index"])] != holder]
    assert owed, "this fixture's premise: somebody other than the declarer " \
                "is owed tribute for the cancellation to credit"
    for player in owed:
        cancelled = next(d for d in repo.stats_deltas if d.player_id == player)
        assert cancelled.adds["tribute_cancelled"] == 1, player


# --- refusals -------------------------------------------------------------

def test_a_player_without_both_jesters_cannot_declare() -> None:
    """GD-023 grants the choice only to the player DEALT both Jesters. Another
    seated player asking is refused, and told why."""
    state = _window_open_state(GREATER_FINISH_ORDER)
    impostor = next(seat for seat in range(4)
                    if seat != REVOLUTION_SEED_HOLDER)
    repo = FakeRepo(state, Variant.GREAT_DALMUTI)
    c.bind_repository(repo)  # type: ignore[arg-type]
    dispatch = c.route(_command("declare_revolution", PLAYERS[impostor]),
                       now="2026-07-28T00:00:00Z")

    assert dispatch.denial is not None, "a non-holder must be refused"
    assert "jester" in dispatch.denial.lower(), (
        f"the refusal must name why; got {dispatch.denial!r}"
    )
    assert repo.committed is None, "a refused declaration commits nothing"


def test_a_non_seated_actor_cannot_declare() -> None:
    """Authorization, not merely state: a channel member with no seat is
    refused before the engine is consulted at all
    (req~sec.access-control~1)."""
    state = _window_open_state(GREATER_FINISH_ORDER)
    repo = FakeRepo(state, Variant.GREAT_DALMUTI)
    c.bind_repository(repo)  # type: ignore[arg-type]
    dispatch = c.route(_command("declare_revolution", "lurker"),
                       now="2026-07-28T00:00:00Z")

    assert dispatch.denial is not None
    assert "seated player" in dispatch.denial, (
        f"the denial must name the required role; got {dispatch.denial!r}"
    )
    assert repo.committed is None
    assert any(getattr(a, "outcome", None) == "denied" for a in repo.audits), (
        "every denial is audited"
    )


def test_a_declaration_after_taxation_has_begun_is_refused() -> None:
    """GD-025a fixes the window "immediately after the deal and before
    taxation begins". Once taxation has run the window is gone, so the same
    verb from the same holder must be refused rather than retroactively
    unwinding an exchange the table has already seen."""
    dealt = _window_open_state(GREATER_FINISH_ORDER)
    taxed = g.settle_taxation(dealt)
    assert taxed["hands"] != dealt["hands"], (
        "premise: taxation actually moved cards in this fixture"
    )

    repo = FakeRepo(taxed, Variant.GREAT_DALMUTI)
    c.bind_repository(repo)  # type: ignore[arg-type]
    dispatch = c.route(
        _command("declare_revolution", PLAYERS[REVOLUTION_SEED_HOLDER]),
        now="2026-07-28T00:00:00Z")

    assert dispatch.denial is not None, (
        "GD-025a: no declaring after taxation has begun"
    )
    assert "window" in dispatch.denial.lower()
    assert repo.committed is None


def test_declining_is_final_for_the_deal() -> None:
    """GD-025a: "declining is final for that deal (no declaring after seeing
    tax cards)." A decline resolves the window by running the exchange, and a
    second thought afterwards is refused — the holder has by then seen their
    tax cards, which is exactly what the ruling forecloses."""
    state = _window_open_state(GREATER_FINISH_ORDER)
    holder = PLAYERS[REVOLUTION_SEED_HOLDER]

    repo = FakeRepo(state, Variant.GREAT_DALMUTI)
    c.bind_repository(repo)  # type: ignore[arg-type]
    declined = c.route(_command("decline_revolution", holder),
                       now="2026-07-28T00:00:00Z")
    assert declined.denial is None, declined.denial
    committed = repo.committed
    assert committed is not None
    assert g.revolution_window(committed.state).get("window") == "declined", (
        "declining must be recorded EXPLICITLY, not inferred from absence"
    )
    assert committed.state["hands"] != state["hands"], (
        "GD-017: the exchange is mandatory once the revolution is declined"
    )
    assert committed.state["current_seat"] is not None, (
        "play opens once the window resolves"
    )

    # Second thoughts, same deal, same holder.
    repo2 = FakeRepo(committed.state, Variant.GREAT_DALMUTI)
    c.bind_repository(repo2)  # type: ignore[arg-type]
    again = c.route(_command("declare_revolution", holder),
                    now="2026-07-28T00:00:01Z")
    assert again.denial is not None, "GD-025a: declining is FINAL for the deal"
    assert repo2.committed is None


def test_no_seat_may_play_while_the_window_is_open() -> None:
    """The window is only meaningful if it actually holds the table: a seat
    that could lead would be playing cards before taxation resolved, which
    GD-025a's ordering forbids. Deny-by-default does the work — the dealt
    round names no current seat, so `play` fails authorization."""
    state = _window_open_state(GREATER_FINISH_ORDER)
    repo = FakeRepo(state, Variant.GREAT_DALMUTI)
    c.bind_repository(repo)  # type: ignore[arg-type]
    dispatch = c.route(_command("play", PLAYERS[0], seat="0", rank="9",
                                count="1"),
                       now="2026-07-28T00:00:00Z")
    assert dispatch.denial is not None, "play must be refused mid-window"
    assert repo.committed is None


def test_cancelling_mid_window_stops_prompting_the_holder() -> None:
    """A game cancelled while the window is open must not keep asking. The
    prompt is gated on the COMMITTED status, so an ended game re-issues nothing
    — asking for a decision nothing can apply is worse than asking nothing."""
    state = dict(_window_open_state(GREATER_FINISH_ORDER))
    state["lobby_state"] = "started"
    repo = FakeRepo(state, Variant.GREAT_DALMUTI)
    c.bind_repository(repo)  # type: ignore[arg-type]
    dispatch = c.route(_command("cancel", PLAYERS[0]),
                       now="2026-07-28T00:00:00Z")

    assert dispatch.denial is None, dispatch.denial
    committed = repo.committed
    assert committed is not None and committed.status == "cancelled"
    assert g.revolution_window_is_open(committed.state), (
        "premise: the cancel did not itself resolve the window"
    )
    assert not [v for v in dispatch.views if v.surface is Surface.TURN_PROMPT], (
        "a cancelled game must issue no declaration prompt"
    )


def test_round_one_offers_no_revolution_and_refuses_the_verb() -> None:
    """Round one has no hierarchy and no taxation (this engine seats by join
    order — decisions.md D-013), so GD-023's revolution has nothing to do
    there: there is no exchange to cancel and no order to reverse (GD-024).
    Offering the choice would be offering a no-op that only stalls the table,
    so no window is opened and the verb is refused."""
    started = {"variant": "great-dalmuti", "seats": list(PLAYERS),
               "host_seat": 0, "round_limit": 4, "lobby_state": "started"}
    round_one = g.deal_new_game(started, Random(REVOLUTION_SEED))
    assert g.revolution_window(round_one) == {}, (
        "round one must open no declaration window"
    )
    assert round_one["current_seat"] in range(len(PLAYERS)), (
        "round one's lead is a random valid seat (D-031)")

    repo = FakeRepo(round_one, Variant.GREAT_DALMUTI)
    c.bind_repository(repo)  # type: ignore[arg-type]
    dispatch = c.route(
        _command("declare_revolution", PLAYERS[REVOLUTION_SEED_HOLDER]),
        now="2026-07-28T00:00:00Z")
    assert dispatch.denial is not None
    assert repo.committed is None


def test_the_president_variant_never_opens_a_window() -> None:
    """decisions.md D-008: revolution is a Great-Dalmuti-only mechanic in this
    baseline. `detect_revolution` is False for every President hand, so no deal
    of that variant can open a window — no player is ever offered the choice,
    and the verb has nothing to accept."""
    repo, dispatch = _advance_into_a_dealt_round(
        GREATER_FINISH_ORDER, variant="president", seed=REVOLUTION_SEED)
    committed = repo.committed
    assert committed is not None
    assert g.revolution_window(committed.state) == {}, (
        "D-008: a President deal must never open a revolution window"
    )
    assert committed.state["current_seat"] is not None, (
        "the President round taxes and opens play in one step, as before"
    )
    # Hoisted out of the comprehension below, where it used to sit as a third
    # filter clause that did not depend on `v`. As a filter clause it is a loop
    # invariant: the day a deal opens play ON the seed holder it empties the
    # comprehension by itself, and the assertion passes having inspected no
    # view at all. As a premise it fails loudly instead. It holds today —
    # Random(17) deals President with seat 2 on lead — but nothing pins that, and
    # the assertion below is only meaningful while it does.
    assert committed.state["current_seat"] != REVOLUTION_SEED_HOLDER, (
        "premise: the President deal opens play on a seat other than the seed "
        "holder, so a turn prompt addressed to the holder could only be a "
        "revolution prompt"
    )
    assert not [v for v in dispatch.views
                if v.surface is Surface.TURN_PROMPT
                and v.audience_id == PLAYERS[REVOLUTION_SEED_HOLDER]], (
        "no revolution prompt is offered for a variant with no revolution"
    )

    repo2 = FakeRepo(committed.state, Variant.PRESIDENT)
    c.bind_repository(repo2)  # type: ignore[arg-type]
    refused = c.route(
        _command("declare_revolution", PLAYERS[REVOLUTION_SEED_HOLDER]),
        now="2026-07-28T00:00:00Z")
    assert refused.denial is not None, "D-008: nothing to declare in President"
    assert repo2.committed is None


# --- the UNANSWERED window: the stall path ----------------------------------
# req~dom.dalmuti4.stall-handling~1. Everything below enters at
# `Scheduler.tick_once` — the same entry point the live daemon's `_loop` calls —
# and never at `pacing.classify_due_action`. Entering at the classifier would
# have passed against the gap this closes: the classifier was reachable all
# along, and the reason an unanswered window sat forever was that no DEADLINE
# was ever written for it, so no tick reached the classifier at all.

# `_advance_into_a_dealt_round` routes its round-ending play at this instant, so
# the deadline that commit writes is 24h (reminder) and 48h (stall) past it.
BOUNDARY_NOW = "2026-07-28T00:00:00Z"
BEFORE_REMINDER = "2026-07-28T23:59:59Z"
AFTER_REMINDER = "2026-07-29T00:00:01Z"
BEFORE_STALL = "2026-07-29T23:59:59Z"
AFTER_STALL = "2026-07-30T00:00:01Z"


def _paused_round_with_its_deadline(
        finish_order: tuple[int, ...] = GREATER_FINISH_ORDER) -> FakeRepo:
    """A committed, PAUSED round together with the pacing deadline `route()`
    wrote in the same commit.

    Both halves are production output: the state from a real routed round
    boundary, the deadline from that commit's own `deadline=` argument. The
    assertion below is the load-bearing one — a router that writes no deadline
    for a paused round leaves nothing for any tick to find, which is exactly the
    gap this section closes.
    """
    repo, _dispatch = _advance_into_a_dealt_round(finish_order)
    assert repo.committed is not None
    assert g.revolution_window_is_open(repo.committed.state), (
        "premise: the pinned seed's deal paused this round at the window"
    )
    assert repo.deadline is not None, (
        "route() must write a pacing deadline for a round paused at the "
        "declaration window; without one no scheduler tick ever fires for it "
        "and an unanswered window waits forever"
    )
    return repo


def _tick(repo: FakeRepo, now: str) -> tuple[list, list]:
    """Run one real tick against `repo`, collecting what it delivered.

    Returns (views delivered to the channel, reminders delivered as
    (record, seat)).
    """
    delivered: list = []
    reminded: list = []
    sched = pacing.Scheduler(
        repo.config, repo=repo,  # type: ignore[arg-type]
        reminder_sink=lambda record, seat: reminded.append((record, seat)),
        view_sink=lambda views, channel: delivered.extend(views))
    c.bind_repository(repo)  # type: ignore[arg-type]
    sched.tick_once(now)
    return delivered, reminded


def test_a_paused_round_is_given_a_deadline_naming_the_holder() -> None:
    """The window's deadline names the seat whose ANSWER is owed.

    `Deadline.awaiting_seat` carries "the seat the game is waiting on", which for
    a paused round is the holder rather than a seat holding the turn — there is
    no seat holding the turn. Gating the write on `current_seat is not None`
    alone (as it once was) wrote no deadline at all here, so nothing downstream
    could fire however correct it was.
    """
    repo = _paused_round_with_its_deadline()
    deadline = repo.deadline
    assert deadline is not None
    assert repo.committed is not None
    assert repo.committed.state["current_seat"] is None, (
        "premise: no seat holds the turn, so awaiting_seat cannot mean that"
    )
    assert deadline.awaiting_seat == REVOLUTION_SEED_HOLDER, (
        f"the deadline must name the holder; got {deadline.awaiting_seat!r}"
    )
    assert deadline.game_version == repo.committed.version, (
        "the deadline keys the version actually committed, so the stall "
        "event_id names the state that is genuinely waiting"
    )


def test_an_unanswered_window_is_declined_by_the_tick() -> None:
    """The main event: a holder who never answers gets GD-023's own default.

    GD-023 grants a choice a qualifying player "may, but is not required to"
    take, so NOT answering IS declining — the timeout takes no discretionary
    action on anyone's behalf. Past the stall threshold the tick applies that
    decline, `settle_taxation` runs the mandatory exchange (GD-017), and play
    opens with `hierarchy[0]` leading (GD-026).
    """
    repo = _paused_round_with_its_deadline()
    paused = repo.committed
    assert paused is not None
    untaxed_hands = dict(paused.state["hands"])  # type: ignore[arg-type]

    _tick(repo, AFTER_STALL)

    settled = repo.committed
    assert settled is not None
    assert settled.version == paused.version + 1, (
        "the tick must commit exactly one further version"
    )
    assert g.revolution_window(settled.state).get("window") == "declined", (
        "an unanswered window resolves to DECLINED and is recorded as such, "
        "so a later declaration can be refused against a fact"
    )
    assert settled.state["hands"] != untaxed_hands, (
        "GD-017: the exchange the window deferred is mandatory once declined"
    )
    assert settled.state["current_seat"] == GREATER_FINISH_ORDER[0], (
        "GD-026: the top role leads once the window resolves"
    )
    assert paused.state["roles"] == settled.state["roles"], (
        "a DECLINE reverses nothing — GD-024's reversal belongs to a declared "
        "greater revolution only"
    )


def test_the_tick_never_declares_for_the_holder() -> None:
    """Auto-DECLARING would be a rules invention, not a default.

    GD-023's revolution is optional, so the system may resolve the window by
    taking the option away (declining) but never by exercising it. This pins the
    direction: the routed verb is the decline, and none of GD-024's reversal
    happens.
    """
    repo = _paused_round_with_its_deadline()
    paused = repo.committed
    assert paused is not None
    holder_is_greater_peon = GREATER_FINISH_ORDER[-1] == REVOLUTION_SEED_HOLDER
    assert holder_is_greater_peon, (
        "premise: this finish order makes a DECLARATION a greater revolution, "
        "so an auto-declare would visibly reverse the order"
    )

    _tick(repo, AFTER_STALL)

    settled = repo.committed
    assert settled is not None
    verbs = [getattr(a, "detail", {}).get("verb") for a in repo.audits]
    assert "decline_revolution" in verbs, f"audits: {verbs}"
    assert "declare_revolution" not in verbs, (
        "the stall handler must never call a revolution for the holder"
    )
    assert g.revolution_window(settled.state).get("window") != "declared"
    assert settled.state["current_seat"] != REVOLUTION_SEED_HOLDER, (
        "GD-024's reversal would have made the former Greater Peon lead; a "
        "decline must leave the dealt hierarchy alone"
    )


def test_the_tick_declines_through_the_router_not_a_back_door() -> None:
    """The auto-decline is the SAME verb a human types, routed the same way.

    `decline_revolution` is a player-facing handler (not an internal verb like
    `auto_pass`), and the tick submits it with the holder's own actor_id, so it
    passes `authorize`'s SEATED_PLAYER check and the engine's window/seat checks
    exactly as a click would. Evidence, not assertion by comment: the accepted
    audit names the verb and the holder, and the commit carries a receipt under
    the stall idempotency key.
    """
    repo = _paused_round_with_its_deadline()
    holder = PLAYERS[REVOLUTION_SEED_HOLDER]
    stall_version = repo.deadline.game_version  # type: ignore[union-attr]

    _tick(repo, AFTER_STALL)

    accepted = [a for a in repo.audits
                if getattr(a, "event", "") == "command.accepted"
                and getattr(a, "detail", {}).get("verb") == "decline_revolution"]
    assert len(accepted) == 1, f"audits: {repo.audits}"
    assert accepted[0].actor_id == holder, (
        "the synthetic command acts AS the holder, which is what makes "
        "authorization real rather than bypassed"
    )
    assert c.resolve_handler("decline_revolution") is not None, (
        "the verb the tick routes is a genuine handler, so nothing about this "
        "path is privileged"
    )
    assert ("system", f"G1:{stall_version}:stall") in repo.receipts, (
        "the commit records the stall idempotency key (D-010), so a redelivery "
        "replays rather than re-applies"
    )


def test_two_overlapping_ticks_decline_once() -> None:
    """req~dom.dalmuti4.scheduler~1: overlapping ticks produce one action.

    `tick_once` SCANS the game and its deadline together, so a tick that started
    before another one committed classifies against both as they were — an open
    window and the deadline keyed to that version — while everything it does
    afterwards (`route()`'s own load, the announce step's re-read) still sees the
    live, already-settled row. `stale_scan` models exactly that split; a fake
    that answered the scan and the later loads from one field would let a
    double-announcement pass unnoticed.

    The second tick builds the same stall event_id, finds the receipt the first
    apply wrote, and applies nothing: the same short-circuit `auto_pass` relies
    on, working for the same reason (the auto-action is ROUTED, so it inherits
    the router's idempotency instead of needing its own).
    """
    repo = _paused_round_with_its_deadline()
    paused, stale = repo.committed, repo.deadline
    first, _reminded = _tick(repo, AFTER_STALL)
    once = repo.committed
    assert once is not None and once is not paused
    assert len([v for v in first if v.surface is Surface.ANNOUNCEMENT]) == 1

    assert paused is not None and stale is not None
    repo.stale_scan = (paused, stale)  # the overlapping tick's snapshot
    second, _again = _tick(repo, AFTER_STALL)

    assert repo.committed is once, (
        "a re-tick at the same game_version must commit nothing further, and "
        "must not run the exchange a second time"
    )
    assert not second, (
        f"the replayed tick must deliver NOTHING — announcing again would tell "
        f"the table twice that the system acted, which is what makes "
        f"'announce follows a committed apply' true rather than aspirational; "
        f"got {[(v.surface, v.text) for v in second]}"
    )


def test_a_paused_round_is_not_escalated_to_the_host() -> None:
    """The trap: a paused round still carries `trick_state == "trick_open"`.

    `deal_next_round` stamps an open pile and an open trick, so a classifier
    that reached its trick branches first would read the pause as a stalled LEAD
    and escalate to the host — unsetting `host_seat` and CLEARING the deadline,
    after which nothing would ever resolve the window at all. The window must be
    classified before the trick state.
    """
    repo = _paused_round_with_its_deadline()
    paused = repo.committed
    assert paused is not None
    assert paused.state["trick_state"] == "trick_open", (
        "premise: the pause looks exactly like a stalled lead to a classifier "
        "that checks trick_state first"
    )
    host_before = paused.state["host_seat"]

    _tick(repo, AFTER_STALL)

    settled = repo.committed
    assert settled is not None
    assert settled.state["host_seat"] == host_before, (
        "an unanswered window is resolvable, so it must NOT escalate"
    )
    assert repo.deadlines_cleared == 0, (
        "escalation clears the deadline; a cleared deadline over an open "
        "window is a permanently stalled table"
    )
    assert not g.revolution_window_is_open(settled.state), (
        "the tick must actually RESOLVE the window, not merely avoid escalating"
    )


def test_the_auto_decline_is_announced_without_naming_the_holder() -> None:
    """req~dom.dalmuti4.stall-handling~1 requires each auto-action be announced
    publicly; req~q.security~1 forbids publishing who held both Jesters.

    Both hold at once: the announcement says the system resolved the window and
    who leads, and names no seat as the one that was owed the answer. A HUMAN
    decline stays silent (play just begins) — the announcement belongs to the
    SYSTEM acting, not to the decline.
    """
    repo = _paused_round_with_its_deadline()
    holder = PLAYERS[REVOLUTION_SEED_HOLDER]
    leader = PLAYERS[GREATER_FINISH_ORDER[0]]
    assert leader != holder, (
        "premise: this finish order puts the holder at the BOTTOM, so naming "
        "the leader cannot accidentally name the holder"
    )

    delivered, _reminded = _tick(repo, AFTER_STALL)

    announcements = [v for v in delivered if v.surface is Surface.ANNOUNCEMENT]
    assert len(announcements) == 1, (
        f"exactly one public announcement; got "
        f"{[(v.surface, v.text) for v in delivered]}"
    )
    text = announcements[0].text or ""
    assert text, "the announcement must carry its OWN text, not a bare board"
    assert leader in text, f"the table needs told who leads; {text!r}"
    assert holder not in text, (
        f"naming the holder publishes who was dealt both Jesters; {text!r}"
    )
    assert "jester" not in text.lower(), f"no card is ever named publicly; {text!r}"
    assert presentation.audience_of(announcements[0]) is Audience.PUBLIC


def test_a_reminder_re_prompts_the_holder_with_the_declaration() -> None:
    """Before the stall threshold, the window gets REMINDERS, not a decline.

    Widening `awaiting_seat` to the holder is what makes this work at all, and
    it works correctly: the reminder's TURN_PROMPT for a seat whose window is
    open renders the DECLARATION prompt, so the nudge re-issues the choice
    rather than offering plays that do not exist yet. TURN_PROMPT is
    unconditionally PRIVATE, so no reminder can leak the holder either.
    """
    repo = _paused_round_with_its_deadline()
    paused = repo.committed
    assert paused is not None

    delivered, reminded = _tick(repo, AFTER_REMINDER)

    assert repo.committed is paused, "a reminder commits no state"
    assert [seat for _record, seat in reminded] == [REVOLUTION_SEED_HOLDER], (
        f"the nudge goes to the holder; got {reminded!r}"
    )
    assert not delivered, "a reminder posts nothing to the channel"

    # The real render tail: what the holder is actually re-sent.
    record, seat = reminded[0]
    views = pacing.notify_turn(record, seat)
    assert len(views) == 1 and views[0].surface is Surface.TURN_PROMPT
    assert presentation.audience_of(views[0]) is Audience.PRIVATE
    intent = http_api.render_view(views[0], "C1", record)
    assert "revolution" in intent.text.lower(), (
        f"the reminder must re-offer the DECLARATION; got {intent.text!r}"
    )


def test_nothing_fires_before_the_stall_threshold() -> None:
    """The window is not resolved early: before the reminder interval the tick
    does nothing at all, and before the stall threshold it only nudges."""
    repo = _paused_round_with_its_deadline()
    paused = repo.committed
    assert paused is not None

    _delivered, reminded = _tick(repo, BEFORE_REMINDER)
    assert repo.committed is paused and not reminded, (
        "no reminder and no auto-action inside the first interval"
    )

    _tick(repo, BEFORE_STALL)
    assert repo.committed is paused, (
        "a reminder is owed here, but the DECLINE must wait for the stall "
        "threshold — the holder still has the choice"
    )
    assert g.revolution_window_is_open(paused.state)


def test_a_deadline_naming_the_wrong_seat_declines_nothing() -> None:
    """The routed path is not a back door, proved by making it fail.

    A deadline naming a seat other than the holder produces a command the ENGINE
    refuses ("not yours to call") — nothing is committed and the window stays
    open. A scheduler that wrote `revolution` and `hands` directly would have
    happily settled the deal on the wrong player's behalf.
    """
    repo = _paused_round_with_its_deadline()
    paused = repo.committed
    assert paused is not None
    other = (REVOLUTION_SEED_HOLDER + 1) % len(PLAYERS)
    repo.deadline = replace(repo.deadline, awaiting_seat=other)  # type: ignore[arg-type]

    _tick(repo, AFTER_STALL)

    assert repo.committed is paused, "nothing may be committed for a non-holder"
    assert g.revolution_window_is_open(paused.state), "the window stays open"
    assert [a for a in repo.audits if getattr(a, "event", "") == "play.rejected"], (
        "the refusal is audited, so a misaddressed auto-action is visible "
        "rather than silent"
    )


def test_the_auto_decline_is_counted_as_an_auto_action() -> None:
    """req~ops.observability~1's `auto_actions_taken` counts every action the
    system took for a player, so it must count this one.

    A HUMAN decline must NOT advance it — the counter would then measure
    declines rather than auto-actions. Both halves are asserted, because the
    auto-decline routes the same verb as the human one and only the platform
    marker tells them apart.
    """
    from dalmuti4 import telemetry

    telemetry.reset()
    repo = _paused_round_with_its_deadline()
    _tick(repo, AFTER_STALL)
    assert telemetry.snapshot().auto_actions_taken == 1, (
        "the stall handler's decline is an auto-action and must be counted"
    )

    telemetry.reset()
    human = FakeRepo(_window_open_state(GREATER_FINISH_ORDER),
                     Variant.GREAT_DALMUTI)
    c.bind_repository(human)  # type: ignore[arg-type]
    dispatch = c.route(_command("decline_revolution",
                                PLAYERS[REVOLUTION_SEED_HOLDER]),
                       now=BOUNDARY_NOW)
    assert dispatch.denial is None, dispatch.denial
    assert human.committed is not None, "premise: the human decline applied"
    assert telemetry.snapshot().auto_actions_taken == 0, (
        "a player's own decline is not an auto-action"
    )


def test_a_round_boundary_persists_no_awaiting_taxation_state() -> None:
    """Why `AutoAction.TAXATION_DEFAULT` is not among the actions a stall can be
    classified as.

    Taxation in this build is HEADLESS: `settle_taxation` runs the whole
    exchange inside the committing transaction (`await_returns(chosen={})` takes
    the digest's default for every high seat), so no committed state ever awaits
    a taxation CHOICE. `classify_due_action` used to branch on a `round_state`
    key to spot one; nothing has ever written that key, and this pins why —
    neither the paused nor the settled shape carries it.
    """
    repo = _paused_round_with_its_deadline()
    paused = repo.committed
    assert paused is not None
    assert "round_state" not in paused.state, (
        "a paused round awaits a DECLARATION, not a taxation choice"
    )

    _tick(repo, AFTER_STALL)

    settled = repo.committed
    assert settled is not None
    assert "round_state" not in settled.state, (
        "the exchange ran to completion inside the commit, so nothing is left "
        "awaiting a taxation choice"
    )
    assert settled.state["current_seat"] is not None, (
        "and the settled round awaits a PLAY, which the trick branches classify"
    )


def test_the_auto_decline_on_a_choice_game_is_announced_without_a_leader() -> None:
    """The one decline outcome that seats NO leader still announces.

    In a `taxation-choice` game the system's decline does not settle: it opens
    the choice window (D-023), commits `current_seat=None`, and the emitter's
    leader guard used to return the empty tuple — the channel saw a bare board
    flip and no word that the system had acted, on exactly the auto-action
    req~dom.dalmuti4.stall-handling~1 says must be announced. The leaderless
    text names nobody at all: no leader exists, the holder stays private, and
    no card is ever public.
    """
    state = _completed_round(GREATER_FINISH_ORDER)
    state["taxation_choice"] = True
    repo = FakeRepo(state, Variant("great-dalmuti"), REVOLUTION_SEED)
    c.bind_repository(repo)  # type: ignore[arg-type]
    penultimate = GREATER_FINISH_ORDER[-2]
    boundary = c.route(_command("play", PLAYERS[penultimate],
                                seat=str(penultimate), rank="5", count="1"),
                       now="2026-07-28T00:00:00Z")
    assert boundary.denial is None, boundary.denial
    assert repo.committed is not None
    assert g.revolution_window_is_open(repo.committed.state), (
        "premise: the pinned seed's deal paused this round at the window")
    assert repo.deadline is not None

    delivered, _reminded = _tick(repo, AFTER_STALL)

    committed = repo.committed
    assert g.revolution_window_is_open(committed.state) is False
    assert committed.state.get(g.TAXATION_WINDOW_KEY), (
        "premise: on a choice game the decline opens the taxation window")
    assert committed.state.get("current_seat") is None, (
        "premise: the choice-window commit seats no leader")

    announcements = [v for v in delivered if v.surface is Surface.ANNOUNCEMENT]
    assert len(announcements) == 1, (
        f"the system acted and must say so even with no leader to name; got "
        f"{[(v.surface, v.text) for v in delivered]}")
    text = announcements[0].text or ""
    assert "revolution" in text.lower(), text
    assert "jester" not in text.lower(), f"no card is ever named; {text!r}"
    for player in PLAYERS:
        assert player not in text, (
            f"a leaderless announcement can name no seat at all — naming one "
            f"risks naming the holder; {text!r}")
    assert presentation.audience_of(announcements[0]) is Audience.PUBLIC


def test_a_stale_auto_action_is_refused_when_the_game_has_moved_on() -> None:
    """A scan-to-dispatch race must never pass a seat's FRESH turn.

    The scheduler scans an overdue stall at version N; a human action then
    advances the game before dispatch, and the same seat can legitimately
    hold a NEW turn at version N+1. The stale routed auto-pass carries the
    same game id, an actor who IS the current seat again, and — before the
    version claim — no freshness evidence at all: the receipt key names the
    old version (no receipt exists, nothing was applied), CURRENT_SEAT
    authorization passes, and the old timeout would consume a turn that is
    seconds old. Lives here because FakeRepo is the tick-plus-route fake
    with the stale-scan seam built for exactly this interleaving.
    """
    from dalmuti4 import pacing as pacing_module

    live_trick = {
        "variant": "great-dalmuti",
        "seats": list(PLAYERS),
        "current_seat": 1,
        "trick_state": "trick_live",
        "consecutive_passes": 0,
        "seats_holding_cards": [0, 1, 2, 3],
        "last_seat_to_play": 0,
        "finish_order": [],
        "host_seat": 0,
        "round_limit": 4,
        "round_number": 1,
        "standings": [],
        "pile": {"is_open": False, "rank": 5, "count": 1, "played_by_seat": 0},
        "hands": {"0": {"5": 2}, "1": {"6": 1}, "2": {"2": 1}, "3": {"3": 1}},
    }
    repo = FakeRepo(dict(live_trick), Variant.GREAT_DALMUTI)
    stale_record = repo.record                       # version 1, the scan's read
    stale_deadline = Deadline(
        game_id="G1", game_version=1, awaiting_seat=1,
        reminder_due_at="2026-07-20T00:00:00Z",
        stall_due_at="2026-07-20T00:00:00Z", reminders_sent=2)
    # The human acted between scan and dispatch: the LIVE game sits at
    # version 2 with the SAME seat freshly awaited.
    repo.record = GameRecord("G1", 2, Variant.GREAT_DALMUTI, "active",
                             dict(live_trick))
    repo.deadline = Deadline(
        game_id="G1", game_version=2, awaiting_seat=1,
        reminder_due_at="2026-07-22T00:00:00Z",
        stall_due_at="2026-07-24T00:00:00Z", reminders_sent=0)
    repo.stale_scan = (stale_record, stale_deadline)
    c.bind_repository(repo)  # type: ignore[arg-type]

    delivered: list = []
    sched = pacing_module.Scheduler(
        repo.config, repo=repo,
        view_sink=lambda views, channel: delivered.extend(views))
    work = sched.tick_once("2026-07-21T00:00:00Z")

    assert len(work) == 1
    assert work[0].action is pacing_module.AutoAction.AUTO_PASS, (
        "premise: the stale scan classifies the old stall")
    assert repo.committed is None, (
        "the stale auto-action applied to the ADVANCED game — it consumed a "
        "turn the seat had held for seconds")
    outcomes = [getattr(a, "outcome", "") for a in repo.audits]
    assert "stale_capability" in outcomes, (
        f"the moved table must answer stale_capability; got {outcomes!r}")
    assert not delivered, "a refused auto-action announces nothing"
