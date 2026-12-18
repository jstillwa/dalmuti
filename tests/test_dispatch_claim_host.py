"""`claim_host`: the ack and the takeover announcement, driven end to end
through the real command stack.

Every test here enters through `commands.route` — the same seam a Slack or
Mattermost click enters through — never `engine.lobby.claim_host` directly.
That distinction is load-bearing: `lobby.claim_host` was already correct
(tests/test_gate_dom_lobby.py, tests/test_gate_dom_lobby_dispatch.py both pin
it at the engine layer), and `tests/test_e2e_lobby_edges.py` already proves
the verb is *routable*. What none of those catch is that `route()`'s
POST-COMMIT view assembly had no branch for a host claim at all, and that
`http_api._confirmation` had no entry for the verb — a gap invisible to any
test that stops at the engine's `LobbyOutcome` or at `apply_command`'s
returned state, because both of those looked correct in isolation. This
suite drives the full dispatch so a regression that reintroduces either gap
fails here.

Finding 1 (docs/findings/2026-07-31-decomp-validation.md): `claim_host` made
the takeover happen but told nobody. `req~dom.dalmuti4.lobby~1` is priority
**must** (its header in decomposition/01_spec.md), and 02_logic.md's two
`claim_host` transitions under `dom.dalmuti4.lobby` require
both to "set host_seat to the actor's seat and
announce the takeover" — the announcement half, and a real ack in place of
the raw "Done: claim_host." token, are what this file pins.

# oft: test -> req~dom.dalmuti4.lobby~1
"""

from __future__ import annotations

from dalmuti4 import commands as c
from dalmuti4 import http_api
from dalmuti4 import pacing
from dalmuti4.contracts import AppConfig, GameCommand, GameRecord, Surface, Variant


def _config() -> AppConfig:
    """A minimal AppConfig; claim_host deals no cards, so no seed is needed."""
    return AppConfig(
        database_url="postgresql://unused/none", port=8123,
        enabled_platforms=("slack",), reminder_interval_hours=24,
        stall_threshold_hours=48, lobby_expiry_days=7,
        scheduler_tick_seconds=300,
    )


class FakeRepo:
    """The minimal repository surface `route()` touches, in memory.

    Modelled on tests/test_dispatch_revolution.py's fake for the same reason:
    this suite is about the ROUTER's post-commit behaviour, and a real
    Postgres would add nothing an in-memory commit doesn't already prove.
    """

    def __init__(self, state: dict[str, object], variant: Variant) -> None:
        self.record = GameRecord("G1", 1, variant, "active", state)
        self.config = _config()
        self.audits: list[object] = []
        self.committed: GameRecord | None = None
        self.deadlines_cleared = 0
        self.receipts: set[tuple[str, str]] = set()

    def find_event_receipt(self, platform: str, event_id: str):
        return (platform, event_id) if (platform, event_id) in self.receipts else None

    def load_by_channel(self, channel_id: str) -> GameRecord:
        return self.record

    def commit_turn(self, record, expected_version, receipt,
                    audit_events, deadline=None, play=None, retire_board=False):
        self.audits.extend(audit_events)
        self.receipts.add((receipt.platform, receipt.event_id))
        self.committed = GameRecord(record.game_id, expected_version + 1,
                                    record.variant, record.status, record.state)
        self.record = self.committed
        return self.committed

    def write_audit(self, event) -> None:
        self.audits.append(event)

    def clear_deadline(self, game_id: str) -> None:
        self.deadlines_cleared += 1


def _command(verb: str, actor: str, **args: str) -> GameCommand:
    return GameCommand(game_id="G1", channel_id="C1", actor_id=actor, verb=verb,
                       args=args, event_id=f"E-{verb}-{actor}", platform="slack")


def _host_absent_started_game() -> dict[str, object]:
    """A 4-seat started game whose host went absent — the exact shape
    `lobby.host_inactive`'s escalation branch leaves behind (`host_seat=None`
    on a `started` lobby_state), which is what makes `claim_host` reachable
    at all (req~dom.dalmuti4.lobby~1's "absent host" obstacle)."""
    return {
        "variant": "great-dalmuti",
        "seats": ["p0", "p1", "p2", "p3"],
        "lobby_state": "started",
        "host_seat": None,
        "current_seat": 0,
    }


def test_claim_host_ack_is_a_real_sentence_not_the_generic_fallback() -> None:
    """`http_api._CONFIRMATIONS` carries a real ack for every other routable
    user verb; `claim_host` was simply absent, so a claimant was shown the
    literal string "Done: claim_host." — a raw machine token, underscore and
    all (the leak class `presentation.action_label` documents avoiding).

    Driven through `commands.route`, not `lobby.claim_host`: the ack is
    computed from `dispatch.command`, the router's own output, so this fails
    if the router ever stops accepting the claim just as surely as if the
    confirmation table regressed.
    """
    repo = FakeRepo(_host_absent_started_game(), Variant.GREAT_DALMUTI)
    c.bind_repository(repo)  # type: ignore[arg-type]

    dispatch = c.route(_command("claim_host", "p2"), now="2026-07-28T00:00:00Z")

    assert dispatch.denial is None, dispatch.denial
    assert repo.committed is not None, "premise: the claim must actually commit"

    ack = http_api._confirmation(dispatch.command)
    assert ack != f"Done: {dispatch.command.verb}.", (
        "the claimant must not see the raw machine token fallback"
    )
    assert "_" not in ack, f"a real ack never leaks an underscored verb: {ack!r}"
    assert ack == "You now hold the host controls."


def test_claim_host_announces_the_takeover_naming_the_claimant() -> None:
    """02_logic.md's two `claim_host` transitions under `dom.dalmuti4.lobby`
    must both "announce the
    takeover". `presentation.render_board` never reads `host_seat`
    (`pacing.notify_host_escalated` — a board view renders identically turn to
    turn), so
    the announcement must carry its own text, the same pattern
    `notify_auto_passed`/`notify_host_escalated` already use — a bare board
    refresh tells the channel nothing happened.
    """
    repo = FakeRepo(_host_absent_started_game(), Variant.GREAT_DALMUTI)
    c.bind_repository(repo)  # type: ignore[arg-type]

    dispatch = c.route(_command("claim_host", "p2"), now="2026-07-28T00:00:00Z")

    assert dispatch.denial is None, dispatch.denial
    assert repo.committed is not None
    assert repo.committed.state["host_seat"] == 2, (
        "premise: the claim must actually have taken effect"
    )

    announcements = [v for v in dispatch.views
                     if v.surface is Surface.ANNOUNCEMENT]
    assert len(announcements) == 1, (
        f"exactly one public announcement for the takeover; got "
        f"{[(v.surface, v.text) for v in dispatch.views]}"
    )
    text = announcements[0].text or ""
    assert text, "the announcement must carry its OWN text, not a bare board"
    assert "p2" in text, (
        f"the announcement must name the claiming player; got {text!r}"
    )
    assert announcements[0].audience_id == "channel", (
        "the takeover is a public event, not a private reply to the claimant"
    )

    # The announcement is delivered ALONGSIDE the board, not instead of it —
    # commands.py's C10 board append still runs for every committed turn.
    boards = [v for v in dispatch.views if v.surface is Surface.BOARD]
    assert len(boards) == 1, "the board must still be appended after the claim"


def test_a_refused_claim_announces_nothing() -> None:
    """A denied claim (host already seated) must commit and announce
    nothing — the announcement belongs to an ACCEPTED takeover only."""
    hosted = _host_absent_started_game()
    hosted["host_seat"] = 0
    repo = FakeRepo(hosted, Variant.GREAT_DALMUTI)
    c.bind_repository(repo)  # type: ignore[arg-type]

    dispatch = c.route(_command("claim_host", "p2"), now="2026-07-28T00:00:00Z")

    assert dispatch.denial is not None, "a host-present claim must be refused"
    assert repo.committed is None, "a refused claim commits nothing"
    assert not [v for v in dispatch.views if v.surface is Surface.ANNOUNCEMENT], (
        "a refused claim must announce nothing"
    )


def test_notify_host_claimed_names_the_claiming_seat() -> None:
    """Unit pin for `pacing.notify_host_claimed` itself, complementing the
    dispatch-level proof above: the view it builds is a public
    Surface.ANNOUNCEMENT naming the given seat, mirroring
    `notify_auto_passed`'s and `notify_host_escalated`'s own shape."""
    record = GameRecord("G1", 2, Variant.GREAT_DALMUTI, "active", {
        "seats": ["p0", "p1", "p2", "p3"],
    })

    views = pacing.notify_host_claimed(record, 2)

    assert len(views) == 1
    view = views[0]
    assert view.surface is Surface.ANNOUNCEMENT
    assert view.audience_id == "channel"
    assert view.text is not None and "p2" in view.text
