"""Faces survive the SEAM, not just the renderer.

`tests/test_president_faces.py` proves every renderer prints faces when it is
handed the variant. Each of those tests hands it over itself, which is exactly
what production could not do: the accepted-play ack read its variant from
`commands.Dispatch.record`, a field only the `status` verb ever populated, so
every play and every taxation ack rendered internal ranks. A player pressed a
button under a hand line reading ``J`` and was answered "You played `11`" —
two vocabularies for one card, in one post, minutes apart from each other.

So these tests take the variant from the GAME, never from an argument written
here. What they pin is the wiring between the router and the renderer, and the
last test is the whole-surface sweep the defect escaped: no 11-15 named as a
rank by anything a president game shows a player.

# oft: test -> req~ux.presentation~1
"""

from __future__ import annotations

import re
from random import Random

from dalmuti4 import commands as c
from dalmuti4 import http_api, pacing, presentation
from support import game_driver
from dalmuti4.contracts import AppConfig, GameCommand, GameRecord, GameView, Surface, Variant
from dalmuti4.engine import game as eg
from dalmuti4.engine.deck import rank_label
from dalmuti4.store import EventReceipt

GAME_ID = "b17e0c4a9d2f4e6b8a1c3d5e7f90a2b4"
CODE = "lad928"
CHANNEL = "C_TABLE"

CARD_SPAN = re.compile(r"`([^`]+)`")
INTERNAL_RANK = re.compile(r"\b1[1-5]\b")
"""The five President ranks whose number is not their name (`engine.deck`). A
digit 11-15 inside a rendered card span is an unconverted internal rank —
nothing else in this variant's vocabulary can produce one."""

NAMED_RANK = re.compile(r"\brank\s+(1[1-5])\b", re.IGNORECASE)
"""The same five ranks, named OUTSIDE a span — the board's pile line
("1×rank J") and every play/pick/tax button label ("Play 1×rank J", "Pick rank
J", "Send rank J down") print a rank in words, with no backticks around it.

Anchored on the word rather than scanning for a bare 11-15 anywhere, because
several lines carry a plain number that is NOT a rank: "13 cards", "Showing 5
of 13 playable ranks". Every renderer that names a rank in prose puts "rank"
in front of it (`presentation.pile_summary`, `presentation.action_label`), so
the anchor costs no coverage on the surfaces this sweep reaches."""


def _config() -> AppConfig:
    return AppConfig(
        database_url="postgresql://unused/none", port=8123,
        enabled_platforms=("mattermost",), reminder_interval_hours=24,
        stall_threshold_hours=48, lobby_expiry_days=7,
        scheduler_tick_seconds=300)


class _Repo:
    """The repository surface route touches, in memory."""

    def __init__(self, state: dict) -> None:
        self.record = GameRecord(GAME_ID, 4, Variant.PRESIDENT, "active",
                                 state, CODE)
        self.config = _config()
        self.committed: GameRecord | None = None

    def find_event_receipt(self, platform, event_id):
        return None

    def record_event_receipt(self, receipt):
        return None

    def load_by_channel(self, channel_id):
        return self.record if channel_id == CHANNEL else None

    def load_live_game(self, token, installation_id=None):
        return self.record if token.lower() in (CODE, GAME_ID) else None

    def load_game(self, game_id):
        return self.record if game_id == GAME_ID else None

    def channel_of(self, game_id):
        return CHANNEL if game_id == GAME_ID else None

    def write_audit(self, event):
        return None

    def clear_deadline(self, game_id):
        return None

    def delete_board_message(self, game_id):
        return None

    def commit_turn(self, record, expected_version, receipt, audit_events,
                    deadline=None, play=None, retire_board=False):
        self.committed = GameRecord(record.game_id, expected_version + 1,
                                    record.variant, record.status,
                                    record.state, record.game_code)
        self.record = self.committed
        return self.committed


class _RacedRepo(_Repo):
    """A repo whose event receipt appears only on the SECOND read.

    That is a concurrent DUPLICATE delivery of one event id, exactly: route's
    entry check runs before the sibling's transaction commits and finds
    nothing, and `commands._refuse`'s own re-read runs after it and finds the
    acceptance the sibling wrote. The state the double serves is the table the
    sibling already moved, so this delivery meets a refusal branch — and the
    refusal is discarded in favour of replaying the acceptance.
    """

    def __init__(self, state: dict) -> None:
        super().__init__(state)
        self.receipt_reads = 0

    def find_event_receipt(self, platform, event_id):
        self.receipt_reads += 1
        if self.receipt_reads == 1:
            return None
        return EventReceipt(platform, event_id, GAME_ID, "accepted", "")


def _playing_state() -> dict:
    """Seat 0 to act against a lone rank 5, holding a Jack and a King.

    President is high-is-strong (PR-023), so both beat the pile and both are
    ranks whose NUMBER is not their name — which is the whole point of the
    hand chosen here.
    """
    return {
        "variant": "president",
        "seats": ["u0", "u1", "u2"],
        "hands": {"0": {"11": 1, "13": 1, "3": 2}, "1": {"4": 3},
                  "2": {"6": 3}},
        "trick_state": "trick_live",
        "current_seat": 0,
        "consecutive_passes": 0,
        "seats_holding_cards": [0, 1, 2],
        "last_seat_to_play": 1,
        "finish_order": [],
        "pile": {"is_open": False, "rank": 5, "count": 1,
                 "played_by_seat": 1},
        "round_number": 2,
        "round_limit": 3,
        "play_sequence": 4,
        "seat_last_sequence": {"1": 4},
        "manual_pass": True,
    }


def _taxing_state() -> dict:
    """A real president round paused on its taxation returns.

    Dealt and advanced by the production dealer rather than hand-written, so
    the window, the roles and the hands are the ones a live round produces.
    """
    started = {"variant": "president", "seats": ["u0", "u1", "u2", "u3"],
               "lobby_state": "started", "host_seat": 0, "round_limit": 3,
               "taxation_choice": True}
    one = eg.deal_new_game(started, Random(7))
    completed = dict(one, finish_order=[2, 0, 3, 1], current_seat=None)
    return eg.advance_to_next_round(completed, Random(11))


def _route(repo, command):
    prior = c._repository
    c.bind_repository(repo)
    try:
        return c.route(command, now="2026-08-17T00:00:00Z")
    finally:
        c.bind_repository(prior)


def _ack(dispatch) -> str:
    """The acking line, built from the dispatch exactly as `http_api.plan`
    builds it — same arguments, same order, nothing supplied here that the
    HTTP path does not supply itself."""
    return http_api.outcome_line(dispatch.command, dispatch.denial,
                                 dispatch.hand_after_play,
                                 game_code=dispatch.game_code,
                                 taxation=dispatch.taxation,
                                 record=dispatch.record)


def _spans(text: str) -> list[str]:
    return CARD_SPAN.findall(text or "")


def _internal_ranks(text: str) -> list[str]:
    """Every place `text` names a President rank by its internal number.

    Both shapes, because the renderers use both: inside a card span, where a
    hand, a pile and an ack print cards, and in prose outside one, where the
    board's pile line and the button labels print "rank J". A span-only scan
    reads a button label as bare text and sees nothing in it.
    """
    text = text or ""
    return ([span for span in _spans(text) if INTERNAL_RANK.search(span)]
            + [f"rank {number}" for number in NAMED_RANK.findall(text)])


# --- the ack the acting player reads ---------------------------------------


def test_an_accepted_play_acks_in_the_variants_own_vocabulary() -> None:
    """The reported defect, at the seam that produced it. Nothing here tells
    the ack which variant it is in; the router has to carry it."""
    repo = _Repo(_playing_state())
    dispatch = _route(repo, GameCommand(
        game_id="", channel_id=CHANNEL, actor_id="u0", verb="play",
        args={"rank": "11", "count": "1"}, event_id="E-play",
        platform="mattermost"))

    assert dispatch.denial is None, dispatch.denial
    ack = _ack(dispatch)
    assert ack == "✅ You played `J`. You have left `3 3 · K`.", ack


def test_an_accepted_play_dispatch_carries_the_game_it_acted_on() -> None:
    """The mechanism the ack above depends on. Held separately because a
    dispatch that drops the record fails silently: the ack still renders, in
    the wrong vocabulary, and only a player who knows the deck can tell."""
    repo = _Repo(_playing_state())
    dispatch = _route(repo, GameCommand(
        game_id="", channel_id=CHANNEL, actor_id="u0", verb="play",
        args={"rank": "11", "count": "1"}, event_id="E-play",
        platform="mattermost"))

    assert dispatch.record is not None, (
        "an accepted play must carry the record its ack names cards from")
    assert dispatch.record.state.get("variant") == "president", dispatch.record


def test_an_accepted_taxation_acks_in_the_variants_own_vocabulary() -> None:
    """The tax ack reads its variant from the same field the play ack does, so
    it broke in the same place and is pinned in the same way."""
    state = _taxing_state()
    window = state.get(eg.TAXATION_WINDOW_KEY) or {}
    seat = next(int(s) for s, owed in window.items() if int(owed) > 0)
    hand = {int(rank): int(n)
            for rank, n in state["hands"][str(seat)].items()}
    rank = max(hand)
    assert rank >= 11, (
        f"premise: this seat must hold a card whose number is not its name, "
        f"or the assertion below cannot fail; got {hand!r}")

    repo = _Repo(state)
    dispatch = _route(repo, GameCommand(
        game_id="", channel_id=CHANNEL, actor_id=state["seats"][seat],
        verb="tax", args={"rank": str(rank)}, event_id="E-tax",
        platform="mattermost"))

    assert dispatch.denial is None, dispatch.denial
    ack = _ack(dispatch)
    face = presentation.hand_inline({rank: 1}, Variant.PRESIDENT)
    assert face in ack, (ack, face)
    assert not _internal_ranks(ack), ack


def test_a_great_dalmuti_ack_still_prints_its_numbers() -> None:
    """Great Dalmuti's ranks ARE its card names, so the fix must be invisible
    there — the variant now reaching the renderer must not start relabelling a
    deck that never needed it."""
    state = _playing_state()
    state["variant"] = "great-dalmuti"
    state["hands"] = {"0": {"11": 1, "9": 1}, "1": {"4": 3}, "2": {"6": 3}}
    state["pile"] = {"is_open": False, "rank": 12, "count": 1,
                     "played_by_seat": 1}
    repo = _Repo(state)
    repo.record = GameRecord(GAME_ID, 4, Variant.GREAT_DALMUTI, "active",
                             state, CODE)
    dispatch = _route(repo, GameCommand(
        game_id="", channel_id=CHANNEL, actor_id="u0", verb="play",
        args={"rank": "11", "count": "1"}, event_id="E-play",
        platform="mattermost"))

    assert dispatch.denial is None, dispatch.denial
    assert _ack(dispatch) == "✅ You played `11`. You have left `9`.", _ack(dispatch)


def test_a_replayed_acceptance_acks_in_the_variants_own_vocabulary() -> None:
    """The third card-naming path out of route, and the one no receipt check
    guards: a duplicate delivery that LOSES every race.

    Its sibling committed the play, so by the time this delivery authorizes,
    the turn has moved off the actor and the branch it reaches is a refusal.
    `_refuse` throws that refusal away — the event succeeded — and replays the
    acceptance, which is an accepted play's ack built somewhere no acceptance
    ever passed through.
    """
    state = _playing_state()
    state["current_seat"] = 1  # the sibling's commit already moved the turn
    repo = _RacedRepo(state)
    dispatch = _route(repo, GameCommand(
        game_id="", channel_id=CHANNEL, actor_id="u0", verb="play",
        args={"rank": "11", "count": "1"}, event_id="E-dup",
        platform="mattermost"))

    assert dispatch.denial is None, dispatch.denial
    ack = _ack(dispatch)
    assert ack == "✅ You played `J`.", ack


def test_a_replayed_acceptance_carries_the_game_it_replayed() -> None:
    """The mechanism the ack above depends on, held separately for the reason
    its accepted-commit twin is: a dispatch that drops the record still acks,
    in the wrong vocabulary."""
    state = _playing_state()
    state["current_seat"] = 1
    dispatch = _route(_RacedRepo(state), GameCommand(
        game_id="", channel_id=CHANNEL, actor_id="u0", verb="play",
        args={"rank": "11", "count": "1"}, event_id="E-dup",
        platform="mattermost"))

    assert dispatch.record is not None, (
        "a replayed acceptance must carry the record its ack names cards from")
    assert dispatch.record.state.get("variant") == "president", dispatch.record


def test_a_great_dalmuti_replayed_acceptance_still_prints_its_numbers() -> None:
    """The same guard the accepted-commit path carries: a deck whose ranks ARE
    its card names must read identically after the record starts arriving."""
    state = _playing_state()
    state["variant"] = "great-dalmuti"
    state["current_seat"] = 1
    repo = _RacedRepo(state)
    repo.record = GameRecord(GAME_ID, 4, Variant.GREAT_DALMUTI, "active",
                             state, CODE)
    dispatch = _route(repo, GameCommand(
        game_id="", channel_id=CHANNEL, actor_id="u0", verb="play",
        args={"rank": "11", "count": "1"}, event_id="E-dup",
        platform="mattermost"))

    assert dispatch.denial is None, dispatch.denial
    assert _ack(dispatch) == "✅ You played `11`.", _ack(dispatch)


def test_a_taxation_settle_notice_names_the_cards_that_moved() -> None:
    """`pacing.notify_taxation_settled` is a card-naming surface reached from
    the scheduler and from route's settle, never from `render_view`'s own
    surface switch — so the sweep below could not see it and this pins it
    directly. It tells a player what left their hand and what arrived, which
    is the one message where two vocabularies for one card is unreadable.
    """
    settled = eg.settle_taxation(_taxing_state())
    record = GameRecord(GAME_ID, 5, Variant.PRESIDENT, "active", settled, CODE)
    notices = pacing.notify_taxation_settled(record)
    assert notices, "premise: this settled round must have moved cards"

    moved = settled["taxation_result"]
    ranks = {int(rank) for seat in moved.values()
             for side in ("gave", "got")
             for rank in (seat.get(side) or {})}
    assert ranks & {11, 12, 13, 14, 15}, (
        f"premise: some card whose number is not its name must have moved; "
        f"got {sorted(ranks)}")

    for view in notices:
        text = presentation.as_plain_text(
            http_api.render_view(view, CHANNEL, record))
        assert not _internal_ranks(text), text


def test_a_refused_taxation_pick_names_the_card_that_was_pressed() -> None:
    """A refusal answers ONE named card, so it is a card-naming surface like
    any other. `/dalmuti tax 2 2` against a single deuce answered "you do not
    hold another rank 15", which names a card this deck does not contain."""
    state = _taxing_state()
    window = state.get(eg.TAXATION_WINDOW_KEY) or {}
    seat = next(int(s) for s, owed in window.items() if int(owed) > 1)
    hand = {int(rank): int(n)
            for rank, n in state["hands"][str(seat)].items()}
    single = next(rank for rank in sorted(hand, reverse=True)
                  if hand[rank] == 1)
    assert single >= 11, (
        f"premise: the twice-named card must be one whose number is not its "
        f"name; got {hand!r}")

    repo = _Repo(state)
    dispatch = _route(repo, game_driver.tax_two_ranks(
        state["seats"][seat], "E-tax-twice", single, single,
        channel=CHANNEL))

    ack = _ack(dispatch)
    face = rank_label(Variant.PRESIDENT, single)
    assert f"another rank {face} to send down" in ack, ack
    assert f"rank {single}" not in ack, ack


# --- the sweep -------------------------------------------------------------


def _every_surface(record: GameRecord, audience: str,
                   picked_rank: int | None = None) -> dict[str, str]:
    """Each surface `render_view` can produce for one seat, as plain text —
    button labels included, since a label names a rank as surely as a line
    of the body does.

    Surface.ANNOUNCEMENT is swept with the rest even though a text-less one
    can only render a round summary or the final standings, which name no
    card: that emptiness is req~q.security~1's doing — an announcement is
    PUBLIC, and every private hand it could describe is hidden information —
    so what the scan pins there is that no card vocabulary, right or wrong,
    reaches a public surface. The announcements that DO carry their own text
    are swept as notices below.
    """
    rendered = {}
    for surface in Surface:
        view = GameView(game_id=record.game_id, game_version=record.version,
                        audience_id=audience, surface=surface)
        intent = http_api.render_view(view, CHANNEL, record,
                                      picked_rank=picked_rank)
        rendered[surface.name] = presentation.as_plain_text(intent)
    return rendered


def _every_taxation_notice(record: GameRecord) -> dict[str, str]:
    """The settle notices, as plain text.

    `pacing` emits these directly rather than through the surface switch
    `_every_surface` walks, so they are the card-naming views that sweep
    cannot reach: the private per-seat note saying what left and what arrived,
    and the public announcement that the stall handler settled the window.
    """
    rendered = {}
    for label, views in (("settled", pacing.notify_taxation_settled(record)),
                         ("defaulted", pacing.notify_taxation_defaulted(record))):
        for view in views:
            intent = http_api.render_view(view, CHANNEL, record)
            rendered[f"{label}/{view.audience_id}"] = (
                presentation.as_plain_text(intent))
    return rendered


def test_the_sweep_can_see_a_rank_named_outside_a_card_span() -> None:
    """The scanner's own control.

    A sweep whose detector cannot see the shape it hunts passes on every
    input, which is the failure mode that let the seam defect ship in the
    first place. Both leaks here are produced by the real renderers handed no
    variant — the state the seam bug left them in — rather than by a string
    written in this test, and neither carries a backtick, so a span-only scan
    reads both as clean.
    """
    pile = {"is_open": False, "rank": 11, "count": 1, "played_by_seat": 1}
    leaked = {"pile line": presentation.pile_summary(["u0", "u1"], pile),
              "button label": presentation.action_label("play 11:1")}

    for name, text in leaked.items():
        assert "`" not in text, (name, text)
        assert _spans(text) == [], (name, text)
        assert _internal_ranks(text) == ["rank 11"], (name, text)


def test_no_surface_of_an_president_game_shows_an_internal_rank() -> None:
    """Every surface, every prompt shape, one scan.

    This is the check that was run against production by hand after the fact.
    It belongs in the suite because the defect was not a renderer that could
    not print faces — every renderer could, and each was tested doing it — but
    a call site that never asked for them, which no per-renderer test can see.

    Five situations, because the private surface a seat gets is chosen by the
    game's state rather than by the request: a live turn, the two-step rank
    picker's second step, an overflowing hand that degrades to the picker, a
    round paused on its taxation returns, and that round once the exchange has
    settled and each trader is told what moved.
    """
    leaks: dict[str, list[str]] = {}

    def scan(label: str, texts: dict[str, str]) -> None:
        for name, text in texts.items():
            found = _internal_ranks(text)
            if found:
                leaks[f"{label}/{name}"] = found

    faces = _playing_state()
    faces["hands"]["0"] = {"11": 1, "12": 1, "13": 1, "14": 1, "15": 1, "3": 2}
    # A pile whose own rank is one of the five, so the board's "1×rank J" line
    # and the prompt's pile line are face-bearing here rather than naming a
    # card that reads the same in both vocabularies.
    faces["pile"] = {"is_open": False, "rank": 11, "count": 1,
                     "played_by_seat": 1}
    scan("turn", _every_surface(_Repo(faces).record, "u0"))
    scan("picked", _every_surface(_Repo(faces).record, "u0", picked_rank=13))

    wide = _playing_state()
    wide["hands"]["0"] = {str(rank): 4 for rank in range(3, 16)}
    wide["pile"] = {"is_open": True, "rank": 0, "count": 0,
                    "played_by_seat": -1}
    scan("picker", _every_surface(_Repo(wide).record, "u0"))

    taxing = _taxing_state()
    window = taxing.get(eg.TAXATION_WINDOW_KEY) or {}
    owing = next(int(s) for s, owed in window.items() if int(owed) > 0)
    record = GameRecord(GAME_ID, 4, Variant.PRESIDENT, "active", taxing, CODE)
    scan("taxation", _every_surface(record, taxing["seats"][owing]))

    settled = GameRecord(GAME_ID, 5, Variant.PRESIDENT, "active",
                         eg.settle_taxation(_taxing_state()), CODE)
    scan("settled", _every_surface(settled, settled.state["seats"][0]))
    scan("notice", _every_taxation_notice(settled))

    dispatch = _route(_Repo(_playing_state()), GameCommand(
        game_id="", channel_id=CHANNEL, actor_id="u0", verb="play",
        args={"rank": "11", "count": "1"}, event_id="E-play",
        platform="mattermost"))
    scan("ack", {"play": _ack(dispatch)})

    replayed = _playing_state()
    replayed["current_seat"] = 1
    scan("replay", {"play": _ack(_route(_RacedRepo(replayed), GameCommand(
        game_id="", channel_id=CHANNEL, actor_id="u0", verb="play",
        args={"rank": "11", "count": "1"}, event_id="E-dup",
        platform="mattermost")))})

    assert not leaks, leaks
