"""A turn prompt the platform would not take is RECORDED, not just counted.

`req~dom.dalmuti4.notifications~1` (must) carries a delivery-failure obstacle:
"If a notification cannot be delivered, then the failure shall be recorded and
the turn prompt shall be re-issued on the player's next interaction." The
re-issue half is the reminder interval and the next commit. The record half had
no production discharge at all — `pacing.record_delivery_failure` existed,
carried a `Callable` signature matching its own test double, and had no caller
in `src/`, so the only trace of a lost prompt was a `platform_api_failures`
counter that advances with nothing to look up.

An operator asked "whose prompt went missing, in which game, at which version?"
could not answer. These pins are that question, answered.

# oft: test -> req~dom.dalmuti4.notifications~1
# oft: test -> req~q.reliability~1
"""

from __future__ import annotations

from dalmuti4 import http_api, pacing
from dalmuti4.contracts import AuditEvent, GameRecord, GameView, Surface, Variant


def _record(version: int = 4) -> GameRecord:
    return GameRecord(
        game_id="G1", version=version, variant=Variant.GREAT_DALMUTI,
        status="active",
        state={"seats": ["p0", "p1"], "current_seat": 1,
               "variant": "great-dalmuti"},
    )


def _view(surface: Surface, audience: str = "p1") -> GameView:
    return GameView(game_id="G1", game_version=4, audience_id=audience,
                    surface=surface)


class _AuditRepo:
    """A repository double that keeps only what was written to the audit log."""

    def __init__(self) -> None:
        self.audits: list[AuditEvent] = []

    def write_audit(self, event: AuditEvent) -> None:
        self.audits.append(event)


class _BoomRepo(_AuditRepo):
    def write_audit(self, event: AuditEvent) -> None:
        raise RuntimeError("audit store unreachable")


def _with_repo(repo: object, fn):
    from dalmuti4 import commands
    prior = commands._repository
    commands.bind_repository(repo)  # type: ignore[arg-type]
    try:
        return fn()
    finally:
        commands.bind_repository(prior)


def test_a_refused_turn_prompt_writes_an_audit_row_naming_the_player() -> None:
    """The obstacle's "shall be recorded" half, discharged. The row names the
    player, the game and the version, which is exactly what the counter cannot:
    an operator holding `platform_api_failures = 3` knows only that something
    failed three times."""
    repo = _AuditRepo()

    _with_repo(repo, lambda: http_api._record_prompt_delivery_failure(
        _view(Surface.TURN_PROMPT), _record(version=7)))

    assert len(repo.audits) == 1, repo.audits
    event = repo.audits[0]
    assert event.event == "notification.delivery", event
    assert event.outcome == "delivery_failed", event
    assert event.game_id == "G1", event
    assert event.actor_id == "p1", (
        f"the row names the player who lost the prompt; got {event.actor_id!r}")
    assert event.detail.get("game_version") == "7", (
        f"the version pins WHICH prompt was lost — a later one may have "
        f"landed; got {event.detail!r}")


def test_only_a_turn_prompt_is_a_notification() -> None:
    """A board or a recap that fails is not a lost notification. The board is
    a surface the player recovers by looking at the channel, and a failed
    recap already logs `delivery.recap_failed` and is documented as never
    failing the prompt it precedes. Recording either as a lost notification
    would put rows in the audit log for prompts that were never owed."""
    for surface in (Surface.BOARD, Surface.RECAP, Surface.HAND,
                    Surface.ANNOUNCEMENT):
        repo = _AuditRepo()
        _with_repo(repo, lambda s=surface: http_api._record_prompt_delivery_failure(
            _view(s), _record()))
        assert repo.audits == [], (
            f"{surface} is not a turn notification; got {repo.audits!r}")


def test_a_seat_that_cannot_be_resolved_records_nothing() -> None:
    """An audience who holds no seat in this game has no notification to have
    lost. Writing a row keyed on a seat we could not find would name the wrong
    player, which is worse than the counter alone."""
    repo = _AuditRepo()

    _with_repo(repo, lambda: http_api._record_prompt_delivery_failure(
        _view(Surface.TURN_PROMPT, audience="stranger"), _record()))

    assert repo.audits == [], repo.audits


def test_an_audit_store_fault_never_fails_the_delivery_path() -> None:
    """Recording a delivery fault must not become a second one. Every other
    side effect on this path is caught for the same reason — a fault here
    would take down the ack for a turn that already committed."""
    _with_repo(_BoomRepo(), lambda: http_api._record_prompt_delivery_failure(
        _view(Surface.TURN_PROMPT), _record()))
    # Reaching here without raising IS the assertion.


def test_the_audit_honours_the_repository_it_was_handed() -> None:
    """The scheduler's reminder sink delivers against the repository it was
    HANDED, not the process-global one — `_save_prompt` takes `repo=` for
    exactly that reason, because the global may be bound to another (a
    test's). The prompt row and the audit row for one failed delivery must
    not land in two different stores, so this takes `repo=` on the same
    terms. Pinned because production binds both to the same object, which
    would let the divergence sit unnoticed until a caller does not."""
    handed, global_repo = _AuditRepo(), _AuditRepo()

    _with_repo(global_repo, lambda: http_api._record_prompt_delivery_failure(
        _view(Surface.TURN_PROMPT), _record(), repo=handed))

    assert len(handed.audits) == 1, (
        f"the row goes to the repository the caller delivered through; got "
        f"{handed.audits!r}")
    assert global_repo.audits == [], (
        f"and NOT to the process-global one; got {global_repo.audits!r}")


def test_a_repository_without_write_audit_is_a_no_op() -> None:
    """Probed the way `_save_prompt` probes its own writer: a double that
    does not implement the method is a no-op, not a logged AttributeError on
    every failed delivery."""
    class _Bare:
        pass

    _with_repo(_AuditRepo(), lambda: http_api._record_prompt_delivery_failure(
        _view(Surface.TURN_PROMPT), _record(), repo=_Bare()))
    # Reaching here without raising IS the assertion.


def test_the_classifier_takes_the_fact_not_a_predicate() -> None:
    """`record_delivery_failure` used to take `Callable[[GameView], bool]` and
    re-render the notification to ask whether it WOULD deliver — the shape of
    the test double it was derived from, which classified a different delivery
    from the one that actually failed. It takes the result now."""
    assert pacing.record_delivery_failure(
        _record(), seat_index=1, delivered=True) is None
    assert isinstance(pacing.record_delivery_failure(
        _record(), seat_index=1, delivered=False), AuditEvent)
