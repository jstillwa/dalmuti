"""Gate for sec.authn.

Verify method: signature and token verification, at both seams the requirement
covers.

Both adapters are live: Slack verifies an HMAC signature, Mattermost compares a
per-webhook shared token. The parametrization exercises each with its own
mechanism, so a single-platform pass can never masquerade as full coverage.

The `http_layer` tests cover the OTHER seam, and the one this gate's
`# oft: impl ->` tag actually names: `dalmuti4.http_api`. An adapter that
rejects a bad signature correctly proves nothing about whether `plan` calls it
before routing, or about the deny-by-default refusal of a declared route with
no constructed adapter — which no adapter's verify() is reached for at all.
Before these existed the tag pointed at http_api and this file imported nothing
from it.

# oft: test -> req~sec.authn~1
"""

from __future__ import annotations

import hashlib
import hmac
import json
import time
import urllib.parse

import pytest

from conftest import PLATFORMS
from dalmuti4.adapters.mattermost import MattermostAdapter, MattermostCredentials
from dalmuti4.adapters.slack import (
    SIGNATURE_VERSION,
    TIMESTAMP_TOLERANCE_SECONDS,
    SlackAdapter,
    SlackCredentials,
    signing_base_string,
)
from dalmuti4.contracts import AppConfig, InboundRequest

SECRET = "test-signing-secret-req-sec-authn"
WRONG_SECRET = "not-the-configured-signing-secret"

MM_TOKEN = "mattermost-per-webhook-token"
MM_WRONG_TOKEN = "not-the-configured-webhook-token"
MM_BASE_URL = "https://mm.example.test"


def _config() -> AppConfig:
    """A minimal AppConfig for the adapter; the pure lane touches no database."""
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


def _slack_adapter(secret: str = SECRET) -> SlackAdapter:
    # No http_post injected: verify/to_command never reach the transport, so the
    # real one is inert here.
    return SlackAdapter(
        SlackCredentials(signing_secret=secret, bot_token="xoxb-test"), _config()
    )


def _sign(body: bytes, secret: str, timestamp: int) -> str:
    base = signing_base_string(str(timestamp), body)
    return (
        f"{SIGNATURE_VERSION}="
        + hmac.new(secret.encode("utf-8"), base, hashlib.sha256).hexdigest()
    )


def _slack_request(
    body: bytes,
    *,
    secret: str = SECRET,
    timestamp: int | None = None,
    signature: str | None = None,
) -> InboundRequest:
    ts = int(time.time()) if timestamp is None else timestamp
    sig = signature if signature is not None else _sign(body, secret, ts)
    return InboundRequest(
        platform="slack",
        headers={
            "Content-Type": "application/x-www-form-urlencoded",
            "X-Slack-Request-Timestamp": str(ts),
            "X-Slack-Signature": sig,
        },
        body=body,
        received_at="2026-07-22T00:00:00Z",
    )


def _slash_body(**overrides: str) -> bytes:
    fields = {
        "command": "/dalmuti",
        "text": "create great-dalmuti",
        "user_id": "U_REAL",
        "channel_id": "C123",
        "team_id": "T123",
        "trigger_id": "trig-1",
    }
    fields.update(overrides)
    return urllib.parse.urlencode(fields).encode("utf-8")


def _mattermost_adapter(token: str = MM_TOKEN) -> MattermostAdapter:
    # No http_post injected: verify/to_command never reach the transport.
    return MattermostAdapter(
        MattermostCredentials(
            webhook_token=token, bot_token="mm-bot", base_url=MM_BASE_URL,
            public_base_url="https://dalmuti.authn.test",
        ),
        _config(),
    )


def _mm_slash_body(**overrides: str) -> bytes:
    fields = {
        "token": MM_TOKEN,
        "command": "/dalmuti",
        "text": "create great-dalmuti",
        "user_id": "u_real",
        "channel_id": "c_table",
        "team_id": "t_league",
        "trigger_id": "trig-1",
    }
    fields.update(overrides)
    return urllib.parse.urlencode(fields).encode("utf-8")


def _mm_request(body: bytes, *, headers: dict[str, str] | None = None) -> InboundRequest:
    return InboundRequest(
        platform="mattermost",
        headers=headers if headers is not None else {
            "Content-Type": "application/x-www-form-urlencoded"
        },
        body=body,
        received_at="2026-07-23T00:00:00Z",
    )


def _assert_mattermost_token_authn() -> None:
    """Mattermost authenticates by comparing a per-webhook shared token: the
    configured token is accepted; a wrong, missing, or non-ASCII token is
    rejected without raising, before any game state is read."""
    adapter = _mattermost_adapter()

    # The honest request the rejected ones are derived from is accepted.
    assert adapter.verify(_mm_request(_mm_slash_body())) is True

    # Wrong token: fails the constant-time compare (the Mattermost analogue of a
    # wrong Slack secret).
    assert adapter.verify(_mm_request(_mm_slash_body(token=MM_WRONG_TOKEN))) is False

    # Missing token is refused outright, never raised.
    assert adapter.verify(_mm_request(_mm_slash_body(token=""))) is False

    # A non-ASCII token does not raise; the bytes compare simply mismatches.
    assert adapter.verify(_mm_request(_mm_slash_body(token="tökén-Ø"))) is False

    # No configured secret fails closed.
    assert _mattermost_adapter(token="").verify(
        _mm_request(_mm_slash_body())
    ) is False

    # Missing headers/body are refused outright, never raised.
    assert adapter.verify(
        InboundRequest(platform="mattermost", headers={}, body=b"", received_at="0")
    ) is False

    # verify holds no repository and reads no game state.
    assert not hasattr(adapter, "_repository")


@pytest.mark.parametrize("platform", PLATFORMS)
def test_tampered_and_stale_requests_rejected(platform: object) -> None:
    """A tampered body, a stale timestamp and a wrong token are each
    rejected with 401 before any game state is read.
    """
    if platform == "mattermost":
        _assert_mattermost_token_authn()
        return

    adapter = _slack_adapter()
    body = _slash_body()

    # Sanity: the honest request the tampered ones are derived from is accepted.
    assert adapter.verify(_slack_request(body)) is True

    # Tampered body: signature is valid for the ORIGINAL body, but the delivered
    # body differs, so the recomputed HMAC no longer matches.
    honest_sig = _sign(body, SECRET, int(time.time()))
    tampered = _slack_request(
        _slash_body(text="create great-dalmuti", channel_id="C_ATTACKER"),
        signature=honest_sig,
    )
    assert adapter.verify(tampered) is False

    # Stale timestamp: correctly signed for its own (old) timestamp, yet still
    # rejected because the window check runs BEFORE the body is HMACed or
    # parsed — the replay defense. The body here is deliberately not even valid
    # form-encoding, proving nothing parses it before the timestamp is refused.
    stale_ts = int(time.time()) - (TIMESTAMP_TOLERANCE_SECONDS + 120)
    stale_body = b"\xff\xfe not-parseable-body"
    stale = _slack_request(stale_body, timestamp=stale_ts)
    assert adapter.verify(stale) is False

    # Wrong secret: a request signed with a secret the adapter does not hold
    # (the Slack analogue of a wrong Mattermost token) fails the constant-time
    # compare.
    wrong = _slack_request(body, secret=WRONG_SECRET)
    assert adapter.verify(wrong) is False

    # Missing headers are refused outright, never raised.
    no_headers = InboundRequest(
        platform="slack", headers={}, body=body, received_at="2026-07-22T00:00:00Z"
    )
    assert adapter.verify(no_headers) is False

    # verify holds no repository and reads no game state; rejection is a pure
    # function of the request envelope, which is what "before any game-state
    # read" means at this layer.
    assert not hasattr(adapter, "_repository")


@pytest.mark.parametrize("platform", PLATFORMS)
def test_valid_signature_accepted(platform: object) -> None:
    """A correctly signed request passes verification.
    """
    if platform == "mattermost":
        adapter = _mattermost_adapter()
        # The configured token, in the body, is accepted.
        assert adapter.verify(_mm_request(_mm_slash_body())) is True
        # The same token supplied via an Authorization header is also accepted.
        header_req = _mm_request(
            b"", headers={"Authorization": f"Token {MM_TOKEN}"}
        )
        assert adapter.verify(header_req) is True
        return

    adapter = _slack_adapter()
    assert adapter.verify(_slack_request(_slash_body())) is True

    # Header names are matched case-insensitively, as HTTP requires.
    body = _slash_body()
    ts = int(time.time())
    lowercased = InboundRequest(
        platform="slack",
        headers={
            "x-slack-request-timestamp": str(ts),
            "x-slack-signature": _sign(body, SECRET, ts),
        },
        body=body,
        received_at="2026-07-22T00:00:00Z",
    )
    assert adapter.verify(lowercased) is True


def test_actor_identity_comes_from_the_verified_payload() -> None:
    """A user-supplied actor field in the body cannot override the verified
    platform user id.
    """
    adapter = _slack_adapter()

    # A slash command that smuggles a spoofed actor field alongside the real
    # Slack-provided user_id.
    spoofed_slash = _slash_body(user_id="U_REAL", actor_id="U_ATTACKER")
    request = _slack_request(spoofed_slash)
    assert adapter.verify(request) is True
    command = adapter.to_command(request)
    assert command.actor_id == "U_REAL"
    assert command.actor_id != "U_ATTACKER"

    # A block-action interaction that carries a forged top-level actor_id; the
    # authenticated user.id is the only identity that counts.
    payload = {
        "type": "block_actions",
        "user": {"id": "U_REAL"},
        "channel": {"id": "C123"},
        "team": {"id": "T123"},
        "trigger_id": "trig-2",
        "actor_id": "U_ATTACKER",
        "actions": [{"action_id": "play", "value": "3:2"}],
    }
    # urlencode percent-encodes the JSON as the single `payload` form field,
    # exactly as Slack posts interactivity.
    body = urllib.parse.urlencode({"payload": json.dumps(payload)}).encode("utf-8")
    interaction = _slack_request(body)
    assert adapter.verify(interaction) is True
    command = adapter.to_command(interaction)
    assert command.actor_id == "U_REAL"
    assert command.actor_id != "U_ATTACKER"


def _signed_slack_request(secret: str, body: str = "text=rules") -> InboundRequest:
    """A Slack form-encoded command request signed with `secret`.

    Signed with the SAME construction `SlackAdapter.verify` checks, so a
    request signed with SECRET verifies and one signed with WRONG_SECRET does
    not — the discriminator these tests turn on.
    """
    timestamp = str(int(time.time()))
    base = signing_base_string(timestamp, body.encode("utf-8"))
    digest = hmac.new(secret.encode("utf-8"), base, hashlib.sha256).hexdigest()
    return InboundRequest(
        platform="slack",
        headers={
            "x-slack-request-timestamp": timestamp,
            "x-slack-signature": f"{SIGNATURE_VERSION}={digest}",
            "content-type": "application/x-www-form-urlencoded",
        },
        body=body.encode("utf-8"),
        received_at="2026-07-31T00:00:00Z",
    )


def test_http_layer_refuses_a_request_the_adapter_cannot_verify() -> None:
    """`http_api.plan` answers 401 when the signature does not check out.

    This is the HTTP layer's own authn clause, on the module that carries
    `# oft: impl -> req~sec.authn~1`. The rest of this file proves the
    adapters' verify() mechanisms in isolation, which is a different seam: an
    adapter that rejects correctly still proves nothing about whether `plan`
    CALLS it before routing, and `plan`'s deny-by-default ordering is the part
    the requirement names.
    """
    from dalmuti4 import http_api, telemetry

    telemetry.reset()
    request = _signed_slack_request(WRONG_SECRET)
    result = http_api.plan(request, _config(), {"slack": _slack_adapter()},
                           "POST", "/slack/commands")

    assert result.response.status == 401, (
        f"a request whose signature does not verify reached the router: "
        f"got {result.response.status}")
    assert result.views == (), (
        "a refused request must produce no outbound views")
    # The auth_failures counter must advance as a CONSEQUENCE of driving a
    # genuinely unverifiable request through plan(), not by direct increment().
    # This proves the wiring is real; a missing or deleted increment() call
    # would be caught here rather than hidden by a direct-call test.
    assert telemetry.snapshot().auth_failures == 1, (
        "a refused request must increment the auth_failures counter")


def test_http_layer_admits_a_request_the_adapter_verifies() -> None:
    """The 401 above comes from verification, not from something else.

    Without this control the refusal test passes just as well against a `plan`
    that answers 401 unconditionally, or that 404s the path, or that trips the
    body cap — every one of which would leave the authn clause unproven while
    reading green.
    """
    from dalmuti4 import http_api, telemetry

    telemetry.reset()
    request = _signed_slack_request(SECRET)
    result = http_api.plan(request, _config(), {"slack": _slack_adapter()},
                           "POST", "/slack/commands")

    assert result.response.status != 401, (
        "a correctly signed request was refused by the authentication "
        "middleware")
    # Verify that auth_failures does not increment on successful verification.
    # This catches an increment() placed too broadly that would increment on
    # all requests rather than only on auth failures.
    assert telemetry.snapshot().auth_failures == 0, (
        "a successfully verified request must not increment auth_failures")


def test_http_layer_refuses_a_declared_route_with_no_constructed_adapter() -> None:
    """Deny by default: a declared route whose adapter is absent is refused.

    `req~sec.authn~1` says a route that is not explicitly wrapped is refused
    rather than served. A Mattermost route in a Slack-only deployment is that
    case, and it cannot be reached through any adapter's verify() at all — so
    no adapter-level test in this file can cover it.
    """
    from dalmuti4 import http_api

    request = _signed_slack_request(SECRET)
    result = http_api.plan(request, _config(), {"slack": _slack_adapter()},
                           "POST", "/mattermost/commands")

    assert result.response.status == 401, (
        f"a declared route with no constructed adapter was served: "
        f"got {result.response.status}")


def test_a_signed_button_cannot_be_replayed_as_another_player() -> None:
    """A button's signature binds WHO may press it, not just what it does.

    Found by external review (kimi K-01), verified by execution before this
    test was written. `action_signing_base` covered only
    (version, action, value, action_id); `user_id`, `channel_id`, `team_id`
    and `post_id` all rode the UNSIGNED envelope, and `_action_to_command`
    took `actor_id` straight from it. So any player holding a validly-signed
    context — which is every player, since their own turn prompt's context
    must reach their client to be echoed back — could POST it to
    /mattermost/actions with somebody else's `user_id` and act as them.

    That is precisely what req~sec.authn~1 forbids: "player identity comes
    exclusively from the authenticated payload's platform user id, never from
    a user-supplied field". On this path the body IS the payload, so a field
    the signature does not cover is a user-supplied field.

    Slack was never exposed — its v0 signature covers the whole body, envelope
    included. This is the Mattermost-only gap, and it exists because a JSON
    action callback carries no token at all, so the signature had to be
    reconstructed from `context` and originally reconstructed too little.
    """
    from dalmuti4.adapters.mattermost import (
        MattermostAdapter, MattermostCredentials, sign_action_context)
    from dalmuti4.contracts import InboundRequest

    secret = "mm-impersonation-secret"
    adapter = MattermostAdapter(
        MattermostCredentials(webhook_token=secret, bot_token="mm-bot",
                              base_url=MM_BASE_URL,
                              public_base_url="https://dalmuti.authn.test"),
        _config())

    owner, owner_channel, owner_game = "U_OWNER", "C_OWNERS_GAME", "G_OWNERS_GAME"
    # `ch` carries the GAME channel and is what the signature binds; the
    # callback envelope's own channel is not consulted, because a DM-delivered
    # prompt reports the DM channel it lives in rather than the game's. `v`
    # and `g` are both REQUIRED non-empty by `verify` (same fail-closed rule
    # as `ch`), so this fixture -- like every real rendered button -- signs
    # real values for both, not the empty string.
    context = {
        "action": "play", "value": "3:2", "id": "playx3x2",
        "ch": owner_channel, "v": "1", "g": owner_game,
        "sig": sign_action_context("play", "3:2", "playx3x2", owner,
                                   owner_channel, "1", owner_game, secret),
    }

    def callback(user: str, channel: str, post_id: str,
                 ctx: dict | None = None) -> InboundRequest:
        return InboundRequest(
            platform="mattermost",
            headers={"content-type": "application/json"},
            body=json.dumps({
                "user_id": user, "channel_id": channel, "team_id": "T",
                "post_id": post_id, "context": context if ctx is None else ctx,
            }).encode("utf-8"),
            received_at="2026-08-04T00:00:00Z")

    assert adapter.verify(callback(owner, owner_channel, "p1")) is True, (
        "the player the button was rendered FOR must still be able to press "
        "it, or the fix has broken every button instead of securing it")

    # The attack: the signed triple byte-identical, only the envelope changed.
    assert adapter.verify(callback("U_ATTACKER", owner_channel, "p1")) is False, (
        "a signed context replayed under a DIFFERENT user_id must be refused "
        "— otherwise any player can act as any other player")

    # The channel is no longer bound through the ENVELOPE. It rides inside the
    # signed context as `ch` and is authoritative, because a DM-delivered
    # prompt's callback legitimately names the DM channel the post lives in
    # rather than the game's (D-020) — so refusing on an envelope mismatch
    # would refuse every real click.
    #
    # The property the old envelope check stood for is unchanged and is now
    # asserted where it actually lives: at the COMMAND. A context replayed into
    # someone else's channel still resolves to the game it was minted for, so
    # one captured button cannot reach every live game.
    replayed = adapter.to_command(callback(owner, "C_SOMEONE_ELSES_GAME", "p1"))
    assert replayed.channel_id == owner_channel, (
        f"a signed context replayed into a DIFFERENT channel must still act on "
        f"the game it was minted for; got {replayed.channel_id!r}")
    assert replayed.actor_id == owner, (
        "and it must still act as the player it was rendered for")

    # And `ch` cannot simply be edited to point at another game, because it is
    # covered by the signature — which is what makes trusting it safe.
    forged = dict(context, ch="C_SOMEONE_ELSES_GAME")
    assert adapter.verify(callback(owner, owner_channel, "p1", forged)) is False, (
        "editing the signed channel must break the digest — otherwise moving "
        "the binding into the context would have removed it rather than "
        "relocated it")

    # `g` cannot be edited either, for the same reason and for a newer one:
    # it is what the action idempotency key is keyed on instead of `ch`
    # (round 2 of this review found `ch` alone still collided across a
    # rematch), so a forgeable `g` would let a captured button be replayed
    # under a DIFFERENT game's idempotency key at will.
    forged_game = dict(context, g="G_SOMEONE_ELSES_GAME")
    assert adapter.verify(
        callback(owner, owner_channel, "p1", forged_game)) is False, (
        "editing the signed game id must break the digest — it is what the "
        "idempotency key is keyed on, so a forgeable one would defeat the "
        "whole point of signing it")


def test_an_action_context_without_a_signed_channel_is_refused() -> None:
    """A context carrying no `ch` fails closed rather than falling back.

    `ch` is the GAME channel and is what routing uses. `_action_to_command`
    used to fall back to the callback ENVELOPE's channel when `ch` was absent,
    which is the one remaining path by which an unsigned, attacker-controlled
    channel could reach `commands.route`. There is no legitimate producer of a
    ch-less context: every button this adapter renders carries one.
    """
    from dalmuti4.adapters.mattermost import (
        MattermostAdapter, MattermostCredentials, sign_action_context)
    from dalmuti4.contracts import InboundRequest

    secret = "mm-nochannel-secret"
    adapter = MattermostAdapter(
        MattermostCredentials(webhook_token=secret, bot_token="mm-bot",
                              base_url=MM_BASE_URL,
                              public_base_url="https://dalmuti.authn.test"),
        _config())

    def callback(context: dict) -> InboundRequest:
        return InboundRequest(
            platform="mattermost",
            headers={"content-type": "application/json"},
            body=json.dumps({
                "user_id": "U_OWNER", "channel_id": "C_ENVELOPE",
                "team_id": "T", "post_id": "p1", "context": context,
            }).encode("utf-8"),
            received_at="2026-08-04T00:00:00Z")

    # Signed with the EMPTY channel, which is the digest a ch-less context
    # produces — so this is the strongest form of the attack, not a typo.
    empty_ch = {
        "action": "play", "value": "3:2", "id": "playx3x2",
        "sig": sign_action_context("play", "3:2", "playx3x2", "U_OWNER",
                                   "", "", "", secret),
    }
    assert adapter.verify(callback(empty_ch)) is False, (
        "a context with no signed channel must be refused, not routed against "
        "the envelope's channel")

    present_but_blank = dict(empty_ch, ch="")
    assert adapter.verify(callback(present_but_blank)) is False, (
        "an explicitly empty `ch` is the same hole and must be refused too")


def test_the_signature_version_covers_the_signed_field_set() -> None:
    """The scheme version must change whenever the signed fields change.

    `ACTION_SIGNATURE_VERSION` leads the signing base so a button from an older
    scheme cannot validate under a newer rule. `ch` joined the signed base
    without a bump, which made two different schemes both call themselves
    mmv2 — exactly what the constant exists to prevent.
    """
    from dalmuti4.adapters import mattermost as mm

    assert mm.ACTION_SIGNATURE_VERSION == "mmv3", (
        "adding `ch` to the signed base is a scheme change and must bump the "
        "version; leaving it at mmv2 lets a pre-`ch` button be indistinguishable "
        "from a post-`ch` one")
    assert mm.ACTION_SIGNATURE_VERSION.encode("utf-8") in mm.action_signing_base(
        "play", "3:2", "playx3x2", "U", "C", "1", "G"), (
        "the version must actually lead the signing base, not merely exist")


def test_an_empty_recipient_capability_is_not_accepted() -> None:
    """A signature minted with no recipient must not accept any presser.

    Verification used to try the envelope's `user_id` and THEN the empty
    string, so an empty-recipient capability validated for whoever claimed to
    be pressing it — an identity-spoofing capability if one ever leaked. The
    branch existed for public buttons, and no renderer emits any: both
    `render_board` and `render_announcement` pass `actions=()`. Unreachable by
    design is not a reason to keep an accept path; it is the reason to delete
    one.
    """
    from dalmuti4.adapters.mattermost import (
        MattermostAdapter, MattermostCredentials, sign_action_context)
    from dalmuti4.contracts import InboundRequest

    secret = "mm-public-form-secret"
    adapter = MattermostAdapter(
        MattermostCredentials(webhook_token=secret, bot_token="mm-bot",
                              base_url=MM_BASE_URL,
                              public_base_url="https://dalmuti.authn.test"),
        _config())

    channel = "C_GAME"
    # `v`/`g` are given real values, not the empty string: `verify` now fails
    # closed on either being blank BEFORE it ever reaches the recipient check
    # below, and a context that stopped there would exercise that gate
    # instead of the empty-recipient one this test means to check.
    public_form = {
        "action": "pass", "value": "", "id": "pass", "ch": channel,
        "v": "1", "g": "G_GAME",
        "sig": sign_action_context("pass", "", "pass", "", channel, "1",
                                   "G_GAME", secret),
    }
    body = json.dumps({
        "user_id": "U_ANYBODY", "channel_id": channel, "team_id": "T",
        "post_id": "p1", "context": public_form,
    }).encode("utf-8")
    assert adapter.verify(InboundRequest(
        platform="mattermost", headers={"content-type": "application/json"},
        body=body, received_at="2026-08-04T00:00:00Z")) is False, (
        "an empty-recipient capability must not verify for an arbitrary "
        "presser")


def test_a_public_intent_carrying_actions_is_a_construction_error() -> None:
    """The invariant is enforced where the mistake would be made.

    With the empty-recipient accept path gone, a public button would render
    fine and then fail every click with a 401 — a defect discoverable only in
    production. Refusing at render turns it into an immediate, local error.
    """
    import pytest as _pytest

    from dalmuti4.adapters import mattermost as mm
    from dalmuti4.contracts import Audience, ViewIntent

    public_with_actions = ViewIntent(
        kind="board", audience=Audience.PUBLIC, channel_id="C1",
        recipient_id=None, text="board", actions=("pass",), game_version=1)
    with _pytest.raises(ValueError, match="public intent"):
        mm._actions_to_attachments(public_with_actions, "tok",
                                   "https://dalmuti.authn.test")


def test_a_nul_byte_in_a_signed_field_cannot_shift_the_field_boundaries() -> None:
    """The NUL separator is only unambiguous if NUL cannot appear in a field.

    `"a\\x00b" + sep + "c"` and `"a" + sep + "b\\x00c"` are the same bytes, so a
    field that could carry a NUL would let one signature stand for two
    different field splits. Today every input is a server-generated id, which
    is why this is hardening rather than a live defect — and exactly why the
    invariant should be enforced instead of assumed.
    """
    import pytest as _pytest

    from dalmuti4.adapters import mattermost as mm
    from dalmuti4.contracts import InboundRequest

    with _pytest.raises(ValueError, match="NUL"):
        mm.action_signing_base("play", "3:2\x00extra", "playx3x2", "U", "C",
                               "1", "G")

    # Verification must FAIL CLOSED on the same input, never raise: `verify`
    # promises it never raises, and a 500 on a malformed body is itself a
    # defect.
    adapter = mm.MattermostAdapter(
        mm.MattermostCredentials(webhook_token="s", bot_token="b",
                                 base_url=MM_BASE_URL,
                                 public_base_url="https://dalmuti.authn.test"),
        _config())
    # `v`/`g` are given real values so `verify` reaches the NUL-triggering
    # `sign_action_context` call this test means to exercise, rather than
    # failing closed earlier on a blank `v`/`g` and proving nothing about NUL
    # handling at all.
    body = json.dumps({
        "user_id": "U", "channel_id": "C", "team_id": "T", "post_id": "p1",
        "context": {"action": "play", "value": "3:2\x00x", "id": "i",
                    "ch": "C", "v": "1", "g": "G", "sig": "00" * 32},
    }).encode("utf-8")
    assert adapter.verify(InboundRequest(
        platform="mattermost", headers={"content-type": "application/json"},
        body=body, received_at="2026-08-04T00:00:00Z")) is False


def test_an_action_carries_no_workspace_taken_from_its_envelope() -> None:
    """`workspace_id` must not come from the unsigned envelope.

    It fed `rate_limited()` and the lazy installation upsert, so a replayed
    action could vary `team_id` freely to evade the per-workspace limiter and
    to create installation rows.

    The fix is to drop it rather than sign it. The adapter cannot sign a
    workspace it does not know — credentials carry none, and one Mattermost
    server hosts many teams — and neither consumer needs it here: the limiter
    falls back to `command.channel_id`, which is the SIGNED game channel, and
    self-install is skipped, which is correct because an action targets a game
    that already exists.
    """
    from dalmuti4.adapters.mattermost import (
        MattermostAdapter, MattermostCredentials, sign_action_context)
    from dalmuti4.contracts import InboundRequest

    secret = "mm-workspace-secret"
    adapter = MattermostAdapter(
        MattermostCredentials(webhook_token=secret, bot_token="mm-bot",
                              base_url=MM_BASE_URL,
                              public_base_url="https://dalmuti.authn.test"),
        _config())

    channel = "C_GAME"
    # `v`/`g` are REQUIRED for `_action_to_command` to read past them --
    # it reads both by bare subscript, relying on `verify` having already
    # refused a context missing either -- so this fixture, calling
    # `to_command` directly, must carry both the way a real callback does.
    context = {
        "action": "play", "value": "3:2", "id": "playx3x2", "ch": channel,
        "v": "1", "g": "G_GAME",
        "sig": sign_action_context("play", "3:2", "playx3x2", "U_REAL",
                                   channel, "1", "G_GAME", secret),
    }
    # `team_id` is an arbitrary, attacker-controllable value: nothing in the
    # signed context binds it, so if it reached the command it could be varied
    # freely across replays of the same signed context.
    body = json.dumps({
        "user_id": "U_REAL", "channel_id": channel, "team_id": "T_ANYTHING",
        "post_id": "p1", "context": context,
    }).encode("utf-8")
    command = adapter.to_command(InboundRequest(
        platform="mattermost", headers={"content-type": "application/json"},
        body=body, received_at="2026-08-04T00:00:00Z"))

    assert "workspace_id" not in command.args, (
        f"an action must not carry an envelope-derived workspace; got "
        f"{command.args!r}")

    # The limiter therefore keys on the signed channel, not on a claim.
    from dalmuti4 import http_api
    http_api._RATE_STATE.clear()
    workspace_key = command.args.get("workspace_id") or command.channel_id
    assert workspace_key == command.channel_id
    assert http_api.rate_limited(workspace_key, "0") is False
    assert list(http_api._RATE_STATE) == [command.channel_id]


def test_a_button_from_an_earlier_turn_is_refused_rather_than_applied() -> None:
    """A prompt the table has moved past cannot act.

    Task 6 makes a re-pressed button idempotent, but a button NEVER pressed
    stays live: a prompt from turn 5 clicked at turn 40 produces a real
    command, and if the engine happens to find it legal it applies. The signed
    game version bounds that — and gives the player "the table has moved"
    instead of a confusing engine refusal.

    Wall-clock expiry was rejected: it needs clock handling and an arbitrary
    TTL, while the version is the exact fact that makes a prompt stale.
    """
    import itertools

    from dalmuti4 import commands
    from dalmuti4.contracts import GameRecord, Variant
    from support import game_driver as gd

    record = GameRecord("G1", 40, Variant.GREAT_DALMUTI, "active",
                        {"variant": "great-dalmuti", "seats": ["p0", "p1"],
                         "current_seat": 0, "hands": {"0": {"5": 1}},
                         "trick_state": "trick_open",
                         "pile": {"is_open": True, "rank": 0, "count": 0,
                                  "played_by_seat": -1}})

    class _Repo:
        def __init__(self) -> None:
            self.config = _config()
            self.audits: list = []
            self.commits = 0

        def find_event_receipt(self, platform, event_id):
            return None

        def load_by_channel(self, channel_id):
            return record

        def write_audit(self, event):
            self.audits.append(event)

        def commit_turn(self, *a, **k):
            self.commits += 1
            raise AssertionError("a stale capability must never commit")

    repo = _Repo()
    prior = commands._repository
    commands.bind_repository(repo)  # type: ignore[arg-type]
    try:
        # Built through the driver (fixture-producer parity: tests/support/
        # contracts/fixture-parity.md) rather than a bare GameCommand, so the
        # version claim is one a real Mattermost button actually carries.
        dispatch = commands.route(gd.cmd("pass", "p0", itertools.count(),
                                         game_id="G1",
                                         platform="mattermost",
                                         expected_version=5))
    finally:
        commands.bind_repository(prior)

    assert repo.commits == 0
    assert dispatch.denial is not None and "moved" in dispatch.denial.lower(), (
        f"a stale capability must be refused in words the player can act on; "
        f"got {dispatch.denial!r}")
    assert [a.outcome for a in repo.audits] == ["stale_capability"]


def test_a_button_from_an_earlier_game_is_refused_rather_than_applied() -> None:
    """A rematch reopens the version space, so the version claim alone cannot
    age out a button from the channel's PREVIOUS game.

    Versions restart at 1 per game: a G1 prompt signed at version 3, never
    pressed, stays live after G1 ends (D-020 makes Mattermost prompts
    persistent DMs), and when a rematch in the same channel reaches version 3
    the stale capability passes the `expected_version` guard. Only comparing
    the signed game id against the loaded record catches it -- which is why
    the verified `g` must ride the command as `GameCommand.game_id` rather
    than being dropped once the idempotency key is built. The failure this
    pins: an accidental click on an old prompt consuming a real turn in a
    game it was never rendered for.
    """
    import json

    from dalmuti4 import commands
    from dalmuti4.adapters.mattermost import (
        MattermostAdapter, MattermostCredentials, sign_action_context)
    from dalmuti4.contracts import GameRecord, InboundRequest, Variant

    secret = "mm-rematch-secret"
    adapter = MattermostAdapter(
        MattermostCredentials(webhook_token=secret, bot_token="mm-bot",
                              base_url=MM_BASE_URL,
                              public_base_url="https://dalmuti.authn.test"),
        _config())

    # A genuine G_FINISHED button: signed by this deployment, recipient and
    # channel intact -- only the GAME has since been replaced by a rematch.
    context = {
        "action": "play", "value": "3:2", "id": "playx3x2", "ch": "C1",
        "v": "3", "g": "G_FINISHED",
        "sig": sign_action_context("play", "3:2", "playx3x2", "p0", "C1",
                                   "3", "G_FINISHED", secret),
    }
    body = json.dumps({"user_id": "p0", "channel_id": "C1", "post_id": "p9",
                       "context": context}).encode("utf-8")
    command = adapter.to_command(InboundRequest(
        platform="mattermost", headers={"content-type": "application/json"},
        body=body, received_at="2026-08-04T00:00:00Z"))

    assert command.game_id == "G_FINISHED", (
        "the verified signed game id must ride the command; dropping it is "
        "what disarmed the router's game-mismatch guard for every button")
    assert command.expected_version == 3

    # The rematch: same channel, same players, and -- versions restarting at
    # 1 per game -- the exact version the old button was signed for, so the
    # staleness guard is structurally blind to it.
    record = GameRecord("G_REMATCH", 3, Variant.GREAT_DALMUTI, "active",
                        {"variant": "great-dalmuti", "seats": ["p0", "p1"],
                         "current_seat": 0, "hands": {"0": {"3": 2}},
                         "trick_state": "trick_open",
                         "pile": {"is_open": True, "rank": 0, "count": 0,
                                  "played_by_seat": -1}})

    class _Repo:
        def __init__(self) -> None:
            self.config = _config()
            self.audits: list = []
            self.commits = 0

        def find_event_receipt(self, platform, event_id):
            return None

        def load_by_channel(self, channel_id):
            return record

        def write_audit(self, event):
            self.audits.append(event)

        def commit_turn(self, *a, **k):
            self.commits += 1
            raise AssertionError(
                "a button from another game must never commit")

    repo = _Repo()
    prior = commands._repository
    commands.bind_repository(repo)  # type: ignore[arg-type]
    try:
        dispatch = commands.route(command)
    finally:
        commands.bind_repository(prior)

    assert repo.commits == 0
    assert dispatch.denial is not None and "no longer" in dispatch.denial.lower(), (
        f"the refusal must say the game moved on, not cite a rules problem in "
        f"a game the player cannot see; got {dispatch.denial!r}")
    assert [a.outcome for a in repo.audits] == ["game_mismatch"]
