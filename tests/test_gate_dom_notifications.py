"""Gate for dom.dalmuti4.notifications.

Verify method: stream: ordering, duplicates, replay.
Skeletal by design at Phase 6: each function names the invariant it
will enforce once the node's body is filled.

# oft: test -> req~dom.dalmuti4.notifications~1
"""

from __future__ import annotations

from dalmuti4.contracts import Deadline, GameRecord, Surface, Variant
from dalmuti4 import pacing


def _record(version: int = 4) -> GameRecord:
    return GameRecord(
        game_id="G1", version=version, variant=Variant.GREAT_DALMUTI,
        status="active",
        state={"seats": ["p0", "p1"], "current_seat": 1, "hands": {"1": {"5": 1}}},
    )


def _deadline(version: int, sent: int) -> Deadline:
    return Deadline(
        game_id="G1", game_version=version, awaiting_seat=1,
        reminder_due_at="2026-07-22T00:00:00Z",
        stall_due_at="2026-07-23T00:00:00Z", reminders_sent=sent,
    )


def test_one_notification_per_pointer_move() -> None:
    """Each pointer move notifies the newly current seat exactly once,
    keyed on game version."""
    views = pacing.notify_turn(_record(version=4), seat_index=1)
    assert len(views) == 1
    view = views[0]
    assert view.game_id == "G1"
    assert view.game_version == 4
    assert view.surface is Surface.TURN_PROMPT
    assert view.audience_id == "p1", "the notification targets the current seat's player"


def test_replayed_event_emits_no_duplicate_notification() -> None:
    """Reprocessing the same version emits nothing."""
    # A deadline already marked sent at this version means the move was notified.
    assert pacing.already_notified(_deadline(version=4, sent=1), game_version=4) is True
    # A never-sent deadline, or a different version, is not yet notified.
    assert pacing.already_notified(_deadline(version=4, sent=0), game_version=4) is False
    assert pacing.already_notified(_deadline(version=3, sent=1), game_version=4) is False


def test_round_complete_announces_publicly_once() -> None:
    record = GameRecord(
        game_id="G1", version=6, variant=Variant.GREAT_DALMUTI, status="active",
        state={"seats": ["p0", "p1"], "finish_order": [0, 1], "current_seat": None},
    )
    views = pacing.notify_round_complete(record)
    assert len(views) == 1
    assert views[0].surface is Surface.ANNOUNCEMENT
    assert views[0].game_version == 6


def test_delivery_failure_is_recorded_for_reissue() -> None:
    """An undelivered notification is recorded so the prompt is re-issued."""
    from dalmuti4.contracts import AuditEvent

    record = pacing.record_delivery_failure(_record(version=4), seat_index=1,
                                            delivered=False)
    assert isinstance(record, AuditEvent)
    assert record.outcome == "delivery_failed"
    assert record.game_id == "G1"
    assert record.actor_id == "p1", (
        f"the row names the player who lost the prompt, not the seat "
        f"ordinal; got {record.actor_id!r}")
    # A successful delivery records nothing.
    assert pacing.record_delivery_failure(_record(version=4), seat_index=1,
                                          delivered=True) is None


def test_every_notify_builder_addresses_a_real_audience() -> None:
    """Each `notify_*` builder returns views whose audience_id is either
    "channel" or a seated player id — a view addressed to nobody is delivered
    to nobody, which is how an announcement silently goes missing."""
    import inspect

    # The state carries whatever each builder needs to have something to say,
    # so "produced no views" below stays a real failure rather than a report
    # that the fixture was too thin. `taxation_result` is here for
    # notify_taxation_settled, which announces an exchange and correctly says
    # nothing when none happened.
    record = GameRecord("G1", 2, Variant.GREAT_DALMUTI, "active",
                        {"seats": ["u0", "u1"], "lobby_state": "started",
                         "host_seat": 0, "current_seat": 1,
                         "variant": "great-dalmuti",
                         "taxation_result": {
                             "0": {"gave": {"12": 1}, "got": {"1": 1}},
                             "1": {"gave": {"1": 1}, "got": {"12": 1}}},
                         "taxation_window": {"0": 1}})
    builders = [(name, fn) for name, fn in vars(pacing).items()
                if name.startswith("notify_") and inspect.isfunction(fn)]
    assert builders, "no notify_* builders found"
    checked = 0
    for name, fn in builders:
        params = list(inspect.signature(fn).parameters)
        if params != ["record"]:
            continue  # builders needing a seat index (or similar) are covered
                      # by their own dedicated tests elsewhere in this file
        views = fn(record)
        assert views, f"{name} produced no views"
        checked += 1
        for view in views:
            assert view.audience_id in ("channel", "u0", "u1"), (
                f"{name} addressed {view.audience_id!r}, which is neither the "
                f"channel nor a seated player")
            # A text-less ANNOUNCEMENT (notify_round_complete) is a DELIBERATE
            # deferral to the delivery-time default
            # (http_api.render_view: `view.text or _announcement_text(record)`,
            # since round-end/game-over text needs the COMMITTED record this
            # builder never receives) — only a builder that precomputes its
            # own text (a cancel, an expiry, an escalation, ...) must not
            # precompute an empty one.
            if view.text is not None:
                assert view.text.strip(), f"{name} produced an empty view text"
    assert checked, (
        "no record-only notify_* builder was exercised — the signature "
        "filter above matched nothing real"
    )


def test_a_player_who_just_played_is_shown_their_remaining_hand() -> None:
    """The actor sees their hand after cards leave it.

    Reported from a live playtest as a suspected engine bug: after
    `/dalmuti play 11 1` the player still saw the 11. The engine was correct --
    the card IS removed from committed state -- but `route` notifies only the
    seat `current_seat` NOW names, so the player who just acted received
    nothing, and the newest thing in their DM stayed the prompt rendered BEFORE
    they played, listing the card they no longer held.

    A fresh private view rather than rewriting the spent prompt: message_ref is
    persisted for BOARD posts only, so editing a prompt would need a whole new
    per-recipient ref table to correct a display.
    """
    from dalmuti4 import pacing, presentation
    from dalmuti4.contracts import Audience, GameRecord, Variant

    state = {"variant": "great-dalmuti", "seats": ["u0", "u1", "u2", "u3"],
             "current_seat": 1,
             "hands": {"0": {"5": 1, "9": 2}, "1": {"7": 1}}}
    record = GameRecord("G1", 4, Variant.GREAT_DALMUTI, "active", state)

    views = pacing.notify_hand_after_acting(record, 0)
    assert len(views) == 1, f"exactly one view for the actor; got {len(views)}"
    assert views[0].audience_id == "u0"
    assert presentation.audience_of(views[0]) is Audience.PRIVATE, (
        "a hand is hidden information and is never posted publicly")

    rendered = presentation.render_hand(views[0], {5: 1, 9: 2}).text
    assert presentation.hand_inline({5: 1, 9: 2}) in rendered, (
        f"the view must show the committed hand; got {rendered!r}")


def test_no_hand_view_when_the_actor_still_holds_the_turn_or_has_gone_out() -> None:
    """Two cases where a second message would be noise or a lie.

    Still holding the turn: `notify_turn` is already sending this seat a full
    prompt carrying its hand, so a second message duplicates it -- the exact
    duplicate-DM complaint an earlier playtest reported.

    Gone out: an empty hand has nothing to show, and the standings already
    announce the finish.
    """
    from dalmuti4 import pacing
    from dalmuti4.contracts import GameRecord, Variant

    holds = GameRecord("G1", 4, Variant.GREAT_DALMUTI, "active",
                       {"variant": "great-dalmuti", "seats": ["u0", "u1"],
                        "current_seat": 0, "hands": {"0": {"5": 1}}})
    assert pacing.notify_hand_after_acting(holds, 0) == (), (
        "the turn prompt already carries this seat's hand")

    out = GameRecord("G1", 4, Variant.GREAT_DALMUTI, "active",
                     {"variant": "great-dalmuti", "seats": ["u0", "u1"],
                      "current_seat": 1, "hands": {"0": {}}})
    assert pacing.notify_hand_after_acting(out, 0) == (), (
        "a seat that has gone out has no hand to show")

    off = GameRecord("G1", 4, Variant.GREAT_DALMUTI, "active",
                     {"variant": "great-dalmuti", "seats": ["u0", "u1"],
                      "current_seat": 1, "hands": {"0": {"5": 1}}})
    assert pacing.notify_hand_after_acting(off, 99) == (), (
        "a seat index outside the table produces nothing, never an IndexError")
