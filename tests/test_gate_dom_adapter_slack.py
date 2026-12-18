"""Gate for dom.dalmuti4.adapter-slack.

Verify method: recorded-fixture contract tests.

Realistic Slack payloads are built inline: a signed slash command, a signed
block-action interaction, and canned Web API responses returned by an injected
transport, so the whole in/out path runs without a network.

# oft: test -> req~dom.dalmuti4.adapter-slack~1
"""

from __future__ import annotations

import hashlib
import hmac
import json
import time
import urllib.parse
from dataclasses import replace

import pytest

from dalmuti4.adapters.protocol import IntentKind
from dalmuti4.adapters.slack import (
    ACK_DEADLINE_SECONDS,
    SIGNATURE_VERSION,
    SlackAdapter,
    SlackCredentials,
    signing_base_string,
)
from dalmuti4.contracts import AppConfig, Audience, InboundRequest, ViewIntent

SECRET = "test-signing-secret-adapter-slack"


def _config() -> AppConfig:
    return AppConfig(
        database_url="postgresql://unused/none",
        port=8123,
        enabled_platforms=("slack",),
        reminder_interval_hours=24,
        stall_threshold_hours=48,
        lobby_expiry_days=7,
        scheduler_tick_seconds=300,
        slack_signing_secret=SECRET,
        slack_bot_token="xoxb-test",
    )


class _Transport:
    """A fake http_post: records every outbound call, returns a canned reply."""

    def __init__(self, reply: dict | None = None) -> None:
        self.reply = reply if reply is not None else {"ok": True, "ts": "170.100"}
        self.calls: list[dict] = []

    def __call__(self, url: str, token: str, payload: dict) -> dict:
        self.calls.append({"url": url, "token": token, "payload": payload})
        return self.reply

    @property
    def methods(self) -> list[str]:
        return [call["url"].rsplit("/", 1)[-1] for call in self.calls]


def _adapter(transport: _Transport | None = None) -> SlackAdapter:
    return SlackAdapter(
        SlackCredentials(signing_secret=SECRET, bot_token="xoxb-test"),
        _config(),
        http_post=transport,
    )


def _sign(body: bytes, timestamp: int) -> str:
    base = signing_base_string(str(timestamp), body)
    return (
        f"{SIGNATURE_VERSION}="
        + hmac.new(SECRET.encode("utf-8"), base, hashlib.sha256).hexdigest()
    )


def _request(body: bytes, *, extra_headers: dict[str, str] | None = None) -> InboundRequest:
    ts = int(time.time())
    headers = {
        "Content-Type": "application/x-www-form-urlencoded",
        "X-Slack-Request-Timestamp": str(ts),
        "X-Slack-Signature": _sign(body, ts),
    }
    if extra_headers:
        headers.update(extra_headers)
    return InboundRequest(
        platform="slack", headers=headers, body=body, received_at="2026-07-22T00:00:00Z"
    )


def _slash_body(**overrides: str) -> bytes:
    fields = {
        "command": "/dalmuti",
        "text": "create great-dalmuti",
        "user_id": "U_HOST",
        "channel_id": "C_LOBBY",
        "team_id": "T_WS",
        "trigger_id": "trig-create",
    }
    fields.update(overrides)
    return urllib.parse.urlencode(fields).encode("utf-8")


def _interaction_body(**payload_overrides: object) -> bytes:
    payload = {
        "type": "block_actions",
        "user": {"id": "U_PLAYER"},
        "channel": {"id": "C_TABLE"},
        "team": {"id": "T_WS"},
        "trigger_id": "trig-play",
        "response_url": "https://hooks.slack.test/response/abc",
        "actions": [{"action_id": "play", "value": "3:2"}],
    }
    payload.update(payload_overrides)
    return urllib.parse.urlencode({"payload": json.dumps(payload)}).encode("utf-8")


def test_slack_payloads_map_to_commands_and_intents() -> None:
    """Recorded slash-command and block-action payloads produce the
    expected commands and outbound API calls.
    """
    adapter = _adapter()

    # --- inbound: slash command -> create command ---
    slash = _request(_slash_body())
    assert adapter.verify(slash) is True
    create = adapter.to_command(slash)
    assert create.verb == "create"
    assert create.args["variant"] == "great-dalmuti"
    assert create.args["workspace_id"] == "T_WS"
    assert create.actor_id == "U_HOST"
    assert create.channel_id == "C_LOBBY"
    assert create.event_id == "trig-create"
    assert create.platform == "slack"

    # --- inbound: block action -> play command ---
    interaction = _request(_interaction_body())
    assert adapter.verify(interaction) is True
    play = adapter.to_command(interaction)
    assert play.verb == "play"
    assert play.args["rank"] == "3"
    assert play.args["count"] == "2"
    assert play.actor_id == "U_PLAYER"
    assert play.channel_id == "C_TABLE"
    assert play.args["workspace_id"] == "T_WS"

    # --- inbound: a malformed slash-command body is refused. This routes to
    # `_slash_to_command`'s incomplete-command guard and never reaches
    # `_parse_action` — see
    # `test_an_unrecognized_interaction_action_is_refused_at_the_parser` below
    # for the interaction path that actually exercises the allowlist's raise. ---
    with pytest.raises(ValueError):
        adapter.to_command(_request(b"nothing=useful"))

    # --- outbound: public post -> chat.postMessage ---
    post_transport = _Transport()
    result = _adapter(post_transport).deliver(
        ViewIntent(
            kind=IntentKind.POST_PUBLIC.value,
            audience=Audience.PUBLIC,
            channel_id="C_TABLE",
            recipient_id=None,
            text="A new game has started.",
            actions=(),
            game_version=1,
        )
    )
    assert result.delivered is True
    assert post_transport.methods == ["chat.postMessage"]
    assert post_transport.calls[0]["payload"]["channel"] == "C_TABLE"
    assert post_transport.calls[0]["payload"]["text"] == "A new game has started."

    # --- outbound: in-place board update -> chat.update, given a stored id
    # (with no message_ref this would be the first board and must post
    # instead — covered by test_board_posts_first_then_updates_in_place) ---
    update_transport = _Transport()
    _adapter(update_transport).deliver(
        ViewIntent(
            kind=IntentKind.UPDATE_PUBLIC.value,
            audience=Audience.PUBLIC,
            channel_id="C_TABLE",
            recipient_id=None,
            text="Board refreshed.",
            actions=(),
            game_version=2,
            message_ref="170.100",
        )
    )
    assert update_transport.methods == ["chat.update"]
    assert update_transport.calls[0]["payload"]["ts"] == "170.100"

    # --- outbound: private hand -> chat.postEphemeral addressed to the owner ---
    private_transport = _Transport()
    _adapter(private_transport).deliver(
        ViewIntent(
            kind=IntentKind.SEND_PRIVATE.value,
            audience=Audience.PRIVATE,
            channel_id="C_TABLE",
            recipient_id="U_PLAYER",
            text="Your hand: 3x rank 5.",
            actions=(),
            game_version=2,
        )
    )
    assert private_transport.methods == ["chat.postEphemeral"]
    assert private_transport.calls[0]["payload"]["user"] == "U_PLAYER"


def test_slow_interaction_acks_then_follows_up() -> None:
    """Processing beyond the 3-second deadline acknowledges immediately and
    delivers via response_url.
    """
    transport = _Transport()
    adapter = _adapter(transport)
    interaction = _request(_interaction_body())
    assert adapter.verify(interaction) is True

    # The acknowledgement is immediate: it wraps the already-decided text in
    # Slack's accepted response shape well inside the deadline and performs no
    # outbound call. `acknowledge` gained the `text` parameter when
    # `http_api._ack_reply` started building the real ack body through this
    # member instead of inline — the JSON shape sent on the wire is
    # unchanged, only who constructs it moved.
    start = time.monotonic()
    ack = adapter.acknowledge(interaction, "You played `6 6`.")
    elapsed = time.monotonic() - start
    assert json.loads(ack) == {
        "response_type": "ephemeral", "text": "You played `6 6`.",
    }
    assert elapsed < ACK_DEADLINE_SECONDS
    assert transport.calls == []

    # The slow outcome is delivered afterwards through response_url, not by
    # re-answering the original request.
    response_url = "https://hooks.slack.test/response/abc"
    late = ViewIntent(
        kind=IntentKind.POST_PUBLIC.value,
        audience=Audience.PUBLIC,
        channel_id="C_TABLE",
        recipient_id=None,
        text="You played 2x rank 3.",
        actions=(),
        game_version=3,
    )
    result = adapter.follow_up(response_url, late)
    assert result.delivered is True
    assert len(transport.calls) == 1
    assert transport.calls[0]["url"] == response_url  # response_url, not the Web API
    assert not transport.calls[0]["url"].startswith("https://slack.com/api")
    assert transport.calls[0]["payload"]["text"] == "You played 2x rank 3."


def test_retry_replays_recorded_outcome() -> None:
    """A Slack retry of a processed event applies nothing new.

    The mechanism is the idempotency key alone: a redelivery carries the same
    payload, so it maps to the same event id and `find_event_receipt`'s
    `(platform, event_id)` lookup replays the recorded outcome instead of
    re-executing. No retry-header sniffing is involved — the slash and
    interaction surfaces this adapter serves do not carry Slack's Events-API
    retry headers, and the dedup must hold for ANY resubmission, marked or
    not.
    """
    fresh = _request(_interaction_body())
    retried = _request(
        _interaction_body(), extra_headers={"X-Slack-Retry-Num": "1"}
    )

    adapter = _adapter()
    assert adapter.to_command(fresh).event_id == adapter.to_command(retried).event_id


def test_failed_ephemeral_never_posts_publicly() -> None:
    """An undeliverable private message is withheld, not downgraded.
    """
    transport = _Transport(reply={"ok": False, "error": "user_not_in_channel"})
    adapter = _adapter(transport)
    result = adapter.deliver(
        ViewIntent(
            kind=IntentKind.SEND_PRIVATE.value,
            audience=Audience.PRIVATE,
            channel_id="C_TABLE",
            recipient_id="U_PLAYER",
            text="Your hand: 3x rank 5.",
            actions=(),
            game_version=4,
        )
    )
    assert result.delivered is False
    assert result.error == "user_not_in_channel"

    # The only call attempted was the private ephemeral one; the failure was NOT
    # retried through any public method (req~q.security~1's no-downgrade rule).
    assert transport.methods == ["chat.postEphemeral"]
    assert "chat.postMessage" not in transport.methods
    assert "chat.update" not in transport.methods


def test_default_transport_reports_a_stalled_exchange_as_a_failed_delivery(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The REAL default transport drives deliver() against a real socket
    server that never answers: the whole stack through the real wire fails
    the delivery inside the total deadline rather than hanging the request
    thread (codex v43 #1)."""
    import sys
    from pathlib import Path

    sys.path.insert(0, str(Path(__file__).resolve().parent / "support"))
    from raw_http_server import raw_http_server
    from dalmuti4.adapters import slack as slack_mod

    monkeypatch.setattr(slack_mod, "_HTTP_TIMEOUT_SECONDS", 0.4)
    adapter = SlackAdapter(
        SlackCredentials(signing_secret=SECRET, bot_token="xoxb-test"),
        _config(),
    )
    intent = ViewIntent(
        kind=IntentKind.POST_PUBLIC.value, audience=Audience.PUBLIC,
        channel_id="C_TABLE", recipient_id=None, text="hi", actions=(),
        game_version=1,
    )
    with raw_http_server("stall_headers") as url:
        monkeypatch.setattr(slack_mod, "SLACK_API_BASE", url.rsplit("/", 2)[0])
        started = time.monotonic()
        result = adapter.deliver(intent)
        elapsed = time.monotonic() - started
    assert result.delivered is False, "a stalled exchange must fail, not hang"
    assert elapsed < 1.2, (
        f"the delivery dies at the total deadline: {elapsed:.2f}s")


def test_verify_never_raises_on_non_ascii_signature() -> None:
    """A non-ASCII X-Slack-Signature header is refused, not a 500.

    hmac.compare_digest raises TypeError when comparing a str containing a
    non-ASCII character; verify's contract is never to raise, so an attacker
    sending a header like this must get a clean False, not an unhandled
    exception.
    """
    adapter = _adapter()
    body = _slash_body()
    ts = int(time.time())
    request = InboundRequest(
        platform="slack",
        headers={
            "Content-Type": "application/x-www-form-urlencoded",
            "X-Slack-Request-Timestamp": str(ts),
            "X-Slack-Signature": "v0=ÿþ-not-ascii",
        },
        body=body,
        received_at="2026-07-22T00:00:00Z",
    )
    assert adapter.verify(request) is False


def test_private_audience_is_never_delivered_publicly_even_if_mislabeled() -> None:
    """`intent.audience` is authoritative: a PRIVATE-audience intent is
    delivered privately even when `intent.kind` is mislabeled as a public
    kind (e.g. "post_public"), which is what a hidden-info leak would need.
    """
    transport = _Transport()
    adapter = _adapter(transport)
    result = adapter.deliver(
        ViewIntent(
            kind=IntentKind.POST_PUBLIC.value,  # mislabeled: says public...
            audience=Audience.PRIVATE,  # ...but the audience says PRIVATE.
            channel_id="C_TABLE",
            recipient_id="U_PLAYER",
            text="Your hand: 3x rank 5.",
            actions=(),
            game_version=5,
        )
    )
    assert result.delivered is True
    # Delivered through the private surface only — never through a public one,
    # even though `kind` claimed "post_public" (req~q.security~1).
    assert transport.methods == ["chat.postEphemeral"]
    assert "chat.postMessage" not in transport.methods
    assert "chat.update" not in transport.methods
    assert transport.calls[0]["payload"]["user"] == "U_PLAYER"


def test_board_posts_first_then_updates_in_place() -> None:
    """The first board has no stored message id, so it is posted; a later
    board carrying that id updates the same message rather than posting a
    second one (req~ux.presentation~1's in-place board)."""
    calls: list[tuple[str, dict]] = []

    def _post(url: str, token: str, payload: dict) -> dict:
        calls.append((url, payload))
        return {"ok": True, "ts": "1700000000.000100"}

    adapter = SlackAdapter(SlackCredentials("s", "t"), _config(),
                           http_post=_post)
    board = ViewIntent(kind="board", audience=Audience.PUBLIC, channel_id="C1",
                       recipient_id=None, text="board", actions=(),
                       game_version=1)

    first = adapter.deliver(board)
    assert calls[-1][0].endswith("/chat.postMessage")
    assert "ts" not in calls[-1][1]
    assert first.message_ref == "1700000000.000100"

    adapter.deliver(replace(board, message_ref=first.message_ref,
                            game_version=2))
    assert calls[-1][0].endswith("/chat.update")
    assert calls[-1][1]["ts"] == "1700000000.000100"


def test_an_unrecognized_interaction_action_is_refused_at_the_parser() -> None:
    """The existing malformed-body test posts `b"nothing=useful"`, which routes
    to `_slash_to_command` and never reaches `_parse_action`. This one enters
    through the interaction path the allowlist actually guards
    (req~q.compatibility~1, must)."""
    from dalmuti4.adapters import slack as sl

    with pytest.raises(ValueError) as caught:
        sl._parse_action({"action_id": "definitely_not_a_verb", "value": ""})
    assert "definitely_not_a_verb" in str(caught.value), (
        "the refusal must name the action it refused, or an operator reading "
        "the log cannot tell which button broke")


def test_a_missing_trigger_id_is_refused_rather_than_defaulted() -> None:
    """The idempotency key must never fall back to a value two events can share.

    `find_event_receipt` keys on `(platform, event_id)` with NO channel scoping,
    so a collapsed key swallows commands deployment-wide -- and the ack still
    still reads "You played `…`" with no audit row to show it did not happen.

    The slash path took `trigger_id` without requiring it, so an absent one
    produced `event_id=""` -- one key shared by every verb, user and channel.
    The interaction path fell back to `action_id`, which is coarser still:
    `action_id` is only unique WITHIN a message's block, so every "pass" click
    in the deployment collapses onto one key.

    Both now fail CLOSED with the `unsupported action:` ValueError this parser
    already uses everywhere, which `plan` answers with a friendly 200.
    """
    adapter = _adapter()

    for missing in ("", None):
        form = dict(urllib.parse.parse_qsl(_slash_body().decode("utf-8")))
        if missing is None:
            form.pop("trigger_id")
        else:
            form["trigger_id"] = missing
        with pytest.raises(ValueError, match="unsupported action"):
            adapter.to_command(_request(
                urllib.parse.urlencode(form).encode("utf-8")))

    with pytest.raises(ValueError, match="unsupported action"):
        adapter.to_command(_request(_interaction_body(trigger_id="")))
    payload = json.loads(urllib.parse.parse_qs(
        _interaction_body().decode("utf-8"))["payload"][0])
    del payload["trigger_id"]
    with pytest.raises(ValueError, match="unsupported action"):
        adapter.to_command(_request(urllib.parse.urlencode(
            {"payload": json.dumps(payload)}).encode("utf-8")))

    # The complete payloads Slack actually sends are unaffected.
    assert adapter.to_command(_request(_slash_body())).event_id == "trig-create"
    assert adapter.to_command(
        _request(_interaction_body())).event_id == "trig-play"


def test_create_carries_an_explicit_round_limit_through_the_parser() -> None:
    """The Slack mirror of the Mattermost test of the same name.

    `/dalmuti create president 10` silently dropped the 10: the `if verb ==
    "create"` branch read only `tokens[1]`, so the third token never reached
    `args`, while `commands.route` has parsed `args["round_limit"]` all along.
    """
    adapter = _adapter()

    limited = adapter.to_command(_request(_slash_body(text="create president 10")))
    assert limited.verb == "create"
    assert limited.args["variant"] == "president"
    assert limited.args["round_limit"] == "10", (
        f"the round limit must reach route(), got {limited.args!r}")

    plain = adapter.to_command(_request(_slash_body(text="create president")))
    assert "round_limit" not in plain.args

    # Flag-first ordering, mirrored from the Mattermost test: the round count
    # is the first NON-FLAG token wherever the player put it, so
    # `create great-dalmuti manual-pass 10` no longer drops the 10 silently.
    flag_first = adapter.to_command(_request(_slash_body(
        text="create great-dalmuti manual-pass 10")))
    assert flag_first.args["round_limit"] == "10", (
        f"a flag before the round count must not swallow it; "
        f"got {flag_first.args!r}")
    assert flag_first.args["manual_pass"] == "1"


#: FAM-02-create-flag-order, one row per cell of the create-flag x
#: round-count-order product. The flag axis is the adapter's own
#: `_CREATE_FLAGS`; the order axis is `rounds-first` / `rounds-last`, plus the
#: flagless `rounds-only` cell. `family_check.py` re-derives the covered set by
#: reading these command literals back out of this module, so the strings must
#: stay literal — an f-string built at call time is invisible to it, and a flag
#: added to the adapter with no row here fails the close-out gate as an
#: uncovered cell.
_CREATE_FLAG_ORDER_CELLS = (
    ("no-flag", "rounds-only", "create great-dalmuti 3"),
    ("manual-pass", "rounds-first", "create great-dalmuti 3 manual-pass"),
    ("manual-pass", "rounds-last", "create great-dalmuti manual-pass 3"),
    ("taxation-choice", "rounds-first", "create great-dalmuti 3 taxation-choice"),
    ("taxation-choice", "rounds-last", "create great-dalmuti taxation-choice 3"),
    ("lesser-roles", "rounds-first", "create great-dalmuti 3 lesser-roles"),
    ("lesser-roles", "rounds-last", "create great-dalmuti lesser-roles 3"),
)

#: The `args` key each create flag sets, so a cell can assert both that its own
#: flag arrived and that the other one did not leak in. Derived from
#: `_CREATE_FLAG_ORDER_CELLS` rather than hand-listed, so a flag added there
#: with no corresponding entry here cannot silently drift out of sync.
_CREATE_FLAG_ARGS = {flag: flag.replace("-", "_")
                     for flag, _order, _text in _CREATE_FLAG_ORDER_CELLS
                     if flag != "no-flag"}


@pytest.mark.parametrize(
    ("flag", "order", "text"), _CREATE_FLAG_ORDER_CELLS,
    ids=[f"{flag}-{order}" for flag, order, _ in _CREATE_FLAG_ORDER_CELLS])
def test_create_parses_the_round_count_in_every_flag_order_cell(
        flag: str, order: str, text: str) -> None:
    """The Slack mirror of the Mattermost gate of the same name.

    Both adapters carry their own copy of the create parser, so FAM-02
    enumerates the create-flag x round-count-order product against each of
    them: a fix applied to one and missed in the other is exactly the drift
    this family exists to report.
    """
    command = _adapter().to_command(_request(_slash_body(text=text)))

    assert command.verb == "create"
    assert command.args["variant"] == "great-dalmuti"
    assert command.args["round_limit"] == "3", (
        f"cell {flag}/{order}: the round count must reach route() wherever "
        f"the player put it; got {command.args!r}")
    for token, arg in _CREATE_FLAG_ARGS.items():
        expected = "1" if token == flag else None
        assert command.args.get(arg) == expected, (
            f"cell {flag}/{order}: {arg} must be {expected!r}; "
            f"got {command.args!r}")


def test_an_undecided_ack_leaves_the_pressed_prompt_untouched() -> None:
    """An UNDECIDED interaction ack — a transient datastore fault answered
    after route() raised — answers the plain ephemeral shape: nothing
    committed, the pressed prompt's buttons are still live, and the player's
    retry is the button they just pressed (review v36, qwen#1)."""
    adapter = _adapter()
    outcome = ("a temporary problem prevented handling this command; "
               "please try again")

    body = json.loads(adapter.acknowledge(
        _request(_interaction_body(message={"text": "▶️ Your turn"})),
        outcome, decided=False))

    assert "replace_original" not in body, (
        f"an undecided ack must not rewrite the post it answers; got {body!r}")
    assert body["text"] == outcome, (
        f"the undecided ack carries the outcome alone, not the quoted "
        f"prompt; got {body!r}")


def test_a_ts_less_post_reply_fails_closed_instead_of_recording_nothing() -> None:
    """An ok:true reply from chat.postMessage or chat.update carrying no ts
    names no message this adapter could ever update — reporting it delivered
    would silently skip the board-row save that keys on the ref, leaving the
    empty claim sentinel until a takeover posts a duplicate (review v40,
    codex #2; the Mattermost adapter's id guard is the same boundary)."""
    board = ViewIntent(kind="board", audience=Audience.PUBLIC,
                       channel_id="C1", recipient_id=None, text="board",
                       actions=(), game_version=1)
    no_ts = _Transport(reply={"ok": True})
    result = _adapter(no_ts).deliver(board)

    assert not result.delivered, (
        f"a ts-less post reply must fail closed, got {result!r}")
    assert result.message_ref is None
    assert "no Slack message ts" in (result.error or "")

    updated = _adapter(_Transport(reply={"ok": True})).deliver(
        replace(board, message_ref="1700000000.000100", game_version=2))
    assert not updated.delivered, (
        f"the update leg rides the same boundary: {updated!r}")


def test_a_ts_reply_is_recorded_as_today() -> None:
    """The conformant happy path is untouched by the boundary: a reply
    carrying ts records it as the ref and the delivered-order stamp."""
    board = ViewIntent(kind="board", audience=Audience.PUBLIC,
                       channel_id="C1", recipient_id=None, text="board",
                       actions=(), game_version=1)
    result = _adapter(_Transport(
        reply={"ok": True, "ts": "1700000000.000100"})).deliver(board)
    assert result.delivered and result.message_ref == "1700000000.000100"
    assert result.delivered_order == pytest.approx(1700000000.0001)


def test_the_ephemeral_leg_keeps_its_no_ref_design_exemption() -> None:
    """chat.postEphemeral replies carry `message_ts` and no `ts` — the
    ephemeral shape records no prompt row and keeps no durable ref BY DESIGN
    (the ref is already None there), so the boundary exempts it."""
    private = ViewIntent(kind="turn_prompt", audience=Audience.PRIVATE,
                         channel_id="C1", recipient_id="U1", text="your turn",
                         actions=(), game_version=1)
    transport = _Transport(reply={"ok": True, "message_ts": "1700000000.000200"})
    result = _adapter(transport).deliver(private)

    assert transport.calls[-1]["url"].endswith("/chat.postEphemeral")
    assert result.delivered, f"the exempt ephemeral leg still delivers: {result!r}"
    assert result.message_ref is None


def _transport_against_real_server(monkeypatch: pytest.MonkeyPatch,
                                   mode: str) -> tuple[object, float]:
    """Drive the REAL transport against a raw socket server in `mode`.

    The total-deadline pins live at the transport seam against a real socket,
    not a fake response: a fake models the code's probe chain, and the v42
    wave's fake proved only loop termination — the shape it modeled was not
    production's (codex v43 #1 / qwen v43 #1)."""
    import sys
    from pathlib import Path

    sys.path.insert(0, str(Path(__file__).resolve().parent / "support"))
    from raw_http_server import raw_http_server
    from dalmuti4.adapters import slack as slack_mod

    monkeypatch.setattr(slack_mod, "_HTTP_TIMEOUT_SECONDS", 0.4)
    with raw_http_server(mode) as url:
        started = time.monotonic()
        try:
            outcome = slack_mod._default_http_post(url, "", {"x": 1})
        except Exception as exc:
            outcome = exc
        return outcome, time.monotonic() - started


def test_the_happy_path_against_a_real_server(
        monkeypatch: pytest.MonkeyPatch) -> None:
    """A prompt 200 with a JSON body parses exactly as before."""
    outcome, _elapsed = _transport_against_real_server(monkeypatch, "ok_json")
    assert outcome == {"ok": True, "ts": "1700000000.000100", "id": "post-1"}, (
        f"the happy path is byte-identical through the real wire: {outcome!r}")


def test_an_error_status_raises_like_urlopen_did(
        monkeypatch: pytest.MonkeyPatch) -> None:
    """A 4xx raises HTTPError — the failure mapping `_call` has always had."""
    import urllib.error

    outcome, _elapsed = _transport_against_real_server(monkeypatch, "error")
    assert isinstance(outcome, urllib.error.HTTPError), (
        f"a 4xx must raise the urlopen-shaped failure, got {outcome!r}")


def test_a_stalled_pre_response_phase_fails_inside_the_total_deadline(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A server that never answers the status line must not hold the thread
    past the total bound: connect completed, but status and headers never
    arrive — the phase urlopen's per-recv timeout could not bound (codex v43
    #1)."""
    outcome, elapsed = _transport_against_real_server(
        monkeypatch, "stall_headers")
    # Fail-closed either way: the watchdog's socket shutdown raises, or the
    # header parser takes the EOF as end-of-headers and the partial body is
    # unparsable — both map to a failed delivery at the caller.
    assert not (isinstance(outcome, dict)
                and (outcome.get("ok") or outcome.get("ts"))), (
        f"a stalled status line must fail the exchange, got {outcome!r}")
    assert elapsed < 1.2, (
        f"the whole exchange dies at the total deadline: {elapsed:.2f}s")


def test_a_trickling_response_body_fails_inside_the_total_deadline(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A body dribbled one byte per 200ms — every recv answering inside the
    per-op socket timeout — still fails inside the total bound, the real-wire
    pin for the trickle shape (codex v42 #1 / v43 #1)."""
    outcome, elapsed = _transport_against_real_server(
        monkeypatch, "trickle_body")
    assert not (isinstance(outcome, dict)
                and (outcome.get("ok") or outcome.get("ts"))), (
        f"a trickling body must fail the exchange, got {outcome!r}")
    assert elapsed < 1.2, (
        f"the whole exchange dies at the total deadline: {elapsed:.2f}s")


def test_a_blackholed_connect_fails_inside_the_total_deadline(
        monkeypatch: pytest.MonkeyPatch) -> None:
    """An unroutable target parks the connect phase — the socket op timeout
    bounds it per-op, and the entry-join bounds the exchange absolutely
    (codex v44 V44-01: the connect phase used to sit outside the total
    deadline entirely)."""
    from dalmuti4.adapters import slack as slack_mod

    monkeypatch.setattr(slack_mod, "_HTTP_TIMEOUT_SECONDS", 0.4)
    started = time.monotonic()
    try:
        outcome = slack_mod._default_http_post("http://10.255.255.1:9/", "",
                                               {"x": 1})
    except Exception as exc:
        outcome = exc
    elapsed = time.monotonic() - started
    assert not (isinstance(outcome, dict) and outcome.get("ok")), (
        f"a blackholed connect must fail the exchange, got {outcome!r}")
    assert elapsed < 1.2, f"connect fails inside the total bound: {elapsed:.2f}s"


def test_a_slow_dns_resolution_fails_inside_the_total_deadline(
        monkeypatch: pytest.MonkeyPatch) -> None:
    """getaddrinfo carries no timeout knob, so only the worker-join bounds it
    — the discriminating pin for that mechanism: without the join the caller
    waits out the resolver (codex v44 V44-01 / kimi v44 #1). The sleep
    simulates the slow resolver at the stdlib seam; no real-socket shape can
    stall DNS."""
    import socket as socket_mod

    from dalmuti4.adapters import slack as slack_mod

    real_getaddrinfo = socket_mod.getaddrinfo

    def _slow(*a, **kw):
        time.sleep(2.0)
        return real_getaddrinfo(*a, **kw)

    monkeypatch.setattr(slack_mod, "_HTTP_TIMEOUT_SECONDS", 0.4)
    monkeypatch.setattr(socket_mod, "getaddrinfo", _slow)
    started = time.monotonic()
    try:
        outcome = slack_mod._default_http_post("http://127.0.0.1:9/", "",
                                               {"x": 1})
    except Exception as exc:
        outcome = exc
    elapsed = time.monotonic() - started
    assert not (isinstance(outcome, dict) and outcome.get("ok")), (
        f"a slow resolver must fail the exchange, got {outcome!r}")
    assert elapsed < 1.2, (
        f"the caller is freed at the bound even mid-DNS: {elapsed:.2f}s")


def test_a_tls_handshake_stall_fails_inside_the_total_deadline(
        monkeypatch: pytest.MonkeyPatch) -> None:
    """A peer that accepts TCP but never speaks TLS parks the handshake —
    the shape the watchdog could not wake (codex v44 V44-01). Behaviorally
    pinned here; the op timeout and the join budget coincide under the patch,
    so the mechanism's discriminating pin is the DNS one above."""
    import sys
    from pathlib import Path

    sys.path.insert(0, str(Path(__file__).resolve().parent / "support"))
    from raw_http_server import raw_http_server
    from dalmuti4.adapters import slack as slack_mod

    monkeypatch.setattr(slack_mod, "_HTTP_TIMEOUT_SECONDS", 0.4)
    with raw_http_server("silent_tcp") as url:
        started = time.monotonic()
        try:
            outcome = slack_mod._default_http_post(
                "https" + url[len("http"):], "", {"x": 1})
        except Exception as exc:
            outcome = exc
        elapsed = time.monotonic() - started
    assert not (isinstance(outcome, dict) and outcome.get("ok")), (
        f"a stalled handshake must fail the exchange, got {outcome!r}")
    assert elapsed < 1.2, f"handshake fails inside the total bound: {elapsed:.2f}s"


def test_an_oversized_numeric_timestamp_is_refused_not_raised() -> None:
    """A syntactically numeric X-Slack-Request-Timestamp of unbounded size
    must fail closed: mixed float/int arithmetic on it used to raise
    OverflowError out of verification (codex v44 V44-03) — now the window
    check runs in integer arithmetic, so a number too big to be within any
    replay window is simply stale."""
    adapter = _adapter()
    body = b"payload={}"
    request = InboundRequest(
        platform="slack",
        headers={"Content-Type": "application/x-www-form-urlencoded",
                 "X-Slack-Request-Timestamp": str(10**40),
                 "X-Slack-Signature": "v0=" + "0" * 64},
        body=body, received_at="2026-07-23T00:00:00Z")
    assert adapter.verify(request) is False


def test_a_trailing_token_after_the_game_is_refused_in_words() -> None:
    """play 12 12 ace351 1 misorders the wilds token after the game — the
    parser keeps it for a refusal instead of dropping it silently, the same
    discipline the tax grammar applies to positional garbage."""
    adapter = _adapter()
    try:
        adapter.to_command(_request(_slash_body(text="play 12 12 ace351 1")))
    except ValueError as exc:
        assert "extra" in str(exc), f"the refusal names the extra token: {exc}"
    else:
        raise AssertionError("a misordered extra token must refuse, not drop")


def test_a_leftover_rank_shaped_token_is_refused_in_words() -> None:
    """play 12 12 1 5 and play 12 12 Q leave one unconsumed rank-shaped
    token with no game token — outside the grammar, so they refuse in words
    instead of committing with the tail silently dropped (kimi v45 #1; the
    refusal keys on consumption, not remainder length)."""
    adapter = _adapter()
    for text, tail in (("play 12 12 1 5", "5"), ("play 12 12 Q", "Q")):
        try:
            adapter.to_command(_request(_slash_body(text=text)))
        except ValueError as exc:
            assert tail in str(exc), (
                f"the refusal names the dropped token: {exc}")
        else:
            raise AssertionError(f"{text!r} must refuse, not commit minus {tail!r}")


def test_surplus_tokens_after_tax_and_status_refuse_in_words() -> None:
    """tax 5 Q ace351 garbage and status ace351 extra leave tokens no grammar
    position owns — the same consumption-keyed refusal play got, so a mistyped
    tail answers in words instead of vanishing (the silent-drop class, D-019)."""
    adapter = _adapter()
    for text, tail in (("tax 5 Q ace351 garbage", "garbage"),
                       ("status ace351 extra", "extra")):
        try:
            adapter.to_command(_request(_slash_body(text=text)))
        except ValueError as exc:
            assert tail in str(exc), (
                f"the refusal names the dropped token: {exc}")
        else:
            raise AssertionError(f"{text!r} must refuse, not commit minus {tail!r}")

def test_a_create_with_surplus_non_flag_tokens_refuses_in_words() -> None:
    """create president 10 20 and create great-dalmuti manual-pass 10 20 keep
    the first non-flag token as the round count and must refuse the rest in
    words (codex F46-01 / glm v46 #1): a surplus token can never vanish while
    the ack says the lobby opened."""
    adapter = _adapter()
    for text, tail in (("create president 10 20", "20"),
                       ("create great-dalmuti manual-pass 10 20", "20"),
                       ("create president lots 10", "10")):
        try:
            adapter.to_command(_request(_slash_body(text=text)))
        except ValueError as exc:
            assert tail in str(exc), (
                f"the refusal names the surplus token: {exc}")
        else:
            raise AssertionError(f"{text!r} must refuse, not commit minus {tail!r}")


def test_a_lone_rank_shaped_status_token_refuses_in_words() -> None:
    """status 5 and status Q name a rank where a game belongs — a rank can
    never be a game, so the lone unconsumed token refuses in words instead of
    silently resolving the channel's live game (kimi v46 #2 / glm v46 #2).
    Non-rank garbage still passes through to route's named refusal — the
    game_id_from_token pass-through contract."""
    adapter = _adapter()
    for text in ("status 5", "status Q"):
        try:
            adapter.to_command(_request(_slash_body(text=text)))
        except ValueError as exc:
            assert "not a game" in str(exc), exc
        else:
            raise AssertionError(f"{text!r} must refuse, not resolve the channel")
    command = adapter.to_command(_request(_slash_body(text="status nonsense")))
    assert command.args.get("game_id") == "nonsense", (
        f"non-rank garbage passes through for route to refuse: {command.args}")


def test_a_pre_closed_connection_never_auto_reconnects_into_a_mutation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The abandoned check's second leg: http.client send() auto-opens a fresh
    connection when sock is None (the abort timer closing the vetted one in the
    check→request gap), so the guard also refuses a None socket. Pinned through
    the real _bounded_exchange with the connection class faked to a vetted
    connect whose sock is already gone — the unit shape of the boundary race
    the zero-bytes pins cannot drive (kimi v46 #3)."""
    import http.client
    from dalmuti4.adapters import slack as mod

    class _VettedThenGone:
        def __init__(self, *a, **kw):
            self.sock = None

        def settimeout(self, *a):
            """No-op: the fake has no real socket to retime."""

        def connect(self):
            """No-op: the vetting phase already succeeded in this shape."""

        def request(self, *a, **kw):
            raise AssertionError("no mutation may ship past the guard")

        def close(self):
            """No-op: there is no live socket to close."""

    monkeypatch.setattr(http.client, "HTTPConnection", _VettedThenGone)
    try:
        mod._bounded_exchange("http://127.0.0.1:1/api/test", "POST", {}, "")
    except TimeoutError:
        pass
    else:
        raise AssertionError("a closed connection must refuse, not reconnect")
def test_a_no_arg_verb_refuses_any_tail_in_words() -> None:
    """join extra / pass now / start foo: a verb with no grammar slots owns no
    tail — the shared catch-all used to swallow it into the text arg and commit
    the verb with the player's words silently dropped (D-019; codex F47-01,
    kimi/glm/qwen v47). Keyed on the shared VERB_ARGUMENTS inventory, so a verb
    gaining a slot gains the tail back automatically."""
    adapter = _adapter()
    for text, tail in (("join extra", "extra"), ("pass now", "now"),
                       ("start foo", "foo"), ("leave whatever", "whatever"),
                       ("claim_host x", "x"), ("declare_revolution y", "y")):
        try:
            adapter.to_command(_request(_slash_body(text=text)))
        except ValueError as exc:
            assert tail in str(exc) and "no arguments" in str(exc), (
                f"the refusal names the verb's slotless grammar and the tail: "
                f"{exc}")
        else:
            raise AssertionError(f"{text!r} must refuse, not commit minus {tail!r}")

    # Bare no-arg verbs parse as before.
    for text in ("join", "pass", "start"):
        command = adapter.to_command(_request(_slash_body(text=text)))
        assert command.verb == text and "text" not in command.args, command.args
    # A text-carrying verb and an unknown verb with a tail keep their shapes.
    command = adapter.to_command(_request(_slash_body(text="config rounds 6")))
    assert command.verb == "config"
    command = adapter.to_command(_request(_slash_body(text="wat foo")))
    assert command.verb == "wat" and command.args.get("text") == "foo"

def test_an_all_digit_32_hex_game_id_stays_a_game_token() -> None:
    """A 32-hex game id that happens to be ALL DIGITS must stay typeable:
    unbounded, isdigit() would class it as a rank and the id would silently
    drop out of the game slot (codex F48-05). The rank branch is bounded to
    two digits — no deck deals a three-digit rank, count or wild count."""
    adapter = _adapter()
    all_digit = "1" * 32
    play = adapter.to_command(_request(_slash_body(text=f"play 5 2 {all_digit}")))
    assert play.args.get("game_id") == all_digit, play.args
    tax = adapter.to_command(_request(_slash_body(text=f"tax 5 Q {all_digit}")))
    assert tax.args.get("game_id") == all_digit, tax.args
    status = adapter.to_command(_request(_slash_body(text=f"status {all_digit}")))
    assert status.args.get("game_id") == all_digit, status.args

def test_a_caller_timeout_means_the_mutation_never_hits_the_wire(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The deadline expiring DURING a pre-request stall (DNS here) must
    leave the platform untouched: the abandoned worker resumes when the
    stall resolves and aborts between connect and request — pre-fix the
    request bytes shipped after the delivery was already recorded failed
    (codex v45 F45-01)."""
    import socket as _socket
    import sys
    from pathlib import Path

    sys.path.insert(0, str(Path(__file__).resolve().parent / "support"))
    from raw_http_server import raw_http_server
    from dalmuti4.adapters import slack as slack_mod

    received: list[bytes] = []
    real = _socket.getaddrinfo

    def _slow(*args: object, **kwargs: object) -> object:
        time.sleep(0.6)
        return real(*args, **kwargs)

    with raw_http_server("record_request", sink=received) as url:
        monkeypatch.setattr(_socket, "getaddrinfo", _slow)
        monkeypatch.setattr(slack_mod, "_HTTP_TIMEOUT_SECONDS", 0.3)
        with pytest.raises(TimeoutError):
            slack_mod._default_http_post(url, "tok", {"x": 1})
        # Room for the abandoned worker to resume after the stall and —
        # pre-fix — connect and write the request.
        time.sleep(1.0)
    assert received == [], (
        f"no request may reach the platform after the caller left: "
        f"{received!r}")
