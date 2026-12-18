"""Gate for q.security.

Verify method: leak gate over every public intent.

# oft: test -> req~q.security~1
"""

from __future__ import annotations

import pytest

from dalmuti4 import http_api, presentation as p, telemetry
from dalmuti4.adapters.protocol import IntentKind
from dalmuti4.engine import variants
from dalmuti4.adapters.slack import SlackAdapter, SlackCredentials
from dalmuti4.contracts import (
    AppConfig, Audience, GameCommand, GameRecord, GameView, Surface, Variant,
    ViewIntent,
)


SEAT_COUNTS = (4, 5, 6, 7, 8)
"""Every seat count the product supports. The board and the round-end
announcement both enumerate 1..n, so the numerals they emit — and therefore
whether they collide with a card rank — CHANGE with the seat count. A gate
pinned at one table size cannot see that."""

VARIANT_SEATS = tuple(
    (variant, seat_count)
    for variant in (Variant.GREAT_DALMUTI, Variant.PRESIDENT)
    for seat_count in SEAT_COUNTS
    if seat_count <= variants.resolve(variant.value).max_players
)
"""Each variant paired with every seat count its RuleSet actually supports —
Great Dalmuti 4..8, President 4..7 (engine/variants.py). The two differ in role
vocabulary rather than in numerals, but a gate asserted on one variant only has
never seen the other's board."""


def _record(seat_count: int = 4,
            variant: Variant = Variant.GREAT_DALMUTI) -> GameRecord:
    """A REAL round-two state from the real engine, at `seat_count` seats.

    Hand-built for years as two seats holding ranks 11/12/7, which is not a
    shape production ever renders — and that is precisely how it stayed green
    while the live board tripped this gate at four, six, seven and eight seats.
    At two seats the board's ordinals are 1 and 2 and its per-seat counts are
    small, all of them already published by the projection, so no ordinal could
    ever collide with a hidden rank. `advance_to_next_round` gives the state
    the renderers actually receive: real dealt hands, real `roles`, real
    per-seat counts, a real round number.

    `finish_order` is deliberately neither identity order nor its reverse, so
    the derived hierarchy is a genuine permutation of seat order."""
    from random import Random

    from dalmuti4.engine import game as engine_game

    state = engine_game.advance_to_next_round({
        "variant": variant.value,
        "seats": [f"p{index}" for index in range(seat_count)],
        "finish_order": [3, 1, 0, 2] + list(range(4, seat_count)),
        "round_number": 1,
        "host_seat": 0,
        "round_limit": 5,
        "standings": [],
    }, Random(42))
    return GameRecord("G1", 2, variant, "active", state)


def _with_closed_pile(record: GameRecord) -> GameRecord:
    """The same record after one REAL play, so the pile is CLOSED.

    A closed pile is the only card identity a public render ever prints
    ("{count}×rank {rank}", presentation._board_pile_line), so it is the one
    board shape whose numerals the leak gate must legitimize BY VALUE rather
    than by position. Every fixture in this file used to leave the pile open,
    which is exactly the state in which that legitimation is never exercised."""
    from dalmuti4.engine import game as engine_game

    state = record.state
    seat = int(state["current_seat"])                    # type: ignore[arg-type]
    hand = {int(rank): int(count)
            for rank, count in dict(state["hands"][str(seat)]).items()}
    rank, count = sorted(hand.items(), key=lambda item: (-item[1], item[0]))[0]
    result = engine_game.apply_command(state, GameCommand(
        game_id="G1", channel_id="channel",
        actor_id=str(list(state["seats"])[seat]), verb="play",
        args={"seat": str(seat), "rank": str(rank), "count": str(count)},
        event_id="e-close-pile", platform="slack"))
    assert result.rejection is None, result.rejection
    assert result.state["pile"]["is_open"] is False      # type: ignore[index]
    return GameRecord(record.game_id, record.version, record.variant,
                      record.status, result.state)


@pytest.mark.parametrize("seat_count", SEAT_COUNTS)
@pytest.mark.parametrize("surface", ("board", "announcement"))
def test_public_intents_leak_no_hidden_cards(surface: str,
                                             seat_count: int) -> None:
    """No public intent rendered from populated state leaks another hand's cards.

    Swept across every supported seat count because the false-positive this
    assertion suffered was seat-count dependent: the board's "{n}. {player}"
    ordinals and its "{n} cards" counts are numerals no projected FIELD
    carries, so at n=4 the ordinal 4, at n=6 the count 13, at n=7 the counts
    11/12 and at n=8 the count 10 each equalled a rank some seat really held.
    n=5 alone was clean, by the coincidence that its numerals were already
    published elsewhere in the state."""
    record = _record(seat_count)
    view = GameView("G1", 2, "channel", Surface(surface))
    intent = http_api.render_view(view, "C_REAL", record)
    assert intent.audience is Audience.PUBLIC
    assert p.contains_hidden_cards(intent, record.state) is False, (
        f"the live {surface} render at {seat_count} seats trips the project's "
        f"own leak assertion: {intent.text!r}")


@pytest.mark.parametrize("variant,seat_count", VARIANT_SEATS)
@pytest.mark.parametrize("surface", ("board", "announcement"))
def test_the_closed_pile_render_is_not_read_as_a_leak(surface: str,
                                                      variant: Variant,
                                                      seat_count: int) -> None:
    """The board that PRINTS a card must still pass the leak gate.

    `presentation._board_pile_line` renders the pile to beat as
    "{count}×rank {rank}" — the one card identity a public surface is supposed
    to show, since the pile is face up on the table. The gate's legitimate set
    is now an ALLOWLIST of exactly those two pile fields
    (`presentation._PUBLIC_CARD_FIELDS`), so this is the shape that proves the
    allowlist is wide enough: narrow it further and the live board reports a
    leak of whatever rank is on the pile, at every table that ever plays a card.
    Every other fixture in this file leaves the pile OPEN, which never exercises
    it. Both variants, because President and Great Dalmuti differ in what a legal
    opening play is."""
    record = _with_closed_pile(_record(seat_count, variant))
    intent = http_api.render_view(
        GameView("G1", 2, "channel", Surface(surface)), "C_REAL", record)
    assert intent.audience is Audience.PUBLIC
    if surface == "board":
        assert "×rank " in intent.text, (
            "premise: this board really prints the pile's card — without it "
            "the assertion below passes vacuously")
    assert p.contains_hidden_cards(intent, record.state) is False, (
        f"the live {surface} render of a CLOSED pile at {seat_count} "
        f"{variant.value} seats trips the project's own leak assertion: "
        f"{intent.text!r}")


@pytest.mark.parametrize("seat_count", SEAT_COUNTS)
def test_every_card_rank_leaks_detectably_including_the_low_ones(
    seat_count: int,
) -> None:
    """A leak of ANY rank 1..13 is caught on a real engine-reachable state.

    This is the assertion whose absence let
    docs/findings/2026-07-27-leak-gate-seat-index-masking.md persist. The gate
    used to build its legitimate set by walking the whole state and
    stringifying every scalar, which put SEAT INDICES in the same set as card
    identities. `engine/trick.py` removes a seat from `seats_holding_cards` and
    appends it to `finish_order` in one step, so those two fields partition
    0..n-1 on every reachable state — the numerals 0..n-1 were therefore always
    "public" and a leak of ranks 1..n-1 was invisible: 1,2,3 missed at n=4 and
    1..7 missed at n=8, plus rank 5 at n=4 because this fixture's `round_limit`
    is 5 and that was a walked field too.

    Every rank is asserted, not a sample, and the whole missed set is reported
    at once: the gap was rank-band shaped, so a spot check at one rank cannot
    see it reopen. The premise — that every rank really is in somebody's
    hand — is asserted, because a rank nobody holds cannot be leaked and would
    pass vacuously."""
    record = _record(seat_count)
    held = {int(rank) for hand in dict(record.state["hands"]).values()
            for rank in dict(hand)}
    assert held == set(range(1, 14)), (
        f"premise: a full Great Dalmuti deal covers every rank; got {sorted(held)}")

    missed = [rank for rank in range(1, 14)
              if not p.contains_hidden_cards(
                  ViewIntent(kind="announcement", audience=Audience.PUBLIC,
                             channel_id="channel", recipient_id=None,
                             text=f"p0 holds rank {rank}.", actions=(),
                             game_version=2),
                  record.state)]
    assert missed == [], (
        f"at {seat_count} seats a public render naming rank(s) {missed} goes "
        f"undetected — those ranks are masked by some numeral the gate treats "
        f"as legitimately public")


def test_view_supplied_announcement_text_still_faces_the_leak_gate() -> None:
    """`GameView.text` is a path into PUBLIC intent text that render_view
    delivers VERBATIM, with no leak check of its own — and every other case in
    this file constructs its views positionally, so `text` is always None and
    the gate has never seen the path at all.

    Both halves are asserted, because a gate that only ever sees clean text
    proves nothing: a benign emitter-supplied announcement passes, and the
    same path carrying another seat's card identity is CAUGHT. `text` is
    therefore the only thing standing between an emitter and req~q.security~1,
    exactly as GameView's invariant says."""
    record = _record()
    assert [seat for seat, hand in dict(record.state["hands"]).items()
            if "11" in hand], (
        "premise: some seat in this real deal really holds rank 11 — without "
        "a holder the leak assertion below has nothing to catch and would "
        "pass vacuously")

    benign = GameView("G1", 2, "channel", Surface.ANNOUNCEMENT,
                      text="p0 has stalled. Host controls are now claimable.")
    intent = http_api.render_view(benign, "C_REAL", record)
    assert intent.audience is Audience.PUBLIC
    assert intent.text == "p0 has stalled. Host controls are now claimable."
    assert p.contains_hidden_cards(intent, record.state) is False

    leaky = GameView("G1", 2, "channel", Surface.ANNOUNCEMENT,
                     text="p0 has stalled while holding rank 11.")
    leaked = http_api.render_view(leaky, "C_REAL", record)
    assert p.contains_hidden_cards(leaked, record.state) is True, (
        "text supplied on the view reaches public output verbatim, so the "
        "leak gate must see it exactly as it sees a state-derived render")


@pytest.mark.parametrize("seat_count", SEAT_COUNTS)
def test_persisted_roles_never_legitimize_a_hidden_card_rank(
    seat_count: int,
) -> None:
    """req~q.security~1: the `roles` persisted per seat must not make a CARD
    rank look public.

    Each entry carries `rank_in_hierarchy` and `seat_index` (0..n-1) and
    `tax_cards` (±1/±2) — hierarchy numerals, never card identities, and every
    one of them collides with a low card rank. Legitimizing them would mark 1
    and 2 "public" in every game past round one, flipping a genuine leak of
    those ranks from caught to MASKED.

    The fixture is now the plain engine-reachable round-two state. It used to
    narrow `seats_holding_cards` to [0, 3] WITHOUT the matching `finish_order`
    append — a state `engine/trick.py` never produces — because back then the
    gate walked `seats_holding_cards` too, and that walk legitimized 0..n-1 on
    its own, masking `roles`' own contribution. `presentation._public_card_
    tokens` is an allowlist of pile fields now, so neither field is read at
    all and no invariant has to be broken to isolate this one.

    That also changes what this test can still fail on. It can no longer fail
    by `roles` being walked "by default" — nothing is. It fails if someone
    widens the allowlist to include `roles` (or any hierarchy numeral), which
    is exactly the regression it was written to pin, so it is kept rather than
    retired. The premise that makes it non-vacuous is asserted directly: the
    leaked rank really does appear as a numeral inside `roles`.

    Mutation analysis found this test is not the independent guard that
    scoping suggests: every mutation that kills it also kills
    `test_every_card_rank_leaks_detectably_including_the_low_ones`, which
    asserts all 13 ranks and is strictly stronger. This pin is non-vacuous and
    worth keeping, but as redundant reinforcement of a documented invariant —
    not the only thing standing behind it."""
    record = _record(seat_count)
    state = record.state
    role_numerals = {str(value) for role in state["roles"]  # type: ignore[union-attr]
                     for value in dict(role).values() if isinstance(value, int)}
    assert "1" in role_numerals, (
        f"premise: `roles` really carries the numeral 1 (a hierarchy position "
        f"or a tax size), so legitimizing role numerals would mask a leak of "
        f"card rank 1; got {sorted(role_numerals)}")
    holders = [seat for seat, hand in dict(state["hands"]).items()
               if "1" in dict(hand)]
    assert holders, "premise: some seat in this real deal really holds rank 1"

    player = list(state["seats"])[int(holders[0])]     # type: ignore[arg-type]
    leaked = http_api.render_view(
        GameView("G1", 2, "channel", Surface.ANNOUNCEMENT,
                 text=f"{player} is down to rank 1."), "C_REAL", record)
    assert p.contains_hidden_cards(leaked, state) is True, (
        "a hierarchy position is not a card identity and must never excuse "
        "one — this text leaks rank 1 and must be caught with `roles` present")


def test_logs_and_exceptions_redact_hands() -> None:
    """Hand contents never survive scrub, including in an exception payload."""
    scrubbed = telemetry.scrub({"hands": {"0": {"11": 3}}, "error": "boom"})
    assert scrubbed["hands"] == telemetry.REDACTED
    assert scrubbed["error"] == "boom"


def test_private_delivery_never_falls_back_to_public() -> None:
    """A failed private delivery is withheld, never posted publicly."""
    calls: list[dict] = []
    def _post(url: str, token: str, payload: dict) -> dict:
        calls.append({"url": url})
        return {"ok": False, "error": "user_not_in_channel"}
    config = AppConfig(database_url="postgresql://unused/none", port=1,
                       enabled_platforms=("slack",), reminder_interval_hours=24,
                       stall_threshold_hours=48,                       lobby_expiry_days=7, scheduler_tick_seconds=300,
                       slack_signing_secret="s", slack_bot_token="t")
    adapter = SlackAdapter(SlackCredentials("s", "t"), config, http_post=_post)
    result = adapter.deliver(ViewIntent(
        kind=IntentKind.SEND_PRIVATE.value, audience=Audience.PRIVATE,
        channel_id="C", recipient_id="U", text="Your hand: rank 11.",
        actions=(), game_version=1))
    assert result.delivered is False
    assert [c["url"].rsplit("/", 1)[-1] for c in calls] == ["chat.postEphemeral"]


def test_deterministic_seed_outside_test_mode_refuses_start(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A fixed shuffle seed outside test mode aborts startup (a cheating vector)."""
    from dalmuti4.app import ConfigError, load_config
    monkeypatch.setenv("DATABASE_URL", "postgresql://localhost/none")
    # Pinned, not left to the default: with ENABLED_PLATFORMS unset, load_config
    # now defaults to `mattermost` and raises for the MISSING MATTERMOST_* creds
    # instead — so this test would keep passing with the seed check deleted.
    # Naming the platform whose credentials are supplied is what keeps the
    # raise attributable to the seed, which the message assertion then confirms.
    monkeypatch.setenv("ENABLED_PLATFORMS", "slack")
    monkeypatch.setenv("SLACK_SIGNING_SECRET", "s")
    monkeypatch.setenv("SLACK_BOT_TOKEN", "t")
    monkeypatch.setenv("DALMUTI_DETERMINISTIC_SEED", "42")
    monkeypatch.delenv("DALMUTI_TEST_MODE", raising=False)
    with pytest.raises(ConfigError) as caught:
        load_config()
    assert "DALMUTI_DETERMINISTIC_SEED" in str(caught.value), (
        "the refusal must name the seed, or this test passes on any startup "
        "failure at all")
