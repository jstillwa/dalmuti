"""Milestone harness schedules: live-play scenarios derived from the
manifest's `families` block, each driven through the real command router and
scheduler against real PostgreSQL, reusing `tests/support/game_driver.py`'s
own patterns (the pinned-seed deal, `route()` calls with an injected clock, no
sleeps). Every run writes a run artifact under `decomposition/runs/` in the
same key shape the checker artifacts use (`checker`, `argv`, `exit`,
`codes_fired`, `script_sha256`).

DERIVATION RULE (the contract, not the count): the schedule list is never a
hand-typed literal. Three BASE scenarios (`returning-player`, `reload`,
`long-absence`) always run. On top of those, every family in the manifest's
`families.entries` whose bare id (the "FAM-NN" prefix of its full
`family_id`, e.g. "FAM-02" out of "FAM-02-create-flag-order") is in
`INTERACTION_SHAPED_FAMILIES` gets one schedule per of the first two bases
(`returning-player`, `reload`) — a family's invariant asserted while that base
scenario is in flight. `long-absence` is excluded from the family cross
because it exercises the pacing ladder itself, which is orthogonal to a
family's own invariant. A family is "interaction-shaped" when its invariant
is something a live player-facing flow can exercise (a parsed command, a
settled round, a delivered announcement) rather than a static-analysis
property of the source tree (FAM-01's telemetry counter, FAM-03's redaction
boundary, FAM-04's consumed-field subset) — `INTERACTION_SHAPED_FAMILIES`
names that predicate's answer, so removing or renaming a family in the
manifest changes what this module runs without anyone editing this file.
"""

from __future__ import annotations

import hashlib
import itertools
import json
import os
import sys
from collections.abc import Callable
from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from random import Random

from dalmuti4 import commands as c
from dalmuti4 import pacing
from dalmuti4.contracts import AppConfig, GameCommand, Surface, Variant
from dalmuti4.engine import game as engine_game
from dalmuti4.engine import taxation as tx
from dalmuti4.engine import variants as engine_variants
from dalmuti4.store import Repository, apply_migrations

from . import game_driver

THIS_FILE = Path(__file__).resolve()
REPO_ROOT = THIS_FILE.parents[2]
RUNS_DIR = REPO_ROOT / "decomposition" / "runs"
MIGRATIONS_DIR = REPO_ROOT / "src" / "dalmuti4" / "migrations"
SCRIPT_SHA256 = hashlib.sha256(THIS_FILE.read_bytes()).hexdigest()

INTERACTION_SHAPED_FAMILIES = ("FAM-02", "FAM-05", "FAM-06")

BASE = (
    ("returning-player", "actor absent across one full round then acts"),
    ("reload", "client reloads between prompt and act"),
    ("long-absence", "clock advanced past two reminder deadlines"),
)

_TS_FMT = "%Y-%m-%dT%H:%M:%SZ"


@dataclass(frozen=True)
class Schedule:
    """One milestone run: a name to key its artifact on, the manifest family
    it probes (None for a bare base scenario), and a human-readable
    description of what it drives."""

    name: str
    family: str | None
    desc: str


def _family_key(fam: dict) -> str:
    """The bare "FAM-NN" prefix of a manifest family entry's full id.

    Manifest ids carry a descriptive suffix (e.g. "FAM-02-create-flag-order"
    for the family whose bare id is "FAM-02"); the derivation predicate
    matches on the prefix alone so it reads the same regardless of the suffix
    text.
    """
    parts = str(fam["family_id"]).split("-")
    return "-".join(parts[:2])


def derive_schedules(manifest_path: str | Path) -> list[Schedule]:
    """Every schedule this milestone runs, read fresh from the manifest.

    Never a hand list: see the module docstring for the derivation rule. A
    family added, renamed or removed in `manifest_path` changes this list on
    the next call with no edit here.
    """
    document = json.loads(Path(manifest_path).read_text())
    families = document["families"]["entries"]
    out = [Schedule(name=base_name, family=None, desc=base_desc)
           for base_name, base_desc in BASE]
    for fam in families:
        key = _family_key(fam)
        if key not in INTERACTION_SHAPED_FAMILIES:
            continue
        for base_name, _base_desc in BASE[:2]:
            out.append(Schedule(
                name=f"{key}-{base_name}", family=key,
                desc=f"{fam['invariant']} under {base_name}"))
    return out


# --- shared plumbing: a fresh, isolated Postgres repo per schedule ----------


def _config(**overrides: object) -> AppConfig:
    base: dict[str, object] = dict(
        database_url=os.environ.get(
            "DATABASE_URL", "postgresql://localhost/dalmuti4_test"),
        port=8123, enabled_platforms=("slack",), reminder_interval_hours=24,
        stall_threshold_hours=48, lobby_expiry_days=7,
        scheduler_tick_seconds=300,
    )
    base.update(overrides)
    return AppConfig(**base)  # type: ignore[arg-type]


def _fresh_repo(**config_overrides: object) -> Repository:
    """A connected Repository against a migrated, truncated database.

    Truncated rather than keyed with fresh ids per schedule: every schedule
    runs in complete isolation from the others (and from a prior run of the
    same schedule), the same isolation `tests/conftest.py`'s `postgres`
    fixture gives every gate test.
    """
    config = _config(**config_overrides)
    apply_migrations(config, MIGRATIONS_DIR)
    repo = Repository(config)
    repo.connect()
    repo.truncate_all()
    return repo


def _parse_ts(ts: str) -> datetime:
    return datetime.strptime(ts, _TS_FMT).replace(tzinfo=timezone.utc)


def _format_ts(dt: datetime) -> str:
    return dt.strftime(_TS_FMT)


def _past_stall(deadline: "pacing.Deadline") -> str:
    """One second past `deadline`'s stall threshold — the first instant a tick
    classifies the awaited seat's turn as overdue rather than merely due a
    reminder."""
    return _format_ts(_parse_ts(deadline.stall_due_at) + timedelta(seconds=1))


# --- BASE: returning-player --------------------------------------------------


def _drive_round_with_one_absent_seat(
        repo: Repository, game_id: str, variant: Variant,
        events: "itertools.count[int]", absent_seat: int, now: str) -> str:
    """Drive the CURRENT round to completion. Every seat but `absent_seat`
    plays a real, chosen-legal action through `route()`; `absent_seat` issues
    no command of its own for the whole round — whenever the turn is theirs
    against a STANDING pile, the clock is advanced past their stall deadline
    and the scheduler's own tick auto-passes on their behalf, exactly as an
    absent player's turn is handled in production.

    `absent_seat` must never be round one's opening leader: a stall tick can
    only AUTO_PASS a standing pile, never answer an OPEN one (a lead is a
    discretionary card choice, which escalates to the host instead), and the
    dealt leader opens the round on an open pile. That invariant is asserted
    below rather than assumed — and since round one's leader is a random
    draw (D-031), a caller must derive `absent_seat` from the dealt leader
    rather than pin a fixed seat.

    One mid-round exception exists and is driven rather than asserted away:
    an OUTGOING seat hands the next trick's lead to the next seat holding
    cards, and that inheritance can land on `absent_seat` even though the
    seat never won a trick (a departure, not a victory, moved the lead). The
    harness leads for the seat there — its one voluntary act of the round —
    because production's answer to a stalled lead is host escalation, which
    wedges the round until the seat returns, and this schedule's subject is
    the RETURN, not the escalation.

    Returns the clock `now` has advanced to.
    """
    sched = pacing.Scheduler(repo.config, repo)
    start_round = int(repo.load_game(game_id).state.get("round_number", 1))
    for _ in range(game_driver.MAX_STEPS):
        rec = repo.load_game(game_id)
        if (rec.status == "complete"
                or int(rec.state.get("round_number", 1)) != start_round):
            return now
        state = rec.state
        seat = state.get("current_seat")
        assert seat is not None, "an active round must always name a turn"
        if int(seat) == absent_seat:
            if state.get("trick_state") == "trick_open":
                assert state.get("finish_order"), (
                    "the absent seat was asked to LEAD with nobody yet out — "
                    "it must be the dealt opening leader, which the "
                    "schedule's premise excludes (D-031 made that seat a "
                    "random draw; derive absent_seat from it)"
                )
                verb, args = game_driver.choose_action(variant, state,
                                                       absent_seat)
                dispatch = c.route(game_driver.cmd(
                    verb, str(state["seats"][absent_seat]), events, **args),
                    now=now)
                assert dispatch.denial is None, (
                    f"the absent seat's inherited lead was refused: "
                    f"{dispatch.denial}")
                continue
            deadline = repo.load_deadline(game_id)
            assert deadline is not None, "a turn in progress carries a deadline"
            now = _past_stall(deadline)
            work = sched.tick_once(now)
            assert work and work[0].action is pacing.AutoAction.AUTO_PASS, (
                f"the absent seat's overdue turn must auto-pass, got {work}")
            continue
        verb, args = game_driver.choose_action(variant, state, int(seat))
        actor = str(state["seats"][int(seat)])
        dispatch = c.route(game_driver.cmd(verb, actor, events, **args), now=now)
        assert dispatch.denial is None, (
            f"legal {verb} for seat {seat} was refused: {dispatch.denial}")
    raise AssertionError(
        f"round did not complete within {game_driver.MAX_STEPS} steps")


def _drive_returning_player(repo: Repository, *, round_limit: int = 3,
                            absent_seat: int | None = None) -> None:
    """req~dom.dalmuti4.scheduler~1 / req~dom.dalmuti4.stall-handling~1: a
    player absent for a whole round is not locked out of the next one.

    Drives round one with `absent_seat` stall-handled — never a voluntary
    answer to a standing pile of its own (an INHERITED lead, which a stall
    tick cannot answer, is led for it; see `_drive_round_with_one_absent_seat`) —
    then drives into round two and proves the
    same seat's first REAL, voluntarily-chosen action there is accepted and
    correctly applied — the hand loses exactly what it played, when the round
    is still in progress to check that against.

    `absent_seat=None` (the default) derives the seat from the dealt roster:
    any seat other than round one's randomly-drawn opening leader (D-031),
    because the absent seat must never be the opening leader.
    """
    game_driver.setup_repo(repo)
    events: "itertools.count[int]" = itertools.count()
    variant = Variant.GREAT_DALMUTI
    game_id, _round_one_hands = game_driver.create_join_start(
        repo, variant.value, round_limit, events)
    if absent_seat is None:
        dealt = repo.load_game(game_id)
        leader = int(dealt.state["current_seat"])  # type: ignore[arg-type]
        absent_seat = (leader + 1) % len(dealt.state["seats"])  # type: ignore[arg-type]

    now = "2026-08-01T00:00:00Z"
    now = _drive_round_with_one_absent_seat(
        repo, game_id, variant, events, absent_seat, now)

    rec = repo.load_game(game_id)
    assert rec.status == "active", (
        "round two must still be in progress for the return to be provable")
    assert int(rec.state.get("round_number", 1)) == 2

    acted = False
    for _ in range(game_driver.MAX_STEPS):
        rec = repo.load_game(game_id)
        if rec.status == "complete":
            break
        state = rec.state
        seat = int(state["current_seat"])
        round_before = int(state.get("round_number", 1))
        pre_hand = (game_driver.int_hand(state["hands"][str(seat)])
                    if seat == absent_seat else None)
        verb, args = game_driver.choose_action(variant, state, seat)
        actor = str(state["seats"][seat])
        dispatch = c.route(game_driver.cmd(verb, actor, events, **args), now=now)
        assert dispatch.denial is None, (
            f"the returning player's real {verb} must be accepted: "
            f"{dispatch.denial}")
        if seat == absent_seat:
            acted = True
            after = repo.load_game(game_id)
            same_round = (after.status == "active"
                         and int(after.state.get("round_number", 1))
                         == round_before)
            if verb == "play" and same_round:
                after_hand = game_driver.int_hand(
                    after.state["hands"].get(str(seat), {}))
                assert pre_hand is not None
                played = int(args["count"]) + int(args.get("wilds", 0))
                assert (sum(pre_hand.values()) - sum(after_hand.values())
                       == played), (
                    "the returning player's play did not correctly reduce "
                    "their hand")
            break
    assert acted, "the previously-absent seat never received a real turn"


def _run_returning_player() -> None:
    repo = _fresh_repo()
    try:
        _drive_returning_player(repo)
    finally:
        repo.close()


# --- BASE: reload -------------------------------------------------------


def _drive_reload(repo: Repository, *, round_limit: int = 3) -> None:
    """req~dom.dalmuti4.command-router~1: a reload between the prompt and the
    act changes nothing and a double-submit still lands once.

    Fetches the board twice before acting (the "reload") two ways: once as a
    raw repository read, and once through the PRODUCT's own view path — the
    `hand` query verb, which `route()` answers without ever calling
    `commit_turn` (commands.py's `_QUERY_VERBS` branch: no version bump, no
    receipt consumed, no state mutated). Two independent `hand` queries
    (fresh event ids each, so neither is a receipt replay of the other) must
    return the identical `GameView`, which is what a client's reload actually
    observes — a raw-state comparison alone cannot tell a change in what the
    router LOADS from a change in what it SHOWS. Then routes the SAME command
    object — same event id — twice, proving `route()`'s receipt short-circuit
    is what makes a reloaded client's duplicate press land exactly once
    rather than twice.
    """
    game_driver.setup_repo(repo)
    events: "itertools.count[int]" = itertools.count()
    variant = Variant.GREAT_DALMUTI
    game_id, _ = game_driver.create_join_start(
        repo, variant.value, round_limit, events)

    pre_reload = repo.load_game(game_id)
    re_fetched = repo.load_game(game_id)
    assert re_fetched.version == pre_reload.version
    assert re_fetched.state == pre_reload.state, (
        "the re-fetched board must match the pre-reload board exactly")

    seat = int(pre_reload.state["current_seat"])
    actor = str(pre_reload.state["seats"][seat])
    now = "2026-08-01T00:00:00Z"

    prompt_view = c.route(game_driver.cmd("hand", actor, events), now=now)
    assert prompt_view.denial is None, prompt_view.denial
    reload_view = c.route(game_driver.cmd("hand", actor, events), now=now)
    assert reload_view.denial is None, reload_view.denial
    assert prompt_view.views == reload_view.views, (
        "the reloaded view (fetched through the real `hand` query path) "
        f"must match the pre-reload view exactly: {prompt_view.views!r} != "
        f"{reload_view.views!r}")

    verb, args = game_driver.choose_action(variant, pre_reload.state, seat)
    command = game_driver.cmd(verb, actor, events, **args)

    first = c.route(command, now=now)
    assert first.denial is None, first.denial
    after_first = repo.load_game(game_id)

    second = c.route(command, now=now)
    assert second.denial is None, (
        "a replayed idempotency key must replay the accepted outcome")
    after_second = repo.load_game(game_id)
    assert after_second.version == after_first.version, (
        "the reloaded double-submit must apply the action exactly once")
    assert after_second.state == after_first.state


def _run_reload() -> None:
    repo = _fresh_repo()
    try:
        _drive_reload(repo)
    finally:
        repo.close()


# --- BASE: long-absence ------------------------------------------------


def _run_long_absence() -> None:
    """req~dom.dalmuti4.reminders~1: the reminder ladder fires exactly twice
    (a private nudge, then an escalating one) and then falls silent.

    `stall_threshold_hours` is widened to 96h for this run only, so the
    clock crosses two 24h reminder boundaries while staying comfortably below
    the stall threshold — isolating the reminder ladder from the auto-pass
    machinery `_drive_round_with_one_absent_seat` exercises instead.

    Deadline bookkeeping alone (`reminders_sent`, the advancing
    `reminder_due_at`) proves the SCHEDULER decided to remind, not that
    anything was actually DELIVERED — `pacing.Scheduler._send_reminder`
    (pacing.py) only nudges the awaited seat through the injected
    `reminder_sink`, and only escalates PUBLICLY (`notify_public_mention`,
    a `Surface.ANNOUNCEMENT` view via `view_sink`) on the second reminder,
    never the first. Both sinks are wired in here so the ladder's actual
    output — not just its bookkeeping — is asserted.
    """
    repo = _fresh_repo(stall_threshold_hours=96)
    try:
        game_driver.setup_repo(repo)
        events: "itertools.count[int]" = itertools.count()
        variant = Variant.GREAT_DALMUTI
        game_id, _ = game_driver.create_join_start(repo, variant.value, 3, events)

        rec = repo.load_game(game_id)
        seat = int(rec.state["current_seat"])
        actor = str(rec.state["seats"][seat])
        verb, args = game_driver.choose_action(variant, rec.state, seat)
        boundary = "2026-08-10T00:00:00Z"
        dispatch = c.route(game_driver.cmd(verb, actor, events, **args), now=boundary)
        assert dispatch.denial is None, dispatch.denial
        pinned_version = repo.load_game(game_id).version
        awaited_seat = repo.load_game(game_id).state["current_seat"]

        deadline = repo.load_deadline(game_id)
        assert deadline is not None
        assert deadline.reminder_due_at == "2026-08-11T00:00:00Z"
        assert deadline.stall_due_at == "2026-08-14T00:00:00Z"

        reminded: list = []
        delivered: list = []
        sched = pacing.Scheduler(
            repo.config, repo,
            reminder_sink=lambda record, awaiting: reminded.append(
                (record, awaiting)),
            view_sink=lambda views, ch: delivered.extend(views))

        first_due = deadline.reminder_due_at
        work = sched.tick_once(first_due)
        assert len(work) == 1, f"exactly one due game at the reminder boundary: {work}"
        assert work[0].send_reminder is True, "the first reminder must fire on time"
        assert work[0].action is pacing.AutoAction.NONE, (
            "no turn action before the stall threshold")
        after_first = repo.load_deadline(game_id)
        assert after_first is not None and after_first.reminders_sent == 1
        assert after_first.reminder_due_at == "2026-08-12T00:00:00Z"
        assert len(reminded) == 1, (
            f"the first reminder must actually be delivered via "
            f"reminder_sink, got {reminded}")
        assert reminded[0][1] == awaited_seat, (
            "the private nudge must name the awaited seat")
        assert not delivered, (
            "the first reminder is a PRIVATE nudge and must not escalate "
            f"publicly, got {delivered}")

        second_due = after_first.reminder_due_at
        work2 = sched.tick_once(second_due)
        assert len(work2) == 1 and work2[0].send_reminder is True, (
            "the escalating second reminder must fire at the next interval")
        after_second = repo.load_deadline(game_id)
        assert after_second is not None and after_second.reminders_sent == 2
        assert len(reminded) == 2, (
            f"the second reminder must ALSO nudge via reminder_sink, got "
            f"{reminded}")
        assert reminded[1][1] == awaited_seat

        assert delivered and any(v.surface is Surface.ANNOUNCEMENT
                                 for v in delivered), (
            "the second reminder must escalate with >= 1 public "
            f"ANNOUNCEMENT view, got {delivered}")

        assert pacing.reminder_due(after_second, "2099-01-01T00:00:00Z") is False, (
            "the ladder has exactly two rungs — a third must never fire")
        assert repo.load_game(game_id).version == pinned_version, (
            "a reminder touches only the deadline, never the game")
    finally:
        repo.close()


# --- FAM-02: create-flag x round-count-order --------------------------------


def _probe_create_flag_order() -> int:
    """`_CREATE_FLAGS` x round-count-order cells parse `round_limit` through
    BOTH shipped adapters' real slash-command parsers, whichever side of the
    flag the round count landed on. Returns the round limit used, so the
    caller can build the base scenario's game around this family's own
    parsed value rather than a value picked independently of it.
    """
    from dalmuti4.adapters.mattermost import MattermostAdapter, MattermostCredentials
    from dalmuti4.adapters.slack import SlackAdapter, SlackCredentials

    config = _config()
    adapters = {
        "slack": SlackAdapter(SlackCredentials(signing_secret="x", bot_token="x"),
                              config),
        "mattermost": MattermostAdapter(
            MattermostCredentials(webhook_token="x", bot_token="x",
                                  base_url="https://mm.example",
                                  public_base_url="https://dalmuti.example"),
            config),
    }
    round_limit = "5"
    for flag in ("manual-pass", "taxation-choice"):
        flag_key = flag.replace("-", "_")
        for order, text in (
            ("rounds-first", f"create great-dalmuti {round_limit} {flag}"),
            ("rounds-last", f"create great-dalmuti {flag} {round_limit}"),
        ):
            for name, adapter in adapters.items():
                form = {"command": ["/dalmuti"], "text": [text],
                        "user_id": ["u0"], "channel_id": ["C1"],
                        "team_id": ["W1"], "trigger_id": ["t-1"],
                        "post_id": ["p1"]}
                command = adapter._slash_to_command(form, name)  # type: ignore[attr-defined]
                assert command.args.get("round_limit") == round_limit, (
                    f"{name} {flag}/{order}: round_limit not parsed, got "
                    f"{command.args!r}")
                assert command.args.get(flag_key) == "1", (
                    f"{name} {flag}/{order}: flag not parsed, got "
                    f"{command.args!r}")
    return int(round_limit)


def _run_fam02_returning_player() -> None:
    repo = _fresh_repo()
    try:
        round_limit = _probe_create_flag_order()
        _drive_returning_player(repo, round_limit=round_limit)
    finally:
        repo.close()


def _run_fam02_reload() -> None:
    repo = _fresh_repo()
    try:
        round_limit = _probe_create_flag_order()
        _drive_reload(repo, round_limit=round_limit)
    finally:
        repo.close()


# --- FAM-05: taxation fill ---------------------------------------------


def _int_keyed(cards: dict | None) -> dict[int, int]:
    """A rank->count mapping with int keys/values, whichever the source used.

    `taxation_result`'s "gave"/"got" entries carry string rank keys (the same
    JSON-compatible shape `dealt["hands"]` uses); `default_selection` and
    `_distinct_selection` return int-keyed dicts built straight from an
    int-keyed hand. Comparing the two AS DICTS would fail on key type alone
    even when they name the identical cards, which would hide a real
    mismatch behind a spurious one — this normalizes both sides once, at the
    comparison site, so `==` compares what the cards actually are.
    """
    return {int(rank): int(count) for rank, count in (cards or {}).items()}


def _distinct_selection(hand: dict[int, int], count: int) -> dict[int, int]:
    """A `count`-card selection from `hand`, greedily taken from the
    LOWEST-numbered ranks first — the opposite end of the hand from
    `tx.default_selection`'s worst-cards-first pick (Great Dalmuti's
    low-is-strong order makes the lowest-numbered ranks the STRONGEST). Built
    independently of `default_selection` so a `partial`/`full` fill cell
    drawn from it can never coincide with what a `settle_taxation` that
    silently discarded `chosen` and fell back to the digest default would
    produce — the exact defect class this family exists to catch.
    `decomposition/scripts/family_check.py`'s own FILL_DRIVER builds its
    `full`/`partial` cells the same way, from the lowest ranks up.
    """
    chosen: dict[int, int] = {}
    remaining = count
    for rank in sorted(hand):
        if remaining <= 0:
            break
        take = min(hand[rank], remaining)
        if take:
            chosen[rank] = take
            remaining -= take
    if remaining > 0:
        raise ValueError(f"hand holds fewer than {count} cards: {hand!r}")
    return chosen


def _cell_chosen_and_expected(
        fill: str, givers: list, hands: dict[int, dict[int, int]],
        variant: Variant) -> tuple[dict[int, dict[int, int]],
                                   dict[int, dict[int, int]]]:
    """One fill cell's `chosen` claim and the `expected` settlement of it.

    The `empty` cell names no chooser (every giver takes the digest
    default); the `partial` cell answers only the FIRST giver and leaves
    the rest defaulted; the `full` cell answers every giver with a
    selection provably distinct from the default, so the settle's
    conservation spot-check can tell a real choice from the default it
    would coincide with.
    """
    chosen: dict[int, dict[int, int]] = {}
    expected: dict[int, dict[int, int]] = {}
    for index, t in enumerate(givers):
        default = tx.default_selection(hands[t.from_seat], t.card_count,
                                       variant)
        if fill == "empty" or (fill == "partial" and index != 0):
            expected[t.from_seat] = default
            continue
        distinct = _distinct_selection(hands[t.from_seat], t.card_count)
        assert distinct != default, (
            f"premise: a selection distinct from the default must exist "
            f"for seat {t.from_seat}'s {t.card_count}-card return; both "
            f"ends of the hand picked the same {default!r}")
        chosen[t.from_seat] = distinct
        expected[t.from_seat] = distinct
    return chosen, expected




def _probe_taxation_fill_cells() -> None:
    """`settle_taxation` terminates with a settled round for every fill cell
    of its `chosen` dict — nobody chose (empty, the digest default applies to
    every giver), one giver seat chose and the other defaulted (partial), or
    every giver seat chose (full) — AND the settled result actually reflects
    what was chosen, seat for seat, rather than merely conserving the total
    card count.

    `partial`/`full` draw their supplied picks from `_distinct_selection`,
    which is guaranteed different from what the digest default would pick.
    That is what makes the per-seat `gave`/`got` assertions below able to
    catch a `settle_taxation` that silently discards `chosen` (its `gave`
    would show the DEFAULT pick instead of the distinct one supplied), that
    no-ops the exchange (`gave`/`got` absent or empty), or that delivers the
    right cards to the wrong seat while the total card count still conserves
    (the giving seat's `gave` would match, but the paired seat's `got` would
    not) — none of which a total-count-only conservation check can tell apart
    from a correct settle.

    Each cell is built from the SAME production dealer output
    (`deal_new_game` + `deal_next_round`, the pattern
    `tests/test_gate_dom_taxation.py` pins), so the hands `chosen` draws from
    are real dealt cards rather than a hand-typed fixture.
    """
    variant = Variant.GREAT_DALMUTI
    finish_order = [2, 0, 3, 1]

    for fill in ("empty", "partial", "full"):
        started = {"variant": variant.value, "seats": ["u0", "u1", "u2", "u3"],
                  "lobby_state": "started", "host_seat": 0,
                  "round_limit": None}
        one = engine_game.deal_new_game(started, Random(7))
        completed = dict(one, finish_order=finish_order, current_seat=None)
        dealt = engine_game.deal_next_round(completed, Random(11))

        pre_tax_total = sum(sum(int(c) for c in hand.values())
                            for hand in dealt["hands"].values())
        hierarchy = tuple(
            r["seat_index"] for r in
            sorted(dealt["roles"], key=lambda r: r["rank_in_hierarchy"]))
        schedule = engine_variants.resolve(variant.value).taxation_schedule
        givers = [t for t in tx.resolve_schedule(hierarchy, schedule)
                 if t.giver_chooses]
        assert givers, "premise: this variant's schedule names a giver side"
        hands = {int(seat): {int(rank): int(count)
                            for rank, count in hand.items()}
                for seat, hand in dealt["hands"].items()}

        # `expected[giver.from_seat]` is what THIS cell's `chosen` claims (or,
        # for a giver deliberately left absent from it, the digest default)
        # — the exact cards `taxation_result` must show that seat gave, and
        # its paired low-role seat must show it got.
        chosen, expected = _cell_chosen_and_expected(fill, givers, hands,
                                                     variant)

        settled = engine_game.settle_taxation(dealt, chosen)
        assert settled.get("taxation_result"), (
            f"settle_taxation must terminate with a settled round for the "
            f"{fill!r} chosen cell")
        result = settled["taxation_result"]
        for t in givers:
            want = expected[t.from_seat]
            got_gave = _int_keyed(result.get(str(t.from_seat), {}).get("gave"))
            assert got_gave == want, (
                f"the {fill!r} cell: seat {t.from_seat} was recorded as "
                f"giving {got_gave!r}, not the {want!r} this cell chose (or "
                f"defaulted) — settle_taxation must not silently discard "
                f"`chosen`")
            got_got = _int_keyed(result.get(str(t.to_seat), {}).get("got"))
            assert got_got == want, (
                f"the {fill!r} cell: seat {t.to_seat} was recorded as "
                f"receiving {got_got!r}, not the {want!r} seat "
                f"{t.from_seat} gave — a mismatch here is a misdelivery "
                f"even though the total card count still conserves")

        # The gave/got checks above only prove `taxation_result` is
        # internally consistent with itself — a settle that fabricated a
        # correct-looking record while never touching the actual hands (a
        # no-op dressed up as a settle) or delivering the real cards
        # elsewhere would still pass them. Closing that gap: every seat's
        # ACTUAL post-tax hand must equal its pre-tax hand with exactly what
        # `taxation_result` claims it gave removed and what it claims it got
        # added — for every seat in the game, not only the `chosen`-bearing
        # givers, since a misdelivery could just as easily land on an
        # otherwise-uninvolved seat.
        for seat in range(len(hands)):
            gave = _int_keyed(result.get(str(seat), {}).get("gave"))
            got = _int_keyed(result.get(str(seat), {}).get("got"))
            claimed_post = dict(hands[seat])
            for rank, count in gave.items():
                claimed_post[rank] = claimed_post.get(rank, 0) - count
            for rank, count in got.items():
                claimed_post[rank] = claimed_post.get(rank, 0) + count
            claimed_post = {r: c for r, c in claimed_post.items() if c > 0}
            actual_post = _int_keyed(settled["hands"].get(str(seat), {}))
            assert actual_post == claimed_post, (
                f"the {fill!r} cell: seat {seat}'s actual post-tax hand "
                f"{actual_post!r} does not match pre-tax {hands[seat]!r} "
                f"adjusted by what taxation_result claims it gave "
                f"({gave!r}) and got ({got!r}) — expected {claimed_post!r}; "
                f"a settle that fabricates its own record, no-ops the real "
                f"exchange, or delivers cards to a different seat than it "
                f"reports would all show up here")

        post_tax_total = sum(sum(int(c) for c in hand.values())
                            for hand in settled["hands"].values())
        assert post_tax_total == pre_tax_total, (
            f"the {fill!r} cell must conserve every card across the exchange")


def _run_fam05_returning_player() -> None:
    repo = _fresh_repo()
    try:
        _drive_returning_player(repo)
        _probe_taxation_fill_cells()
    finally:
        repo.close()


def _run_fam05_reload() -> None:
    repo = _fresh_repo()
    try:
        _drive_reload(repo)
        _probe_taxation_fill_cells()
    finally:
        repo.close()


# --- FAM-06: auto-decline shapes ----------------------------------------


REVOLUTION_SEED = 17
"""Deals both Jesters to dealt position 3 (the Greater Peon); combined with
GREATER_FINISH_ORDER below the holder is seat 0. Pinned by
tests/test_dispatch_revolution.py; reused here rather than re-derived so a
seed whose deal stops qualifying fails LOUDLY (the assertion in
`_open_revolution_window`) instead of silently exercising nothing."""

GREATER_FINISH_ORDER = (2, 1, 3, 0)
REVOLUTION_SEED_HOLDER = 0
REVOLUTION_PLAYERS = ("p0", "p1", "p2", "p3")
REVOLUTION_BOUNDARY_NOW = "2026-08-10T00:00:00Z"


def _completed_round_state(finish_order: tuple[int, ...]) -> dict[str, object]:
    """A four-seat round-one board one legal play from ending, with
    `finish_order` fixed for the seats already out — mirrors
    `test_dispatch_revolution.py`'s `_completed_round`, the established way
    this codebase reaches a round boundary without playing an entire hand
    card by card. What comes OUT of the boundary (the next round's deal) is
    still produced by the production dealer, seeded via `deterministic_seed`
    in `_open_revolution_window`."""
    out_already = list(finish_order[:-2])
    penultimate, last = finish_order[-2], finish_order[-1]
    hands = {str(seat): {} for seat in range(4)}
    hands[str(penultimate)] = {"5": 1}
    hands[str(last)] = {"9": 2}
    return {
        "variant": "great-dalmuti", "seats": list(REVOLUTION_PLAYERS),
        "hands": hands, "trick_state": "trick_open",
        "current_seat": penultimate, "consecutive_passes": 0,
        "seats_holding_cards": [penultimate, last],
        "last_seat_to_play": None, "finish_order": out_already,
        "pile": {"is_open": True, "rank": 0, "count": 0, "played_by_seat": -1},
        "roles": [], "host_seat": 0, "round_limit": 4, "round_number": 1,
        "standings": [],
    }


def _seed_revolution_ready_game(repo: Repository, game_id: str,
                                channel_id: str,
                                finish_order: tuple[int, ...]) -> None:
    with repo.connection() as conn:  # type: ignore[attr-defined]
        conn.execute(
            "INSERT INTO installations (installation_id, platform, "
            "workspace_id, bot_token_ref) VALUES (%s, 'slack', %s, 'ref')",
            (f"I-{game_id}", f"W-{game_id}"))
        conn.execute(
            "INSERT INTO games (game_id, installation_id, channel_id, "
            "variant, status, version, state) VALUES "
            "(%s, %s, %s, 'great-dalmuti', 'active', 1, %s)",
            (game_id, f"I-{game_id}", channel_id,
             json.dumps(_completed_round_state(finish_order))))


def _open_revolution_window(repo: Repository, game_id: str, channel_id: str,
                            finish_order: tuple[int, ...],
                            seed: int) -> None:
    """Route the round-ending play with `deterministic_seed` pinned, landing
    the next round's real deal on the qualifying both-Jesters hand and
    opening GD-023's declaration window. Asserts the window actually opened —
    the premise every scenario below depends on."""
    repo.config = replace(repo.config, deterministic_seed=seed)
    c.bind_repository(repo)  # type: ignore[arg-type]
    penultimate = finish_order[-2]
    dispatch = c.route(GameCommand(
        game_id=game_id, channel_id=channel_id,
        actor_id=REVOLUTION_PLAYERS[penultimate], verb="play",
        args={"seat": str(penultimate), "rank": "5", "count": "1"},
        event_id=f"E-open-{game_id}", platform="slack"),
        now=REVOLUTION_BOUNDARY_NOW)
    assert dispatch.denial is None, dispatch.denial
    committed = repo.load_game(game_id)
    assert engine_game.revolution_window_is_open(committed.state), (
        "the pinned seed no longer deals a qualifying both-Jesters hand; "
        "this schedule's premise is gone")


def _run_fam06_returning_player() -> None:
    """A committed auto-decline yields >= 1 Surface.ANNOUNCEMENT view — proven
    on the shape a REAL absent player produces: the declaration window's
    holder never answers (returning-player's own "absent" semantic, applied
    to the window rather than an ordinary turn), the stall tick auto-declines
    for them, and once the settled round hands them a turn they act on it
    exactly as a returning player must.
    """
    repo = _fresh_repo()
    try:
        game_id, channel_id = "G-FAM06-RP", "C-FAM06-RP"
        _seed_revolution_ready_game(repo, game_id, channel_id,
                                    GREATER_FINISH_ORDER)
        _open_revolution_window(repo, game_id, channel_id,
                                GREATER_FINISH_ORDER, REVOLUTION_SEED)
        deadline = repo.load_deadline(game_id)
        assert deadline is not None
        assert deadline.awaiting_seat == REVOLUTION_SEED_HOLDER, (
            "the deadline must await the window's holder")

        delivered: list = []
        sched = pacing.Scheduler(
            repo.config, repo,
            view_sink=lambda views, ch: delivered.extend(views))
        now = _past_stall(deadline)
        work = sched.tick_once(now)
        assert len(work) == 1 and work[0].action is pacing.AutoAction.DECLINE_REVOLUTION, (
            f"an unanswered window must auto-decline past the stall "
            f"threshold, got {work}")
        settled = repo.load_game(game_id)
        assert engine_game.revolution_window(settled.state).get("window") == "declined"
        assert delivered and any(v.surface is Surface.ANNOUNCEMENT
                                 for v in delivered), (
            "a committed auto-decline must yield >= 1 ANNOUNCEMENT view")

        events: "itertools.count[int]" = itertools.count()
        acted = False
        for _ in range(game_driver.MAX_STEPS):
            rec = repo.load_game(game_id)
            if rec.status == "complete" or rec.state.get("current_seat") is None:
                break
            seat = int(rec.state["current_seat"])
            verb, args = game_driver.choose_action(
                Variant.GREAT_DALMUTI, rec.state, seat)
            actor = str(rec.state["seats"][seat])
            dispatch = c.route(
                game_driver.cmd(verb, actor, events, channel=channel_id,
                                **args), now=now)
            assert dispatch.denial is None, dispatch.denial
            if seat == REVOLUTION_SEED_HOLDER:
                acted = True
                break
        assert acted, (
            "the former window holder never got a real turn to prove the "
            "return")
    finally:
        repo.close()


def _run_fam06_reload() -> None:
    """The same >= 1 ANNOUNCEMENT invariant, proven under reload semantics: a
    board fetched twice before anything happens reads identically, and a
    reload-shaped duplicate scan (two overlapping ticks) still lands the
    decline exactly once.
    """
    repo = _fresh_repo()
    try:
        game_id, channel_id = "G-FAM06-RL", "C-FAM06-RL"
        _seed_revolution_ready_game(repo, game_id, channel_id,
                                    GREATER_FINISH_ORDER)
        _open_revolution_window(repo, game_id, channel_id,
                                GREATER_FINISH_ORDER, REVOLUTION_SEED)

        pre_reload = repo.load_game(game_id)
        re_fetched = repo.load_game(game_id)
        assert re_fetched.version == pre_reload.version
        assert re_fetched.state == pre_reload.state, (
            "the re-fetched board must match the pre-reload board exactly")

        deadline = repo.load_deadline(game_id)
        assert deadline is not None
        delivered: list = []
        sched = pacing.Scheduler(
            repo.config, repo,
            view_sink=lambda views, ch: delivered.extend(views))
        now = _past_stall(deadline)

        first_work = sched.tick_once(now)
        assert len(first_work) == 1 and first_work[0].action is pacing.AutoAction.DECLINE_REVOLUTION
        after_first = repo.load_game(game_id)

        second_work = sched.tick_once(now)
        after_second = repo.load_game(game_id)
        assert after_second.version == after_first.version, (
            "the reload-shaped duplicate scan must land the decline exactly "
            "once")
        assert second_work == (), (
            "the second scan must find nothing due: the settled round's own "
            "fresh deadline is not yet overdue, so nothing but the receipt "
            f"short-circuit could have kept the version still, got "
            f"{second_work}")

        assert delivered and any(v.surface is Surface.ANNOUNCEMENT
                                 for v in delivered), (
            "a committed auto-decline must yield >= 1 ANNOUNCEMENT view")
    finally:
        repo.close()


# --- run + artifact ----------------------------------------------------


_SCENARIOS: dict[str, Callable[[], None]] = {
    "returning-player": _run_returning_player,
    "reload": _run_reload,
    "long-absence": _run_long_absence,
    "FAM-02-returning-player": _run_fam02_returning_player,
    "FAM-02-reload": _run_fam02_reload,
    "FAM-05-returning-player": _run_fam05_returning_player,
    "FAM-05-reload": _run_fam05_reload,
    "FAM-06-returning-player": _run_fam06_returning_player,
    "FAM-06-reload": _run_fam06_reload,
}

HARNESS_ASSERTION_FAILED = "HARNESS_ASSERTION_FAILED"
"""A live-play invariant this schedule asserts did not hold — a real defect
in the system under test, not a harness bug."""

HARNESS_EXCEPTION = "HARNESS_EXCEPTION"
"""The scenario raised something other than an assertion (a lookup, type or
connection error) before it could even evaluate its invariant."""

HARNESS_UNKNOWN_SCHEDULE = "HARNESS_UNKNOWN_SCHEDULE"
"""`derive_schedules` produced a name this module has no scenario for — a
registration gap in this file, caught rather than silently skipped."""


def run_schedule(schedule: Schedule) -> Path:
    """Run one schedule and write its run artifact, returning the path.

    Never raises for a scenario failure: a failing schedule is a real defect
    to be FILED, not one that should stop the other eight from running (see
    the module docstring and the task report for what a failure here means).
    The artifact records exactly what happened either way.
    """
    RUNS_DIR.mkdir(parents=True, exist_ok=True)
    argv = [sys.executable, "-m", "tests.support.schedules",
           "decomposition/manifest.json", schedule.name]
    scenario = _SCENARIOS.get(schedule.name)
    if scenario is None:
        codes = [HARNESS_UNKNOWN_SCHEDULE]
        exit_code = 1
    else:
        try:
            scenario()
        except AssertionError as exc:
            print(f"{schedule.name}: {exc}", file=sys.stderr)
            codes = [HARNESS_ASSERTION_FAILED]
            exit_code = 1
        except Exception as exc:  # recorded below, never swallowed silently
            print(f"{schedule.name}: {type(exc).__name__}: {exc}",
                 file=sys.stderr)
            codes = [HARNESS_EXCEPTION]
            exit_code = 1
        else:
            codes = []
            exit_code = 0
    artifact = {
        "checker": f"harness-{schedule.name}",
        "argv": argv,
        "exit": exit_code,
        "codes_fired": codes,
        "script_sha256": SCRIPT_SHA256,
    }
    path = RUNS_DIR / f"harness-{schedule.name}.json"
    path.write_text(json.dumps(artifact, indent=2))
    return path


def main(argv: list[str]) -> int:
    """Standalone entry point: `python -m tests.support.schedules
    <manifest_path> <schedule_name>` runs exactly the one named schedule and
    writes its artifact — the same invocation `run_schedule` records in
    every artifact's own `argv` field, so that field is a real reproduction
    command and not merely descriptive.
    """
    if len(argv) != 3:
        print("usage: schedules.py <manifest_path> <schedule_name>",
             file=sys.stderr)
        return 2
    manifest_path, name = argv[1], argv[2]
    by_name = {s.name: s for s in derive_schedules(manifest_path)}
    schedule = by_name.get(name)
    if schedule is None:
        print(f"no such schedule: {name!r}", file=sys.stderr)
        return 2
    path = run_schedule(schedule)
    artifact = json.loads(path.read_text())
    print(json.dumps(artifact))
    return int(artifact["exit"])


if __name__ == "__main__":
    sys.exit(main(sys.argv))
