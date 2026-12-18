""""What you missed": a recap that spans several tricks must read as
several tricks.

`_recap_blocks` renders everything a seat missed since it last acted
VOLUNTARILY, and an auto-pass deliberately leaves that watermark where it was
(`engine.game.apply_command`) so the skipped player is told they were skipped.
Two auto-passes later the window covers more than one trick, and a run-on
stream then reads as one: a lead that opened a fresh trick looks like a play
that beat the one before it. Reported from live play, where "@d4 `2` … @d4 `6`"
read as 6 beating 2 when in fact @d4 had won the trick and led again.

Both facts the recap needs are known only at WRITE time — the committed state
keeps just the pile a play left behind, not the pile it answered — so the play
log records them: an action of "lead" for a play onto an open pile, and
"auto_pass" for a pass the table made on a seat's behalf. Rows written before
those values existed carry "play"/"pass" and must render exactly as they always
did, which the production log makes a hard requirement rather than a courtesy.

What the log records and what the recap SHOWS are two questions. "auto_pass"
is recorded always and shown only to the seat it was made for: the cascade
fires when a seat holds no legal reply, so marking another seat's skip would
report its cards.

# oft: test -> req~ux.presentation~1
# oft: test -> req~dom.dalmuti4.rendering~1
# oft: test -> req~dom.dalmuti4.stall-handling~1
"""

from __future__ import annotations

import json
from types import SimpleNamespace
from uuid import uuid4

from dalmuti4 import commands as c
from dalmuti4 import gamecode
from dalmuti4 import presentation
from dalmuti4.contracts import AppConfig, GameCommand, GameRecord, GameView, Surface, Variant

TABLE = {"seats": ["d1", "d2", "d3", "d4"],
         "cards_remaining": {"0": 4, "1": 3, "2": 5, "3": 2}}


def _view(audience: str = "d1") -> GameView:
    return GameView(game_id="G1", game_version=9, audience_id=audience,
                    surface=Surface.RECAP)


def _row(seat: int, action: str, rank: int | None = None,
         count: int = 0, sequence: int = 0, wilds: int = 0) -> SimpleNamespace:
    """One play-log row, in the shape `store.Play` presents to the renderer.

    `wilds` defaults to 0 and is OMITTED from the namespace entirely there,
    because rows written before the log recorded wilds carry no such field
    and must keep rendering exactly as they always did.
    """
    row = SimpleNamespace(seat_index=seat, action=action, rank=rank,
                          count=count, sequence=sequence)
    if wilds:
        row.wilds = wilds
    return row


def _recap(recent: tuple, audience: str = "d1",
           trick_number: int | None = None,
           watermark: int | None = None,
           lead_sequences: tuple | None | bool = False,
           cut: bool = False) -> str:
    """The recap DM's whole text, rendered by its own surface.

    The recap is a surface of its own now, not a block sliced out of the
    prompt — so the text IS the contract, with no roster boundary to slice
    against.

    `trick_number=N` asks for the window's NEWEST group to render as Trick N:
    the lead basis is synthesized to make it so (the real lead rows' sequences
    preceded by enough pre-window leads to align the absolute numbers).
    `lead_sequences` overrides the basis outright (for the truncated-window
    pins); pass None to pin the unnumbered degradation. Rows whose sequences
    are all the default 0 are restamped ascending first — ties would make the
    bisect numbering meaningless, and no assertion here reads a sequence.
    """
    if recent and all(int(getattr(p, "sequence", 0) or 0) == 0
                      for p in recent):
        recent = tuple(SimpleNamespace(**{**vars(p), "sequence": i + 1})
                       for i, p in enumerate(recent))
    if lead_sequences is False:
        if trick_number is None:
            lead_sequences = None
        else:
            leads = [int(getattr(p, "sequence", 0))
                     for p in recent if getattr(p, "action", "") == "lead"]
            pad = trick_number - len(leads)
            lead_sequences = (tuple(range(-pad, 0)) if pad > 0 else ())+ tuple(leads)
    return presentation.render_recap(
        _view(audience), recent, TABLE, recipient=audience,
        watermark=watermark,
        lead_sequences=lead_sequences if lead_sequences is not False else None,
        cut=cut).text


def test_the_recap_marks_where_one_trick_ended_and_the_next_began() -> None:
    """A lead onto an open pile closes the trick it interrupts — the winner's
    name concludes that trick's line — and opens the next trick on its own
    numbered line BELOW it (oldest first), so the two tricks read as two.
    """
    block = _recap((
        _row(1, "play", rank=3, count=1),
        _row(2, "pass"),
        _row(3, "play", rank=2, count=1),
        _row(0, "auto_pass"),
        _row(1, "pass"),
        _row(2, "pass"),
        _row(3, "lead", rank=6, count=1),
    ), trick_number=2)

    assert block == (
        "What you missed:\n"
        "**Trick 1**\n"
        "d2 `3`\n"
        "d3 passed\n"
        "d4 `2`\n"
        "the table passed for you\n"
        "d2 passed\n"
        "d3 passed\n"
        "d4 won the trick\n"
        "**Trick 2**\n"
        "d4 `6`"
    ), block


def test_a_wild_assisted_set_names_its_wilds_rather_than_printing_two_of_a_singleton_rank(
) -> None:
    """The deck holds one natural `1`, so a recap row that folds a Jester
    wild into the count prints `` `1 1`` — a hand the deck cannot hold, read
    from live play as a deck bug. The row names the wild beside the set, in
    `render_play_ack`'s own phrasing, so the actor's DM and the log describe
    one event in the same words."""
    block = _recap((
        _row(0, "play", rank=5, count=2),
        _row(1, "play", rank=3, count=2),
        _row(3, "play", rank=1, count=1, wilds=1),
    ), trick_number=1)

    assert "d4 `1` plus 1 wild" in block, block
    assert "`1 1`" not in block, block


def test_the_recap_names_the_trick_winner_even_when_someone_else_leads() -> None:
    """GD-040: a trick winner who went out does not lead — the lead passes
    clockwise. The winner is still the seat that last PLAYED, so the boundary
    must be built from the log rather than from "whoever leads next", which
    would name the wrong player in exactly the case a player most needs the
    record."""
    block = _recap((
        _row(3, "play", rank=1, count=1),
        _row(0, "pass"),
        _row(1, "pass"),
        _row(2, "auto_pass"),
        _row(0, "lead", rank=8, count=2),
    ), audience="d3", trick_number=2)

    assert block == (
        "What you missed:\n"
        "**Trick 1**\n"
        "d4 `1`\n"
        "d1 passed\n"
        "d2 passed\n"
        "the table passed for you\n"
        "d4 won the trick\n"
        "**Trick 2**\n"
        "d1 `8 8`"
    ), f"the winner and the new leader are different seats here; got {block!r}"


def test_a_lead_with_no_earlier_play_in_the_window_is_still_marked() -> None:
    """The log window is bounded (`Repository.plays_from`'s cap) and starts
    at the seat's own watermark, so the play that won the trick can fall
    outside it. The boundary must degrade to what is still true — a fresh trick
    was led — rather than inventing a winner."""
    block = _recap((
        _row(2, "pass"),
        _row(3, "lead", rank=6, count=1),
    ), trick_number=2)

    assert block == (
        "What you missed:\n"
        "**Trick 1**\n"
        "d3 passed\n"
        "**Trick 2**\n"
        "d4 `6`"
    ), f"the lead opens the newest numbered trick even with no winner in "\
       f"the window; got {block!r}"


def test_each_trick_gets_its_own_numbered_line_oldest_first() -> None:
    """One trick, one numbered line, oldest at the top — the recap reads
    downward in the order the round happened, ending on the trick under
    decision, which is the line closest to the prompt delivered after it.
    Asserted as a whole block rather than by fragments, because the layout IS
    the contract: which events share a line and in which order the lines run
    is exactly what a fragment assertion cannot pin.
    """
    block = _recap((
        _row(2, "auto_pass"),
        _row(3, "auto_pass"),
        _row(0, "auto_pass"),
        _row(1, "lead", rank=6, count=1),
        _row(2, "auto_pass"),
        _row(3, "play", rank=5, count=1),
        _row(0, "auto_pass"),
        _row(1, "auto_pass"),
        _row(2, "auto_pass"),
        _row(3, "lead", rank=8, count=1),
        _row(1, "play", rank=7, count=1),
    ), audience="d1", trick_number=3)

    assert block == (
        "What you missed:\n"
        "**Trick 1**\n"
        "d3 passed\n"
        "d4 passed\n"
        "the table passed for you\n"
        "**Trick 2**\n"
        "d2 `6`\n"
        "d3 passed\n"
        "d4 `5`\n"
        "the table passed for you\n"
        "d2 passed\n"
        "d3 passed\n"
        "d4 won the trick\n"
        "**Trick 3**\n"
        "d4 `8`\n"
        "d2 `7`"
    ), block


def test_the_heading_stands_alone_once_the_recap_has_a_boundary() -> None:
    """The heading introduces the whole block, not the first trick. Leaving it
    inline would make trick one wider than every other line for no reason, and
    would read as though those events belonged to the heading."""
    block = _recap((_row(2, "pass"), _row(3, "lead", rank=6, count=1)),
                   trick_number=2)

    assert block.splitlines()[0] == "What you missed:", (
        f"the heading takes its own line once the recap is broken up; got "
        f"{block!r}")
    assert [ln for ln in block.splitlines() if ln.startswith("**Trick")] == [
        "**Trick 1**", "**Trick 2**",
    ], f"the trick the lead concluded, then the trick it opened; got {block!r}"


def test_a_recap_spanning_one_trick_still_takes_the_block_shape() -> None:
    """One trick is still a labelled block over its own rows: the layout is
    what makes a row scannable, and a shape that changed with the window's
    size would make the reader re-learn it whenever the table sped up."""
    block = _recap((_row(1, "play", rank=3, count=1), _row(2, "pass")),
                   trick_number=1)

    assert block == (
        "What you missed:\n"
        "**Trick 1**\n"
        "d2 `3`\n"
        "d3 passed"
    ), block


def test_the_recap_marks_the_seats_own_last_turn() -> None:
    """The trick holding the row at the seat's watermark IS their last turn —
    marked so the recap reads downward from where they last acted to the live
    decision."""
    block = _recap((
        _row(0, "play", rank=5, count=2, sequence=5),
        _row(1, "play", rank=4, count=2, sequence=6),
        _row(2, "lead", rank=7, count=1, sequence=7),
    ), trick_number=2, watermark=5)

    assert block == (
        "What you missed:\n"
        "**Trick 1 (Your Last Turn)**\n"
        "you `5 5`\n"
        "d2 `4 4`\n"
        "d2 won the trick\n"
        "**Trick 2**\n"
        "d3 `7`"
    ), block


def test_an_unnumbered_trick_count_renders_bare_labels() -> None:
    """A play log that cannot answer the count degrades the numbers, never
    the recap: bare Trick labels, still oldest-first, still one line per
    trick."""
    block = _recap((
        _row(1, "lead", rank=6, count=1),
        _row(2, "pass"),
        _row(3, "lead", rank=8, count=1),
    ))

    assert block == (
        "What you missed:\n"
        "**Trick**\n"
        "d2 `6`\n"
        "d3 passed\n"
        "d2 won the trick\n"
        "**Trick**\n"
        "d4 `8`"
    ), block


def test_the_recap_tells_you_when_the_table_passed_for_you() -> None:
    """An auto-pass leaves the seat's watermark untouched precisely so the
    skipped player finds their own skip here. This is the one place the skip
    is named, and it costs nothing to withhold it elsewhere: the line reaches
    only the seat it was made for, so it tells no opponent anything, while
    "d1 passed" would state something that player did not do."""
    line = _recap((
        _row(3, "play", rank=2, count=1),
        _row(0, "auto_pass"),
        _row(1, "pass"),
    ), audience="d1")

    assert "the table passed for you" in line, (
        f"the recipient's own auto-pass must be named in the second person and "
        f"must say the table acted, not the player; got {line!r}")
    assert "d1 passed" not in line, (
        f"the viewer's own skip must not read as an ordinary pass; got {line!r}")
    assert "d2 passed" in line, (
        f"another seat's deliberate pass still reads as a pass; got {line!r}")


def test_another_seats_skip_is_indistinguishable_from_a_pass() -> None:
    """Naming another seat's skip reports that seat's CARDS. The no-legal-play
    cascade (`commands._seat_must_pass`) fires exactly when a seat holds
    nothing that beats the pile, and the channel is deliberately never told
    (D-022) — so a recap line marking it hands every later reader a fact the
    table withheld. A chosen pass carries no such tell, since the digest
    permits passing while holding a legal play, so the two must read alike."""
    line = _recap((_row(2, "auto_pass"), _row(3, "pass")), audience="d1")

    assert "d3 passed" in line, (
        f"a skip the table made for another seat reads as an ordinary pass; "
        f"got {line!r}")
    assert "d4 passed" in line, f"a chosen pass is unchanged; got {line!r}"
    assert "auto" not in line, (
        f"no wording may separate the two for a seat that is not the "
        f"recipient — that separation IS the leak; got {line!r}")


def test_rows_from_the_deployed_build_render_flat_in_one_trick() -> None:
    """The production play log is full of rows written with only "play" and
    "pass". They render flat inside a SINGLE trick block — no boundary, no
    auto-pass wording, no crash — which is the whole compatibility
    requirement for widening the action vocabulary in place rather than
    migrating the column."""
    line = _recap((
        _row(1, "play", rank=7, count=2),
        _row(2, "pass"),
        _row(3, "play", rank=4, count=2),
    ), trick_number=1)

    assert line == (
        "What you missed:\n"
        "**Trick 1**\n"
        "d2 `7 7`\n"
        "d3 passed\n"
        "d4 `4 4`"
    ), (
        f"a log of pre-existing rows reads flat inside one trick, opening no "
        f"second label; got {line!r}")


def test_an_unrecognized_action_still_renders_its_cards() -> None:
    """Total on the same terms as every other renderer here: a value this
    build does not know must degrade to the cards it carries rather than
    raising inside a turn prompt."""
    line = _recap((_row(1, "something-else", rank=7, count=1),))

    assert "d2 `7`" in line, f"got {line!r}"


def test_nothing_missed_still_renders_no_heading() -> None:
    """`_recap_blocks`'s standing contract, re-pinned because the boundary work
    touches every branch of it — on the recap surface (empty text, the
    skip-on-empty premise of the separate DM) and on the prompt (no heading,
    because the recap no longer rides inside it at all)."""
    recap = presentation.render_recap(_view(), (), TABLE, recipient="d1").text
    assert recap == "", recap

    prompt = presentation.render_turn_prompt(
        _view("d1"), {5: 1}, (),
        pile={"is_open": False, "rank": 6, "count": 1},
        table=TABLE).text
    assert "What you missed" not in prompt, prompt


# --- the newlines have to survive the wire ---------------------------------


def _multi_trick_recap() -> object:
    """A real recap DM spanning two tricks, ready to deliver."""
    return presentation.render_recap(
        _view("d1"),
        (_row(1, "play", rank=3, count=1),
         _row(2, "pass"),
         _row(3, "pass"),
         _row(1, "lead", rank=6, count=1)),
        TABLE, recipient="d1")


def test_both_adapters_deliver_the_recap_with_its_line_breaks_intact() -> None:
    """The layout only exists if it reaches the player. Both adapters carry
    `intent.text` into the outbound payload, so the break is adapter-neutral by
    construction — this drives the real `deliver` on both to keep it that way,
    because a renderer that ever chunked, joined or stripped the text would
    silently collapse the recap back into the flat run this fix removed.
    """
    from dalmuti4.adapters.mattermost import (
        MattermostAdapter,
        MattermostCredentials,
    )
    from dalmuti4.adapters.slack import SlackAdapter, SlackCredentials

    intent = _multi_trick_recap()
    assert "\n" in intent.text, "premise: the recap under test must be broken up"

    slack_calls: list[dict] = []
    slack = SlackAdapter(
        SlackCredentials(signing_secret="s", bot_token="xoxb-test"), _config(),
        http_post=lambda url, token, payload: (
            slack_calls.append(payload) or {"ok": True, "ts": "1.0"}))
    slack.deliver(intent)

    mm_calls: list[dict] = []

    def _mm_post(url, token, payload, http_method="POST"):
        mm_calls.append(payload)
        return {"id": "dm-channel"} if url.endswith("/channels/direct") \
            else {"id": "post-1"}

    mattermost = MattermostAdapter(
        MattermostCredentials(webhook_token="t", bot_token="b",
                              base_url="https://mm.test",
                              public_base_url="https://svc.test"),
        _config(), http_post=_mm_post,
        http_get=lambda url, token: {"id": "bot-id"})
    mattermost.deliver(intent)

    for name, calls in (("slack", slack_calls), ("mattermost", mm_calls)):
        wire = json.dumps(calls)
        assert "\\n" in wire, (
            f"{name}: the recap's line breaks must reach the player; got "
            f"{wire!r}")
        assert "won the trick" in wire and "Trick" in wire, (
            f"{name}: the trick boundary must still break across lines on the "
            f"wire; got {wire!r}")


# --- what the log actually records -----------------------------------------


def _config() -> AppConfig:
    return AppConfig(
        database_url="postgresql://unused/none", port=8123,
        enabled_platforms=("slack",), reminder_interval_hours=24,
        stall_threshold_hours=48, lobby_expiry_days=7,
        scheduler_tick_seconds=300,
    )


class _RecordingRepo:
    """The repository surface `route()` touches, capturing the play row."""

    def __init__(self, state: dict[str, object]) -> None:
        self.record = GameRecord("G1", 3, Variant.GREAT_DALMUTI, "active", state)
        self.config = _config()
        self.plays: list[object] = []
        self.audits: list[object] = []
        self.receipts: set[tuple[str, str]] = set()

    def find_event_receipt(self, platform: str, event_id: str):
        return None

    def record_event_receipt(self, receipt) -> None:
        self.receipts.add((receipt.platform, receipt.event_id))

    def load_by_channel(self, channel_id: str) -> GameRecord:
        return self.record

    def commit_turn(self, record, expected_version, receipt, audit_events,
                    deadline=None, play=None, retire_board=False):
        self.audits.extend(audit_events)
        self.receipts.add((receipt.platform, receipt.event_id))
        if play is not None:
            self.plays.append(play)
        self.record = GameRecord(record.game_id, expected_version + 1,
                                 record.variant, record.status, record.state)
        return self.record

    def write_audit(self, event) -> None:
        self.audits.append(event)

    def clear_deadline(self, game_id: str) -> None:
        return None


def _state(pile: dict[str, object]) -> dict[str, object]:
    return {
        "variant": "great-dalmuti",
        "seats": ["p0", "p1"],
        "hands": {"0": {"5": 2}, "1": {"6": 3}},
        "trick_state": "trick_open" if pile.get("is_open") else "trick_live",
        "current_seat": 0,
        "consecutive_passes": 0,
        "seats_holding_cards": [0, 1],
        "last_seat_to_play": None if pile.get("is_open") else 1,
        "finish_order": [],
        "pile": pile,
        "round_number": 2,
        "round_limit": 4,
        "play_sequence": 6,
        "seat_last_sequence": {},
        "manual_pass": True,
    }


def _route(repo: _RecordingRepo, verb: str, **args: str):
    prior = c._repository
    c.bind_repository(repo)  # type: ignore[arg-type]
    try:
        return c.route(GameCommand(game_id="", channel_id="C1", actor_id="p0",
                                   verb=verb, args=args, event_id=f"E-{verb}",
                                   platform="slack"),
                       now="2026-08-17T00:00:00Z")
    finally:
        c.bind_repository(prior)


def test_the_log_records_a_play_onto_an_open_pile_as_a_lead() -> None:
    """The pile a play ANSWERED is gone by the time the turn commits — the
    committed state carries only the pile the play left behind — so "this
    opened a fresh trick" is knowable at the write and nowhere after it."""
    repo = _RecordingRepo(_state({"is_open": True, "rank": 0, "count": 0,
                                  "played_by_seat": -1}))
    dispatch = _route(repo, "play", rank="5", count="2")

    assert dispatch.denial is None, dispatch.denial
    assert [p.action for p in repo.plays] == ["lead"], (
        f"a play onto an OPEN pile led a fresh trick; got {repo.plays!r}")


def test_the_log_records_a_play_onto_a_standing_pile_as_a_play() -> None:
    repo = _RecordingRepo(_state({"is_open": False, "rank": 9, "count": 2,
                                  "played_by_seat": 1}))
    dispatch = _route(repo, "play", rank="5", count="2")

    assert dispatch.denial is None, dispatch.denial
    assert [p.action for p in repo.plays] == ["play"], (
        f"a play answering a standing pile is not a lead; got {repo.plays!r}")


def test_the_log_keeps_an_auto_pass_apart_from_a_pass() -> None:
    """Both verbs reach the trick machine as a pass, and the log used to
    collapse them there. The seat did not act in one of them, which is the
    fact the recap needs and the dispute record should carry anyway."""
    live = {"is_open": False, "rank": 9, "count": 2, "played_by_seat": 1}
    chosen = _RecordingRepo(_state(live))
    forced = _RecordingRepo(_state(live))

    assert _route(chosen, "pass", seat="0").denial is None
    assert _route(forced, "auto_pass", seat="0").denial is None

    assert [p.action for p in chosen.plays] == ["pass"], chosen.plays
    assert [p.action for p in forced.plays] == ["auto_pass"], forced.plays


def test_the_marker_follows_a_lead_into_the_trick_it_opens() -> None:
    """The seat's last turn being a LEAD marks the trick that lead opens, not
    the trick it closes: the watermark row's sequence lands in the new group,
    so the marker must move with it (pre-fix the marker set before the lead
    branch opened its group and landed on the closed trick — or nowhere, when
    the lead was the window's first row)."""
    block = _recap((
        _row(1, "lead", rank=6, count=1, sequence=4),
        _row(2, "play", rank=7, count=1, sequence=5),
        _row(0, "lead", rank=9, count=1, sequence=6),
    ), trick_number=2, watermark=6)

    assert block == (
        "What you missed:\n"
        "**Trick 1**\n"
        "d2 `6`\n"
        "d3 `7`\n"
        "d3 won the trick\n"
        "**Trick 2 (Your Last Turn)**\n"
        "you `9`"
    ), block


def test_a_capped_window_keeps_the_marker_and_marks_the_elision() -> None:
    """The window is anchored at the seat's watermark: when the cap drops
    NEWER rows, the marked last turn stays (it is the window's oldest row, so
    it heads the recap), the dropped gap is marked on the LAST line — the end
    those rows belong to, and the heading must never claim a window that was
    cut — and every visible line is numbered from the lead basis, correct even
    though the live trick is not in the window (review v43, codex #2 /
    kimi #2 / qwen #3)."""
    # Seat 0 ("you", the audience) rows land at sequences 4, 8, 12; the
    # watermark names their last turn (sequence 4), and the leads at 5 and
    # 10 bound the window's three tricks. The live trick's lead (15) sits
    # outside the window, as it must for a cut window.
    rows = tuple(
        _row(i % 4, "play" if i not in (5, 10) else "lead",
             rank=6, count=1, sequence=i)
        for i in range(1, 14))
    block = _recap(rows, trick_number=3, watermark=4,
                   lead_sequences=(1, 5, 10, 15), cut=True)

    lines = block.splitlines()
    assert lines[0] == "What you missed:"
    assert lines[-1] == presentation._RECAP_CUT, (
        f"a cut window must mark the elision after the newest visible trick, "
        f"the end the dropped rows belong to; got {block!r}")
    assert any("(Your Last Turn)" in line for line in lines), (
        f"the marker must survive truncation — the watermark row is the "
        f"window's anchor; got {block!r}")
    labels = [ln for ln in lines if ln.startswith("**Trick")]
    assert labels[-1] == "**Trick 3**", (
        f"the newest visible trick numbers from the lead basis even under a "
        f"cut window; got {block!r}")
    assert lines[1] == "**Trick 1 (Your Last Turn)**", block
    marked_rows = lines[2:lines.index(labels[1])]
    assert "you `6`" in marked_rows, (
        f"the seat's own last turn is a row of the trick the marker names, "
        f"not merely somewhere in the window; got {marked_rows!r}")


def test_an_uncapped_window_marks_no_elision() -> None:
    """The ellipsis is the truncation marker, not decoration: a window that
    lost nothing shows none."""
    block = _recap((_row(1, "play", rank=6, count=1),), trick_number=1)

    assert "…" not in block, block


def test_an_over_budget_recap_elides_oldest_tricks_with_a_named_count() -> None:
    """The recap DM fits the platform's message budget by construction: when
    the window's tricks overflow MAX_MESSAGE_CHARS, whole OLDEST tricks are
    elided and counted in a printed line — never mid-trick, never silent —
    and the newest trick, the one the player must answer, is never dropped
    (PLAN-2026-08-22-recap-separate-message test #3).

    A trick spans a label and its rows, so "whole" is a claim about BLOCKS:
    a trim by line would strand rows under the label of a trick that was
    dropped, and the printed count would name tricks still on screen."""
    # 150 two-row tricks, oldest first: far past the 3000-char budget, so
    # elision is the only shape that can survive.
    rows = []
    for _ in range(150):
        rows.append(_row(1, "lead", rank=6, count=1))
        rows.append(_row(2, "play", rank=7, count=1))
    text = _recap(tuple(rows), trick_number=150)

    assert len(text) <= presentation.MAX_MESSAGE_CHARS, (
        f"the recap must fit the budget by construction; got {len(text)}")
    lines = text.splitlines()
    assert lines[0] == "What you missed:"
    assert lines[-3:] == ["**Trick 150**", "d2 `6`", "d3 `7`"], (
        f"the newest trick is never the one dropped, and it arrives whole — "
        f"label and every row; got {lines[-3:]!r}")
    assert lines[1].startswith("…") and "earlier trick" in lines[1] \
        and lines[1].endswith("omitted"), (
        f"the elision is printed and counted under the heading, where the "
        f"tricks it replaced were; got {lines[1]!r}")
    assert lines[2].startswith("**Trick"), (
        f"what survives the trim starts on a label, never part-way into a "
        f"dropped trick's rows; got {lines[2]!r}")
    dropped = int(lines[1].split("…")[1].split(" ")[0])
    visible = sum(1 for line in lines if line.startswith("**Trick"))
    assert dropped + visible == 150, (
        f"the count must name exactly the tricks elided; got dropped="
        f"{dropped}, visible={visible}")


def test_a_lone_trick_over_the_budget_is_fitted_by_its_own_rows() -> None:
    """A trick can outgrow the budget ON ITS OWN, so dropping whole tricks is
    not always available: a seat that passed is offered the turn again in the
    same trick (04_acceptance.md's own edge case), so one trick holds no fixed
    number of rows and the caller's 200-row window can land entirely inside
    one. With a single block there is nothing left to drop, and the fit falls
    back to that trick's OLDEST rows.

    Before this, `_fit_recap` returned its input oversized and the delivery
    seam's `compact_if_oversized` severed the tail mid-row — which since the
    reversal is the NEWEST trick, so the player was handed a half-written card
    span for the very state they were being asked to answer. A prior review
    dismissed the case as unreachable on the premise that a trick holds "at
    most one entry per seat"; the offered-again edge is exactly why it does
    not (PR #14, codeant).
    """
    rows = [_row(0, "lead", rank=12, count=5, sequence=1)]
    rows += [_row(i % 4, "play", rank=11, count=5, sequence=i + 1)
             for i in range(2, 201)]
    text = _recap(tuple(rows), lead_sequences=(1,))

    stamped = presentation.named_for_game(
        presentation.ViewIntent(
            kind="recap", audience=presentation.Audience.PRIVATE,
            channel_id="G", recipient_id="d1", text=text, actions=(),
            game_version=1),
        uuid4().hex)
    assert len(stamped.text) <= presentation.MAX_MESSAGE_CHARS, (
        f"the fit must survive the stamp by construction; got "
        f"{len(stamped.text)}")
    assert presentation.compact_if_oversized(stamped).text == stamped.text, (
        "the seam must be left with nothing to sever")

    lines = text.splitlines()
    assert lines[0] == "What you missed:", lines[0]
    assert lines[1] == "**Trick 1**", (
        f"the label survives its own rows being trimmed; got {lines[1]!r}")
    assert lines[2].startswith("…") and lines[2].endswith(
        "in this trick omitted"), (
        f"the dropped rows are counted where they were; got {lines[2]!r}")
    named = {0: "you", 1: "d2", 2: "d3", 3: "d4"}
    source = ["you `12 12 12 12 12`"]
    source += [f"{named[i % 4]} `11 11 11 11 11`" for i in range(2, 201)]
    omitted = int(lines[2].split("…")[1].split(" ")[0])
    assert lines[3:] == source[omitted:], (
        f"what survives is the NEWEST tail of the window, every row whole and "
        f"in order — a fit that trimmed the newest rows instead of the oldest "
        f"would leave the same card text everywhere and pass a suffix check; "
        f"got {lines[3:][:3]!r} … {lines[-1]!r}")
    assert omitted + len(lines[3:]) == len(source), (
        f"the count names exactly the rows elided; got omitted={omitted}, "
        f"visible={len(lines[3:])}")


def test_the_recap_fit_reserves_the_stamp_the_delivery_seam_adds() -> None:
    """`named_for_game` prepends the game line AFTER the recap is fitted, so
    the fit reserves that line's longest shape — the 32-char `uuid4().hex`
    id names a longer line than any minted code. Without the reserve, a
    budget-full recap overflows once stamped and `compact_if_oversized`
    severs the omission count at the tail (review v64, codex / kimi /
    qwen)."""
    longest = presentation.named_for_game(
        presentation.ViewIntent(
            kind="recap", audience=presentation.Audience.PRIVATE,
            channel_id="G", recipient_id="d1", text="",
            actions=(), game_version=1),
        uuid4().hex).text
    assert longest.endswith("\n"), longest
    assert presentation._STAMP_HEADROOM == len(longest)
    coded = presentation.named_for_game(
        presentation.ViewIntent(
            kind="recap", audience=presentation.Audience.PRIVATE,
            channel_id="G", recipient_id="d1", text="",
            actions=(), game_version=1),
        gamecode.WORDS[-1] + "999").text
    assert len(coded) <= presentation._STAMP_HEADROOM
