"""Pure-lane tests for the demo harness's DRIVER loop.

`tests/test_harness_verifier.py` pins the verdict logic — what the harness
concludes once a game has been played. This file pins the decisions it makes
WHILE playing: which prompt to press, when the table has finished, whether the
awaited human is really seated, and which invocations cannot play a real game
at all. Those decisions used to live inside one loop body where nothing could
reach them without a live Mattermost server and a 30-minute game; they are
extracted now, so they are pinned here at unit speed.

Nothing here touches the network. Every helper under test is a function of an
already-fetched payload, so the fixtures are the payload shapes Mattermost
actually serves: `{"order": [...newest first...], "posts": {...}}`.

The harness is deliberately stdlib-only and lives outside the package, so it
is loaded by file path.
"""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

_HARNESS = Path(__file__).resolve().parents[1] / "scripts" / "mm_demo_game.py"
_spec = importlib.util.spec_from_file_location("mm_demo_game", _HARNESS)
h = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(h)

BOT = "botid"
T0 = 1_000_000


def _page(*posts: dict) -> dict:
    """A Mattermost posts page. `order` is NEWEST FIRST, as the server serves
    it — the ordering the press decision depends on."""
    return {"order": [p["id"] for p in posts],
            "posts": {p["id"]: p for p in posts}}


def _post(pid: str, *, buttons: tuple[str, ...] = (), message: str = "",
          user: str = BOT, at: int = T0, updated: int | None = None) -> dict:
    props = {"attachments": [
        {"text": message,
         "actions": [{"id": b, "name": b, "type": "button"} for b in buttons]}]}
    return {"id": pid, "user_id": user, "create_at": at,
            "update_at": at if updated is None else updated,
            "message": message, "props": props if buttons else {}}


# ---------------------------------------------------------------------------
# The load path itself
# ---------------------------------------------------------------------------

def test_the_harness_loads_by_path_with_no_sys_modules_entry() -> None:
    """Every pure-lane test file loads this harness with
    `spec_from_file_location` + `exec_module` and never registers it in
    `sys.modules`. Module-level machinery that resolves its annotations
    through `sys.modules[cls.__module__]` fails on that path — `@dataclass`
    under `from __future__ import annotations` is the live example — and it
    fails at IMPORT, so one such line takes out every test in all eight files
    that load this harness, at once.
    """
    spec = importlib.util.spec_from_file_location("mm_demo_game_reload",
                                                  _HARNESS)
    module = importlib.util.module_from_spec(spec)
    assert "mm_demo_game_reload" not in sys.modules
    spec.loader.exec_module(module)
    table = module.Table(base="https://mm.example", admin="tok", team={},
                         channel={}, bot={})
    assert table.base == "https://mm.example"


# ---------------------------------------------------------------------------
# Which prompt gets pressed
# ---------------------------------------------------------------------------

def test_only_the_newest_unseen_prompt_is_actionable() -> None:
    """A superseded prompt must never be pressed: the server correctly refuses
    it, and the verifier reads that refusal as the renderer having served a
    control it then denied — a violation against a clean game."""
    seen: set[str] = set()
    page = _page(_post("new", buttons=("pass",)),
                 _post("old", buttons=("pass",)))

    actionable = h._actionable_post(page, seen)

    assert actionable is not None
    assert actionable["id"] == "new"


def test_every_swept_post_is_marked_seen_even_when_not_pressed() -> None:
    """The superseded prompts are consumed by the sweep that skipped them, so
    the next sweep cannot rediscover one and press it late."""
    seen: set[str] = set()
    page = _page(_post("new", buttons=("pass",)),
                 _post("old", buttons=("pass",)),
                 _post("chatter"))

    h._actionable_post(page, seen)

    assert seen == {"new", "old", "chatter"}
    assert h._actionable_post(page, seen) is None, (
        "a second sweep over the same page has nothing left to press")


def test_a_post_without_buttons_is_never_actionable() -> None:
    page = _page(_post("notice", message="Taxation: you sent `9`"))
    assert h._actionable_post(page, set()) is None


def test_an_empty_page_is_never_actionable() -> None:
    assert h._actionable_post({}, set()) is None


def test_a_button_post_newer_than_a_plain_one_still_wins() -> None:
    """`order` is newest first, so the newest BUTTON-bearing post is the
    target even when plainer posts sit either side of it."""
    page = _page(_post("chatter-newest"),
                 _post("prompt", buttons=("playx5x1", "pass")),
                 _post("older-prompt", buttons=("pass",)))

    actionable = h._actionable_post(page, set())

    assert actionable is not None
    assert actionable["id"] == "prompt"


# ---------------------------------------------------------------------------
# When the game is over
# ---------------------------------------------------------------------------

def test_a_game_over_from_the_bot_inside_the_window_is_found() -> None:
    page = _page(_post("go", message="🏆 Game over — @p1 wins!", at=T0 + 5))
    assert h._find_game_over(page, BOT, T0) == "🏆 Game over — @p1 wins!"


def test_final_standings_alone_also_ends_the_game() -> None:
    page = _page(_post("go", message="📊 Final standings\n#  Pts", at=T0 + 5))
    assert h._find_game_over(page, BOT, T0) is not None


def test_a_game_over_from_before_the_window_is_not_this_runs() -> None:
    """Live run R3's failure mode in the other direction: a "Game over" left in
    the channel by the game this run CANCELLED would end the run instantly,
    against a game that never played a card."""
    page = _page(_post("stale", message="🏆 Game over — @p1 wins!",
                       at=T0 - 5_000))
    assert h._find_game_over(page, BOT, T0) is None


def test_an_edited_post_counts_from_its_update_time() -> None:
    """The bound is the LATER of create and update: the standings post is
    rewritten in place, so an announcement created before the window and
    updated inside it belongs to this run."""
    page = _page(_post("go", message="🏆 Game over — @p1 wins!",
                       at=T0 - 5_000, updated=T0 + 5))
    assert h._find_game_over(page, BOT, T0) is not None


def test_a_player_saying_game_over_does_not_end_the_run() -> None:
    page = _page(_post("chat", message="is it Game over yet?", user="human",
                       at=T0 + 5))
    assert h._find_game_over(page, BOT, T0) is None


def test_a_quiet_channel_reports_no_game_over() -> None:
    page = _page(_post("board", message="🎲 round 2", at=T0 + 5))
    assert h._find_game_over(page, BOT, T0) is None


# ---------------------------------------------------------------------------
# Whether the awaited human is seated
# ---------------------------------------------------------------------------

def test_a_fresh_post_naming_the_player_seats_them() -> None:
    page = _page(_post("join", message="@jstillwa took a seat.", at=T0 + 5))
    assert h._human_joined(page, "jstillwa", T0) is True


def test_a_join_from_before_the_lobby_opened_does_not_seat_them() -> None:
    """The lobby's own history mentions everyone who ever played in the
    channel; without the bound the wait would return instantly and start a
    game the human is not in."""
    page = _page(_post("old", message="@jstillwa took a seat.",
                       at=T0 - 60_000))
    assert h._human_joined(page, "jstillwa", T0) is False


def test_an_edit_after_the_lobby_opened_seats_them() -> None:
    page = _page(_post("join", message="@jstillwa took a seat.",
                       at=T0 - 60_000, updated=T0 + 5))
    assert h._human_joined(page, "jstillwa", T0) is True


def test_a_post_naming_somebody_else_does_not_seat_them() -> None:
    page = _page(_post("join", message="@someone-else took a seat.",
                       at=T0 + 5))
    assert h._human_joined(page, "jstillwa", T0) is False


def test_an_empty_channel_seats_nobody() -> None:
    assert h._human_joined({}, "jstillwa", T0) is False


# ---------------------------------------------------------------------------
# The lobby's ack contract
# ---------------------------------------------------------------------------

def test_an_expected_ack_survives_the_accepted_marker() -> None:
    assert h._expect(f"{h.ACCEPTED_MARKER}You've taken a seat.",
                     "You've taken a seat.", "join") is True
    assert h._expect("You've taken a seat.", "You've taken a seat.",
                     "join") is True


def test_a_different_ack_fails_the_lobby_step() -> None:
    assert h._expect(f"{h.REFUSED_MARKER}denied: the game is full",
                     "You've taken a seat.", "join") is False


def test_the_create_ack_is_accepted_bare() -> None:
    assert h._expect_create(
        f"{h.ACCEPTED_MARKER}{h.CREATE_ACK_PREFIX}", "create") is True


def test_the_create_ack_may_carry_a_minted_game_code() -> None:
    """The code is optional — minting falls back to NULL — which is why this
    one ack is checked by prefix plus shape rather than as a literal."""
    assert h._expect_create(
        f"{h.CREATE_ACK_PREFIX} Game code: abc123.", "create") is True
    assert h._expect_create(
        f"{h.CREATE_ACK_PREFIX} Game code: ab123.", "create") is True


def test_the_create_ack_rejects_an_unrecognized_suffix() -> None:
    """A suffix the harness does not recognise means the ack shape changed
    under it, and driving on would test a contract nobody checked."""
    assert h._expect_create(
        f"{h.CREATE_ACK_PREFIX} and something new", "create") is False
    assert h._expect_create(
        f"{h.CREATE_ACK_PREFIX} Game code: TOOLONG9.", "create") is False


def test_the_create_ack_rejects_a_different_prefix() -> None:
    assert h._expect_create("a game is already open here", "create") is False


# ---------------------------------------------------------------------------
# Invocations that cannot play a real game
# ---------------------------------------------------------------------------

def _args(*argv: str):
    return h._build_parser().parse_args(list(argv))


def _with_env(monkeypatch) -> None:
    monkeypatch.setenv("MATTERMOST_URL", "https://mm.example/")
    monkeypatch.setenv("MATTERMOST_BOT_TOKEN", "token")


def test_parser_defaults_are_the_documented_ones() -> None:
    args = _args()
    assert args.players == 4
    assert args.rounds == 2
    assert args.variant == "great-dalmuti"
    assert args.team == "nota404"
    assert args.channel == "test"
    assert args.password == h.DEFAULT_PASSWORD
    assert args.user_prefix == h.USERNAME_PREFIX
    assert args.idle == h.IDLE_LIMIT_SECONDS
    assert args.poll == h.POLL_SECONDS
    assert args.await_player is None
    assert args.require_revolution is None
    assert args.json_out is None
    assert (args.taxation_choice, args.declare_revolution, args.manual_pass,
            args.resume) == (False, False, False, False)


def test_a_valid_invocation_reports_no_usage_error(monkeypatch) -> None:
    _with_env(monkeypatch)
    assert h._usage_error(_args("--players", "5")) is None


def test_a_seat_count_the_variant_cannot_hold_is_a_usage_error(
        monkeypatch, capsys) -> None:
    """Out of range would silently play a DIFFERENT table than the one the
    invocation names, and every seat-shaped invariant would be checked against
    the wrong geometry."""
    _with_env(monkeypatch)
    assert h._usage_error(_args("--players", "9")) == h.EXIT_ENV
    assert h._usage_error(_args("--variant", "president",
                                "--players", "8")) == h.EXIT_ENV
    assert "would silently play a different table" in capsys.readouterr().err


def test_a_revolution_flag_on_a_variant_without_one_is_a_usage_error(
        monkeypatch, capsys) -> None:
    _with_env(monkeypatch)
    assert h._usage_error(_args("--variant", "president",
                                "--declare-revolution")) == h.EXIT_ENV
    assert h._usage_error(_args("--variant", "president",
                                "--require-revolution", "any")) == h.EXIT_ENV
    assert "silently test nothing" in capsys.readouterr().err


def test_a_missing_server_variable_is_a_usage_error(
        monkeypatch, capsys) -> None:
    _with_env(monkeypatch)
    monkeypatch.delenv("MATTERMOST_BOT_TOKEN")
    assert h._usage_error(_args()) == h.EXIT_ENV
    assert "MATTERMOST_BOT_TOKEN is unset" in capsys.readouterr().err


# ---------------------------------------------------------------------------
# Window arithmetic and the render classifier
# ---------------------------------------------------------------------------

def test_render_kind_separates_notices_prompts_and_plain_hands() -> None:
    assert h._render_kind("🔁 Taxation: you sent `9`\nYour hand: `3`") == \
        "notice"
    assert h._render_kind("Your turn:\nYour hand: `3`") == "prompt"
    assert h._render_kind("Your hand: `3`") == "hand"


def test_window_bounds_open_round_one_at_the_run_start() -> None:
    boundaries = [{"at": T0 + 100_000}, {"at": T0 + 200_000}]
    assert h._window_bounds(1, boundaries, T0) == (T0, T0 + 100_000)
    assert h._window_bounds(2, boundaries, T0) == (T0 + 100_000,
                                                   T0 + 200_000)
    assert h._window_bounds(3, boundaries, T0) == (T0 + 200_000, None)


def test_the_last_window_has_no_close() -> None:
    assert h._window_bounds(1, [], T0) == (T0, None)


def test_the_boundary_blackout_covers_the_last_20s_of_a_window() -> None:
    """A DM delivered by the same commit as a round boundary can land either
    side of the announcement, so the tail of a window cannot be trusted to
    describe that window's deal."""
    end = T0 + 100_000
    assert h._in_boundary_blackout(end - 20_001, end) is False
    assert h._in_boundary_blackout(end - 20_000, end) is True
    assert h._in_boundary_blackout(end + 1, end) is True
    assert h._in_boundary_blackout(T0, None) is False


def test_round_ones_dealt_hand_is_the_first_render() -> None:
    """A player only sheds cards by playing, and their first prompt precedes
    their first play by construction."""
    entries = [(T0 + 1_000, "prompt", [1, 2, 3]),
               (T0 + 2_000, "hand", [2, 3])]
    assert h._first_round_snapshot(entries, T0 + 100_000) == [1, 2, 3]


def test_a_first_render_inside_the_blackout_is_no_dealt_hand() -> None:
    entries = [(T0 + 90_000, "prompt", [1, 2, 3])]
    assert h._first_round_snapshot(entries, T0 + 100_000) is None
    assert h._first_round_snapshot([], None) is None


def test_a_later_windows_taxation_notice_is_authoritative_at_once() -> None:
    """In a taxation window the notice IS the post-exchange hand, so it counts
    the moment it lands rather than waiting out the boundary."""
    start = T0 + 100_000
    entries = [(start + 500, "notice", [1, 2, 3])]
    assert h._later_round_snapshot(entries, start, None) == [1, 2, 3]


def test_a_later_windows_prompt_must_clear_the_boundary_first() -> None:
    """A turn prompt riding the boundary commit may still describe the PREVIOUS
    deal, so only one safely past the boundary is read as the dealt hand."""
    start = T0 + 100_000
    assert h._later_round_snapshot(
        [(start + 500, "prompt", [9, 9])], start, None) is None
    assert h._later_round_snapshot(
        [(start + 2_001, "prompt", [9, 9])], start, None) == [9, 9]


def test_renders_from_before_the_windows_slack_are_skipped() -> None:
    start = T0 + 100_000
    entries = [(start - h.BOUNDARY_SLACK_MS - 1, "notice", [1]),
               (start + 500, "notice", [2, 2])]
    assert h._later_round_snapshot(entries, start, None) == [2, 2]


# ---------------------------------------------------------------------------
# Seat geometry and the picker's buttons
# ---------------------------------------------------------------------------

def test_taxation_pairs_shrink_with_the_table() -> None:
    """The (2,1,1,2) exchange needs four distinct seats plus room to spare; a
    table too small for a depth simply has no pair there."""
    assert h._taxation_pairs(5) == [(0, 2), (1, 1)]
    assert h._taxation_pairs(8) == [(0, 2), (1, 1)]
    assert h._taxation_pairs(4) == [(0, 2), (1, 1)]
    assert h._taxation_pairs(3) == [(0, 2)]
    assert h._taxation_pairs(1) == []


def test_offered_ranks_reads_tax_buttons_in_render_order() -> None:
    buttons = [{"id": "taxx12"}, {"id": "taxx11"}, {"id": "pass"},
               {"id": "taxx9"}]
    assert h._offered_ranks(buttons) == [12, 11, 9]
    assert h._offered_ranks([]) == []
