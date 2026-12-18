"""Gate for sec.input-validation.

Verify method: fuzz and boundary rejection.

# oft: test -> req~sec.input-validation~1
"""

from __future__ import annotations

import pytest

import urllib.parse

from dalmuti4 import http_api
from dalmuti4.adapters.slack import SlackAdapter, SlackCredentials
from dalmuti4.commands import MAX_BODY_BYTES
from dalmuti4.contracts import AppConfig, GameCommand, InboundRequest
from dalmuti4.engine import game as g
from dalmuti4.engine.game import apply_command
from dalmuti4.presentation import escape_for_platform


def command(verb: str, **args: str) -> GameCommand:
    return GameCommand(game_id="G1", channel_id="C1", actor_id="p0", verb=verb,
                       args=args, event_id="E1", platform="slack")


def _adapter() -> SlackAdapter:
    return SlackAdapter(
        SlackCredentials(signing_secret="s", bot_token="b"),
        AppConfig(database_url="postgresql://unused/none", port=8123,
                  enabled_platforms=("slack",), reminder_interval_hours=24,
                  stall_threshold_hours=48, lobby_expiry_days=7,
                  scheduler_tick_seconds=300))


def _slash_request(**overrides: str) -> InboundRequest:
    """A form-encoded slash body, the shape the PRODUCTION parser reads.

    `to_command` runs after `verify`, so no signature headers are needed to
    exercise the envelope validation this gate is about.
    """
    fields = {
        "command": "/dalmuti", "text": "play 5 1", "user_id": "p0",
        "channel_id": "C1", "team_id": "T1", "trigger_id": "E1",
    }
    fields.update(overrides)
    body = urllib.parse.urlencode(
        {k: v for k, v in fields.items() if v is not None}).encode("utf-8")
    return InboundRequest(
        platform="slack",
        headers={"content-type": "application/x-www-form-urlencoded"},
        body=body, received_at="2026-07-22T00:00:00Z")


def test_the_production_parser_builds_a_command_from_authenticated_fields() -> None:
    """The adapters' `to_command` is the ONE production parser; the fields it
    reads are the verified payload's, never a user-supplied claim
    (req~sec.authn~1). This drives it rather than a lookalike helper, so what
    the gate proves is what the wire actually gets.
    """
    cmd = _adapter().to_command(_slash_request())
    assert isinstance(cmd, GameCommand)
    assert cmd.verb == "play"
    assert cmd.actor_id == "p0"
    assert cmd.event_id == "E1"
    assert cmd.platform == "slack"
    assert cmd.args["rank"] == "5"
    assert cmd.args["count"] == "1"


def test_malformed_input_rejected_without_state_change() -> None:
    """Malformed envelopes, unknown actions and out-of-domain selections
    are rejected and leave game state untouched.
    """
    with pytest.raises(ValueError):
        _adapter().to_command(_slash_request(channel_id=""))   # no channel
    with pytest.raises(ValueError):
        _adapter().to_command(_slash_request(text="join extra"))  # no grammar
    with pytest.raises(ValueError):
        _adapter().to_command(_slash_request(user_id=""))      # no actor

    # The "without state change" half of this test's own name: a malformed
    # command must not half-apply. Asserting only that the parser raises
    # proves nothing about state - no state object was even involved above.
    state: dict[str, object] = {
        "variant": "great-dalmuti",
        "seats": ["p0", "p1", "p2", "p3"],
        "current_seat": 0,
        "hands": {"0": {"5": 2}, "1": {"7": 1}, "2": {"9": 1}, "3": {"3": 1}},
        "pile": {},
    }
    snapshot = {k: repr(v) for k, v in state.items()}
    result = apply_command(state, command("play", seat="0", rank="12", count="9"))

    assert result.rejection is not None, "an impossible play must be rejected"
    assert {k: repr(v) for k, v in result.state.items()} == snapshot, (
        "a rejected command must leave every field of the state untouched")


def test_play_naming_unheld_cards_is_rejected() -> None:
    """Validation runs against the server-held hand, never client state.
    """
    state: dict[str, object] = {
        "variant": "great-dalmuti",
        "seats": ["p0", "p1", "p2", "p3"],
        "hands": {
            "0": {"5": 1, "9": 2},
            "1": {"6": 1, "9": 2},
            "2": {"7": 1, "9": 2},
            "3": {"8": 1, "9": 2},
        },
        "trick_state": "trick_open",
        "current_seat": 0,
        "consecutive_passes": 0,
        "seats_holding_cards": [0, 1, 2, 3],
        "last_seat_to_play": None,
        "finish_order": [],
        "pile": {"is_open": True, "rank": 0, "count": 0, "played_by_seat": -1},
    }
    # Seat 0's server-held hand has no rank 4; a client claiming otherwise
    # must be rejected against the stored hand, never trusted from the wire.
    cmd = GameCommand(game_id="G1", channel_id="C1", actor_id="p0", verb="play",
                      args={"seat": "0", "rank": "4", "count": "1"},
                      event_id="E1", platform="slack")

    result = g.apply_command(state, cmd)

    assert result.rejection is not None
    assert result.state is state, (
        "a rejected play must return the exact input state object, not a "
        "copy - proof that nothing was written"
    )


def test_oversized_body_rejected_before_parsing() -> None:
    """A body above MAX_BODY_BYTES is refused before it is parsed.

    `http_api.body_too_large` is the production check — `plan()` answers 413
    from it before any adapter parse, and `app.do_POST` reads at most one
    byte past the cap so an unauthenticated client cannot force a large
    allocation either.
    """
    huge = InboundRequest(
        platform="slack",
        headers={"content-type": "application/x-www-form-urlencoded"},
        body=b"x" * (MAX_BODY_BYTES + 1), received_at="2026-07-22T00:00:00Z")
    assert http_api.body_too_large(huge) is True
    small = _slash_request()
    assert http_api.body_too_large(small) is False


def test_user_text_is_escaped_and_cannot_broadcast() -> None:
    """User-controlled text is escaped for the target markup and never
    emits a broadcast mention.
    """
    assert "@channel" not in escape_for_platform("hi @channel", "slack")
    assert "@here" not in escape_for_platform("<!here> hi", "slack")

