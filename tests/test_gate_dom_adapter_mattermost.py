"""Gate for dom.dalmuti4.adapter-mattermost.

Verify method: recorded-fixture contract tests.

Realistic Mattermost payloads are built inline — a signed-token outgoing slash
command, an interactive message action, and a retry of that action — and the
adapter's translation and outbound REST calls are asserted against them. The
outbound transport is injected, so no request leaves the process (pure lane).

Mattermost is the PRIMARY deployment target, so this requirement is `must` and
every obstacle it states is checked here rather than left to reading. Where
each is discharged:

  - capability differences — `test_capability_gap_uses_the_documented_fallback`
  - acknowledgement deadline —
    `test_the_acknowledgement_is_produced_independently_of_delivery`
  - event redelivery — `test_derived_event_id_is_stable_for_retries` (the id is
    a pure function of the post and action ids, so two deliveries of one click
    derive the same key and `commands.route`'s receipt check replays rather
    than re-executes)
  - private delivery failure —
    `test_an_undeliverable_ephemeral_post_never_falls_back_to_a_public_post`,
    plus the no-recipient half inside
    `test_mattermost_payloads_map_to_commands_and_intents`
  - unauthenticated callback —
    `test_rendered_button_context_authenticates_a_real_action_callback` and
    `test_a_tampered_button_context_is_refused`, with the same path driven over
    a real socket by
    tests/test_e2e_mattermost_boundary.py::test_a_rendered_button_drives_a_real_play_through_the_actions_route

# oft: test -> req~dom.dalmuti4.adapter-mattermost~1
"""

from __future__ import annotations

import json
import time
import urllib.parse

import pytest

from dalmuti4.adapters.mattermost import (
    ACTION_CHANNEL_FIELD,
    ACTION_GAME_FIELD,
    ACTION_SIGNATURE_FIELD,
    ACTION_VERSION_FIELD,
    MattermostAdapter,
    MattermostCredentials,
    sign_action_context,
)
from dalmuti4.adapters.protocol import DeliveryResult
from dalmuti4.contracts import AppConfig, Audience, InboundRequest, ViewIntent

TOKEN = "mm-webhook-shared-token"
BASE_URL = "https://mm.example.test"
PUBLIC_BASE_URL = "https://dalmuti.example.test"
"""OUR host, which is not `BASE_URL`. Deliberately a different domain: the two
are the Mattermost server we post to and the service a button click comes back
to, and a fixture that reused one value for both would let a renderer emit
either and still pass."""


def _config() -> AppConfig:
    """A minimal AppConfig; the pure lane touches no database."""
    return AppConfig(
        database_url="postgresql://unused/none",
        port=8123,
        enabled_platforms=("mattermost",),
        reminder_interval_hours=24,
        stall_threshold_hours=48,
        lobby_expiry_days=7,
        scheduler_tick_seconds=300,
        mattermost_token=TOKEN,
        mattermost_url=BASE_URL,
    )


class _Recorder:
    """A fake transport that records calls and returns a canned Mattermost
    post object (or a caller-supplied reply), so delivery is exercised with no
    network."""

    def __init__(self, reply: dict | None = None) -> None:
        self.calls: list[tuple[str, str, dict]] = []
        self.methods: list[str] = []
        self._reply = reply if reply is not None else {"id": "post-created-1"}

    def __call__(self, url: str, token: str, payload: dict | list,
                 http_method: str = "POST") -> dict:
        # The verb is recorded ALONGSIDE `calls` rather than widening its
        # tuples, so the existing `url, token, payload = calls[0]` unpacking
        # stays valid; it mirrors the Slack fake's `.methods` list.
        self.calls.append((url, token, payload))
        self.methods.append(http_method)
        # Opening a direct channel always succeeds, even when `_reply` is an
        # error. That is not fixture convenience — it is what Mattermost
        # actually does: the permission the ephemeral endpoint demands
        # (system admin) is NOT required to open a DM, so a deployment where
        # ephemeral 403s is exactly one where `channels/direct` still works.
        # A fake that failed both could never exercise the fallback.
        if url.endswith("/channels/direct"):
            return {"id": DM_CHANNEL_ID}
        return self._reply


def _adapter(transport: _Recorder | None = None) -> MattermostAdapter:
    return MattermostAdapter(
        MattermostCredentials(
            webhook_token=TOKEN, bot_token="mm-bot", base_url=BASE_URL,
            public_base_url=PUBLIC_BASE_URL,
        ),
        _config(),
        http_post=transport if transport is not None else _Recorder(),
        http_get=_bot_identity,
    )


BOT_USER_ID = "mm-bot-user-id"
DM_CHANNEL_ID = "mm-dm-channel-id"


def _bot_identity(url: str, token: str) -> dict:
    """The bot's own identity, faked.

    Injected on EVERY adapter this file builds, because the DM fallback has to
    resolve the bot's user id before it can open a direct channel. Without it
    the real `_default_http_get` runs and the PURE lane makes an outbound
    network call — which this suite's no-network discipline forbids, and which
    fails slowly (a DNS timeout) rather than loudly.
    """
    return {"id": BOT_USER_ID}


def _slash_body(**overrides: str) -> bytes:
    """A recorded Mattermost slash-command form body."""
    fields = {
        "token": TOKEN,
        "command": "/dalmuti",
        "text": "create great-dalmuti",
        "user_id": "u_real",
        "channel_id": "c_table",
        "team_id": "t_league",
        "trigger_id": "trig-1",
        "post_id": "",
    }
    fields.update(overrides)
    return urllib.parse.urlencode(fields).encode("utf-8")


def _request(body: bytes, *, platform: str = "mattermost") -> InboundRequest:
    return InboundRequest(
        platform=platform,
        headers={"Content-Type": "application/x-www-form-urlencoded"},
        body=body,
        received_at="2026-07-23T00:00:00Z",
    )


def _json_request(payload: dict) -> InboundRequest:
    return InboundRequest(
        platform="mattermost",
        headers={"Content-Type": "application/json"},
        body=json.dumps(payload).encode("utf-8"),
        received_at="2026-07-23T00:00:00Z",
    )


def _action_callback(**overrides: object) -> dict:
    """The exact body Mattermost POSTs when a user clicks an interactive button.

    Mattermost sends `user_id`, `post_id`, `channel_id`, `team_id` and
    `context` — and NO top-level `token`, nor an Authorization header, on this
    call. That is why authentication has to ride inside `context`: it is the
    one part of the button Mattermost keeps confidential and echoes back
    verbatim.
    """
    payload: dict[str, object] = {
        "user_id": "u_real",
        "channel_id": "c_table",
        "team_id": "t_league",
        "post_id": "post-abc",
        # `ch` is REQUIRED as of mmv3 (verify refuses a ch-less context, and
        # `_action_to_command` no longer falls back to the envelope), so a
        # fixture claiming to be "the exact body" a real click carries must
        # include it, same as `_signed_action_callback` already does. `v` and
        # `g` are REQUIRED the same way (`_action_to_command` reads all three
        # by bare subscript, relying on `verify` having already refused a
        # context missing any of them) — a real rendered button always
        # carries all three, so a fixture calling itself "the exact body"
        # must too, or a direct `to_command()` call (bypassing `verify`, as
        # several tests here do) raises a bare `KeyError` instead of
        # exercising what the test actually means to check.
        "context": {"action": "play", "value": "3:2", "id": "play:3:2",
                   ACTION_CHANNEL_FIELD: "c_table", ACTION_VERSION_FIELD: "1",
                   ACTION_GAME_FIELD: "g_table"},
    }
    payload.update(overrides)
    return payload


def _signed_action_callback(*, game_version: int = 1, game_id: str = "g_table",
                            **overrides: object) -> dict:
    """`_action_callback` whose context is signed the way a rendered button is.

    Mattermost authenticates an interactive action only by echoing back the
    confidential `context` the button was rendered with, so a callback verifies
    exactly when its context carries the signature this adapter put there.

    `game_version` and `game_id` are keywords of their own rather than folded
    into `**overrides`: neither is a top-level payload field like `post_id` or
    `user_id`, both are CONTEXT fields the renderer signs, so each has to be
    threaded into both the context and the signature the same way `ch` is.
    """
    payload = _action_callback(**overrides)
    context = dict(payload["context"])  # type: ignore[call-overload]
    # Signed against THIS callback's own envelope, exactly as the button would
    # have been rendered: the signature now binds the recipient and the
    # channel, so a helper that signed the action alone would be producing a
    # signature no real button ever carries.
    # The GAME channel rides in the context and is what gets signed, exactly as
    # the renderer emits it. The envelope's own channel is no longer consulted
    # (a DM-delivered prompt's callback names the DM channel, not the game's),
    # so a fixture that omitted this would be signing something no real button
    # carries.
    context[ACTION_CHANNEL_FIELD] = str(payload.get("channel_id", ""))
    # The GAME VERSION rides in the context too, and is what the action
    # idempotency key is derived from instead of the unsigned `post_id`. A
    # fixture that left this out would be signing a context no real rendered
    # button carries, now that the renderer always sets it.
    context[ACTION_VERSION_FIELD] = str(game_version)
    # The GAME id rides in the context too, and is what the action idempotency
    # key is keyed on INSTEAD OF `ch` -- a channel can host a SEQUENCE of
    # games that each restart at `game_version = 1`, so `ch` alone let a
    # rematch's early turns collide with the previous game's receipt.
    context[ACTION_GAME_FIELD] = str(game_id)
    context[ACTION_SIGNATURE_FIELD] = sign_action_context(
        str(context.get("action", "")),
        str(context.get("value", "")),
        str(context.get("id", "")),
        str(payload.get("user_id", "")),
        str(context[ACTION_CHANNEL_FIELD]),
        str(context[ACTION_VERSION_FIELD]),
        str(context[ACTION_GAME_FIELD]),
        TOKEN,
    )
    payload["context"] = context
    return payload


def _rendered_button_context(adapter: MattermostAdapter,
                             transport: _Recorder) -> dict:
    """Deliver a turn prompt carrying one play button and return the
    `context` Mattermost echoes back when that button is clicked.

    PRIVATE, not PUBLIC: `_actions_to_attachments` now refuses to mint a
    button for a public intent (no renderer ever produces one — both
    `render_board` and `render_announcement` pass `actions=()`), so a
    fixture claiming to model "a board carrying a play button" would be
    asserting a shape production cannot deliver. A real actionable prompt is
    always a private turn prompt, which is what this now builds. Private
    delivery goes through the DM path, so the post carrying `props` is the
    LAST recorded call, not the first (the first opens the DM channel).
    """
    adapter.deliver(
        ViewIntent(
            kind="turn_prompt",
            audience=Audience.PRIVATE,
            channel_id="c_table",
            recipient_id="u_real",
            text="Your turn.",
            actions=("play 3:2",),
            game_version=4,
            game_id="g_table",
        )
    )
    _url, _token, payload = transport.calls[-1]
    attachments = payload["props"]["attachments"]
    return attachments[0]["actions"][0]["integration"]["context"]


def test_rendered_button_context_authenticates_a_real_action_callback() -> None:
    """A button this adapter rendered authenticates when Mattermost posts it back.

    The callback carries no top-level token, so verify has to authenticate it
    from the button's own `context`. Without that, every real button click on
    Mattermost is refused with 401 before any game logic runs (req~sec.authn~1).
    """
    transport = _Recorder()
    adapter = _adapter(transport)

    context = _rendered_button_context(adapter, transport)

    assert adapter.verify(_json_request(_action_callback(context=context))) is True


def test_a_tampered_button_context_is_refused() -> None:
    """A scraped `context` cannot be edited into a different play.

    Mattermost keeps `context` confidential, but confidentiality is not
    integrity: whoever does obtain one must not be able to raise the count,
    change the rank, swap the verb or restamp the button's identity and still
    authenticate. The signature covers exactly the fields the GameCommand is
    derived from, so every such edit invalidates it (req~sec.authn~1).
    """
    adapter = _adapter()
    assert adapter.verify(_json_request(_signed_action_callback())) is True

    for field, forged in (
        ("value", "1:4"),       # a stronger set than the button ever offered
        ("action", "pass"),     # a different verb entirely
        ("id", "play:9:9"),     # a different button identity
        # A different GAME. This is the field the collision fix added: it is
        # what makes the idempotency key unique across a sequence of games in
        # one channel, and that only holds if it cannot be edited in place —
        # otherwise a captured button replayed with a forged `g` would still
        # authenticate while landing on a receipt keyed to another game.
        (ACTION_GAME_FIELD, "g_someone_elses_game"),
    ):
        tampered = _signed_action_callback()
        context = dict(tampered["context"])  # type: ignore[call-overload]
        context[field] = forged
        tampered["context"] = context
        assert adapter.verify(_json_request(tampered)) is False, (
            f"editing {field!r} in a scraped context must invalidate its "
            "signature, or a player can forge a play they were never offered")

    # Stripping the signature is a refusal, never "nothing to check".
    unsigned = _signed_action_callback()
    stripped = dict(unsigned["context"])  # type: ignore[call-overload]
    del stripped[ACTION_SIGNATURE_FIELD]
    unsigned["context"] = stripped
    assert adapter.verify(_json_request(unsigned)) is False

    # A signature minted with a different secret does not verify, so the check
    # is over OUR key and not merely over the shape of a hex digest.
    foreign = _signed_action_callback()
    context = dict(foreign["context"])  # type: ignore[call-overload]
    context[ACTION_SIGNATURE_FIELD] = sign_action_context(
        str(context["action"]), str(context["value"]), str(context["id"]),
        str(foreign["user_id"]), str(context[ACTION_CHANNEL_FIELD]),
        str(context[ACTION_VERSION_FIELD]), str(context[ACTION_GAME_FIELD]),
        "not-the-configured-token")
    foreign["context"] = context
    assert adapter.verify(_json_request(foreign)) is False


def test_token_verify_accepts_right_token_rejects_wrong_and_missing() -> None:
    """Constant-time token comparison: the configured token is accepted, a
    wrong/missing/non-ASCII token is rejected, and verify never raises.
    """
    adapter = _adapter()

    # Right token (in the form body) is accepted.
    assert adapter.verify(_request(_slash_body(token=TOKEN))) is True
    # A JSON interactive-action body is NOT authenticated by a token. Mattermost
    # sends no token on that call at all, so one appearing there was put there
    # by whoever made the request and must not authenticate it; only the
    # signature this adapter rendered into `context` does.
    assert adapter.verify(_json_request(_action_callback(token=TOKEN))) is False
    # Right token in an Authorization header is accepted.
    header_req = InboundRequest(
        platform="mattermost",
        headers={"Authorization": f"Token {TOKEN}"},
        body=b"",
        received_at="0",
    )
    assert adapter.verify(header_req) is True

    # Wrong token is rejected.
    assert adapter.verify(_request(_slash_body(token="not-the-token"))) is False
    # Missing token is rejected.
    assert adapter.verify(_request(_slash_body(token=""))) is False
    # A non-ASCII token does not raise; the bytes compare simply mismatches.
    assert adapter.verify(_request(_slash_body(token="tökén-Ø"))) is False
    # No configured secret fails closed.
    no_secret = MattermostAdapter(
        MattermostCredentials(webhook_token="", bot_token="b",
                              base_url=BASE_URL,
                              public_base_url=PUBLIC_BASE_URL),
        _config(),
        http_post=_Recorder(),
    )
    assert no_secret.verify(_request(_slash_body(token=TOKEN))) is False

    # verify holds no repository and reads no game state; rejection is a pure
    # function of the request envelope.
    assert not hasattr(adapter, "_repository")


def test_mattermost_payloads_map_to_commands_and_intents() -> None:
    """Recorded slash-command and action payloads produce the expected
    commands and outbound API calls.
    """
    adapter = _adapter()

    # Slash command -> a create command; actor is the verified user_id.
    slash = _request(_slash_body())
    assert adapter.verify(slash) is True
    command = adapter.to_command(slash)
    assert command.verb == "create"
    assert command.args["variant"] == "great-dalmuti"
    assert command.args["workspace_id"] == "t_league"
    assert command.actor_id == "u_real"
    assert command.channel_id == "c_table"
    assert command.platform == "mattermost"
    assert command.event_id.startswith("mm-")

    # Interactive action -> a play command carrying the proposed set.
    action = _json_request(_signed_action_callback())
    assert adapter.verify(action) is True
    play = adapter.to_command(action)
    assert play.verb == "play"
    assert play.args["rank"] == "3"
    assert play.args["count"] == "2"
    assert play.actor_id == "u_real"

    # actor identity comes from the verified payload, never a spoofed body
    # field (req~sec.authn~1).
    spoofed = _json_request(
        _signed_action_callback(user_id="u_real", actor_id="u_attacker"))
    assert adapter.verify(spoofed) is True
    assert adapter.to_command(spoofed).actor_id == "u_real"

    # A payload with no `context` at all raises at the payload-completeness
    # guard and never reaches `_parse_context` — see
    # `test_an_unrecognized_action_is_refused_at_the_parser` below for the
    # interaction path that actually exercises the allowlist's raise.
    with pytest.raises(ValueError):
        adapter.to_command(_json_request({"user_id": "u", "channel_id": "c"}))

    # PUBLIC delivery creates a post through the REST API via the injected
    # transport.
    transport = _Recorder({"id": "post-99"})
    adapter = _adapter(transport)
    result = adapter.deliver(
        ViewIntent(
            kind="post_public",
            audience=Audience.PUBLIC,
            channel_id="c_table",
            recipient_id=None,
            text="Round 2 begins",
            actions=(),
            game_version=1,
        )
    )
    assert result.delivered is True
    assert result.message_ref == "post-99"
    assert result.fallback_used is False
    url, token, payload = transport.calls[0]
    assert url == f"{BASE_URL}/api/v4/posts"
    assert token == "mm-bot"
    assert payload == {"channel_id": "c_table", "message": "Round 2 begins"}

    # PRIVATE delivery uses an ephemeral post ONLY — never the public endpoint —
    # even when the kind claims a public shape (audience is authoritative).
    transport = _Recorder({"id": "ephem-1"})
    adapter = _adapter(transport)
    private = adapter.deliver(
        ViewIntent(
            kind="post_public",  # mislabeled; audience must still win
            audience=Audience.PRIVATE,
            channel_id="c_table",
            recipient_id="u_player",
            text="your hand",
            actions=(),
            game_version=1,
        )
    )
    assert private.delivered is True
    # A private intent opens a DM and posts into it (D-020). It used to go to
    # the ephemeral endpoint first; an ephemeral post is never written to the
    # posts table, so a player who reloaded lost their hand and their buttons.
    opened, posted = transport.calls[0], transport.calls[1]
    assert opened[0] == f"{BASE_URL}/api/v4/channels/direct"
    assert opened[2] == [BOT_USER_ID, "u_player"]
    assert posted[0] == f"{BASE_URL}/api/v4/posts"
    assert posted[2]["channel_id"] == DM_CHANNEL_ID, (
        "the hand must go to the DM channel, never the intent's own channel")
    assert posted[2]["message"] == "your hand"

    # A private intent with no recipient reports failure and posts nothing
    # publicly.
    transport = _Recorder()
    adapter = _adapter(transport)
    withheld = adapter.deliver(
        ViewIntent(
            kind="send_private",
            audience=Audience.PRIVATE,
            channel_id="c_table",
            recipient_id=None,
            text="secret hand",
            actions=(),
            game_version=1,
        )
    )
    assert withheld.delivered is False
    assert transport.calls == []  # nothing left the adapter

    # A failed public delivery is reported, not silently dropped.
    transport = _Recorder({"status_code": 403, "message": "permission denied"})
    adapter = _adapter(transport)
    failed = adapter.deliver(
        ViewIntent(
            kind="post_public",
            audience=Audience.PUBLIC,
            channel_id="c_table",
            recipient_id=None,
            text="nope",
            actions=(),
            game_version=1,
        )
    )
    assert failed.delivered is False
    assert failed.error == "permission denied"


def test_derived_event_id_is_stable_for_retries() -> None:
    """The action event id, derived from signed fields only, is stable, so
    retries deduplicate.

    Used to be derived from `post_id` and the action id; `post_id` is
    unsigned, which was itself the finding both adversarial reviewers led with
    (see `test_an_action_event_id_ignores_the_unsigned_post_id`). Now derived
    from `(action_id, game_id, recipient_id, game_version)` -- `game_id`, not
    `channel_id`, because a channel can host a SEQUENCE of games and
    `channel_id` alone let a rematch's early turns collide with the previous
    game's receipt (see
    `test_two_sequential_games_in_one_channel_derive_distinct_keys`).
    """
    adapter = _adapter()

    first = adapter.to_command(_json_request(_action_callback()))
    # A byte-identical retry of the same interaction.
    retry = adapter.to_command(_json_request(_action_callback()))
    assert first.event_id == retry.event_id

    # The id is DERIVED, not merely echoed: it carries the platform prefix and a
    # fixed-width digest, and is not any raw field of the payload.
    assert first.event_id.startswith("mm-")
    assert first.event_id != "post-abc"
    assert first.event_id != "trig-2"

    # A different `post_id` ALONE no longer derives a different id. This used
    # to assert `!=` here -- exactly the bug both reviewers led with: `post_id`
    # is unsigned, so a captured context replayed with a mutated `post_id`
    # minted a fresh key every time and bypassed the receipt check. It is now
    # `==`, deliberately, to track that fix; the full property (still distinct
    # for a different button, still distinct on a later turn) is asserted in
    # `test_an_action_event_id_ignores_the_unsigned_post_id`.
    other = adapter.to_command(_json_request(_action_callback(post_id="post-xyz")))
    assert other.event_id == first.event_id

    # Slash commands derive stably too.
    s1 = adapter.to_command(_request(_slash_body(post_id="post-7")))
    s2 = adapter.to_command(_request(_slash_body(post_id="post-7")))
    assert s1.event_id == s2.event_id


def test_an_action_event_id_ignores_the_unsigned_post_id() -> None:
    """The idempotency key is derived from SIGNED fields only.

    It used to be `sha256(post_id + action_id)`, and `post_id` is not covered
    by the signature — so one captured context replayed with a mutated
    `post_id` produced a fresh key every time and sailed past the receipt
    check. `post_id` cannot be signed: the button is signed inside the payload
    that creates the post, so it does not exist yet. `game_version` replaces
    it — it is on the intent already, and it changes on every committed turn.
    """
    adapter = _adapter()

    first = adapter.to_command(_json_request(_signed_action_callback()))
    same_button_new_post = adapter.to_command(
        _json_request(_signed_action_callback(post_id="post-DIFFERENT")))
    assert first.event_id == same_button_new_post.event_id, (
        "mutating the unsigned post_id must NOT mint a new idempotency key")

    # Two different buttons on one prompt still differ (the K-12 property).
    other = adapter.to_command(_json_request(_signed_action_callback(
        context={"action": "play", "value": "9:1", "id": "playx9x1"})))
    assert other.event_id != first.event_id, (
        "two distinct buttons must still derive distinct keys")

    # The same button re-rendered on a LATER turn is a new key, or a player
    # could only ever press it once per game.
    later = adapter.to_command(_json_request(
        _signed_action_callback(game_version=99)))
    assert later.event_id != first.event_id, (
        "a later turn's prompt must derive a new key")


def test_two_sequential_games_in_one_channel_derive_distinct_keys() -> None:
    """A REMATCH in the same channel must not collide with the prior game's key.

    Task 6's review (round 1) found that keying the idempotency derivation on
    `(action_id, channel_id, recipient_id, game_version)` was STILL a
    collision, just a subtler one than the `post_id` bug it fixed: a CHANNEL
    can host a SEQUENCE of games, and a rematch restarts at `game_version =
    1`. `_button_id("pass", "")` is the constant string `"pass"` on EVERY
    prompt, so the second game's very first `pass` -- same channel, same
    player, same button, same early version -- derived the exact same key as
    the first game's. `route()`'s receipt short-circuit then silently
    swallowed it: `http_api` answered a SUCCESS ack, the turn was never
    applied, and no audit row recorded it. This happens in ORDINARY replay
    with no attacker, on every rematch.

    `game_id` replaces `channel_id` in the key. It is a fresh `uuid4().hex`
    minted per game (`commands.route`), so two games sharing a channel cannot
    collide the way `channel_id` let them.
    """
    adapter = _adapter()

    first_game = adapter.to_command(_json_request(_signed_action_callback(
        context={"action": "pass", "value": "", "id": "pass"},
        game_id="g_first_game")))
    second_game = adapter.to_command(_json_request(_signed_action_callback(
        context={"action": "pass", "value": "", "id": "pass"},
        game_id="g_second_game")))

    assert first_game.event_id != second_game.event_id, (
        "two DIFFERENT games' identical (action, channel, recipient, "
        "version) must derive DIFFERENT keys -- a channel can host a "
        "sequence of games that each restart at game_version 1, so a "
        "rematch's first `pass` would otherwise collide with the previous "
        "game's receipt and silently vanish")


def test_a_missing_identity_field_is_refused_rather_than_defaulted() -> None:
    """The idempotency key must never fall back to a value two events can share.

    `find_event_receipt` keys on `(platform, event_id)` with NO channel scoping,
    so a collapsed key swallows commands deployment-wide -- and the ack still
    still reads "You played `…`" with no audit row to show it did not happen.

    A Mattermost slash carries no `post_id` (the recorded fixture sends ""), so
    the key rested entirely on `trigger_id`; absent it, `trigger_id or command`
    hashed the literal "/dalmuti", shared by every verb, user and channel.

    The interactive path's `post_id` check is no longer about the key at all:
    `post_id` is unsigned and no longer feeds `_derive_action_event_id` (see
    `test_an_action_event_id_ignores_the_unsigned_post_id`), which is derived
    from signed fields only. It stays REQUIRED here purely as a completeness
    check on a well-formed callback -- a real interactive-action POST always
    carries one, so its absence means a malformed or hand-crafted request, not
    a legitimate click missing an identifier.

    Both now fail CLOSED with the `unsupported action:` ValueError the
    surrounding parser already uses everywhere, which `plan` answers with a
    friendly 200 rather than a 500.
    """
    adapter = _adapter()

    for missing in ("", None):
        body = _slash_body()
        form = dict(urllib.parse.parse_qsl(body.decode("utf-8")))
        if missing is None:
            form.pop("trigger_id")
        else:
            form["trigger_id"] = missing
        with pytest.raises(ValueError, match="unsupported action"):
            adapter.to_command(_request(
                urllib.parse.urlencode(form).encode("utf-8")))

    with pytest.raises(ValueError, match="unsupported action"):
        adapter.to_command(_json_request(_action_callback(post_id="")))
    payload = _action_callback()
    del payload["post_id"]
    with pytest.raises(ValueError, match="unsupported action"):
        adapter.to_command(_json_request(payload))

    # The complete payloads both platforms actually send are unaffected.
    assert adapter.to_command(_request(_slash_body())).event_id.startswith("mm-")
    assert adapter.to_command(
        _json_request(_action_callback())).event_id.startswith("mm-")


def test_an_unrecognized_action_is_refused_at_the_parser() -> None:
    """`test_mattermost_payloads_map_to_commands_and_intents`'s malformed-shape
    check posts a payload with no `context` at all, which raises at the
    payload-completeness guard and never reaches `_parse_context`. This one
    enters through the interaction path the allowlist actually guards
    (req~q.compatibility~1, must)."""
    from dalmuti4.adapters import mattermost as mm

    adapter = _adapter()
    action = _json_request(_action_callback(
        context={"action": "definitely_not_a_verb", "value": "", "id": "act-x",
                ACTION_CHANNEL_FIELD: "c_table", ACTION_VERSION_FIELD: "1",
                ACTION_GAME_FIELD: "g_table"}))
    with pytest.raises(ValueError) as caught:
        adapter.to_command(action)
    assert "definitely_not_a_verb" in str(caught.value), (
        "the refusal must name the action it refused, or an operator reading "
        "the log cannot tell which button broke")

    # The allowlist itself, entered directly.
    with pytest.raises(ValueError):
        mm._parse_context({"action": "definitely_not_a_verb", "value": ""})


def test_capability_gap_uses_the_documented_fallback() -> None:
    """An intent Mattermost cannot express natively renders the fallback
    and reports it.
    """
    transport = _Recorder({"id": "post-actions"})
    adapter = _adapter(transport)

    # A prompt-with-actions has no Mattermost-native block-kit equivalent; it is
    # realized through the documented interactive-attachments fallback.
    #
    # PRIVATE, not PUBLIC: `_actions_to_attachments` now refuses to mint a
    # button for a public intent — no renderer ever produces one, since both
    # `render_board` and `render_announcement` pass `actions=()` — so this
    # models the one shape production actually delivers: a private turn
    # prompt. Private delivery goes through the DM path, which opens the DM
    # channel first (`transport.calls[0]`) and posts the message carrying
    # `props` second (`transport.calls[1]`).
    result = adapter.deliver(
        ViewIntent(
            kind="prompt_with_actions",
            audience=Audience.PRIVATE,
            channel_id="c_table",
            recipient_id="u_real",
            text="Your move",
            actions=("play", "pass"),
            game_version=1,
        )
    )
    assert isinstance(result, DeliveryResult)
    assert result.delivered is True
    # The gap is reported, never dropped.
    assert result.fallback_used is True
    # The fallback rendering carries the actions as attachment buttons.
    _, _, payload = transport.calls[1]
    attachments = payload["props"]["attachments"]
    button_ids = [a["id"] for a in attachments[0]["actions"]]
    assert button_ids == ["play", "pass"]

    # A plain post needs no fallback.
    transport = _Recorder({"id": "post-plain"})
    adapter = _adapter(transport)
    plain = adapter.deliver(
        ViewIntent(
            kind="post_public",
            audience=Audience.PUBLIC,
            channel_id="c_table",
            recipient_id=None,
            text="hello",
            actions=(),
            game_version=1,
        )
    )
    assert plain.fallback_used is False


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
    from dalmuti4.adapters import mattermost as mm_mod

    monkeypatch.setattr(mm_mod, "_HTTP_TIMEOUT_SECONDS", 0.4)
    intent = ViewIntent(
        kind="post_public", audience=Audience.PUBLIC, channel_id="c_table",
        recipient_id=None, text="hi", actions=(), game_version=1,
    )
    with raw_http_server("stall_headers") as url:
        adapter = MattermostAdapter(
            MattermostCredentials(
                webhook_token=TOKEN, bot_token="mm-bot",
                base_url=url.rsplit("/api/test", 1)[0],
                public_base_url=PUBLIC_BASE_URL,
            ),
            _config(),
        )
        started = time.monotonic()
        result = adapter.deliver(intent)
        elapsed = time.monotonic() - started
    assert result.delivered is False, "a stalled exchange must fail, not hang"
    assert elapsed < 1.2, (
        f"the delivery dies at the total deadline: {elapsed:.2f}s")


def test_board_posts_first_then_updates_in_place() -> None:
    """The symmetric twin of the Slack gate's
    `test_board_posts_first_then_updates_in_place`.

    req~dom.dalmuti4.adapter-mattermost~1 requires outbound intents be realized
    "using ephemeral posts for private delivery and post update for the
    in-place board". `_build_call` never read `message_ref` and always targeted
    the create endpoint, so the public board was a FRESH POST on every
    committed turn — one per play, pass, join and auto-pass — while the id
    recorded from each was never used again.

    The first board has no stored message id, so it is created with
    POST /api/v4/posts; a later board carrying that id updates the same post
    with PUT /api/v4/posts/{post_id}. Mattermost requires the post id in the
    update BODY as well as the path, and `channel_id` is not an updatable
    field, so it is absent there.
    """
    from dataclasses import replace

    transport = _Recorder({"id": "post-board-1"})
    adapter = _adapter(transport)
    board = ViewIntent(kind="board", audience=Audience.PUBLIC,
                       channel_id="c_table", recipient_id=None,
                       text="board v1", actions=(), game_version=1)

    first = adapter.deliver(board)
    assert first.delivered is True
    assert first.message_ref == "post-board-1"
    assert transport.methods == ["POST"]
    assert transport.calls[-1][0] == f"{BASE_URL}/api/v4/posts"
    assert transport.calls[-1][2] == {"channel_id": "c_table",
                                      "message": "board v1"}

    second = adapter.deliver(replace(board, message_ref=first.message_ref,
                                     text="board v2", game_version=2))
    assert second.delivered is True
    assert transport.methods == ["POST", "PUT"], (
        "a board carrying a message_ref must UPDATE the post, not create "
        "another one")
    assert transport.calls[-1][0] == f"{BASE_URL}/api/v4/posts/post-board-1"
    assert transport.calls[-1][2] == {"id": "post-board-1",
                                      "message": "board v2"}, (
        "Mattermost's update body repeats the post id and omits channel_id, "
        "which is not an updatable field")


def test_only_a_public_update_intent_with_a_ref_is_an_update() -> None:
    """The no-ref->create / ref->update rule is exactly `slack._method_for`'s,
    and audience is authoritative over kind in both directions.

    Each case below is a distinct way the rule could be got wrong: updating
    without a message to update, treating a plain public post as an update,
    and — the security-relevant one — letting a message_ref plus a public kind
    label drag a PRIVATE surface onto the public post endpoint.
    """
    def _delivered(**overrides: object) -> tuple[str, str]:
        transport = _Recorder({"id": "p1"})
        base = dict(kind="board", audience=Audience.PUBLIC,
                    channel_id="c_table", recipient_id=None, text="t",
                    actions=(), game_version=1)
        base.update(overrides)
        _adapter(transport).deliver(ViewIntent(**base))  # type: ignore[arg-type]
        return transport.methods[0], transport.calls[0][0]

    posts = f"{BASE_URL}/api/v4/posts"

    # No message_ref: the game's FIRST board is created.
    assert _delivered() == ("POST", posts)
    # An explicit update_public kind behaves identically to "board".
    assert _delivered(kind="update_public", message_ref="p9") == (
        "PUT", f"{posts}/p9")
    # A plain public post is never an update, even carrying a ref.
    assert _delivered(kind="post_public", message_ref="p9") == ("POST", posts)
    # Audience is authoritative: a PRIVATE surface mislabeled with a public
    # kind and carrying a ref still goes PRIVATE by POST — to the DM channel
    # since D-020, never an in-place update of the public post `p9`.
    assert _delivered(audience=Audience.PRIVATE, recipient_id="u_player",
                      message_ref="p9") == (
        "POST", f"{BASE_URL}/api/v4/channels/direct")


def test_two_buttons_on_one_post_derive_distinct_event_ids() -> None:
    """A generator/parser disagreement about WHERE a button's identity lives
    makes every play button on one post derive the same event_id, and
    commands.route's receipt short-circuit then silently swallows the second
    play. Drive the REAL renderer into the REAL parser: two distinct rendered
    buttons, same post_id, must yield distinct event ids."""
    from dalmuti4.adapters import mattermost as mm

    intent = ViewIntent(
        kind="prompt_with_actions", audience=Audience.PRIVATE,
        channel_id="C1", recipient_id="U1", text="your turn",
        actions=("play 5:2", "play 7:1"), game_version=1,
    )
    buttons = mm._actions_to_attachments(
        intent, TOKEN, PUBLIC_BASE_URL)[0]["actions"]
    assert len(buttons) == 2

    adapter = _adapter()

    event_ids = []
    for button in buttons:
        body = json.dumps({
            "user_id": "U1", "channel_id": "C1", "team_id": "W1",
            "post_id": "POST-SAME", "type": "interactive_message",
            "context": button["integration"]["context"],
        }).encode("utf-8")
        request = InboundRequest(
            platform="mattermost",
            headers={"content-type": "application/json",
                     "authorization": f"Token {TOKEN}"},
            body=body, received_at="2026-01-01T00:00:00Z")
        event_ids.append(adapter.to_command(request).event_id)

    assert event_ids[0] != event_ids[1], (
        "two distinct buttons on one post must not collide — a collision makes "
        "commands.route swallow the second play silently")


#: How long a deliberately hung outbound transport blocks for. The ack
#: assertion below is an ORDERING proof — the acknowledgement must be produced
#: without waiting on delivery — and the wall-clock number is only a proxy for
#: it. `acknowledge` does a single `json.dumps`, so the margin is enormous; the
#: ratio is what matters, the seconds are not.
_HUNG_TRANSPORT_SECONDS = 2.0


def test_the_acknowledgement_is_produced_independently_of_delivery() -> None:
    """req~dom.dalmuti4.adapter-mattermost~1's acknowledgement-deadline
    obstacle: the adapter acknowledges immediately and delivers the outcome
    separately, so outbound REST latency can never delay the ack.

    Mattermost, like Slack, hangs up on a webhook that does not answer
    promptly, and this adapter's outbound calls are REST round trips to a
    server that may be slow, rate-limiting, or wedged. The structural guarantee
    is that `acknowledge` performs NO outbound call at all — it cannot be
    delayed by a transport it never touches — and that the outcome arrives only
    on the separate `deliver` path.

    Asserted three ways, because each rules out a different regression: the ack
    BODY is the real one (an ack that returned nothing would satisfy a
    call-count check), the transport log is EMPTY at ack time (an ack that
    posted first would not), and a transport that blocks for
    `_HUNG_TRANSPORT_SECONDS` does not slow the ack down (an ack rewired to
    deliver inline would inherit exactly that delay).
    """
    transport = _Recorder({"id": "post-ack"})
    adapter = _adapter(transport)
    request = _request(_slash_body(text="start"))

    started = time.monotonic()
    body = adapter.acknowledge(request, "The game has started.")
    ack_elapsed = time.monotonic() - started

    assert json.loads(body) == {"response_type": "ephemeral",
                                "text": "The game has started."}, (
        "the ack must carry the real confirmation text in Mattermost's own "
        "slash-command response shape")
    assert transport.calls == [], (
        "acknowledge must perform no outbound REST call — an ack that posted "
        "first would inherit every timeout, retry and rate limit the "
        "Mattermost API can impose")

    # The outcome arrives on the SEPARATE delivery path, not from the ack.
    delivered = adapter.deliver(
        ViewIntent(kind="prompt_with_actions", audience=Audience.PRIVATE,
                   channel_id="c_table", recipient_id="u_player",
                   text="Your turn.", actions=("play 3:2",), game_version=1))
    assert delivered.delivered is True
    # Two calls, both from `deliver` and none from the ack: a private intent
    # opens the DM channel and posts into it (D-020). The number is the point
    # only insofar as it is NOT zero and NOT produced by `acknowledge`.
    assert [url for url, _t, _p in transport.calls] == [
        f"{BASE_URL}/api/v4/channels/direct",
        f"{BASE_URL}/api/v4/posts",
    ], (f"the outcome must be delivered by `deliver` alone; "
        f"got {[c[0] for c in transport.calls]!r}")

    # A hung endpoint cannot delay the acknowledgement, because the ack never
    # waits on the transport at all.
    def _hung(url: str, token: str, payload: dict,
              http_method: str = "POST") -> dict:
        time.sleep(_HUNG_TRANSPORT_SECONDS)
        return {"id": "never-reached"}

    hung = MattermostAdapter(
        MattermostCredentials(webhook_token=TOKEN, bot_token="mm-bot",
                              base_url=BASE_URL,
                              public_base_url=PUBLIC_BASE_URL),
        _config(), http_post=_hung)
    started = time.monotonic()
    hung.acknowledge(request, "The game has started.")
    hung_elapsed = time.monotonic() - started

    assert hung_elapsed < _HUNG_TRANSPORT_SECONDS / 2, (
        f"the ack took {hung_elapsed:.3f}s against a transport that blocks "
        f"for {_HUNG_TRANSPORT_SECONDS:.1f}s. This is an ORDERING assertion, "
        f"not a performance budget: `acknowledge` must return without touching "
        f"the transport, so an ack that took as long as delivery means it "
        f"started delivering inline.")
    assert ack_elapsed < _HUNG_TRANSPORT_SECONDS / 2


class _FailingTransport:
    """A transport that raises, standing in for a network that is simply gone.

    Distinct from `_Recorder` returning an error object: that exercises
    Mattermost REFUSING the post, this exercises the call never completing.
    Both must be terminal for a private surface, and they take different
    branches of `_call`.
    """

    def __init__(self) -> None:
        self.calls: list[tuple[str, str, dict, str]] = []

    def __call__(self, url: str, token: str, payload: dict,
                 http_method: str = "POST") -> dict:
        self.calls.append((url, token, payload, http_method))
        raise ConnectionError("mattermost unreachable")


def test_an_undeliverable_ephemeral_post_never_falls_back_to_a_public_post() -> None:
    """req~dom.dalmuti4.adapter-mattermost~1's private-delivery-failure
    obstacle: an ephemeral post that cannot be delivered is reported as a
    failure and is never retried as a public post.

    `test_mattermost_payloads_map_to_commands_and_intents` already covers the
    case where the intent is undeliverable BEFORE any call (no recipient, so
    nothing leaves the adapter). Uncovered until now is the case that actually
    happens in production: the ephemeral endpoint is reached and REFUSES, or
    the network drops the call. A hand's contents would then be sitting in a
    payload the adapter is holding, one `except` branch away from a channel
    post — and "report the failure" versus "try the other endpoint" is a
    one-line difference nothing was checking (req~q.security~1).

    Both failure modes are driven, because they take different branches of
    `_call`: a refusal (an error object comes back) and a transport fault (the
    call raises).
    """
    hand = ViewIntent(kind="send_private", audience=Audience.PRIVATE,
                      channel_id="c_table", recipient_id="u_player",
                      text="your hand: 3x rank 4", actions=(), game_version=1)
    public = f"{BASE_URL}/api/v4/posts"

    # 1) Mattermost reaches the ephemeral endpoint and refuses it — the case
    #    that happens on every ordinary deployment, because Mattermost
    #    restricts the ephemeral endpoint to system admins.
    transport = _Recorder({"status_code": 403, "message": "ephemeral refused"})
    refused = _adapter(transport).deliver(hand)

    assert refused.delivered is False, "a refused ephemeral post must report failure"
    assert refused.message_ref is None
    assert refused.error is not None and "ephemeral refused" in refused.error, (
        "the original refusal must survive into the reported error, or an "
        "operator sees only the fallback's symptom and never the 403 that "
        "caused it")

    # THE INVARIANT, restated on the channel rather than the URL. This used to
    # assert that no call reached `{base}/api/v4/posts` at all, which was an
    # exact proxy while the only thing that endpoint could do was post to a
    # channel. It no longer is: a DIRECT MESSAGE is posted to that same
    # endpoint and is distinguished from a public post ONLY by its
    # `channel_id`. So the check moves to what actually matters and always did
    # — a private hand must never be posted into the intent's own channel —
    # which is strictly stronger than the URL check it replaces, because it
    # would also catch a public post made through some other endpoint.
    posted_channels = [
        payload.get("channel_id")
        for url, _token, payload in transport.calls
        if url == public and isinstance(payload, dict)
    ]
    assert "c_table" not in posted_channels, (
        f"a refused private delivery must NEVER be re-attempted into the "
        f"intent's own channel — that is the leak req~q.security~1 forbids; "
        f"posts went to {posted_channels!r}")
    assert transport.calls[0][0] == f"{BASE_URL}/api/v4/channels/direct", (
        "the DM is tried FIRST since D-020 — an ephemeral post is lost on a "
        "client reload, and a turn prompt a player cannot get back is worse "
        "than one left in their message history")

    # 2) The call never completes at all.
    failing = _FailingTransport()
    adapter = MattermostAdapter(
        MattermostCredentials(webhook_token=TOKEN, bot_token="mm-bot",
                              base_url=BASE_URL,
                              public_base_url=PUBLIC_BASE_URL),
        _config(), http_post=failing, http_get=_bot_identity)
    dropped = adapter.deliver(hand)

    assert dropped.delivered is False, "a transport fault must report failure"
    assert dropped.error is not None and "transport error" in dropped.error
    assert failing.calls[0][0] == f"{BASE_URL}/api/v4/channels/direct", (
        "a transport fault must be met while opening the DM — the first call "
        "of the private path since D-020")
    assert all(url != public for url, _t, _p, _m in failing.calls), (
        "when even opening the DM channel faults, nothing may be posted at "
        "all — least of all to a channel")

    # THE LEAK CHECK, under both failure modes, stated exactly.
    #
    # An EPHEMERAL payload legitimately carries `post.channel_id == "c_table"`
    # — that is how an ephemeral works, a message shown to one user inside a
    # channel — so "channel_id is c_table" is not itself the leak. The leak is
    # a post to the PLAIN post endpoint addressed to that channel, because
    # that one is visible to everybody in it.
    plain_posts = [payload for url, _t, payload in transport.calls
                   if url == public and isinstance(payload, dict)]
    plain_posts += [payload for url, _t, payload, _m in failing.calls
                    if url == public and isinstance(payload, dict)]
    for payload in plain_posts:
        assert payload.get("channel_id") != "c_table", (
            f"a private hand was posted, non-ephemerally, into the intent's "
            f"own channel — the leak req~q.security~1 forbids: {payload!r}")

    # And positively: the fallback addressed the DM channel it opened, rather
    # than posting nowhere. A test that only checked "not c_table" would pass
    # against a fallback that silently gave up.
    assert plain_posts, (
        "the DM fallback must actually post somewhere — a refused ephemeral "
        "that delivers nothing at all leaves the player with no hand")
    assert all(p.get("channel_id") == DM_CHANNEL_ID for p in plain_posts), (
        f"every fallback post must go to the direct channel the adapter "
        f"opened; got {[p.get('channel_id') for p in plain_posts]!r}")


def test_a_private_intent_is_delivered_as_a_persistent_direct_message() -> None:
    """The private surface is a DM, and reaches the ephemeral endpoint not at all.

    D-020. An ephemeral post is never written to the posts table — it is pushed
    over the recipient's websocket and lives only in that client's memory — so
    a player who reloads, changes device, or is logged out when it arrives
    LOSES their turn prompt, their hand and their buttons, with only the 24h
    reminder or somebody else's next commit to heal it. Verified against the
    live server rather than inferred: posting an ephemeral returns 201 with a
    real post id, and the channel's `/posts` listing does not contain it.

    This asserts the whole chain — identify the bot, open the direct channel
    with BOTH user ids, post the content there — because each link fails
    differently and a result that merely said `delivered=True` would not say
    which of them ran. It also asserts what is NOT called: reaching the
    ephemeral endpoint at all would mean the old order had crept back.
    """
    transport = _Recorder()
    adapter = _adapter(transport)

    hand = ViewIntent(kind="send_private", audience=Audience.PRIVATE,
                      channel_id="c_table", recipient_id="u_player",
                      text="your hand: 3x rank 4", actions=("pass",),
                      game_version=1)
    result = adapter.deliver(hand)

    assert result.delivered is True, f"the DM must carry the hand; got {result!r}"

    urls = [url for url, _t, _p in transport.calls]
    assert urls == [f"{BASE_URL}/api/v4/channels/direct",
                    f"{BASE_URL}/api/v4/posts"], (
        f"expected open DM -> post; got {urls!r}")
    # The direct-channel call names BOTH parties. Mattermost identifies a DM
    # by its pair, so a body carrying only the recipient opens nothing.
    pair = transport.calls[0][2]
    assert isinstance(pair, list) and set(pair) == {BOT_USER_ID, "u_player"}, (
        f"channels/direct takes a JSON array of the two user ids; got {pair!r}")

    delivered_post = transport.calls[1][2]
    assert delivered_post["channel_id"] == DM_CHANNEL_ID, (
        "the hand goes to the DM channel, never to the intent's own channel")
    # The text rides in the ATTACHMENT, and the post message is blank. Setting
    # both made Mattermost render the prompt TWICE — it draws the message and
    # the attachment — which a live playtest caught. Asserting both halves is
    # what stops the duplicate coming back.
    assert delivered_post["props"]["attachments"][0]["text"] == (
        "your hand: 3x rank 4")
    assert delivered_post["message"] == "", (
        "the message must be blank when an attachment carries the text, or "
        "the player sees the prompt twice")
    assert delivered_post["props"]["attachments"][0]["actions"], (
        "buttons must survive — a turn prompt delivered without its controls "
        "is the same as not delivered")
    assert not any("ephemeral" in u for u in urls), (
        "the ephemeral endpoint must not be touched on the happy path — a "
        "prompt a player can lose on reload is what D-020 rejected")


def test_a_refused_direct_message_falls_back_to_an_ephemeral_post() -> None:
    """The fallback direction, inverted by D-020 and still covered.

    A Mattermost server can restrict direct messages by policy, so the DM is
    not always available. When it is refused the private intent falls back to
    an ephemeral post — a worse surface, but still a PRIVATE one, so the
    no-downgrade guarantee req~q.security~1 states is intact: a private
    delivery never reaches for a channel post, whichever way the fallback runs.
    """
    transport = _Recorder()
    adapter = MattermostAdapter(
        MattermostCredentials(webhook_token=TOKEN, bot_token="mm-bot",
                              base_url=BASE_URL,
                              public_base_url=PUBLIC_BASE_URL),
        _config(),
        http_post=_RefusesDirectChannel(transport),
        http_get=_bot_identity)

    hand = ViewIntent(kind="send_private", audience=Audience.PRIVATE,
                      channel_id="c_table", recipient_id="u_player",
                      text="your hand: 3x rank 4", actions=("pass",),
                      game_version=1)
    result = adapter.deliver(hand)

    assert result.delivered is True, (
        f"a refused DM must not lose the message; got {result!r}")
    urls = [url for url, _t, _p, _m in transport.calls]
    assert urls == [f"{BASE_URL}/api/v4/channels/direct",
                    f"{BASE_URL}/api/v4/posts/ephemeral"], (
        f"expected open DM (refused) -> ephemeral; got {urls!r}")
    assert all(u != f"{BASE_URL}/api/v4/posts" for u in urls), (
        "a refused private delivery must never fall back to a channel post")

    ephemeral_payload = transport.calls[1][2]
    assert ephemeral_payload["user_id"] == "u_player"
    # Same no-duplicate rule on the ephemeral fallback: attachment carries the
    # text, post message stays blank.
    assert ephemeral_payload["post"]["props"]["attachments"][0]["text"] == (
        "your hand: 3x rank 4")
    assert ephemeral_payload["post"]["message"] == ""
    assert ephemeral_payload["post"]["props"]["attachments"][0]["actions"], (
        "buttons must survive the fallback — a turn prompt delivered without "
        "its controls is the same as not delivered")


def test_an_oversized_private_message_is_split_rather_than_refused() -> None:
    """A rules digest arrives whole, across as many posts as it takes.

    Mattermost REFUSES a post over `MaxPostSize` (16,383) rather than
    truncating it, so an over-long message does not arrive degraded — it does
    not arrive at all. Both vendored digests run to ~24-25 KB, half again over
    the limit, so `/dalmuti rules` delivered nothing even once the DM fallback
    was in place. `presentation.render_rules` exempts the digest from the
    interactive budget on the grounds that "the platform's plain-text limit is
    well above" it, which is true of Slack (40,000) and false here.
    """
    from dalmuti4.adapters.mattermost import MAX_POST_MESSAGE_CHARS

    digest = "\n".join(f"clause {n}: " + "x" * 200 for n in range(200))
    assert len(digest) > MAX_POST_MESSAGE_CHARS, "the fixture must be oversized"

    transport = _Recorder()
    adapter = MattermostAdapter(
        MattermostCredentials(webhook_token=TOKEN, bot_token="mm-bot",
                              base_url=BASE_URL,
                              public_base_url=PUBLIC_BASE_URL),
        _config(),
        http_post=_RefusesEphemeral(transport),
        http_get=_bot_identity)

    result = adapter.deliver(ViewIntent(
        kind="rules", audience=Audience.PRIVATE, channel_id="c_table",
        recipient_id="u_player", text=digest, actions=(), game_version=1))

    assert result.delivered is True
    posts = [payload["message"] for url, _t, payload, _m in transport.calls
             if url == f"{BASE_URL}/api/v4/posts"]
    assert len(posts) > 1, (
        f"an oversized digest must be split; got {len(posts)} post(s)")
    assert all(len(p) <= MAX_POST_MESSAGE_CHARS for p in posts), (
        f"every chunk must fit; got {[len(p) for p in posts]!r}")
    assert "\n".join(posts) == digest, (
        "splitting must lose nothing — that is what makes it a split and not "
        "a truncation")


class _RefusesDirectChannel:
    """A transport that refuses to open a DM channel and serves everything else.

    The shape of a server whose policy restricts direct messages: opening the
    channel is denied, while the ephemeral endpoint (which this deployment's
    admin bot may use) still works.
    """

    def __init__(self, recorder: "_Recorder") -> None:
        self._recorder = recorder

    def __call__(self, url: str, token: str, payload: dict | list,
                 http_method: str = "POST") -> dict:
        self._recorder.calls.append((url, token, payload, http_method))
        if url.endswith("/channels/direct"):
            return {"status_code": 403,
                    "message": "Direct messages are disabled on this server."}
        return {"id": "ephemeral-post-1"}


class _RefusesEphemeral:
    """A transport that 403s the ephemeral endpoint and serves everything else.

    Exactly the shape of a real deployment: the permission Mattermost demands
    for an ephemeral post is not required to open a DM or to post into one, so
    a server that refuses the first still serves the other two.
    """

    def __init__(self, recorder: "_Recorder") -> None:
        self._recorder = recorder

    def __call__(self, url: str, token: str, payload: dict | list,
                 http_method: str = "POST") -> dict:
        self._recorder.calls.append((url, token, payload, http_method))
        if url.endswith("/posts/ephemeral"):
            return {"status_code": 403,
                    "message": "You do not have the appropriate permissions."}
        if url.endswith("/channels/direct"):
            return {"id": DM_CHANNEL_ID}
        return {"id": "dm-post-1"}


def test_player_ids_are_rendered_as_mentions() -> None:
    """A board names people instead of printing opaque ids.

    `presentation` knows players only by the opaque `actor_id` the adapter
    handed it, which on Mattermost IS the 26-character user id — so a board
    rendered straight to the wire read `3mgxxc116bddzk55bxy49yw75e - 13 cards`.
    Unusable at a four-person table, and observed on the live deployment.

    The unresolved id in the fixture is the important half: an id-shaped token
    the server does not know must be left EXACTLY as it was, so a false
    positive from the pattern degrades to the old behaviour rather than
    mangling the board.
    """
    known = "3mgxxc116bddzk55bxy49yw75e"
    stranger = "zz9zzc116bddzk55bxy49yw75e"
    transport = _Recorder()

    def _post(url: str, token: str, payload: dict | list,
              http_method: str = "POST") -> dict | list:
        transport.calls.append((url, token, payload))
        if url.endswith("/users/ids"):
            # Mattermost returns ONLY the users that exist; the stranger is
            # simply absent rather than reported as an error.
            return [{"id": known, "username": "alice"}]
        return {"id": "post-1"}

    adapter = MattermostAdapter(
        MattermostCredentials(webhook_token=TOKEN, bot_token="mm-bot",
                              base_url=BASE_URL,
                              public_base_url=PUBLIC_BASE_URL),
        _config(), http_post=_post, http_get=_bot_identity)

    adapter.deliver(ViewIntent(
        kind="board", audience=Audience.PUBLIC, channel_id="c_table",
        recipient_id=None, text=f"Seats:\n1. {known} - 13 cards\n"
                                f"2. {stranger} - 12 cards",
        actions=(), game_version=1))

    posted = [p for url, _t, p in transport.calls
              if url == f"{BASE_URL}/api/v4/posts"][0]["message"]
    assert "@alice" in posted, f"a known player must be mentioned; got {posted!r}"
    assert known not in posted, "the raw id must not survive alongside the name"
    assert stranger in posted, (
        f"an id the server does not resolve must be left untouched, not "
        f"mangled or dropped; got {posted!r}")


def test_a_lookup_failure_never_blocks_the_board() -> None:
    """A board with raw ids is bad; no board at all is worse."""
    def _post(url: str, token: str, payload: dict | list,
              http_method: str = "POST") -> dict:
        if url.endswith("/users/ids"):
            raise OSError("name resolution is down")
        return {"id": "post-1"}

    adapter = MattermostAdapter(
        MattermostCredentials(webhook_token=TOKEN, bot_token="mm-bot",
                              base_url=BASE_URL,
                              public_base_url=PUBLIC_BASE_URL),
        _config(), http_post=_post, http_get=_bot_identity)

    result = adapter.deliver(ViewIntent(
        kind="board", audience=Audience.PUBLIC, channel_id="c_table",
        recipient_id=None, text="Seats:\n1. 3mgxxc116bddzk55bxy49yw75e",
        actions=(), game_version=1))
    assert result.delivered is True, (
        "a failed username lookup is cosmetic and must never fail delivery")


def test_create_carries_an_explicit_round_limit_through_the_parser() -> None:
    """`/dalmuti create president 10` must not silently drop the 10.

    The adapters' `if verb == "create"` branch was an if/elif that read only
    `tokens[1]`, so a third token never reached `args` -- while
    `commands.route` has parsed `args["round_limit"]` all along. The argument
    was implemented at one end of the wire and unreachable from the other, and
    the player got a 4-round game with no indication their 10 was ignored.

    PR-047a says the limit is "chosen at lobby creation". This is what makes
    that true; D-019 records that the DEFAULT is 4, not unlimited.
    """
    adapter = _adapter()

    limited = adapter.to_command(_request(_slash_body(text="create president 10")))
    assert limited.verb == "create"
    assert limited.args["variant"] == "president"
    assert limited.args["round_limit"] == "10", (
        f"the round limit must reach route(), got {limited.args!r}")

    # A create without one still carries no round_limit, so route() applies its
    # own default rather than seeing an empty string it has to interpret.
    plain = adapter.to_command(_request(_slash_body(text="create president")))
    assert "round_limit" not in plain.args

    # A non-numeric third token is passed through, not swallowed: route()'s
    # existing parse is the single place that decides what a bad value means.
    junk = adapter.to_command(_request(_slash_body(text="create president lots")))
    assert junk.args["round_limit"] == "lots"

    # Flag-first ordering: the round count is the first NON-FLAG token
    # wherever the player put it. Reading only `tokens[2]` made
    # `create great-dalmuti manual-pass 10` a silent 4-round game -- the
    # same wrong-but-valid-with-nothing-said class this test exists to close.
    flag_first = adapter.to_command(_request(_slash_body(
        text="create great-dalmuti manual-pass 10")))
    assert flag_first.args["round_limit"] == "10", (
        f"a flag before the round count must not swallow it; "
        f"got {flag_first.args!r}")
    assert flag_first.args["manual_pass"] == "1"
    both = adapter.to_command(_request(_slash_body(
        text="create great-dalmuti taxation-choice 10 manual-pass")))
    assert both.args["round_limit"] == "10"
    assert both.args["manual_pass"] == "1"
    assert both.args["taxation_choice"] == "1"


#: FAM-02-create-flag-order, one row per cell of the create-flag x
#: round-count-order product. The flag axis is the adapter's own
#: `_CREATE_FLAGS`; the order axis is `rounds-first` / `rounds-last`, plus the
#: flagless `rounds-only` cell. `family_check.py` re-derives the covered set by
#: reading these command literals back out of this module, so the strings must
#: stay literal — an f-string built at call time is invisible to it, and a flag
#: added to the adapter with no row here fails the close-out gate as an
#: uncovered cell. `tests/test_gate_dom_adapter_slack.py` carries the Slack
#: half of this same family under an identical block.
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
    """Every create-flag x round-count-order cell parses `round_limit`.

    The single-ordering version of this gate proved the flag-then-count order
    and left the count-then-flag order for one of the two flags untested in
    each adapter — the exact shape of DEF-11, where a player's round count was
    swallowed by a token the parser scanned in the wrong order and the game
    dealt the 4-round default with nothing said. A product this small is
    cheaper to enumerate than to argue about, so FAM-02 enumerates it.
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


def test_a_button_press_is_acknowledged_in_mattermosts_action_shape() -> None:
    """A click gets visible feedback, in the shape the ACTION endpoint reads.

    Reported from a live playtest: a player clicked Pass, the turn was applied,
    and they saw nothing at all — their spent prompt just sat there with its
    buttons.

    The cause is a contract mismatch. `acknowledge` returned
    `{"response_type": "ephemeral", "text": ...}`, which is Mattermost's
    SLASH-COMMAND response shape. An interactive message action reads a
    different envelope — `ephemeral_text` for a note to the clicker, and
    `update` to rewrite the post the button sits on — so our reply was
    silently discarded.

    Dispatch is on body SHAPE, exactly as `verify` and `to_command` already
    dispatch: a JSON body is an action, a form body is a slash command.
    """
    adapter = _adapter()

    action_ack = json.loads(
        adapter.acknowledge(_json_request(_signed_action_callback()),
                            "You passed."))
    assert "ephemeral_text" in action_ack, (
        f"an action callback must be answered in the action shape; got "
        f"{sorted(action_ack)!r}")
    assert action_ack["ephemeral_text"] == "You passed."
    assert "response_type" not in action_ack, (
        "response_type is the slash shape and is ignored on this endpoint")
    # The spent prompt is EDITED, not replaced: its now-stale buttons go, and
    # its words stay so the DM keeps a record of the turn (the append itself is
    # pinned in tests/test_dm_history.py, which supplies a post to read back;
    # this adapter's `_bot_identity` double returns no post, so the re-read
    # comes up empty here and the outcome stands alone).
    assert action_ack["update"]["props"]["attachments"] == [
        {"text": "You passed."}], (
        "the outcome rides in an attachment carrying no actions, or a spent "
        "prompt still offers controls")
    assert action_ack["update"]["message"] == "", (
        "the words live in the attachment they were delivered in")

    # The SLASH path keeps its own shape, unchanged.
    slash_ack = json.loads(
        adapter.acknowledge(_request(_slash_body()), "The game has started."))
    assert slash_ack == {"response_type": "ephemeral",
                         "text": "The game has started."}


def test_an_ephemeral_fallback_success_exposes_no_rewritable_ref() -> None:
    """The ephemeral post's id is not a durable post (D-020), so the delivery
    result carries no message_ref and no ordering stamp — a recorded prompt
    row against it would cost every later typed turn one guaranteed failed
    rewrite before gone-post cleanup (review v26, codex#2)."""
    from dalmuti4.contracts import Audience, ViewIntent

    def _ephemeral_transport(url: str, token: str, payload: dict,
                             http_method: str = "POST") -> dict:
        if url.endswith("/ephemeral"):
            return {"id": "ephemeral-post-1", "status_code": 201}
        # The DM path fails, which is what routes delivery to the fallback.
        return {"status_code": 403, "message": "direct messages restricted"}

    adapter = MattermostAdapter(
        MattermostCredentials(
            webhook_token=TOKEN, bot_token="mm-bot", base_url=BASE_URL,
            public_base_url=PUBLIC_BASE_URL,
        ),
        _config(),
        http_post=_ephemeral_transport,
        http_get=_bot_identity,
    )

    result = adapter.deliver(ViewIntent(
        kind="send_private", audience=Audience.PRIVATE, channel_id="C",
        recipient_id="u-player", text="prompt", actions=(), game_version=1))
    assert result.delivered is True, result.error
    assert result.message_ref is None, (
        "an ephemeral post is not rewritable; the ref must not be recorded")
    assert result.delivered_order is None


def test_a_failed_bot_identity_lookup_is_not_cached() -> None:
    """One transient `/users/me` fault must not pin the empty id for the
    process's lifetime — a cached "" would downgrade every later private
    delivery to the ephemeral fallback (no prompt row, vanishing prompts)
    until restart. The failure answers "" for this call and is retried
    (review v34, codex#3)."""
    calls = {"n": 0}

    def _flaky_get(url: str, token: str) -> dict:
        calls["n"] += 1
        if calls["n"] == 1:
            raise ConnectionError("transient")
        return {"id": "bot-id"}

    adapter = MattermostAdapter(
        MattermostCredentials(
            webhook_token=TOKEN, bot_token="mm-bot", base_url=BASE_URL,
            public_base_url=PUBLIC_BASE_URL,
        ),
        _config(), http_post=_Recorder(), http_get=_flaky_get)

    assert adapter._bot_user_id() == "", "the fault answers empty, not raise"
    assert adapter._bot_user_id() == "bot-id", (
        "the retry must succeed — the failure was never cached")
    assert calls["n"] == 2


def test_a_failed_username_lookup_is_not_cached() -> None:
    """One transient `/users/ids` fault must not pin every unresolved id as
    a permanent miss (review v35, glm#1 / kimi#1 / qwen#3 / codex#7).

    The mention cache and the bot-identity cache are the same family — a
    transient platform lookup failure degrades the ONE render, never the
    process lifetime. Caching the fault as a miss would leave the raw
    26-character id in every later board, ack and spent-prompt rewrite until
    a restart; the failure answers raw ids for THIS render and is retried on
    the next (the same policy `_bot_user_id` applies to `/users/me`).
    """
    known = "3mgxxc116bddzk55bxy49yw75e"
    transport = _Recorder()
    board = ViewIntent(
        kind="board", audience=Audience.PUBLIC, channel_id="c_table",
        recipient_id=None, text=f"Turn: {known}", actions=(), game_version=1)

    def _flaky_post(url: str, token: str, payload: dict | list,
                    http_method: str = "POST") -> dict | list:
        transport.calls.append((url, token, payload))
        transport.methods.append(http_method)
        if url.endswith("/users/ids"):
            if len([u for u, _t, _p in transport.calls
                    if u.endswith("/users/ids")]) == 1:
                raise ConnectionError("transient")
            return [{"id": known, "username": "alice"}]
        return {"id": "post-1"}

    adapter = MattermostAdapter(
        MattermostCredentials(webhook_token=TOKEN, bot_token="mm-bot",
                              base_url=BASE_URL,
                              public_base_url=PUBLIC_BASE_URL),
        _config(), http_post=_flaky_post, http_get=_bot_identity)

    adapter.deliver(board)
    first = [p for url, _t, p in transport.calls
             if url == f"{BASE_URL}/api/v4/posts"][0]["message"]
    assert known in first, (
        "the faulted render degrades to the raw id, never a lost board")

    adapter.deliver(board)
    second = [p for url, _t, p in transport.calls
              if url == f"{BASE_URL}/api/v4/posts"][1]["message"]
    assert "@alice" in second, (
        "the retry must succeed — the fault was never cached as a miss")
    assert known not in second


def test_an_id_less_direct_channel_reply_is_refused_not_posted_into() -> None:
    """A success-shaped `/channels/direct` body with no `id` is a failed DM
    open, not a usable channel (review v35, glm#2 / kimi#2 / qwen#4 / codex#8).

    The post into a DM is keyed by `channel_id`; an id-less body would send
    the prompt to None — a guaranteed-refused platform call that only then
    reports the failure. The refusal belongs at the platform-response
    boundary, so the caller takes the ephemeral fallback directly and no
    `channel_id: null` post is ever attempted.
    """
    transport = _Recorder()

    def _id_less_open(url: str, token: str, payload: dict | list,
                      http_method: str = "POST") -> dict:
        transport.calls.append((url, token, payload))
        transport.methods.append(http_method)
        if url.endswith("/channels/direct"):
            # Success-shaped (2xx, no error key) but naming no channel.
            return {"status_code": 201, "message": "created"}
        if url.endswith("/ephemeral"):
            return {"id": "ephemeral-post-1", "status_code": 201}
        return {"id": "post-1"}

    adapter = MattermostAdapter(
        MattermostCredentials(webhook_token=TOKEN, bot_token="mm-bot",
                              base_url=BASE_URL,
                              public_base_url=PUBLIC_BASE_URL),
        _config(), http_post=_id_less_open, http_get=_bot_identity)

    hand = ViewIntent(kind="send_private", audience=Audience.PRIVATE,
                      channel_id="c_table", recipient_id="u_player",
                      text="your hand: 3x rank 4", actions=(),
                      game_version=1)
    result = adapter.deliver(hand)

    assert result.delivered is True, (
        f"the id-less open must fall back, not lose the message; got {result!r}")
    urls = [url for url, _t, _p in transport.calls]
    assert urls == [f"{BASE_URL}/api/v4/channels/direct",
                    f"{BASE_URL}/api/v4/posts/ephemeral"], (
        f"expected open DM (id-less) -> ephemeral; got {urls!r}")
    assert all(u != f"{BASE_URL}/api/v4/posts" for u in urls), (
        "no post may be attempted against a channel id the reply never named")


def test_an_id_less_post_reply_fails_closed_to_the_ephemeral_fallback() -> None:
    """A success-shaped `/api/v4/posts` body with no `id` is a failed post,
    not a delivered prompt with a null ref (review v37, kimi#3 / qwen#2 /
    codex F36-03).

    The prompt row and the in-place board key on the post id; a
    `delivered=True` with `message_ref=None` would silently skip both saves
    while the caller believed the delivery recorded. The refusal belongs at
    the platform-response boundary — the same style as the id-less
    direct-channel guard — so the DM post fails closed and the ephemeral
    fallback still lands the text.
    """
    transport = _Recorder()

    def _id_less_post(url: str, token: str, payload: dict | list,
                      http_method: str = "POST") -> dict:
        transport.calls.append((url, token, payload))
        transport.methods.append(http_method)
        if url.endswith("/channels/direct"):
            return {"id": DM_CHANNEL_ID}
        if url.endswith("/posts"):
            # Success-shaped (2xx, no error key) but naming no post.
            return {"status_code": 201, "message": "post created"}
        return {"id": "ephemeral-post-1"}

    adapter = MattermostAdapter(
        MattermostCredentials(webhook_token=TOKEN, bot_token="mm-bot",
                              base_url=BASE_URL,
                              public_base_url=PUBLIC_BASE_URL),
        _config(), http_post=_id_less_post, http_get=_bot_identity)

    prompt = ViewIntent(kind="prompt_with_actions",
                        audience=Audience.PRIVATE, channel_id="c_table",
                        recipient_id="u_player",
                        text="your move", actions=("play", "pass"),
                        game_version=1)
    result = adapter.deliver(prompt)

    urls = [url for url, _t, _p in transport.calls]
    assert urls == [f"{BASE_URL}/api/v4/channels/direct",
                    f"{BASE_URL}/api/v4/posts",
                    f"{BASE_URL}/api/v4/posts/ephemeral"], (
        f"expected open DM, refused post, ephemeral fallback; got {urls!r}")
    assert result.delivered is True, (
        f"the fallback must land the text; got {result!r}")
    assert result.message_ref is None, (
        f"no ref may be recorded for an id-less post; got {result!r}")


def test_a_slack_shaped_ts_reply_is_not_a_mattermost_post_id() -> None:
    """A `ts`-only reply on this adapter is a failed delivery, not a usable
    ref (review v37, kimi#3 / qwen#2 / codex F36-03).

    `ts` is Slack's field. Recording it as a Mattermost post id buys a rewrite
    PUT to a post that can never exist, so the adapter refuses the reply
    outright — exercised through `rewrite_spent_prompt`, the same `_call` leg
    the in-place board update rides.
    """
    transport = _Recorder()

    def _ts_only(url: str, token: str, payload: dict | list,
                 http_method: str = "POST") -> dict:
        transport.calls.append((url, token, payload))
        transport.methods.append(http_method)
        return {"ok": True, "ts": "170.100"}

    adapter = MattermostAdapter(
        MattermostCredentials(webhook_token=TOKEN, bot_token="mm-bot",
                              base_url=BASE_URL,
                              public_base_url=PUBLIC_BASE_URL),
        _config(), http_post=_ts_only, http_get=_bot_identity)

    result = adapter.rewrite_spent_prompt("mm-post-1", "you played 3x rank 4")

    assert result.delivered is False, (
        f"a Slack-shaped reply must fail closed on this adapter; got {result!r}")
    assert result.message_ref is None, "no Slack token may be recorded as a ref"
    assert "no Mattermost post id" in (result.error or ""), (
        f"the refusal must name the boundary it fired at; got {result.error!r}")


def test_an_id_less_update_reply_cannot_clobber_the_stored_board_ref() -> None:
    """An id-less PUT reply is a failed update, so no ref flows to the board
    row (review v37, kimi#3 / qwen#2 / codex F36-03, cell c).

    The caller records a board ref only on `delivered=True`; failing the
    update closed is what keeps a non-conformant reply from replacing a good
    stored ref with a null one.
    """
    transport = _Recorder()

    def _id_less_put(url: str, token: str, payload: dict | list,
                     http_method: str = "POST") -> dict:
        transport.calls.append((url, token, payload))
        transport.methods.append(http_method)
        return {"status": "ok"}

    adapter = MattermostAdapter(
        MattermostCredentials(webhook_token=TOKEN, bot_token="mm-bot",
                              base_url=BASE_URL,
                              public_base_url=PUBLIC_BASE_URL),
        _config(), http_post=_id_less_put, http_get=_bot_identity)

    result = adapter.rewrite_spent_prompt("mm-board-1", "round 2")

    assert result.delivered is False, (
        f"an id-less update must fail closed; got {result!r}")
    assert result.message_ref is None, (
        "a failed update must offer no ref the caller could store")
    assert transport.methods == ["PUT"], "the update leg is a PUT"


def test_a_cold_cache_ack_resolves_mentions_with_a_bounded_lookup() -> None:
    """The status regression, at the adapter seam that owns it.

    `acknowledge` used to resolve mentions cache-only: an id no delivered
    surface had yet resolved stayed raw in the ack — so the first `status`
    after every deploy (every restart builds a fresh adapter and empties the
    cache) printed 26-character ids at the player while the board named
    them. Reported from a live game.

    The ack now performs the same `/users/ids` lookup `deliver` does, under
    the short `_ACK_LOOKUP_BUDGET_SECONDS` budget, so the synchronous
    response deadline stays bounded. A WARM cache still costs no call at all
    — that is the review v35 codex#5 property, kept for the common path.
    """
    known = "3mgxxc116bddzk55bxy49yw75e"
    transport = _Recorder()

    def _post(url: str, token: str, payload: dict | list,
              http_method: str = "POST") -> dict | list:
        transport.calls.append((url, token, payload))
        transport.methods.append(http_method)
        if url.endswith("/users/ids"):
            return [{"id": known, "username": "alice"}]
        return {"id": "post-1"}

    adapter = MattermostAdapter(
        MattermostCredentials(webhook_token=TOKEN, bot_token="mm-bot",
                              base_url=BASE_URL,
                              public_base_url=PUBLIC_BASE_URL),
        _config(), http_post=_post, http_get=_bot_identity)

    first = json.loads(adapter.acknowledge(
        _request(_slash_body()), f"Still waiting on {known}."))
    assert "@alice" in first["text"], (
        f"a cold-cache ack must resolve the id through a bounded lookup; "
        f"got {first['text']!r}")
    assert known not in first["text"], (
        "the raw id must not survive alongside the resolved mention")
    lookups = [url for url, _token, _payload in transport.calls
               if url.endswith("/users/ids")]
    assert len(lookups) == 1, (
        f"exactly one lookup resolves a cold cache; got {lookups!r}")

    # The warm cache costs nothing: the second ack names the player with no
    # further platform call.
    second = json.loads(adapter.acknowledge(
        _request(_slash_body()), f"Still waiting on {known}."))
    assert "@alice" in second["text"]
    lookups = [url for url, _token, _payload in transport.calls
               if url.endswith("/users/ids")]
    assert len(lookups) == 1, (
        "an id resolved by the first ack must not be looked up again")


def test_a_slow_username_lookup_does_not_hold_the_ack_past_its_budget(
        monkeypatch: pytest.MonkeyPatch) -> None:
    """A budget, not hope, bounds the ack's lookup.

    A `/users/ids` round trip that stalls past the budget must not hold the
    synchronous response: the ack returns on time with the id still raw —
    the same degraded shape a transport fault produces on the delivery side —
    and the lookup worker that keeps running warms the cache, so the NEXT
    ack names the player.
    """
    from dalmuti4.adapters import mattermost as mm_mod

    known = "3mgxxc116bddzk55bxy49yw75e"
    budget = 0.2
    monkeypatch.setattr(mm_mod, "_ACK_LOOKUP_BUDGET_SECONDS", budget)

    def _post(url: str, token: str, payload: dict | list,
              http_method: str = "POST") -> dict | list:
        if url.endswith("/users/ids"):
            time.sleep(1.0)
            return [{"id": known, "username": "alice"}]
        return {"id": "post-1"}

    adapter = MattermostAdapter(
        MattermostCredentials(webhook_token=TOKEN, bot_token="mm-bot",
                              base_url=BASE_URL,
                              public_base_url=PUBLIC_BASE_URL),
        _config(), http_post=_post, http_get=_bot_identity)

    start = time.monotonic()
    first = json.loads(adapter.acknowledge(
        _request(_slash_body()), f"Turn: {known}."))
    elapsed = time.monotonic() - start
    assert elapsed < budget + 0.5, (
        f"a stalled lookup must release the ack at the budget, not ride it "
        f"to completion; took {elapsed:.2f}s for a {budget:.2f}s budget")
    assert known in first["text"], (
        "an id the lookup could not resolve in budget degrades to the raw "
        "form for this ONE ack — the transport-fault shape, never a block")

    # The abandoned-in-flight lookup still lands: the worker finishes, warms
    # the cache, and the next ack resolves without another call.
    deadline = time.monotonic() + 5.0
    second = json.loads(adapter.acknowledge(
        _request(_slash_body()), f"Turn: {known}."))
    while "@alice" not in second["text"] and time.monotonic() < deadline:
        time.sleep(0.05)
        second = json.loads(adapter.acknowledge(
            _request(_slash_body()), f"Turn: {known}."))
    assert "@alice" in second["text"], (
        "once the in-flight lookup lands, the next ack must name the player")


def test_the_action_ack_quotes_the_remembered_post_with_no_platform_call() -> None:
    """The ACTION-shape ack performs NO platform call either (review v35,
    codex#5 action cell).

    The pressed post's text is remembered at the moment this adapter posted
    it, so quoting it in the ack costs no `/posts/{id}` GET — the ack body is
    the platform's response deadline for every shape, not just the slash one.
    """
    transport = _Recorder()
    gets: list[str] = []

    def _recording_get(url: str, token: str) -> dict:
        gets.append(url)
        return {"id": "mm-bot"}

    adapter = MattermostAdapter(
        MattermostCredentials(webhook_token=TOKEN, bot_token="mm-bot",
                              base_url=BASE_URL, public_base_url=PUBLIC_BASE_URL),
        _config(), http_post=transport, http_get=_recording_get)
    adapter.deliver(ViewIntent(
        kind="board", audience=Audience.PUBLIC, channel_id="c_table",
        recipient_id=None, text="▶️ Your turn — choose your play:",
        actions=(), game_version=1))
    posts_before = len(transport.calls)

    body = json.loads(adapter.acknowledge(
        _json_request(_action_callback(post_id="post-created-1")),
        "✅ You played `6`."))

    assert len(transport.calls) == posts_before and gets == [], (
        "quoting the pressed post must cost no POST and no GET")
    assert body["update"]["props"]["attachments"] == [
        {"text": "▶️ Your turn — choose your play:\n✅ You played `6`."}], (
        f"the quote comes from the delivery this process made; got {body!r}")


def test_the_action_ack_for_an_unremembered_post_stays_off_the_wire() -> None:
    """A post this process never wrote — pressed after a restart or on another
    replica — is a cache miss. The ack still answers in zero platform calls,
    carrying the outcome alone rather than spending the response deadline on
    a read."""
    transport = _Recorder()
    gets: list[str] = []

    def _recording_get(url: str, token: str) -> dict:
        gets.append(url)
        return {"id": "mm-bot"}

    adapter = MattermostAdapter(
        MattermostCredentials(webhook_token=TOKEN, bot_token="mm-bot",
                              base_url=BASE_URL, public_base_url=PUBLIC_BASE_URL),
        _config(), http_post=transport, http_get=_recording_get)

    body = json.loads(adapter.acknowledge(
        _json_request(_action_callback(post_id="post-from-another-replica")),
        "✅ You played `6`."))

    assert transport.calls == [] and gets == [], (
        "a miss answers from memory, never the wire")
    assert body["update"]["props"]["attachments"] == [
        {"text": "✅ You played `6`."}], body


def test_an_undecided_action_ack_answers_ephemeral_text_alone() -> None:
    """An UNDECIDED action ack omits the `update` entirely — nothing
    committed, so the pressed post's controls are still live, and rewriting
    the post would clear the very buttons the player needs to retry with
    (review v36, qwen#1)."""
    transport = _Recorder()

    def _get(url: str, token: str) -> dict:
        return {"id": "mm-bot"}

    adapter = MattermostAdapter(
        MattermostCredentials(webhook_token=TOKEN, bot_token="mm-bot",
                              base_url=BASE_URL, public_base_url=PUBLIC_BASE_URL),
        _config(), http_post=transport, http_get=_get)
    outcome = ("a temporary problem prevented handling this command; "
               "please try again")

    body = json.loads(adapter.acknowledge(
        _json_request(_action_callback(post_id="post-created-1")),
        outcome, decided=False))

    assert "update" not in body, (
        f"an undecided ack must not rewrite the pressed post; got {body!r}")
    assert body["ephemeral_text"] == outcome, body


def test_a_commit_fault_inside_route_acks_without_retiring_the_prompt() -> None:
    """A CAUGHT datastore fault (the commit failing inside route(), answered
    as an ordinary transient Dispatch denial rather than a raise) must not
    retire the pressed post's controls: nothing committed and no receipt was
    consumed, so the player's retry is the button they just pressed — the
    plan-level pin through the real action path, mirroring the Slack one
    (review v37, codex F37-04; the v38 wave's Dispatch.transient flag)."""
    from dalmuti4 import commands as cmd_mod
    from dalmuti4.contracts import GameRecord, Variant
    from dalmuti4.http_api import plan

    class _CommitFaultRepo:
        config = _config()

        def upsert_installation(self, platform, workspace, ref):
            return None

        def find_event_receipt(self, platform, event_id):
            return None

        def load_by_channel(self, channel_id):
            return GameRecord(
                "g_table", 1, Variant.GREAT_DALMUTI, "active", {
                    "variant": "great-dalmuti",
                    "seats": ["u_real", "p1"],
                    "hands": {"0": {"3": 2}, "1": {"6": 1}},
                    "trick_state": "trick_open", "current_seat": 0,
                    "consecutive_passes": 0,
                    "seats_holding_cards": [0, 1], "last_seat_to_play": None,
                    "finish_order": [],
                    "pile": {"is_open": True, "rank": 0, "count": 0,
                             "played_by_seat": -1},
                })

        def commit_turn(self, record, expected_version, receipt,
                        audit_events, deadline=None, play=None, retire_board=False):
            raise RuntimeError("datastore down")

    prior = cmd_mod._repository
    cmd_mod.bind_repository(_CommitFaultRepo())  # type: ignore[arg-type]
    try:
        adapter = _adapter(_Recorder())
        payload = _signed_action_callback(game_version=1, game_id="g_table")
        payload["channel_id"] = "c_table"
        result = plan(_json_request(payload), _config(),
                      {"mattermost": adapter}, "POST", "/mattermost/actions")
        ack = json.loads(result.response.body)
    finally:
        cmd_mod.bind_repository(prior)

    assert "update" not in ack, (
        f"a transient commit denial decided nothing and must not rewrite "
        f"the pressed post; got {ack!r}")
    assert "please try again" in ack["ephemeral_text"], ack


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
    from dalmuti4.adapters import mattermost as mm_mod

    monkeypatch.setattr(mm_mod, "_HTTP_TIMEOUT_SECONDS", 0.4)
    with raw_http_server(mode) as url:
        started = time.monotonic()
        try:
            outcome = mm_mod._default_http_post(url, "", {"x": 1})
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
                and (outcome.get("ok") or outcome.get("id"))), (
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
                and (outcome.get("ok") or outcome.get("id"))), (
        f"a trickling body must fail the exchange, got {outcome!r}")
    assert elapsed < 1.2, (
        f"the whole exchange dies at the total deadline: {elapsed:.2f}s")




def test_the_get_transport_dies_at_the_total_deadline_too(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The identity lookup rides the same bounded exchange as the posts —
    pinned against the real socket server, not left to indirect coverage:
    a server that never answers the status line must fail the GET inside
    the total bound."""
    import sys
    from pathlib import Path

    sys.path.insert(0, str(Path(__file__).resolve().parent / "support"))
    from raw_http_server import raw_http_server
    from dalmuti4.adapters import mattermost as mm_mod

    monkeypatch.setattr(mm_mod, "_HTTP_TIMEOUT_SECONDS", 0.4)
    with raw_http_server("stall_headers") as url:
        started = time.monotonic()
        try:
            outcome = mm_mod._default_http_get(url, "")
        except Exception as exc:
            outcome = exc
        elapsed = time.monotonic() - started
    assert outcome == {} or isinstance(outcome, TimeoutError), (
        "a stalled status line must fail the GET — empty on a partial parse, "
        f"TimeoutError when the join fires first; got {outcome!r}")
    assert elapsed < 1.2, (
        f"the GET dies at the total deadline: {elapsed:.2f}s")

def test_a_signed_nonnumeric_version_claim_is_refused_not_downgraded() -> None:
    """A validly-signed context whose `v` is not numeric can only come from a
    renderer bug or a hand-built context — verify refuses it closed rather
    than coercing the freshness claim away downstream (codex F48-03: a
    persistent action must carry a numeric signed version into route)."""
    adapter = _adapter()
    payload = _signed_action_callback(game_version="abc")  # type: ignore[arg-type]
    assert not adapter.verify(_json_request(payload)), (
        "a signed nonnumeric v refuses; it must not reach route as None")
    numeric = _signed_action_callback(game_version=1)
    assert adapter.verify(_json_request(numeric)), "a numeric v still verifies"

def test_a_lone_surrogate_action_signature_is_refused_not_raised() -> None:
    """A JSON string can carry a lone surrogate; encoding it for the digest
    compare raises UnicodeEncodeError. verify's never-raise contract means the
    callback is refused, not crashed (codex v43 #3). The form path cannot
    deliver the shape — parse_qs decodes with errors="replace" — so the JSON
    action path is the cell."""
    adapter = _adapter()
    body = json.dumps({"user_id": "u1", "channel_id": "c1", "post_id": "p1",
                       "context": {"action": "play", "value": "3:2",
                                   "id": "play:3:2", "ch": "c1", "v": "1",
                                   "g": "g1", "sig": "\ud800"}}).encode()
    assert adapter.verify(InboundRequest(
        platform="mattermost", headers={"Content-Type": "application/json"},
        body=body, received_at="2026-07-23T00:00:00Z")) is False


def test_a_blackholed_connect_fails_inside_the_total_deadline(
        monkeypatch: pytest.MonkeyPatch) -> None:
    """The connect phase sits inside the total bound (codex v44 V44-01)."""
    from dalmuti4.adapters import mattermost as mm_mod

    monkeypatch.setattr(mm_mod, "_HTTP_TIMEOUT_SECONDS", 0.4)
    started = time.monotonic()
    try:
        outcome = mm_mod._default_http_post("http://10.255.255.1:9/", "",
                                            {"x": 1}, "POST")
    except Exception as exc:
        outcome = exc
    elapsed = time.monotonic() - started
    assert not (isinstance(outcome, dict) and outcome.get("id")), (
        f"a blackholed connect must fail the exchange, got {outcome!r}")
    assert elapsed < 1.2, f"connect fails inside the total bound: {elapsed:.2f}s"


def test_a_slow_dns_resolution_fails_inside_the_total_deadline(
        monkeypatch: pytest.MonkeyPatch) -> None:
    """getaddrinfo carries no timeout knob; only the worker-join bounds it —
    the discriminating pin for the mechanism (kimi v44 #1). The sleep
    simulates the slow resolver at the stdlib seam."""
    import socket as socket_mod

    from dalmuti4.adapters import mattermost as mm_mod

    real_getaddrinfo = socket_mod.getaddrinfo

    def _slow(*a, **kw):
        time.sleep(2.0)
        return real_getaddrinfo(*a, **kw)

    monkeypatch.setattr(mm_mod, "_HTTP_TIMEOUT_SECONDS", 0.4)
    monkeypatch.setattr(socket_mod, "getaddrinfo", _slow)
    started = time.monotonic()
    try:
        outcome = mm_mod._default_http_post("http://127.0.0.1:9/", "",
                                            {"x": 1}, "POST")
    except Exception as exc:
        outcome = exc
    elapsed = time.monotonic() - started
    assert not (isinstance(outcome, dict) and outcome.get("id")), (
        f"a slow resolver must fail the exchange, got {outcome!r}")
    assert elapsed < 1.2, (
        f"the caller is freed at the bound even mid-DNS: {elapsed:.2f}s")


def test_a_tls_handshake_stall_fails_inside_the_total_deadline(
        monkeypatch: pytest.MonkeyPatch) -> None:
    """A peer that accepts TCP but never speaks TLS parks the handshake —
    the shape the socket watchdog could not wake (codex v44 V44-01). The op
    timeout and the join budget coincide under the patch; the mechanism's
    discriminating pin is the DNS one above."""
    import sys
    from pathlib import Path

    sys.path.insert(0, str(Path(__file__).resolve().parent / "support"))
    from raw_http_server import raw_http_server
    from dalmuti4.adapters import mattermost as mm_mod

    monkeypatch.setattr(mm_mod, "_HTTP_TIMEOUT_SECONDS", 0.4)
    with raw_http_server("silent_tcp") as url:
        started = time.monotonic()
        try:
            outcome = mm_mod._default_http_post("https" + url[len("http"):],
                                                "", {"x": 1}, "POST")
        except Exception as exc:
            outcome = exc
        elapsed = time.monotonic() - started
    assert not (isinstance(outcome, dict) and outcome.get("id")), (
        f"a stalled handshake must fail the exchange, got {outcome!r}")
    assert elapsed < 1.2, f"handshake fails inside the total bound: {elapsed:.2f}s"


def test_a_trailing_token_after_the_game_is_refused_in_words() -> None:
    """play 12 12 ace351 1 misorders the wilds token after the game — kept
    for a refusal instead of silently dropped, the tax grammar's discipline."""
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
    from dalmuti4.adapters import mattermost as mod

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
    from dalmuti4.adapters import mattermost as mm_mod

    received: list[bytes] = []
    real = _socket.getaddrinfo

    def _slow(*args: object, **kwargs: object) -> object:
        time.sleep(0.6)
        return real(*args, **kwargs)

    with raw_http_server("record_request", sink=received) as url:
        monkeypatch.setattr(_socket, "getaddrinfo", _slow)
        monkeypatch.setattr(mm_mod, "_HTTP_TIMEOUT_SECONDS", 0.3)
        with pytest.raises(TimeoutError):
            mm_mod._default_http_post(url, "tok", {"x": 1})
        time.sleep(1.0)  # room for the abandoned worker to resume pre-fix
    assert received == [], (
        f"no request may reach the platform after the caller left: "
        f"{received!r}")
