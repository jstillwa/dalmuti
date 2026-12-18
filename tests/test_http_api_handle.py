"""Integration: a validly-signed Slack command flows through http_api.handle
into a real command dispatch.

Pure lane — a fake Repository stands in for PostgreSQL, so the whole boundary
(verify -> parse -> route -> ack) is exercised without a database. This is the
end-to-end proof that the HTTP surface is wired to the command router, not just
that each piece works in isolation.

# oft: test -> req~sec.api~1
# oft: test -> req~if.api-contract~1
"""

from __future__ import annotations

import json
import sys
from collections.abc import Iterator
from pathlib import Path

import pytest

from dalmuti4 import commands
from dalmuti4.contracts import GameCommand, GameView, Surface
from dalmuti4.http_api import (
    HandleResult,
    HttpResponse,
    deliver_pending,
    handle,
    plan,
)

sys.path.insert(0, str(Path(__file__).resolve().parent / "support"))
from http_support import (  # noqa: E402
    FakeRepo,
    build_config,
    slack_adapter,
    slack_request,
    slash_body,
)


@pytest.fixture
def bound_fake_repo() -> Iterator[FakeRepo]:
    """Bind a fake Repository for the router, restoring the prior binding after
    so the process-wide binding never leaks between tests."""
    prior = commands._repository
    repo = FakeRepo(build_config())
    commands.bind_repository(repo)
    try:
        yield repo
    finally:
        commands.bind_repository(prior)


def test_signed_create_command_creates_a_game(bound_fake_repo: FakeRepo) -> None:
    """A validly-signed Slack `create` command returns 200 and route() actually
    ran — a game was created — end to end through http_api.handle."""
    config = build_config()
    request = slack_request(slash_body(text="create great-dalmuti"))

    response = handle(request, config, {"slack": slack_adapter()},
                      "POST", "/slack/commands")

    assert response.status == 200
    payload = json.loads(response.body)
    assert "text" in payload
    # route() ran: the create path inserted exactly one fresh lobby game.
    assert len(bound_fake_repo.created) == 1
    created = bound_fake_repo.created[0]
    assert created.status == "lobby"
    assert created.version == 1


def test_unsupported_payload_is_a_friendly_200(bound_fake_repo: FakeRepo) -> None:
    """A signed but unparseable command is answered with a friendly 200
    rather than a crash, and creates nothing."""
    config = build_config()
    request = slack_request(slash_body(text="join extra"))

    response = handle(request, config, {"slack": slack_adapter()},
                      "POST", "/slack/commands")

    assert response.status == 200
    payload = json.loads(response.body)
    assert "unsupported action" in payload["text"]
    assert bound_fake_repo.created == []


def test_bare_dalmuti_answers_the_status_words(bound_fake_repo: FakeRepo) -> None:
    """The verb-less `/dalmuti` routes as `status` end to end: in a channel
    with no live game that is the ordinary read-only refusal — a friendly 200,
    not the parser's old `unsupported action: empty slash command`, and
    nothing created (2026-08-22 audit)."""
    config = build_config()
    request = slack_request(slash_body(text=""))

    response = handle(request, config, {"slack": slack_adapter()},
                      "POST", "/slack/commands")

    assert response.status == 200
    payload = json.loads(response.body)
    assert "no active game" in payload["text"], payload["text"]
    assert bound_fake_repo.created == []


class _RaisingAdapter:
    """A platform whose delivery is hung/failing — every deliver raises."""

    def __init__(self) -> None:
        self.calls = 0

    def deliver(self, intent: object) -> object:
        self.calls += 1
        raise RuntimeError("platform is hung")


def test_plan_returns_ack_as_result_and_handle_stays_backcompat(
    bound_fake_repo: FakeRepo,
) -> None:
    """FIX A ack-then-deliver split: plan() returns a HandleResult carrying the
    ack HttpResponse (delivery deferred to the caller), performing no outbound
    call itself; handle() remains a thin wrapper returning just the ack."""
    config = build_config()
    sent: list[dict] = []

    result = plan(slack_request(slash_body(text="create great-dalmuti")),
                  config, {"slack": slack_adapter(sent=sent)},
                  "POST", "/slack/commands")
    assert isinstance(result, HandleResult)
    assert result.response.status == 200
    # plan performs no outbound delivery — the recording transport saw nothing.
    assert sent == [], "plan must defer delivery to the caller, never deliver"

    resp = handle(slack_request(slash_body(text="create great-dalmuti")),
                  config, {"slack": slack_adapter(sent=sent)},
                  "POST", "/slack/commands")
    assert isinstance(resp, HttpResponse) and resp.status == 200


def test_ack_is_independent_of_delivery_success() -> None:
    """FIX A: the ack lives in HandleResult.response, produced before any
    delivery. deliver_pending renders from loaded state and performs the
    outbound work afterwards, SWALLOWING a delivery fault, so a hung/failing
    platform never disturbs the ack."""
    from dalmuti4.contracts import GameRecord, Variant

    class _LoadableRepo:
        """Just enough for the render seam: load_game returns a real active state."""
        def load_game(self, game_id: str) -> GameRecord:
            return GameRecord(game_id, 1, Variant.GREAT_DALMUTI, "active", {
                "variant": "great-dalmuti", "seats": ["U1", "U2"],
                "hands": {"0": {"5": 1}, "1": {"6": 1}}, "current_seat": 0,
                "pile": {"is_open": True, "rank": 0, "count": 0, "played_by_seat": -1},
                "trick_state": "trick_open", "seats_holding_cards": [0, 1],
                "consecutive_passes": 0, "last_seat_to_play": None, "finish_order": [],
            })

    prior = commands._repository
    commands.bind_repository(_LoadableRepo())  # type: ignore[arg-type]
    try:
        ack = HttpResponse(200, b'{"text": "ok"}', {"Content-Type": "application/json"})
        view = GameView(game_id="G1", game_version=1, audience_id="U1",
                        surface=Surface.TURN_PROMPT)
        cmd = GameCommand(game_id="G1", channel_id="C1", actor_id="U1", verb="play",
                          args={}, event_id="E1", platform="slack")
        adapter = _RaisingAdapter()
        result = HandleResult(response=ack, adapter=adapter, views=(view,), command=cmd)

        deliver_pending(result)  # delivery attempted post-ack; failure swallowed — no raise
        assert adapter.calls == 1, "delivery was attempted after the ack"
        assert result.response is ack and result.response.status == 200
    finally:
        commands.bind_repository(prior)


def test_a_commit_fault_inside_route_acks_without_retiring_the_prompt(
    bound_fake_repo: FakeRepo,
) -> None:
    """A CAUGHT datastore fault (the commit failing inside route(), answered
    as an ordinary transient denial rather than a raise) must not retire the
    pressed prompt's controls either: nothing committed and no receipt was
    consumed, so the player's retry is the button they just pressed
    (review v37, codex F37-04 — the fourth undecided cell, carried by all
    four v38 reviewers)."""
    import urllib.parse

    from dalmuti4 import commands as cmd_mod

    config = build_config()

    class _CommitFaultRepo:
        def upsert_installation(self, platform: str, workspace: str,
                                ref: str) -> None:
            return None

        def find_event_receipt(self, platform: str, event_id: str):
            return None

        def load_by_channel(self, channel_id: str):
            from dalmuti4.contracts import GameRecord, Variant
            return GameRecord("G1", 1, Variant.GREAT_DALMUTI, "active", {
                "variant": "great-dalmuti", "seats": ["U_ACTOR", "p1"],
                "hands": {"0": {"5": 1, "9": 2}, "1": {"6": 1, "9": 2}},
                "trick_state": "trick_open", "current_seat": 0,
                "consecutive_passes": 0,
                "seats_holding_cards": [0, 1], "last_seat_to_play": None,
                "finish_order": [],
                "pile": {"is_open": True, "rank": 0, "count": 0,
                         "played_by_seat": -1},
            })

        def commit_turn(self, record, expected_version, receipt, audit_events,
                        deadline=None, play=None, retire_board=False):
            raise RuntimeError("datastore down")

    _CommitFaultRepo.config = config

    prior = cmd_mod._repository
    cmd_mod.bind_repository(_CommitFaultRepo())  # type: ignore[arg-type]
    try:
        payload = {
            "type": "block_actions", "user": {"id": "U_ACTOR"},
            "channel": {"id": "C_CHANNEL"}, "team": {"id": "T_WORKSPACE"},
            "trigger_id": "trig-play2",
            "message": {"text": "▶️ Your turn — choose your play:"},
            "actions": [{"action_id": "play", "value": "5:1"}],
        }
        body = urllib.parse.urlencode(
            {"payload": json.dumps(payload)}).encode()
        result = plan(slack_request(body), config,
                      {"slack": slack_adapter()}, "POST", "/slack/commands")
        ack = json.loads(result.response.body)
    finally:
        cmd_mod.bind_repository(prior)

    assert "replace_original" not in ack, (
        f"a transient commit denial decided nothing and must not rewrite the "
        f"pressed prompt; got {ack!r}")
    assert "please try again" in ack["text"], ack


def test_a_datastore_fault_during_route_acks_without_retiring_the_prompt(
    bound_fake_repo: FakeRepo,
) -> None:
    """An UNDECIDED ack (route() raising on an outage) must not retire the
    pressed prompt's controls: the action-shaped request carries its original
    message, but the ack answers the plain ephemeral shape so the player can
    press again once the datastore returns (review v36, qwen#1)."""
    import urllib.parse

    from dalmuti4 import commands as cmd_mod

    config = build_config()

    class _DownRepo:
        def upsert_installation(self, platform: str, workspace: str,
                                ref: str) -> None:
            return None

        def find_event_receipt(self, platform: str, event_id: str):
            raise RuntimeError("datastore down")

    _DownRepo.config = config

    prior = cmd_mod._repository
    cmd_mod.bind_repository(_DownRepo())  # type: ignore[arg-type]
    try:
        payload = {
            "type": "block_actions", "user": {"id": "U_ACTOR"},
            "channel": {"id": "C_CHANNEL"}, "team": {"id": "T_WORKSPACE"},
            "trigger_id": "trig-play",
            "message": {"text": "▶️ Your turn — choose your play:"},
            "actions": [{"action_id": "play", "value": "6:1"}],
        }
        body = urllib.parse.urlencode(
            {"payload": json.dumps(payload)}).encode()
        result = plan(slack_request(body), config,
                      {"slack": slack_adapter()}, "POST", "/slack/commands")
        ack = json.loads(result.response.body)
    finally:
        cmd_mod.bind_repository(prior)

    assert "replace_original" not in ack, (
        f"a transient fault must not rewrite the pressed prompt; got {ack!r}")
    assert "please try again" in ack["text"], ack
    assert "Your turn" not in ack["text"], (
        f"the undecided ack carries the failure words alone; got {ack!r}")


def test_the_route_uniform_health_branch_answers_503_when_not_ready() -> None:
    """http_api.health is the route-uniform path (unreachable in production —
    do_GET serves /healthz — but a cell of the same class): a not-ready
    readiness must fail at the status boundary there too, not only in the
    composition root's handler (review v40, codex: the readiness body/status
    split)."""
    from dalmuti4.http_api import health

    not_ready = health(False, {})
    assert not_ready.status == 503
    assert json.loads(not_ready.body)["ready"] is False
    ready = health(True, {})
    assert ready.status == 200
    assert json.loads(ready.body)["ready"] is True
