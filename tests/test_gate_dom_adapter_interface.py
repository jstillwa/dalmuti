"""Gate for dom.dalmuti4.adapter-interface.

Verify method: protocol conformance per adapter.

Parametrized over both platforms; both adapters are now shipped, so the "both
adapters" claim is exercised for real and cannot be quietly satisfied by Slack
alone.

# oft: test -> req~dom.dalmuti4.adapter-interface~1
"""

from __future__ import annotations

import pytest

from conftest import PLATFORMS
from dalmuti4.adapters.mattermost import MattermostAdapter, MattermostCredentials
from dalmuti4.adapters.protocol import (
    DeliveryResult,
    IntentKind,
    PlatformAdapter,
    registered_platforms,
    supported_intents,
)
from dalmuti4.adapters.slack import SlackAdapter, SlackCredentials
from dalmuti4.contracts import AppConfig, Audience, ViewIntent


def _config() -> AppConfig:
    return AppConfig(
        database_url="postgresql://unused/none",
        port=8123,
        enabled_platforms=("slack",),
        reminder_interval_hours=24,
        stall_threshold_hours=48,
        lobby_expiry_days=7,
        scheduler_tick_seconds=300,
        slack_signing_secret="test-secret",
        slack_bot_token="xoxb-test",
    )


def _ok_transport(url: str, token: str, payload: dict,
                  http_method: str = "POST") -> dict:
    # `http_method` is defaulted because this one fake serves BOTH adapters:
    # Slack's transport is always a POST and passes three arguments, while
    # Mattermost's carries the verb (POST to create a post, PUT to update the
    # in-place board) and passes four.
    #
    # Each platform's endpoints are answered in THAT platform's own shape: the
    # direct-channel open and every post create/update on the Mattermost leg
    # carry `id` (the field the adapter keys refs on), while the Slack leg
    # keeps its `ts` shape. A shared Slack shape here would let this gate
    # certify a delivery through a body production would never send.
    if url.endswith("/channels/direct"):
        return {"id": "mm-dm-channel-id"}
    if "/api/v4/" in url:
        return {"id": "mm-post-id", "status": "ok"}
    if "chat.postEphemeral" in url:
        # Slack's real ephemeral reply carries `message_ts`, not the durable
        # `ts` a posted message carries.
        return {"ok": True, "message_ts": "170.200"}
    return {"ok": True, "ts": "170.100"}


def _mm_get(url: str, token: str) -> dict:
    # Serving `/users/me` lets the conformance gate's PRIVATE intents take the
    # direct-DM path (D-020's primary) instead of falling through to the
    # ephemeral fallback: without a bot id the DM open fails and every private
    # conformance run pinned the fallback's shape.
    return {"id": "bot-id"}


def _adapter_for(platform: str, http_post=_ok_transport) -> PlatformAdapter:
    """Construct the adapter under test for a shipped platform."""
    if platform == "slack":
        return SlackAdapter(
            SlackCredentials(signing_secret="test-secret", bot_token="xoxb-test"),
            _config(),
            http_post=http_post,
        )
    if platform == "mattermost":
        return MattermostAdapter(
            MattermostCredentials(
                webhook_token="mm-token",
                bot_token="mm-bot",
                base_url="https://mm.example.test",
                public_base_url="https://dalmuti.example.test",
            ),
            _config(),
            http_post=http_post,
            http_get=_mm_get,
        )
    pytest.skip(f"{platform} adapter is not shipped")


def _intent_for(kind: IntentKind) -> ViewIntent:
    """A deliverable ViewIntent for each protocol intent kind.

    PROMPT_WITH_ACTIONS is PRIVATE here, not just SEND_PRIVATE: Mattermost's
    `_actions_to_attachments` now refuses to mint a button for a PUBLIC
    intent — every button is signed per recipient, so a public one, signed
    for nobody in particular, could never be verified — and no production
    renderer ever builds one that way (`render_board` and
    `render_announcement` both pass `actions=()`). A conformance fixture that
    paired PROMPT_WITH_ACTIONS with PUBLIC would be asserting a shape
    production cannot deliver.
    """
    private = kind in (IntentKind.SEND_PRIVATE, IntentKind.PROMPT_WITH_ACTIONS)
    actions = ("play", "pass") if kind is IntentKind.PROMPT_WITH_ACTIONS else ()
    return ViewIntent(
        kind=kind.value,
        audience=Audience.PRIVATE if private else Audience.PUBLIC,
        channel_id="C_TABLE",
        recipient_id="U_PLAYER" if private else None,
        text=f"intent {kind.value}",
        actions=actions,
        game_version=1,
    )


@pytest.mark.parametrize("platform", PLATFORMS)
def test_both_adapters_satisfy_the_protocol(platform: object) -> None:
    """Each shipped adapter implements every protocol member; a missing
    member fails here rather than at runtime.
    """
    adapter = _adapter_for(str(platform))
    # runtime_checkable structural conformance: every protocol method is present.
    assert isinstance(adapter, PlatformAdapter)
    for member in ("verify", "to_command", "deliver", "acknowledge"):
        assert callable(getattr(adapter, member))

    # The enumerations both adapters are held to include this platform and cover
    # every intent kind.
    assert str(platform) in registered_platforms()
    assert set(supported_intents()) == set(IntentKind)


@pytest.mark.parametrize("platform", PLATFORMS)
def test_every_intent_kind_is_handled_by_every_adapter(platform: object) -> None:
    """The (adapter, intent) product is covered; an unsupported combination
    must use the documented fallback and report it.
    """
    adapter = _adapter_for(str(platform))
    for kind in supported_intents():
        result = adapter.deliver(_intent_for(kind))
        # Handled explicitly: a real result, never a silent no-op or exception.
        assert isinstance(result, DeliveryResult)
        assert result.delivered is True
        # Whether the platform expressed it natively or via the documented
        # fallback, the outcome is reported, never dropped.
        assert isinstance(result.fallback_used, bool)


def test_the_shared_fake_answers_each_platform_in_its_own_post_shape() -> None:
    """The conformance transport's Mattermost post endpoints carry `id` —
    the field the adapter keys refs on — and the Slack leg keeps `ts`
    (review v37, kimi#3 / qwen#2 / codex F36-03, gate half).

    A shared Slack shape here would let the every-intent gate certify a
    Mattermost delivery through a body production would never send — the
    mask the id-less post-ref gap shipped behind.
    """
    mm_post = _ok_transport("https://mm.example.test/api/v4/posts",
                            "t", {"channel_id": "c"})
    assert mm_post.get("id"), (
        f"the Mattermost post reply must carry id; got {mm_post!r}")
    mm_update = _ok_transport(
        "https://mm.example.test/api/v4/posts/mm-1", "t", {}, "PUT")
    assert mm_update.get("id"), (
        f"the Mattermost update reply must carry id; got {mm_update!r}")
    slack_post = _ok_transport("https://slack.com/api/chat.postMessage",
                               "t", {"channel": "c"})
    assert slack_post.get("ts"), (
        f"the Slack reply keeps its own shape; got {slack_post!r}")


def test_undeliverable_intent_reports_failure_rather_than_dropping() -> None:
    """An intent that cannot be delivered returns delivered=False; it is
    never silently discarded.
    """

    def _failing_transport(url: str, token: str, payload: dict,
                           http_method: str = "POST") -> dict:
        return {"ok": False, "error": "channel_not_found"}

    adapter = _adapter_for("slack", http_post=_failing_transport)
    result = adapter.deliver(_intent_for(IntentKind.POST_PUBLIC))
    assert isinstance(result, DeliveryResult)
    assert result.delivered is False
    assert result.error == "channel_not_found"

    # A private intent with no recipient likewise reports failure instead of
    # falling through to a public channel.
    withheld = adapter.deliver(
        ViewIntent(
            kind=IntentKind.SEND_PRIVATE.value,
            audience=Audience.PRIVATE,
            channel_id="C_TABLE",
            recipient_id=None,
            text="secret hand",
            actions=(),
            game_version=1,
        )
    )
    assert withheld.delivered is False


@pytest.mark.parametrize("platform", PLATFORMS)
def test_is_interaction_separates_a_button_press_from_a_typed_command(
    platform: object,
) -> None:
    """The caller deciding whether a turn owes a prompt rewrite reads this
    member rather than re-deriving each platform's body shapes in http_api.
    """
    from dalmuti4.contracts import InboundRequest

    adapter = _adapter_for(str(platform))
    if str(platform) == "slack":
        slash = InboundRequest(
            "slack", {}, b"text=play+5+1&user_id=U1&channel_id=C1", "t"
        )
        action = InboundRequest(
            "slack", {}, b"payload=%7B%22type%22%3A%22block_actions%22%7D", "t"
        )
    else:
        slash = InboundRequest(
            "mattermost",
            {},
            b"token=t&text=play+5+1&user_id=U1&channel_id=C1&trigger_id=tr",
            "t",
        )
        action = InboundRequest("mattermost", {}, b'{"post_id": "p1"}', "t")
    assert adapter.is_interaction(slash) is False
    assert adapter.is_interaction(action) is True


def test_mattermost_rewrites_a_spent_prompt_by_ref() -> None:
    """The in-place retirement a button press gets via the interaction
    `update` field, taken for a TYPED play: one PUT to the post, the prompt's
    own text plus the outcome in a no-actions attachment.
    """
    calls: list[dict] = []

    def _recording_transport(
        url: str, token: str, payload: dict, http_method: str = "POST"
    ) -> dict:
        calls.append({"url": url, "payload": payload, "method": http_method})
        return {"id": "post-1"}

    adapter = _adapter_for("mattermost", http_post=_recording_transport)
    result = adapter.rewrite_spent_prompt("post-1", "prompt words\n✅ outcome")
    assert result.delivered is True
    assert len(calls) == 1
    assert calls[0]["method"] == "PUT"
    assert calls[0]["url"].endswith("/api/v4/posts/post-1")
    attachment = calls[0]["payload"]["props"]["attachments"][0]
    assert attachment["text"] == "prompt words\n✅ outcome"
    # No `actions` key: the spent prompt's controls are cleared, exactly the
    # retirement `acknowledge`'s `update` performs for a press.
    assert "actions" not in attachment


def test_slack_reports_no_rewritable_prompt() -> None:
    """Slack prompts are ephemeral (D-026) and cannot be updated by ref; the
    member reports the no-op rather than raising, and the caller's durable DM
    outcome line carries the record."""
    adapter = _adapter_for("slack")
    result = adapter.rewrite_spent_prompt("170.100", "any text")
    assert isinstance(result, DeliveryResult)
    assert result.delivered is False


def test_platform_delivery_orders_are_epoch_seconds_on_both_platforms() -> None:
    """The ordering token must hold ONE scale — epoch seconds — because the
    fallback stamp (a local seconds clock) compares against it in the same
    row family: Mattermost's ms `create_at` is divided down, Slack's `ts` is
    parsed as-is (review v25, qwen V25-01)."""
    calls: list[dict] = []

    def _record(url: str, token: str, payload: dict,
                http_method: str = "POST") -> dict:
        calls.append(payload)
        if "mattermost" in str(url) or url.startswith("https://mm"):
            return {"id": "post-1", "create_at": 1787364590123}
        return {"ok": True, "ts": "1787364590.123456"}

    from dalmuti4.contracts import Audience, ViewIntent

    mm = _adapter_for("mattermost", http_post=_record)
    result = mm.deliver(ViewIntent(
        kind="post_public", audience=Audience.PUBLIC, channel_id="C",
        recipient_id=None, text="board", actions=(), game_version=1))
    assert abs(result.delivered_order - 1787364590.123) < 1e-6, (
        result.delivered_order)

    slack = _adapter_for("slack", http_post=_record)
    result = slack.deliver(ViewIntent(
        kind="post_public", audience=Audience.PUBLIC, channel_id="C",
        recipient_id=None, text="board", actions=(), game_version=1))
    assert abs(result.delivered_order - 1787364590.123456) < 1e-9, (
        result.delivered_order)
