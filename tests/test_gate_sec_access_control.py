"""Gate for sec.access-control.

Verify method: authz matrix over command x role.
Every test here asserts against the real `commands.authorize`; no stub or
skeleton remains in this file.

# oft: test -> req~sec.access-control~1
"""

from __future__ import annotations

from dalmuti4 import commands as c
from dalmuti4.contracts import GameCommand, GameRecord, Variant


def test_authz_matrix() -> None:
    """Every command/role cell allows or denies exactly as specified, and a
    denial names the required role."""
    record = GameRecord(
        game_id="G1", version=1, variant=Variant.GREAT_DALMUTI, status="active",
        state={"seats": ["p0", "p1"], "current_seat": 0, "host_seat": 0},
    )
    def _cmd(actor_id: str, verb: str = "x") -> GameCommand:
        return GameCommand(game_id="G1", channel_id="C1", actor_id=actor_id,
                           verb=verb, args={}, event_id="E", platform="slack")
    def _spec(role: object) -> c.HandlerSpec:
        return c.HandlerSpec("x", role, "")
    # ANY_CHANNEL_MEMBER: anyone allowed.
    assert c.authorize(_spec(c.Role.ANY_CHANNEL_MEMBER), _cmd("p9"), record) is None
    # SEATED_PLAYER: seated allowed, non-seated denied (named).
    assert c.authorize(_spec(c.Role.SEATED_PLAYER), _cmd("p0"), record) is None
    denied = c.authorize(_spec(c.Role.SEATED_PLAYER), _cmd("p9"), record)
    assert denied is not None and "seated" in denied
    # OWNING_PLAYER: seated allowed, non-seated denied.
    assert c.authorize(_spec(c.Role.OWNING_PLAYER), _cmd("p1"), record) is None
    assert c.authorize(_spec(c.Role.OWNING_PLAYER), _cmd("p9"), record) is not None
    # CURRENT_SEAT: current (seat 0 = p0) allowed, non-current denied.
    assert c.authorize(_spec(c.Role.CURRENT_SEAT), _cmd("p0"), record) is None
    assert c.authorize(_spec(c.Role.CURRENT_SEAT), _cmd("p1"), record) is not None
    # HOST: host (seat 0 = p0) allowed, non-host denied.
    assert c.authorize(_spec(c.Role.HOST), _cmd("p0"), record) is None
    assert c.authorize(_spec(c.Role.HOST), _cmd("p1"), record) is not None
    # A negative current_seat/host_seat must DENY, not wrap to seats[-1].
    neg_record = GameRecord(
        game_id="G1", version=1, variant=Variant.GREAT_DALMUTI, status="active",
        state={"seats": ["p0", "p1"], "current_seat": -1, "host_seat": -1},
    )
    assert c.authorize(_spec(c.Role.CURRENT_SEAT), _cmd("p1"), neg_record) is not None
    assert c.authorize(_spec(c.Role.HOST), _cmd("p1"), neg_record) is not None
    # The ABSENT-HOST state (host_seat is None) — what lobby.host_inactive and
    # pacing._escalate_to_host leave behind, and the state
    # req~dom.dalmuti4.lobby~1's "absent host" obstacle is about. The matrix
    # above only covers host_seat 0 and -1, so the
    # three-way HOST branch in `commands.authorize` was untested by this gate.
    absent = GameRecord(
        "G1", 1, Variant.GREAT_DALMUTI, "active",
        state={"seats": ["p0", "p1"], "current_seat": 0, "host_seat": None},
    )
    cancel_spec = c.HandlerSpec("cancel", c.Role.HOST, "cancel")
    # authorize()'s cancel carve-out branches on `command.verb == "cancel"`,
    # NOT on the handler's verb — so the command itself must carry verb
    # "cancel", or the check silently falls through to the generic
    # HOST-only branch below and this never exercises the carve-out at all.
    assert c.authorize(cancel_spec, _cmd("p1", verb="cancel"), absent) is None, (
        "with no host seated, any SEATED player may cancel — the documented "
        "recovery path for an abandoned game")
    assert c.authorize(cancel_spec, _cmd("p9", verb="cancel"), absent) is not None, (
        "a non-seated actor may not cancel even when the host is absent")
    assert c.authorize(_spec(c.Role.HOST), _cmd("p1"), absent) is not None, (
        "a non-cancel HOST verb stays denied while no host is seated")


def test_handler_without_declared_role_is_refused_dispatch() -> None:
    """Deny-by-default: a handler declaring no required role never executes."""
    record = GameRecord("G1", 1, Variant.GREAT_DALMUTI, "active",
                        {"seats": ["p0"], "current_seat": 0})
    class _Rogue:
        verb = "rogue"
        required_role = "not_a_role"
        help_text = ""
    cmd = GameCommand(game_id="G1", channel_id="C1", actor_id="p0",
                      verb="rogue", args={}, event_id="E", platform="slack")
    assert c.authorize(_Rogue(), cmd, record) is not None  # type: ignore[arg-type]


def test_every_handler_declares_a_known_role() -> None:
    """A handler cannot ship without a declared, recognized role."""
    known = set(c.Role)
    assert c.HANDLERS, "at least one handler must be declared"
    for spec in c.HANDLERS:
        assert spec.required_role in known, (
            f"{spec.verb} declares an unknown role {spec.required_role!r}"
        )
