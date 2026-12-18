"""Short game codes: `ace351` instead of a 32-character hex id.

The typed escape hatch is only usable if the token in it is typeable. A
`uuid4().hex` is neither memorable nor transcribable, and it is printed on the
one surface a player reads every turn — so the DM hint asked people to copy 32
characters of hex to take their turn.

A code is a short dictionary word plus three digits. It is an IDENTIFIER, not a
capability: it names a game, and naming a game buys the holder nothing that
holding a seat does not already give them. Uniqueness is required only among
LIVE games, so a code is recycled once its game ends — which is what keeps the
namespace small enough to stay memorable.

# oft: test -> req~dom.dalmuti4.game-codes~1
# oft: test -> req~q.usability~1
# oft: test -> req~data.model~1
# oft: test -> req~sec.access-control~1
"""

from __future__ import annotations

import importlib.util
import random
import re
from pathlib import Path
from uuid import uuid4

import pytest

from dalmuti4 import commands as c
from dalmuti4 import gamecode, http_api, presentation
from dalmuti4.contracts import (
    AppConfig,
    GameCommand,
    GameRecord,
    GameView,
    PlayProposal,
    Surface,
    Variant,
)

#: The shape, restated here rather than imported: a test that asserted against
#: `gamecode.CODE_PATTERN` would pass for any pattern the module happened to
#: hold. Byte-identical to it on purpose, ASCII digit class included.
# qlty-ignore(radarlint-python:python:S6353): mirrors gamecode.CODE_PATTERN.
CODE_SHAPE = re.compile(r"\A[a-z]{2,3}[0-9]{3}\Z")

#: Screened out by hand. Not an exhaustive filter — the list is curated, and
#: this is the regression guard that keeps a careless addition from landing.
_UNWANTED = frozenset({
    "ass", "tit", "fag", "gyp", "jap", "sex", "pot", "gun", "war", "die",
    "kkk", "nig", "cum", "pee", "poo", "bum", "hoe", "pis", "god", "jew",
})


# --- the vocabulary --------------------------------------------------------


def test_every_word_is_two_or_three_lowercase_letters() -> None:
    """The shape is the whole contract: a code has to be sayable over a call
    and typeable without a second look."""
    for word in gamecode.WORDS:
        assert re.fullmatch(r"[a-z]{2,3}", word), f"{word!r} is not 2-3 lowercase ascii letters"


def test_the_word_list_is_deduplicated() -> None:
    """A duplicate silently halves that word's share of the namespace and
    makes the collision arithmetic below a lie."""
    assert len(set(gamecode.WORDS)) == len(gamecode.WORDS), (
        f"duplicates: "
        f"{sorted(w for w in set(gamecode.WORDS) if list(gamecode.WORDS).count(w) > 1)}")


def test_the_word_list_carries_nothing_unwanted() -> None:
    """Codes are shown to players and read aloud at tables. The list is
    curated by hand; this pins the screening so a later addition cannot
    quietly reintroduce something."""
    assert not (set(gamecode.WORDS) & _UNWANTED), (
        f"screened words present: {sorted(set(gamecode.WORDS) & _UNWANTED)}")


def test_the_namespace_is_large_enough_to_make_collisions_rare() -> None:
    """Uniqueness is only required among LIVE games, and a deployment holds a
    handful. The list has to be big enough that the retry loop is a safety net
    rather than the normal path."""
    assert len(gamecode.WORDS) >= 150, len(gamecode.WORDS)
    assert len(gamecode.WORDS) * 900 >= 100_000


# --- minting ---------------------------------------------------------------


def test_a_minted_code_is_a_word_and_three_digits() -> None:
    minted = {gamecode.mint(random.Random(seed)) for seed in range(200)}

    for code in minted:
        assert CODE_SHAPE.fullmatch(code), code
        assert code[:-3] in gamecode.WORDS, code
    assert len(minted) > 100, (
        f"a seeded sweep must not collapse onto a handful of codes; got "
        f"{len(minted)} distinct")


def test_the_digits_never_lead_with_zero() -> None:
    """Three digits, always three: a leading zero invites someone to drop it
    when retyping, and `ace51` then names no game."""
    for seed in range(200):
        assert gamecode.mint(random.Random(seed))[-3] != "0"


def test_a_code_is_told_apart_from_a_hex_id_by_shape() -> None:
    assert gamecode.looks_like_code("ace351") is True
    assert gamecode.looks_like_code("ox100") is True
    assert gamecode.looks_like_code(uuid4().hex) is False, (
        "a 32-character hex id is not a code")
    assert gamecode.looks_like_code("351") is False
    assert gamecode.looks_like_code("ace35") is False
    assert gamecode.looks_like_code("acer351") is False
    assert gamecode.looks_like_code("") is False


# --- minting against a repository ------------------------------------------


def _config() -> AppConfig:
    return AppConfig(
        database_url="postgresql://unused/none", port=8123,
        enabled_platforms=("mattermost",), reminder_interval_hours=24,
        stall_threshold_hours=48, lobby_expiry_days=7,
        scheduler_tick_seconds=300, deterministic_seed=11)


class _CodeRepo:
    """A repository whose live games are a fixed set of codes."""

    def __init__(self, taken: set[str] | None = None) -> None:
        self.taken = taken or set()
        self.config = _config()
        self.lookups: list[str] = []

    def load_live_game(self, token: str, installation_id=None):
        self.lookups.append(token)
        if token in self.taken:
            return GameRecord("G-other", 1, Variant.GREAT_DALMUTI, "active", {})
        return None


def test_minting_retries_past_a_code_another_live_game_holds() -> None:
    """A collision is rare but the user asked for it to be handled, and the
    retry is where that happens — the unique index below is the backstop for
    the race this check cannot see."""
    repo = _CodeRepo()
    first = gamecode.mint(random.Random(3))
    repo.taken = {first}

    minted = c.mint_game_code(repo, random.Random(3))  # type: ignore[arg-type]

    assert minted is not None and minted != first, (
        f"the taken code must be retried past; got {minted!r}")
    assert repo.lookups[0] == first, (
        f"the first candidate is checked against live games; got "
        f"{repo.lookups!r}")


def test_minting_gives_up_rather_than_failing_a_game() -> None:
    """A vanity code must never cost a player their game. With every candidate
    taken, minting returns None and creation proceeds on the hex id alone."""
    class _AllTaken(_CodeRepo):
        def load_live_game(self, token: str, installation_id=None):
            return GameRecord("G", 1, Variant.GREAT_DALMUTI, "active", {})

    repo = _AllTaken()

    assert c.mint_game_code(repo, random.Random(1)) is None  # type: ignore[arg-type]


def test_minting_survives_a_repository_that_cannot_answer() -> None:
    """Best-effort, like every other read on this path: a store that cannot be
    queried yields an unchecked code rather than blocking creation. The unique
    index still refuses a genuine duplicate."""
    class _Down:
        config = _config()

        def load_live_game(self, token: str, installation_id=None):
            raise RuntimeError("datastore down")

    minted = c.mint_game_code(_Down(), random.Random(1))  # type: ignore[arg-type]

    assert minted is not None and CODE_SHAPE.fullmatch(minted), minted


# --- the migration ---------------------------------------------------------


_MIGRATIONS = Path(__file__).resolve().parents[1] / "src" / "dalmuti4" / "migrations"


def _migration_sql() -> str:
    """The migration's STATEMENTS, with `--` commentary stripped.

    The assertions below are about what the file executes and in what order,
    and this file's comments discuss the very statements they precede — so
    reading the raw text would let prose about the index satisfy a check meant
    for the index itself.
    """
    matches = sorted(_MIGRATIONS.glob("*_game_codes.sql"))
    assert len(matches) == 1, f"expected one game-code migration; got {matches}"
    return "\n".join(
        line.split("--", 1)[0]
        for line in matches[0].read_text(encoding="utf-8").splitlines())


def test_the_migration_adds_the_column_the_index_and_a_backfill() -> None:
    """All three in one file, in that order. The index must come AFTER the
    backfill or the deploy would have to satisfy uniqueness before the rows
    that need it exist."""
    sql = _migration_sql()
    lowered = " ".join(sql.lower().split())

    assert "add column" in lowered and "game_code" in lowered
    assert "unique index" in lowered
    assert "where status in ('lobby', 'active')" in lowered, (
        f"the index must be PARTIAL — a code is unique among LIVE games only, "
        f"which is what lets an ended game's code be reused; got {lowered!r}")
    assert lowered.index("update games") < lowered.index("unique index"), (
        "the backfill runs before the index that would police it")


def test_the_migrations_backfill_words_are_all_real_list_entries() -> None:
    """The harness of this file: SQL cannot import the Python word list, so
    the migration carries its own copy. This is what stops the two drifting —
    the same cross-check the harness literals get."""
    words = re.findall(r"'([a-z]{2,3})'", _migration_sql())

    assert words, "the backfill must inline the words it assigns"
    assert set(words) <= set(gamecode.WORDS), (
        f"words in the migration that are not in the curated list: "
        f"{sorted(set(words) - set(gamecode.WORDS))}")


def test_the_backfill_cannot_collide_with_itself() -> None:
    """A random backfill could mint the same code twice and then fail the
    index it is about to create, aborting a deploy over a vanity column. The
    assignment is positional instead, so it is unique by construction."""
    lowered = " ".join(_migration_sql().lower().split())

    assert "row_number()" in lowered, (
        f"the backfill assigns positionally, never randomly; got {lowered!r}")
    assert "random()" not in lowered, (
        "randomness here can collide with itself and fail the index")


# --- resolution ------------------------------------------------------------


GAME_ID = uuid4().hex
CODE = "ace351"
DM = "C_DM"


class _ResolvingRepo:
    """Resolves a token the way the real store does: code first, then id,
    among LIVE games only."""

    def __init__(self, *, live: bool = True) -> None:
        self.record = GameRecord(GAME_ID, 4, Variant.GREAT_DALMUTI, "active",
                                 _active_state(), CODE)
        self.live = live
        self.config = _config()
        self.audits: list[object] = []
        self.committed: GameRecord | None = None
        self.receipts: dict[tuple[str, str], object] = {}

    def find_event_receipt(self, platform, event_id):
        return self.receipts.get((platform, event_id))

    def record_event_receipt(self, receipt) -> None:
        self.receipts.setdefault((receipt.platform, receipt.event_id), receipt)

    def load_by_channel(self, channel_id: str):
        return None

    def resolve_installation(self, platform, workspace_id):
        return "I1" if workspace_id else None

    def load_live_game(self, token: str, installation_id=None):
        if installation_id not in (None, "I1") or not self.live:
            return None
        if token.lower() == CODE or token == GAME_ID:
            return self.record
        return None

    def channel_of(self, game_id: str):
        """ID-EXACT, like the real store's `WHERE game_id = %s`.

        Answering unconditionally would make this double incapable of failing:
        `_delivery_channel` looks a game up by whatever token the command
        carries, so a permissive stub reports success for a CODE that the real
        query would never match, and the views of every code-named play would
        silently go undelivered in production while the test stayed green.
        """
        return "C_TABLE" if game_id == GAME_ID else None

    def commit_turn(self, record, expected_version, receipt, audit_events,
                    deadline=None, play=None, retire_board=False):
        self.audits.extend(audit_events)
        self.record_event_receipt(receipt)
        self.committed = GameRecord(record.game_id, expected_version + 1,
                                    record.variant, record.status, record.state,
                                    record.game_code)
        self.record = self.committed
        return self.committed

    def write_audit(self, event) -> None:
        self.audits.append(event)

    def clear_deadline(self, game_id: str) -> None:
        return None


def _active_state() -> dict[str, object]:
    return {
        "variant": "great-dalmuti",
        "seats": ["p0", "p1"],
        "hands": {"0": {"5": 2, "8": 1}, "1": {"6": 3}},
        "trick_state": "trick_live", "current_seat": 0,
        "consecutive_passes": 0, "seats_holding_cards": [0, 1],
        "last_seat_to_play": 1, "finish_order": [],
        "pile": {"is_open": False, "rank": 9, "count": 2, "played_by_seat": 1},
        "round_number": 1, "round_limit": 4, "play_sequence": 3,
        "seat_last_sequence": {"0": 1, "1": 3}, "manual_pass": True,
    }


def _play(token: str, actor: str = "p0", event: str = "E") -> GameCommand:
    from support import game_driver
    return game_driver.play_by_code(actor, event, token, 5, 2, channel=DM)


def _route(repo, command):
    prior = c._repository
    c.bind_repository(repo)
    try:
        return c.route(command, now="2026-08-17T00:00:00Z")
    finally:
        c.bind_repository(prior)


def test_a_code_names_its_game_from_a_channel_that_holds_none() -> None:
    repo = _ResolvingRepo()

    dispatch = _route(repo, _play(CODE))

    assert dispatch.denial is None, dispatch.denial
    assert repo.committed is not None, "the code must reach the game"


def test_a_code_resolves_however_it_was_capitalized() -> None:
    """Players retype codes from a DM, and phone keyboards capitalize. A code
    that only works in lowercase is a code that fails at the moment it is
    needed."""
    for token in ("ACE351", "Ace351", "aCe351"):
        repo = _ResolvingRepo()
        dispatch = _route(repo, _play(token, event=f"E-{token}"))
        assert dispatch.denial is None, f"{token}: {dispatch.denial}"


def test_the_hex_id_still_works_forever() -> None:
    """Existing DM history is full of hex ids, printed by every prompt this
    build replaces. They must keep resolving or a player scrolling back finds
    a command that no longer works."""
    repo = _ResolvingRepo()

    assert _route(repo, _play(GAME_ID)).denial is None


def test_an_unknown_token_is_refused_in_words_that_admit_codes() -> None:
    repo = _ResolvingRepo()

    dispatch = _route(repo, _play("zzz999"))

    assert dispatch.denial is not None
    assert "code" in dispatch.denial.lower(), (
        f"the refusal must admit that codes are accepted, or a player who "
        f"typed one correctly is told their id was wrong; got "
        f"{dispatch.denial!r}")


def test_a_dead_games_code_names_nothing() -> None:
    """Uniqueness is scoped to live games precisely so a code can be recycled.
    The other half of that bargain is that an ended game stops answering to
    its own code."""
    repo = _ResolvingRepo(live=False)

    assert _route(repo, _play(CODE)).denial is not None
    assert repo.committed is None


def test_a_named_game_is_normalized_to_its_id_before_anything_uses_it() -> None:
    """The open defect the code feature introduced: a token is whatever the
    PLAYER typed, and everything downstream of the load treats
    `args["game_id"]` as a game ID — `_delivery_channel` looks the game up with
    it, and the auto-pass cascade stamps it into synthetic commands. A code
    left un-normalized reaches those as a code, where an id-exact lookup finds
    nothing.

    Normalizing once, at the point the record is confirmed, is what keeps the
    rest of route from needing to know the difference.
    """
    repo = _ResolvingRepo()

    dispatch = _route(repo, _play(CODE))

    assert dispatch.denial is None, dispatch.denial
    assert dispatch.command.args["game_id"] == GAME_ID, (
        f"the routed command must carry the resolved ID, not the token the "
        f"player typed; got {dispatch.command.args['game_id']!r}")


def test_a_code_named_plays_views_reach_the_games_channel() -> None:
    """The consequence that made normalization load-bearing rather than tidy:
    `_delivery_channel` resolves a named game's own channel so the public board
    does not land in the player's DM. It looks the game up BY ID, so a code
    reaching it resolves nothing and suppresses every view of the turn."""
    repo = _ResolvingRepo()

    prior = c._repository
    c.bind_repository(repo)
    try:
        dispatch = c.route(_play(CODE), now="2026-08-17T00:00:00Z")
        resolved = http_api._delivery_channel(dispatch.command)
    finally:
        c.bind_repository(prior)

    assert resolved == "C_TABLE", (
        f"a code-named play's board belongs at the table; got {resolved!r}")


def test_the_auto_pass_cascade_carries_the_resolved_id() -> None:
    """The cascade builds synthetic commands from the routed one and re-reads
    the game through the same resolution. Normalization means those carry an
    id, so a nested route never has to resolve a player's typed token again —
    and a code whose game ended mid-cascade cannot silently re-point them."""
    repo = _ResolvingRepo()

    prior = c._repository
    c.bind_repository(repo)
    try:
        dispatch = c.route(_play(CODE), now="2026-08-17T00:00:00Z")
    finally:
        c.bind_repository(prior)

    assert c._load_target_game(repo, dispatch.command) is not None, (
        "the normalized command must still resolve its game")
    assert CODE not in dispatch.command.args.values()


def test_a_code_is_not_a_capability() -> None:
    """The whole security position in one test: a code is printed in a DM and
    a DM can be forwarded, so naming a game must buy nothing. Authorization
    runs against the named game's roster exactly as against the channel's."""
    repo = _ResolvingRepo()

    dispatch = _route(repo, _play(CODE, actor="stranger", event="E-stranger"))

    assert dispatch.denial is not None
    assert repo.committed is None, "a stranger with a valid code commits nothing"


# --- what the prompt prints ------------------------------------------------


def _prompt(game_token: str | None) -> str:
    view = GameView(game_id=GAME_ID, game_version=4, audience_id="p0",
                    surface=Surface.TURN_PROMPT)
    ranks = tuple(PlayProposal(Variant.GREAT_DALMUTI, 0, rank, 1, 0)
                  for rank in range(1, presentation.MAX_PROMPT_ACTIONS + 4))
    return presentation.render_turn_prompt(
        view, {5: 2}, ranks, pile={"is_open": True},
        game_token=game_token).text


def test_the_hints_print_the_code_when_the_game_has_one() -> None:
    text = _prompt(CODE)

    assert f"/dalmuti play <rank> <count> [wilds] {CODE}" in text, text
    assert GAME_ID not in text, (
        f"the hex id must not appear beside the code — two tokens for one "
        f"game is two things to get wrong; got {text!r}")


def test_the_hints_fall_back_to_the_hex_id() -> None:
    """A game minted before codes existed, or one whose mint gave up, still
    has to print something typeable."""
    text = _prompt(None)

    assert f"/dalmuti play <rank> <count> [wilds] {GAME_ID}" in text, text


def test_the_generic_hint_prints_the_code_too() -> None:
    view = GameView(game_id=GAME_ID, game_version=4, audience_id="p0",
                    surface=Surface.TURN_PROMPT)
    text = presentation.render_turn_prompt(
        view, {5: 2}, (PlayProposal(Variant.GREAT_DALMUTI, 0, 5, 2, 0),),
        pile={"is_open": False, "rank": 9, "count": 2},
        game_token=CODE).text

    assert text.splitlines()[-1] == (
        f"⌨️ Or type: `/dalmuti play <rank> <count> [wilds] {CODE}` — works here in "
        f"this DM."), text.splitlines()[-1]


def test_the_printed_code_round_trips_through_both_adapters() -> None:
    """What the prompt prints is what a player types. A code that the parser
    then reads as something other than a game token would be a hint pointing
    at a command that cannot work."""
    import json
    import urllib.parse

    from dalmuti4.adapters.mattermost import (
        MattermostAdapter,
        MattermostCredentials,
    )
    from dalmuti4.adapters.slack import SlackAdapter, SlackCredentials
    from dalmuti4.contracts import InboundRequest

    typed = (_prompt(CODE).splitlines()[-2].split("`")[1]
             .removeprefix("/dalmuti ")
             .replace("<rank>", "5").replace("<count>", "2").replace("[wilds] ", ""))
    assert typed.endswith(CODE), typed

    slack = SlackAdapter(SlackCredentials(signing_secret="s",
                                          bot_token="xoxb"), _config(),
                         http_post=lambda *a: {"ok": True})
    mm = MattermostAdapter(
        MattermostCredentials("t", "b", "https://mm.test", "https://s.test"),
        _config(), http_post=lambda *a, **k: {"id": "p"},
        http_get=lambda u, t: {"id": "bot"})

    slack_cmd = slack.to_command(InboundRequest(
        platform="slack", headers={},
        body=urllib.parse.urlencode({
            "command": "/dalmuti", "text": typed, "user_id": "U",
            "channel_id": DM, "team_id": "T", "trigger_id": "g"}).encode(),
        received_at=""))
    mm_cmd = mm.to_command(InboundRequest(
        platform="mattermost", headers={},
        body=urllib.parse.urlencode({
            "token": "t", "command": "/dalmuti", "text": typed, "user_id": "u",
            "channel_id": DM, "team_id": "t", "trigger_id": "g",
            "post_id": ""}).encode(),
        received_at=""))
    _ = json

    for name, command in (("slack", slack_cmd), ("mattermost", mm_cmd)):
        assert command.args.get("game_id") == CODE, (
            f"{name}: the printed code must parse back as the game token; got "
            f"{command.args!r}")


def test_the_board_headline_carries_the_code() -> None:
    """The channel is where a player looks the code up when their DM has
    scrolled away, so the board is the one public surface that should name it.
    It is public information by construction — the code identifies a game, and
    the game's existence is already the channel's most visible fact."""
    view = GameView(game_id=GAME_ID, game_version=4, audience_id="channel",
                    surface=Surface.BOARD)
    projection = {"variant": "great-dalmuti", "seats": ["p0"],
                  "round_number": 3, "cards_remaining": {"0": 5}}

    text = presentation.render_board(view, projection, game_token=CODE).text

    assert text.splitlines()[0] == (
        f"🃏 *great-dalmuti* — round 3 · `{CODE}`"), text.splitlines()[0]


def test_a_board_with_no_code_renders_exactly_as_before() -> None:
    """Games minted before codes existed, and any whose mint gave up, must
    produce a byte-identical headline — the board is the most frequently
    posted message in the product."""
    view = GameView(game_id=GAME_ID, game_version=4, audience_id="channel",
                    surface=Surface.BOARD)
    projection = {"variant": "great-dalmuti", "seats": ["p0"],
                  "round_number": 3, "cards_remaining": {"0": 5}}

    default = presentation.render_board(view, projection).text
    explicit_none = presentation.render_board(view, projection,
                                              game_token=None).text

    assert default == explicit_none
    assert default.splitlines()[0] == "🃏 *great-dalmuti* — round 3"


def test_a_lobby_board_names_its_code_with_no_round_yet() -> None:
    """A lobby has no round number, and the lobby is exactly when a player
    most needs the code — to hand it to somebody who is joining."""
    view = GameView(game_id=GAME_ID, game_version=1, audience_id="channel",
                    surface=Surface.BOARD)

    text = presentation.render_board(
        view, {"variant": "great-dalmuti", "seats": ["p0"]},
        game_token=CODE).text

    assert text.splitlines()[0] == f"🃏 *great-dalmuti* · `{CODE}`"


# --- what every private message names --------------------------------------
#
# A player in two games reads both games' DMs in the same place, from the same
# sender, and until now nothing near the top of a prompt said which table it
# came from. The board has always named its game in its headline; this is the
# same fact on the surface a player actually acts from.


def _record(game_code: str | None,
            state: dict[str, object] | None = None) -> GameRecord:
    return GameRecord(GAME_ID, 4, Variant.GREAT_DALMUTI, "active",
                      _active_state() if state is None else state, game_code)


def _dm(surface: Surface, *, game_code: str | None = CODE,
        state: dict[str, object] | None = None, audience: str = "p0",
        text: str | None = None) -> str:
    """One private message as it is actually delivered, through the real seam.

    `http_api.render_view` rather than a renderer, because the seam is what
    names the game: a renderer driven directly proves only its own body, and
    the whole point of stamping in one place is that no renderer has to know.
    """
    view = GameView(game_id=GAME_ID, game_version=4, audience_id=audience,
                    surface=surface, text=text)
    return http_api.render_view(view, DM, _record(game_code, state)).text


def _taxing_state() -> dict[str, object]:
    """Seat 0 owing a freely-chosen return — the taxation picker's own state,
    with the round paused and no seat holding the turn."""
    return {**_active_state(), "current_seat": None,
            "taxation_window": {"0": 2}}


def _declaring_state() -> dict[str, object]:
    """Seat 0 holding an OPEN declaration window (GD-025a) — the other paused
    shape, and the one private prompt that names no token of its own."""
    return {**_active_state(), "current_seat": None,
            "revolution": {"seat": "0", "window": "open"}}


#: Every shape a private message takes, keyed by the branch that produces it.
#: Swept rather than asserted one at a time because the requirement is EVERY
#: game-scoped private message: a check that named five of the six shapes
#: would prove the wrong thing, and the sixth is exactly the one an edit
#: forgets.
PRIVATE_SHAPES: dict[str, dict] = {
    "hand": {"surface": Surface.HAND},
    "turn prompt": {"surface": Surface.TURN_PROMPT},
    "taxation picker": {"surface": Surface.TURN_PROMPT,
                        "state": _taxing_state()},
    "revolution prompt": {"surface": Surface.TURN_PROMPT,
                          "state": _declaring_state()},
    "off-turn hand": {"surface": Surface.TURN_PROMPT, "audience": "p1"},
    "rules": {"surface": Surface.RULES},
    "unlock notice": {"surface": Surface.RULES,
                      "text": "🏆 Achievement unlocked!\n🃏 Gang of Four — "
                              "led a four-card set."},
}


@pytest.mark.parametrize("shape", sorted(PRIVATE_SHAPES))
def test_every_private_message_names_its_game(shape: str) -> None:
    """The whole point of the change: a player holding two games can tell which
    table a DM belongs to without reading it to the end.

    The FIRST line rather than anywhere in the text, because that is the part a
    client shows in a notification and in a collapsed post — and because
    `compact_if_oversized` truncates from the tail, so a leading line is the
    only one guaranteed to survive a message at the budget.
    """
    text = _dm(**PRIVATE_SHAPES[shape])

    assert text.splitlines()[0] == f"🃏 Game `{CODE}`", (
        f"{shape}: the first line must name the game; got "
        f"{text.splitlines()[0]!r}")


@pytest.mark.parametrize("shape", sorted(PRIVATE_SHAPES))
def test_a_private_message_falls_back_to_the_hex_id(shape: str) -> None:
    """A game minted before codes existed, and one whose mint gave up, still
    has to say which game it is — the hex id is the only name it has, and a
    line reading "Game `None`" would be worse than the silence it replaced."""
    text = _dm(game_code=None, **PRIVATE_SHAPES[shape])

    assert text.splitlines()[0] == f"🃏 Game `{GAME_ID}`", (
        f"{shape}: got {text.splitlines()[0]!r}")


def test_the_recap_dm_names_its_game() -> None:
    """The recap is the seventh private shape — a delivery-time expansion,
    never minted at commit — so it is stamped at the same single seam as
    every other private DM. It needs a play log that answers a non-empty
    window, so this binds one rather than using the sweep's repo-less `_dm`.
    """
    from types import SimpleNamespace

    class _Repo:
        def plays_from(self, game_id, round_number, from_sequence, limit=12):
            return ((SimpleNamespace(seat_index=1, action="play", rank=7,
                                     count=2, sequence=6),), False)

        def lead_sequences(self, game_id, round_number):
            return (6,)

    state = {**_active_state(), "seat_last_sequence": {"0": 5}}
    record = GameRecord(GAME_ID, 4, Variant.GREAT_DALMUTI, "active", state,
                        CODE)
    view = GameView(game_id=GAME_ID, game_version=4, audience_id="p0",
                    surface=Surface.RECAP)
    prior = c._repository
    c.bind_repository(_Repo())  # type: ignore[arg-type]
    try:
        text = http_api.render_view(view, DM, record).text
    finally:
        c.bind_repository(prior)

    assert "What you missed" in text, (
        f"the window must render non-empty; got {text!r}")
    assert text.splitlines()[0] == f"🃏 Game `{CODE}`", (
        f"the recap DM must name its game first; got "
        f"{text.splitlines()[0]!r}")


def test_a_coded_games_private_message_prints_no_hex_id() -> None:
    """The rule the typed hint already follows, now for the whole message: two
    tokens for one game is two things to get wrong, so a coded game's DM names
    the code and never the hex id beside it."""
    for shape, kwargs in PRIVATE_SHAPES.items():
        text = _dm(**kwargs)
        assert GAME_ID not in text, f"{shape}: {text!r}"


def test_a_named_message_at_the_budget_still_fits_one_post() -> None:
    """The game line goes on BEFORE the budget check, never after. Naming the
    game on an intent that already filled `MAX_MESSAGE_CHARS` would push it
    over on the way out; naming it first means the truncation that keeps it
    inside cuts from the tail, which is the end the game line is not on."""
    oversized = "x" * (presentation.MAX_MESSAGE_CHARS + 500)

    text = _dm(Surface.HAND, text=oversized)

    assert len(text) <= presentation.MAX_MESSAGE_CHARS, len(text)
    assert text.splitlines()[0] == f"🃏 Game `{CODE}`", text.splitlines()[0]


def test_the_public_surfaces_keep_their_own_first_line() -> None:
    """Neither public surface is stamped. The board already names the game in
    its headline, and a second line saying it again would push the board's own
    first line down on the most frequently posted message in the product; an
    announcement is a channel post, where the game is the channel's own most
    visible fact."""
    board = _dm(Surface.BOARD, audience="channel")
    announcement = _dm(Surface.ANNOUNCEMENT, audience="channel")

    assert board.splitlines()[0] == f"🃏 *great-dalmuti* — round 1 · `{CODE}`"
    assert not announcement.startswith("🃏 Game"), announcement.splitlines()[0]


def test_the_gameless_badge_page_names_no_game() -> None:
    """The one private answer that is deliberately NOT named: `achievements`
    browses a player's LIFETIME counters, is answered on the ack rather than as
    a view precisely because it belongs to no game, and there is no game whose
    name would be true on it."""
    from dalmuti4 import achievements

    page = presentation.render_achievements_page(achievements.evaluate(None),
                                                 achievements.CATEGORIES)

    assert not page.startswith("🃏 Game"), page.splitlines()[0]


def test_no_private_view_is_built_outside_the_naming_seam() -> None:
    """What makes ONE stamping point sound rather than merely tidy.

    Every renderer that hardcodes `Audience.PRIVATE` is reached from
    `http_api.render_view` and from nowhere else, so a private message cannot
    reach a player without passing the line that names its game. The sweeps
    above all enter through that seam, so none of them could see a second
    emitter rendering its own private view — it would deliver an unnamed
    message with every test in this file still green.

    Derived from the module's own source rather than a list written here: a new
    private renderer joins the sweep by existing, which is the property a
    hand-copied list cannot have.
    """
    src = Path(__file__).resolve().parents[1] / "src" / "dalmuti4"
    text = (src / "presentation.py").read_text(encoding="utf-8")
    bodies = {name: body for name, body in
              ((chunk.split("(", 1)[0], chunk)
               for chunk in text.split("\ndef ")[1:])}
    private = {name for name, body in bodies.items()
               if name.startswith("render_") and "Audience.PRIVATE" in body}
    assert private, "premise: presentation renders the private surfaces"

    callers: dict[str, set[str]] = {}
    for path in sorted(src.rglob("*.py")):
        if path.name == "presentation.py":
            continue
        source = path.read_text(encoding="utf-8")
        for name in private:
            if f"{name}(" in source:
                callers.setdefault(name, set()).add(path.name)

    assert callers == {name: {"http_api.py"} for name in sorted(private)}, (
        f"a private view is rendered outside the seam that names its game: "
        f"{ {k: sorted(v) for k, v in sorted(callers.items())} }")


_HARNESS = Path(__file__).resolve().parents[1] / "scripts" / "mm_demo_game.py"
_HARNESS_SPEC = importlib.util.spec_from_file_location("mm_demo_game", _HARNESS)
h = importlib.util.module_from_spec(_HARNESS_SPEC)
_HARNESS_SPEC.loader.exec_module(h)


def test_the_game_line_is_invisible_to_every_check_the_harness_runs() -> None:
    """The stamped line rides into every DM the live driver reads
    (`scripts/mm_demo_game.py`), which classifies each message by content,
    parses hands out of it for the deck-conservation check, and recovers a
    press ack as the delta against the text the post first showed.

    Held against the harness MODULE, and by comparing each reading of the
    stamped message with the same reading of the message without its first
    line: an assertion on copies of its regexes would pass for regexes the
    harness no longer has, and the cost of finding this in the live lane is a
    30-minute re-run per debug cycle.
    """
    markers = (h.TAX_NOTICE_MARKER, h.TAX_PICKER_MARKER, h.PLAY_ACK_MARKER,
               h.TAX_ACK_MARKER, h.ROUND_OVER_MARKER, h.AUTO_PASS_MARKER,
               h.REVOLUTION_PROMPT_MARKER)
    for shape, kwargs in PRIVATE_SHAPES.items():
        stamped = _dm(**kwargs)
        body = stamped.split("\n", 1)[1]

        assert h.parse_hand(stamped) == h.parse_hand(body), shape
        assert h.HAND_RE.findall(stamped) == h.HAND_RE.findall(body), shape
        assert h._render_kind(stamped) == h._render_kind(body), shape
        assert h.ERROR_TEXT.search(stamped) is None, shape
        for marker in markers:
            assert (marker in stamped) == (marker in body), f"{shape}: {marker}"
        appended = f"{stamped}\n✅ You played `5 5`."
        assert h.classify_ack(h.ack_of(appended, stamped)) == "ok", shape


def test_the_create_ack_hands_the_player_their_code() -> None:
    """The code has to reach a player at the one moment they can act on it —
    creation — or its only route into their hands is a turn prompt that has not
    been sent yet."""
    from dalmuti4.contracts import GameCommand as _GC

    command = _GC(game_id="", channel_id="C", actor_id="p0", verb="create",
                  args={}, event_id="E", platform="mattermost")

    assert http_api.outcome_line(command, None, None, game_code=CODE) == (
        "✅ Game opened in this channel. Others can now join. "
        "Game code: ace351.")


def test_the_create_ack_says_nothing_about_a_code_it_does_not_have() -> None:
    """A mint that gave up must not produce "Game code: None." — the sentence
    is absent, and the game is created regardless."""
    from dalmuti4.contracts import GameCommand as _GC

    command = _GC(game_id="", channel_id="C", actor_id="p0", verb="create",
                  args={}, event_id="E", platform="mattermost")

    assert http_api.outcome_line(command, None, None) == (
        "✅ Game opened in this channel. Others can now join.")


def test_a_refused_create_names_no_code() -> None:
    """A refusal carries the denial and nothing else; a code for a game that
    was not created would be a token naming nothing."""
    from dalmuti4.contracts import GameCommand as _GC

    command = _GC(game_id="", channel_id="C", actor_id="p0", verb="create",
                  args={}, event_id="E", platform="mattermost")

    assert http_api.outcome_line(command, "this channel already has a game",
                                 None, game_code=CODE) == (
        "🚫 this channel already has a game")


def test_only_create_appends_its_code() -> None:
    """Every other verb is acting on a game the player already reached, so
    repeating the code on each ack would be noise on every turn."""
    from dalmuti4.contracts import GameCommand as _GC

    command = _GC(game_id="", channel_id="C", actor_id="p0", verb="pass",
                  args={}, event_id="E", platform="mattermost")

    assert http_api.outcome_line(command, None, None,
                                 game_code=CODE) == "✅ You passed."


def test_route_reports_the_code_it_minted() -> None:
    """`Dispatch.game_code` is how the ack learns it, on the
    `hand_after_play` precedent: the router knows the minted code and nothing
    downstream can re-derive it, since a create returns before any record
    read."""
    class _CreateRepo:
        config = _config()

        def __init__(self) -> None:
            self.created: GameRecord | None = None

        def find_event_receipt(self, platform, event_id):
            return None

        def load_by_channel(self, channel_id):
            return None

        def load_live_game(self, token, installation_id=None):
            return None

        def resolve_installation(self, platform, workspace_id):
            return "I1"

        def create_game(self, record, installation_id, channel_id, receipt,
                        audits, deadline=None):
            self.created = record
            return record

    repo = _CreateRepo()
    prior = c._repository
    c.bind_repository(repo)  # type: ignore[arg-type]
    try:
        dispatch = c.route(
            GameCommand(game_id="", channel_id="C1", actor_id="p0",
                        verb="create", args={"workspace_id": "W"},
                        event_id="E-create", platform="mattermost"),
            now="2026-08-17T00:00:00Z")
    finally:
        c.bind_repository(prior)

    assert dispatch.denial is None, dispatch.denial
    assert repo.created is not None
    assert dispatch.game_code == repo.created.game_code, (
        "the ack's code must be the one actually inserted")
    assert CODE_SHAPE.fullmatch(dispatch.game_code or ""), dispatch.game_code


def test_a_bare_count_is_still_not_a_game_token() -> None:
    """The disambiguation rule survives codes: a bare integer stays reserved
    for a wild count, and a word+digits code is unambiguous against it."""
    assert c.game_id_from_token("2") is None
    assert c.game_id_from_token(CODE) == CODE
    assert c.game_id_from_token(GAME_ID) == GAME_ID


def test_president_prompts_name_no_wilds_token() -> None:
    """President deals no wild rank, so its typed hint omits [wilds] — the
    token would instruct a shape the variant cannot play (kimi v44 N1)."""
    view = GameView(game_id=GAME_ID, game_version=4, audience_id="p0",
                    surface=Surface.TURN_PROMPT)
    proposal = PlayProposal(Variant.PRESIDENT, 0, 5, 2, 0)
    text = presentation.render_turn_prompt(
        view, {5: 2}, (proposal,), pile={"is_open": False, "rank": 9, "count": 2},
        table={"variant": "president", "seats": ["p0", "p1"]},
        game_token=CODE).text

    assert "[wilds]" not in text, (
        f"a President prompt must not advertise a token it cannot use: {text!r}")
    assert f"/dalmuti play <rank> <count> {CODE}" in text, text
