"""Pure-lane tests for the demo harness's verifier logic.

The harness (scripts/mm_demo_game.py) is the only test that runs against the
live Mattermost server, and its verifier decides pass/fail there — a logic
slip costs a 30-minute live game per debug cycle. These synthetic recorders
pin the verdict logic at unit speed. The harness is deliberately stdlib-only
and lives outside the package, so it is loaded by file path.
"""

from __future__ import annotations

import importlib.util
from pathlib import Path

import pytest

_HARNESS = Path(__file__).resolve().parents[1] / "scripts" / "mm_demo_game.py"
_spec = importlib.util.spec_from_file_location("mm_demo_game", _HARNESS)
h = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(h)

T0 = 1_000_000
NAMES = ["p1", "p2", "p3", "p4", "p5"]
BOT = "botid"
PLAYERS = [{"username": u} for u in NAMES]


def _rank_for(deck: int, i: int) -> int:
    return min(12, 3 + i % 9) if deck == 80 else 3 + i % 13


def make_rec(variant: str = "great-dalmuti", *, taxation_choice: bool = False,
             revolution: str | None = None,
             seed_defects: tuple[str, ...] = ()) -> tuple[object, str]:
    """A clean 5-player, 2-round game as a Recorder; `seed_defects` breaks it.

    Timeline: round-1 dealt-hand prompts at T0+1s, one shrinking render, the
    round-over boundary at T0+100s with the full hierarchy, taxation notices
    for the four exchanging seats, the neutral seat's round-2 prompt, then
    Game over with a standings table.
    """
    rec = h.Recorder()
    info = h.VARIANT_INFO[variant]
    deck = info["deck_size"]
    n = [0]

    def post(where, at, text, buttons=(), user=BOT):
        n[0] += 1
        pid = f"post{n[0]}"
        rec.record({
            "id": pid, "user_id": user, "create_at": at, "update_at": at,
            "message": text,
            "props": {"attachments": [
                {"text": text,
                 "actions": [{"id": b, "name": b, "type": "button"}
                             for b in buttons]}]} if buttons else {},
        }, where)
        return pid

    if "stale-previous-game" in seed_defects:
        # A DM the PREVIOUS game in this channel delivered, before this run's
        # window opens: an endgame hand of four cards, the shape an orphaned
        # game's scheduler tick lands.
        post(NAMES[0], T0 - 5_000, "Your hand: `12 12 12 12`")

    sizes = [16] * 5 if deck == 80 else [11, 11, 10, 10, 10]
    if "short-deal" in seed_defects:
        sizes = sizes[:]
        sizes[0] -= 1
    for i, u in enumerate(NAMES):
        hand = " · ".join(str(_rank_for(deck, j)) for j in range(sizes[i]))
        post(u, T0 + 1000 + i, f"Your turn:\nYour hand: `{hand}`",
             buttons=["playx5x1", "pass"])

    post("p1", T0 + 60_000, "Your hand: `4 · 5 5`")
    if "hand-grow" in seed_defects:
        post("p1", T0 + 61_000, "Your hand: `4 · 5 5 · 9 9`")

    roles = info["roles5"]
    hier = ", ".join(f"{i + 1}. @{NAMES[i]} ({roles[i]})" for i in range(5))
    b1 = T0 + 100_000
    post("channel", b1,
         f"🔄 The round is over. New hierarchy — {hier}. "
         f"@p1 leads the next round.")

    if revolution is None or "revolution-taxation-leak" in seed_defects:
        for pos, cards in ((0, 2), (1, 1), (3, 1), (4, 2)):
            u = NAMES[pos]
            sent = " ".join(["9"] * cards)
            got = " ".join(["3"] * cards)
            hand = " · ".join(str(_rank_for(deck, j)) for j in range(sizes[pos]))
            post(u, b1 + 500 + pos,
                 f"🔁 Taxation: you sent `{sent}` and received `{got}`.\n"
                 f"Your hand: `{hand}`")
    if revolution is None:
        board_roles_after = list(roles)
    elif revolution == "ordinary":
        # p2 (Lesser Dalmuti) declares; roles stay as the boundary said.
        post("channel", b1 + 400,
             "@p2 called a revolution. Taxation is cancelled for this deal; "
             "seating, roles, and who leads are unchanged. @p1 leads.")
        board_roles_after = list(roles)
        if "ordinary-roles-moved" in seed_defects:
            board_roles_after[0], board_roles_after[1] = (
                board_roles_after[1], board_roles_after[0])
    elif revolution == "greater":
        # p5 (Greater Peon) declares; the whole order reverses; p5 leads.
        post("channel", b1 + 400,
             "@p5 called a GREATER revolution. Taxation is cancelled for "
             "this deal and the whole order is reversed — every player "
             "swaps places with their opposite, so @p5 leads the first "
             "trick.")
        board_roles_after = list(reversed(roles))
        if "greater-no-reversal" in seed_defects:
            board_roles_after = list(roles)
    else:
        # Loudly, and here: an unknown kind used to fall through with
        # `board_roles_after` unbound, so a typo'd argument surfaced as a
        # NameError from the board post twenty lines below.
        raise ValueError(f"unknown revolution {revolution!r}")
    if revolution is not None and "no-board-snapshot" not in seed_defects:
        points_after = [4, 3, 2, 1, 0]  # GD-048: first finisher gets 4, last gets 0 in a 5-player round
        rows = "\n".join(
            f"{i + 1}. @{NAMES[i]} ({points_after[i]} {'pt' if points_after[i] == 1 else 'pts'}) — 🎴 {board_roles_after[i]} — 16 cards"
            for i in range(5))
        post("channel", b1 + 1000,
             f"🎲 *The Great Dalmuti* — round 2\n🎯 Turn: @p5\n"
             f"🪑 Seats (in seat order, with roles):\n{rows}")
    if "neutral-notice" in seed_defects:
        post("p3", b1 + 700,
             "🔁 Taxation: you sent `9` and received `3`.\nYour hand: `9 9`")

    hand3 = " · ".join(str(_rank_for(deck, j)) for j in range(sizes[2]))
    post("p3", b1 + 30_000, f"Your turn:\nYour hand: `{hand3}`",
         buttons=["playx5x1", "pass"])

    if taxation_choice:
        hand0 = ("1 · 5 5 · 9 · 11 · 12 12" if deck == 80
                 else "3 3 · 7 · 10 · 14 15")
        ranks = [12, 11, 9, 5, 1] if deck == 80 else [3, 7, 10, 14, 15]
        if "picker-order" in seed_defects:
            ranks = list(reversed(ranks))
        post(NAMES[0], b1 + 300,
             f"💰 Taxation: choose 2 more cards to send down.\n"
             f"Your hand: `{hand0}`",
             buttons=[f"taxx{r}" for r in ranks])

    g = b1 + 200_000
    rows = "\n".join(f"{i + 1:<2} {20 - i:>4} {2:>7}  @{NAMES[i]}"
                     for i in range(5))
    go = (f"🏆 Game over — @p1 wins!\n\n📊 Final standings\n```\n"
          f"#  Pts  Rounds  Player\n----------------------\n{rows}\n```")
    post("channel", g, go)
    return rec, go


def _verify(rec, go, *, variant="great-dalmuti", taxation_choice=False,
            manual_pass=False, require_revolution=None, t0=T0):
    h.verify_run(rec, variant=variant, players=PLAYERS, rounds=2,
                 taxation_choice=taxation_choice, manual_pass=manual_pass,
                 bot_id=BOT, t0=t0, game_over_text=go,
                 require_revolution=require_revolution)


def _checks(rec) -> set[str]:
    return {v["check"] for v in rec.violations}


def test_ack_classification() -> None:
    assert h.classify_ack("You played `6 6`. You have left `5`.") == "ok"
    assert h.classify_ack("You passed.") == "ok"
    assert h.classify_ack("You sent `9` down.") == "ok"
    assert h.classify_ack(
        "the table has moved on since that prompt — ask for your turn "
        "prompt again") == "stale"
    assert h.classify_ack("the table has moved; please try again") == "stale"
    assert h.classify_ack("denied: it is not your turn") == "refused"
    assert h.classify_ack(
        "that does not beat the current pile (GD-031)") == "refused"
    assert h.classify_ack("something never seen before") == "unknown"
    # A REDELIVERY of an already-refused event. Its own kind, deliberately not
    # "stale": the stale bucket's violation reads "the renderer serving stale
    # controls", and a replay is neither racing nor a renderer fault. Observed
    # live at resume time, where it classified "unknown" and failed a correct
    # game.
    assert h.classify_ack(
        "that action was already refused; nothing has been applied") == \
        "replayed"
    assert h.classify_ack(h.ack_of(
        "PROMPT\n🚫 that action was already refused; nothing has been "
        "applied", "PROMPT")) == "replayed", (
        "the replay answer arrives APPENDED and marked, like every other "
        "outcome, so it must survive the delta extraction too")


def test_a_replayed_press_is_tolerated_and_reported() -> None:
    """A replay applies nothing, so it is never a violation — but a bucket
    nothing ever reports would hide a redelivery storm, which is why it warns
    rather than passing silently."""
    rec, go = make_rec()
    rec.presses["post-pressed"] = {
        "player": "p1", "button_id": "passx", "button_name": "Pass",
        "outcome": "replayed", "ack": h.REPLAY_ACK_MARKER}

    _verify(rec, go)

    assert "press-ack-unknown" not in _checks(rec), rec.violations
    assert "press-refused" not in _checks(rec), rec.violations
    assert any(w["check"] == "press-ack-replayed" for w in rec.warnings), (
        f"a replay must be said out loud; got {rec.warnings!r}")


def test_replays_do_not_count_against_the_stale_rate() -> None:
    """The stale-rate violation names a specific cause — the renderer serving
    controls for a turn that has moved. Replays are the platform delivering one
    event twice, so folding them into that arithmetic would let a resume-time
    burst trip a violation pointing at the wrong subsystem."""
    rec, go = make_rec()
    for i in range(8):
        rec.presses[f"post-{i}"] = {
            "player": "p1", "button_id": "passx", "button_name": "Pass",
            "outcome": "replayed", "ack": h.REPLAY_ACK_MARKER}

    _verify(rec, go)

    assert "press-stale-rate" not in _checks(rec), rec.violations


def test_president_hands_parse_faces_back_to_internal_ranks() -> None:
    """Every check in the verifier counts and compares INTERNAL ranks, and
    president renders faces. Without the mapping a Queen simply vanishes from a
    parsed hand — which would break deck conservation and the picker-order
    check for every president run, silently and in the direction of passing.
    """
    span = "3 · J J · Q · K · A · 2"

    assert h.parse_cards(span, "president") == [3, 11, 11, 12, 13, 14, 15]
    assert h.parse_hand("Your hand: `J · 2`", "president") == [11, 15]
    # Great Dalmuti unchanged, default included.
    assert h.parse_cards("5 · 9 9 · 12") == [5, 9, 9, 12]
    assert h.parse_hand("Your hand: `5 · 12`") == [5, 12]
    assert h.parse_hand("Your hand: `5 · 12`", "great-dalmuti") == [5, 12]


def test_an_president_deck_counts_correctly_once_faces_map() -> None:
    """The property the mapping exists to protect: 52 cards, and a face-heavy
    hand contributes every one of its cards."""
    assert len(h.parse_cards("J J J J · Q Q Q Q · 2 2 2 2", "president")) == 12


def test_hand_parsing() -> None:
    assert h.parse_hand("Your turn:\nYour hand: `5 · 9 9 · 12`") == [5, 9, 9, 12]
    assert h.parse_hand("Your hand is empty.") == []
    assert h.parse_hand("no hand here") is None


def test_clean_games_produce_no_violations() -> None:
    rec, go = make_rec()
    _verify(rec, go)
    assert rec.violations == [], rec.violations

    rec, go = make_rec("president", taxation_choice=True)
    _verify(rec, go, variant="president", taxation_choice=True)
    assert rec.violations == [], rec.violations


def test_neutral_seat_taxation_notice_is_caught() -> None:
    rec, go = make_rec(seed_defects=("neutral-notice",))
    _verify(rec, go)
    assert "neutral-seat" in _checks(rec)


def test_short_deal_breaks_conservation() -> None:
    rec, go = make_rec(seed_defects=("short-deal",))
    _verify(rec, go)
    assert "deck-conservation" in _checks(rec)


def test_mid_round_hand_growth_is_caught() -> None:
    rec, go = make_rec(seed_defects=("hand-grow",))
    _verify(rec, go)
    assert "hand-growth" in _checks(rec)


def test_picker_order_violation_is_caught() -> None:
    rec, go = make_rec("president", taxation_choice=True,
                       seed_defects=("picker-order",))
    _verify(rec, go, variant="president", taxation_choice=True)
    assert "taxation-picker-order" in _checks(rec)


def test_picker_in_a_non_choice_game_is_caught() -> None:
    rec, go = make_rec(taxation_choice=True)   # built WITH a picker...
    _verify(rec, go, taxation_choice=False)    # ...verified as non-choice
    assert "taxation-choice" in _checks(rec)


def test_ordinary_declaration_is_clean_and_recorded() -> None:
    rec, go = make_rec(revolution="ordinary")
    _verify(rec, go)
    assert rec.violations == [], rec.violations
    assert [d["kind"] for d in rec.declarations] == ["ordinary"]
    assert rec.declarations[0]["declarer"] == "p2"
    assert rec.declarations[0]["window"] == 2


def test_greater_declaration_with_reversal_is_clean() -> None:
    rec, go = make_rec(revolution="greater")
    _verify(rec, go)
    assert rec.violations == [], rec.violations
    assert [d["kind"] for d in rec.declarations] == ["greater"]


def test_taxation_after_a_declaration_is_caught() -> None:
    rec, go = make_rec(revolution="ordinary",
                       seed_defects=("revolution-taxation-leak",))
    _verify(rec, go)
    assert "revolution-cancelled-taxation" in _checks(rec)


def test_greater_without_reversal_is_caught() -> None:
    rec, go = make_rec(revolution="greater",
                       seed_defects=("greater-no-reversal",))
    _verify(rec, go)
    assert "revolution-reversal" in _checks(rec)


def _warnings(rec) -> set[str]:
    return {w["check"] for w in rec.warnings}


def test_unproven_reversal_is_a_violation_only_when_greater_was_REQUIRED() -> None:
    """A run whose whole purpose is proving GD-024 cannot pass on the
    announcement alone.

    Without a role-bearing board snapshot after the declaration, the reversal
    is unverified — the announcement says the order reversed, and nothing
    checks that it did. That is a warning for an ordinary run (a snapshot can
    legitimately be missed) but a FAILURE under `--require-revolution greater`,
    where the exit code is the only thing standing behind the claim. Warnings
    never touch the exit code, so this run would have exited 0 and "proved"
    GD-024 from bot text.
    """
    rec, go = make_rec(revolution="greater",
                       seed_defects=("no-board-snapshot",))
    _verify(rec, go, require_revolution="greater")
    assert "revolution-reversal" in _checks(rec), (
        f"a required greater reversal must be PROVEN; violations "
        f"{rec.violations!r}")

    lenient, go2 = make_rec(revolution="greater",
                            seed_defects=("no-board-snapshot",))
    _verify(lenient, go2)
    assert lenient.violations == [], lenient.violations
    assert "revolution-reversal" in _warnings(lenient), (
        f"the unproven reversal must still be reported; warnings "
        f"{lenient.warnings!r}")


def test_an_unverifiable_ordinary_declaration_is_warned() -> None:
    """The ordinary branch's silence, matched to the greater branch's warning.

    With no snapshot there is nothing to compare the untouched roles against,
    and the check simply did not run — indistinguishable in the output from a
    check that ran and passed.
    """
    rec, go = make_rec(revolution="ordinary",
                       seed_defects=("no-board-snapshot",))
    _verify(rec, go)
    assert rec.violations == [], rec.violations
    assert "revolution-roles" in _warnings(rec), (
        f"an unrun roles comparison must say so; warnings {rec.warnings!r}")


def test_an_ordinary_declaration_that_moves_roles_is_caught() -> None:
    """GD-023 without GD-024: an ordinary revolution cancels the exchange and
    changes nothing else. A board that shows two players having swapped roles
    after one is the reversal firing where it must not — the check existed
    with no test, so nothing proved it could fire."""
    rec, go = make_rec(revolution="ordinary",
                       seed_defects=("ordinary-roles-moved",))
    _verify(rec, go)
    assert "revolution-roles-changed" in _checks(rec), (
        f"violations {rec.violations!r}")


def test_the_window_start_decides_whether_a_previous_game_is_visible() -> None:
    """Where the verification window OPENS is load-bearing, and live run R3
    proved it: an orphaned game's scheduler tick delivered a 4-card endgame
    hand to a player's DM in the seconds between the harness's timestamp and
    the `/dalmuti cancel` that killed that game. The verifier read it as that
    player's round-1 dealt hand and reported 68 cards against an 80-card deck,
    plus the growth from 4 to 16 when the real dealt hand arrived — two
    violations against a clean game.

    Nothing in the verifier needs fixing: a post at or before `t0` is already
    invisible to it. What this pins is the SEMANTICS the harness must then
    honour — the window has to open after the start ack (`play_t0`), because
    an earlier `t0` makes exactly those two violations reappear.
    """
    rec, go = make_rec(seed_defects=("stale-previous-game",))
    _verify(rec, go)
    assert rec.violations == [], (
        f"a DM delivered before the window opened belongs to the previous "
        f"game and must be invisible; got {rec.violations!r}")

    early, go2 = make_rec(seed_defects=("stale-previous-game",))
    _verify(early, go2, t0=T0 - 10_000)
    assert "deck-conservation" in _checks(early), (
        f"premise: an earlier window start readmits the stale hand; "
        f"violations {early.violations!r}")
    assert "hand-growth" in _checks(early)


def test_an_unknown_revolution_kind_fails_loudly() -> None:
    """A typo'd fixture argument must not build a half-game whose missing
    board post then fails an unrelated assertion pages away."""
    with pytest.raises(ValueError):
        make_rec(revolution="graeter")


def test_board_roles_parser_reads_role_rows_only() -> None:
    text = ("🎲 *The Great Dalmuti* — round 2\n🎯 Turn: @p1\n"
            "🪑 Seats (in seat order, with roles):\n"
            "1. @p1 (4 pts) — 👑 Greater Dalmuti — 16 cards  🎲 to act\n"
            "2. @p2 (3 pts) — 🎴 Merchant — finished\n"
            "3. @p3 (2 pts) — 12 cards\n")           # roleless row: 2 fields only
    roles = h.board_roles(text)
    assert roles == {"p1": "Greater Dalmuti", "p2": "Merchant"}


def test_choose_declares_only_when_asked() -> None:
    btns = [{"id": "declarexrevolution", "name": "Call a revolution"},
            {"id": "declinexrevolution", "name": "Decline"}]
    assert h.choose(btns)["id"] == "declinexrevolution"
    assert h.choose(btns, declare=True)["id"] == "declarexrevolution"
    # The flag must not disturb ordinary play preference.
    play = [{"id": "playx5x1", "name": "Play"}, {"id": "pass", "name": "Pass"}]
    assert h.choose(play, declare=True)["id"] == "playx5x1"


def test_missing_required_revolution() -> None:
    ordinary = [{"kind": "ordinary"}]
    greater = [{"kind": "greater"}]
    assert h.missing_required_revolution([], "any") is True
    assert h.missing_required_revolution(ordinary, "any") is False
    assert h.missing_required_revolution(ordinary, "greater") is True
    assert h.missing_required_revolution(greater, "greater") is False
    assert h.missing_required_revolution([], None) is False
