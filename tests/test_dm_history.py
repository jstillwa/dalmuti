"""The DM is a game log: a press APPENDS its outcome, never destroys the turn.

A pressed prompt used to be rewritten to the bare ack, so the moment a player
acted, the message that told them what they were acting on — the pile, the
trick, the table, their own hand — was gone. The DM became a column of
four-word confirmations with no record of the game they belonged to.

One post per turn, and the post keeps everything: the delivered text
byte-for-byte, plus one outcome line, minus the buttons. Scrolling the DM then
replays the whole game from that seat's side.

The append is also what the live harness reads: it recovers the ack as the
DELTA between the post's current text and the text it first showed, so the
outcome markers below are load-bearing on both ends.

# oft: test -> req~ux.presentation~1
# oft: test -> req~dom.dalmuti4.adapter-slack~1
# oft: test -> req~dom.dalmuti4.adapter-mattermost~1
"""

from __future__ import annotations

import importlib.util
import json
import urllib.parse
from pathlib import Path

from dalmuti4 import http_api
from dalmuti4.adapters.mattermost import MattermostAdapter, MattermostCredentials
from dalmuti4.adapters.slack import SlackAdapter, SlackCredentials
from dalmuti4.contracts import AppConfig, Audience, InboundRequest, ViewIntent

_HARNESS = Path(__file__).resolve().parents[1] / "scripts" / "mm_demo_game.py"
_spec = importlib.util.spec_from_file_location("mm_demo_game", _HARNESS)
h = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(h)

#: One delivered prompt, in the shape the seam actually produces — the game
#: line `http_api.render_view` stamps on every private message included, since
#: the ack is recovered as the delta against exactly this text.
PROMPT = ("🃏 Game `ace351`\n"
          "▶️ Your turn — round 1 of 3\n"
          "🎯 Pile to beat: `7` — 1×rank 7, played by @d4\n"
          "🪑 Seats:\n1. @d1 (0 pts) — 8 cards\n2. you (0 pts) — 10 cards  ▶️ to act\n"
          "Your hand: `5 5 · 6`\nChoose your play:")
ACCEPTED = "✅ You played `6`. You have left `5 5`."
REFUSED = "🚫 denied: it is not your turn"


def _config() -> AppConfig:
    return AppConfig(
        database_url="postgresql://unused/none", port=8123,
        enabled_platforms=("slack", "mattermost"), reminder_interval_hours=24,
        stall_threshold_hours=48, lobby_expiry_days=7,
        scheduler_tick_seconds=300)


# --- Slack: the payload carries the message it is replacing ----------------


def _slack(body: bytes) -> InboundRequest:
    return InboundRequest(platform="slack", headers={}, body=body,
                          received_at="2026-08-17T00:00:00Z")


def _slack_interaction(text: str = PROMPT) -> bytes:
    payload = {
        "type": "block_actions", "user": {"id": "U_P"},
        "channel": {"id": "C_DM"}, "team": {"id": "T"},
        "trigger_id": "trig", "message": {"text": text},
        "actions": [{"action_id": "play", "value": "6:1"}],
    }
    return urllib.parse.urlencode({"payload": json.dumps(payload)}).encode()


def _slack_slash() -> bytes:
    return urllib.parse.urlencode({
        "command": "/dalmuti", "text": "pass", "user_id": "U_P",
        "channel_id": "C_DM", "team_id": "T", "trigger_id": "trig",
    }).encode()


def _slack_adapter() -> SlackAdapter:
    return SlackAdapter(SlackCredentials(signing_secret="s",
                                         bot_token="xoxb-test"), _config(),
                        http_post=lambda url, token, payload: {"ok": True})


def test_slack_appends_the_outcome_to_the_prompt_it_replaces() -> None:
    """Slack hands the original message back in the interaction payload, so the
    append costs no extra call — the whole prompt is already in hand."""
    body = json.loads(_slack_adapter().acknowledge(
        _slack(_slack_interaction()), ACCEPTED))

    assert body["text"] == f"{PROMPT}\n{ACCEPTED}", body
    assert body["replace_original"] is True, (
        f"the press must edit the prompt it was on, not post beside it; got "
        f"{body!r}")
    assert "blocks" not in body, (
        f"the spent prompt keeps its words and loses its controls — a button "
        f"for a turn that is over is a control that exists only to deny you; "
        f"got {body!r}")


def test_slack_appends_a_refusal_the_same_way() -> None:
    """A refused press consumed the player's click just as an accepted one
    did, so it owes the same record — and the prompt it refused is exactly the
    context needed to understand why."""
    body = json.loads(_slack_adapter().acknowledge(
        _slack(_slack_interaction()), REFUSED))

    assert body["text"] == f"{PROMPT}\n{REFUSED}", body


def test_slack_falls_back_to_the_bare_ack_with_no_message_to_append_to() -> None:
    """A slash command has no post to append to, and a payload without a
    message cannot be appended to either. Both answer with the outcome alone —
    today's shape — rather than failing the acknowledgement."""
    slash = json.loads(_slack_adapter().acknowledge(_slack(_slack_slash()),
                                                    ACCEPTED))
    messageless = json.loads(_slack_adapter().acknowledge(
        _slack(_slack_interaction(text="")), ACCEPTED))

    assert slash == {"response_type": "ephemeral", "text": ACCEPTED}, slash
    assert messageless["text"] == ACCEPTED, messageless


# --- Mattermost: the callback carries no text, so the post is remembered ---


class _Recorder:
    def __init__(self) -> None:
        self.gets: list[str] = []

    def get(self, url: str, token: str) -> dict:
        self.gets.append(url)
        return {}


def _mm_adapter(recorder: _Recorder) -> MattermostAdapter:
    return MattermostAdapter(
        MattermostCredentials(webhook_token="t", bot_token="b",
                              base_url="https://mm.test",
                              public_base_url="https://svc.test"),
        _config(), http_post=lambda *a, **k: {"id": "post-1"},
        http_get=recorder.get)


def _delivered(adapter: MattermostAdapter, text: str = PROMPT) -> None:
    """Deliver the prompt through the adapter, so the remembered-posts cache
    holds exactly what the platform now shows on `post-1`."""
    adapter.deliver(ViewIntent(
        kind="board", audience=Audience.PUBLIC, channel_id="c_table",
        recipient_id=None, text=text, actions=(), game_version=1))


def _mm_action(post_id: str = "post-1") -> InboundRequest:
    body = json.dumps({"user_id": "u", "channel_id": "c", "post_id": post_id,
                       "context": {"action": "play"}}).encode()
    return InboundRequest(platform="mattermost", headers={}, body=body,
                          received_at="2026-08-17T00:00:00Z")


def test_mattermost_appends_the_outcome_to_the_pressed_post() -> None:
    """Mattermost's action callback carries no message text at all — only the
    post id — so the adapter quotes the post from what it remembers of its own
    delivery, spending no platform call on the ack. Rebuilding the prompt from
    current state instead would describe the table AFTER the play, which is
    the one thing this record must not do."""
    recorder = _Recorder()
    adapter = _mm_adapter(recorder)
    _delivered(adapter)
    body = json.loads(adapter.acknowledge(_mm_action(), ACCEPTED))

    assert recorder.gets == [], (
        "the ack body is the platform's response deadline; quoting the post "
        "must cost no read of it")
    attachments = body["update"]["props"]["attachments"]
    assert attachments == [{"text": f"{PROMPT}\n{ACCEPTED}"}], (
        f"the prompt keeps its words and loses its actions; got {body!r}")
    assert body["update"]["message"] == "", (
        f"the words stay in the attachment they were delivered in, so the post "
        f"renders as it always did; got {body!r}")
    assert body["ephemeral_text"] == ACCEPTED, (
        f"the clicker still gets a note of their own outcome; got {body!r}")


def test_mattermost_appends_a_refusal_the_same_way() -> None:
    adapter = _mm_adapter(_Recorder())
    _delivered(adapter)
    body = json.loads(adapter.acknowledge(_mm_action(), REFUSED))

    assert body["update"]["props"]["attachments"] == [
        {"text": f"{PROMPT}\n{REFUSED}"}], body


def test_mattermost_reads_a_prompt_delivered_as_a_plain_message() -> None:
    """Not every post carries an attachment — a hand view is a plain message —
    so remembering reads `message` rather than losing the text."""
    adapter = _mm_adapter(_Recorder())
    _delivered(adapter, "Your hand: `5 5`")
    body = json.loads(adapter.acknowledge(_mm_action(), ACCEPTED))

    assert body["update"]["props"]["attachments"] == [
        {"text": f"Your hand: `5 5`\n{ACCEPTED}"}], body


def test_mattermost_degrades_to_the_bare_ack_when_the_post_cannot_be_read() -> None:
    """A post this process never wrote — one pressed after a restart or from
    another replica — is a cache miss. It must not cost the player their
    acknowledgement or a platform round trip, and must still retire the
    buttons: a prompt left clickable after its turn is worse than one left
    contextless."""
    recorder = _Recorder()
    body = json.loads(_mm_adapter(recorder).acknowledge(
        _mm_action("post-written-by-another-process"), ACCEPTED))

    assert recorder.gets == [], "a miss answers from memory, not the wire"
    assert body["ephemeral_text"] == ACCEPTED
    assert body["update"]["props"]["attachments"] == [{"text": ACCEPTED}], body


def test_a_mattermost_slash_command_is_unchanged() -> None:
    """A slash command edits no post; its ack is the ephemeral reply it always
    was."""
    form = urllib.parse.urlencode({"command": "/dalmuti", "text": "pass"})
    request = InboundRequest(platform="mattermost", headers={},
                             body=form.encode(),
                             received_at="2026-08-17T00:00:00Z")
    recorder = _Recorder()

    body = json.loads(_mm_adapter(recorder).acknowledge(request, ACCEPTED))

    assert body == {"response_type": "ephemeral", "text": ACCEPTED}
    assert recorder.gets == [], "a slash command re-reads no post"


# --- the markers, and who reads them ---------------------------------------


def test_the_outcome_line_marks_accepted_and_refused_apart() -> None:
    """One glance down the DM should separate the turns that landed from the
    ones that did not."""
    from dalmuti4.contracts import GameCommand

    command = GameCommand(game_id="", channel_id="C", actor_id="p0",
                          verb="pass", args={}, event_id="E",
                          platform="slack")

    assert http_api.outcome_line(command, None, None) == "✅ You passed."
    assert http_api.outcome_line(command, "denied: it is not your turn",
                                 None) == "🚫 denied: it is not your turn"


def test_help_is_a_document_not_an_outcome() -> None:
    """`help`'s whole answer IS its reply — a multi-line command table — so
    stamping an outcome marker on its first line would make a reference
    document look like the result of a turn."""
    from dalmuti4.contracts import GameCommand

    command = GameCommand(game_id="", channel_id="C", actor_id="p0",
                          verb="help", args={}, event_id="E",
                          platform="slack")

    assert not http_api.outcome_line(command, None, None).startswith("✅")


def test_the_harness_reads_the_ack_as_the_delta() -> None:
    """The press appends, so the ack is what the post gained. Classifying the
    WHOLE text would feed the prompt's own words to the classifier and land
    every accepted turn in "unknown"."""
    appended = f"{PROMPT}\n{ACCEPTED}"

    assert h.ack_of(appended, PROMPT) == "You played `6`. You have left `5 5`."
    assert h.classify_ack(h.ack_of(appended, PROMPT)) == "ok"
    assert h.ack_of(f"{PROMPT}\n{REFUSED}", PROMPT) == \
        "denied: it is not your turn"
    assert h.classify_ack(h.ack_of(f"{PROMPT}\n{REFUSED}", PROMPT)) == "refused"


def test_the_harness_still_reads_a_post_that_was_replaced_not_appended() -> None:
    """Two real cases, both needing the whole text: a game already in flight
    under the build that REPLACED the prompt, and a post the harness first saw
    only after its append (no prefix left to subtract)."""
    assert h.ack_of("You passed.", PROMPT) == "You passed."
    assert h.classify_ack(h.ack_of("You passed.", PROMPT)) == "ok"
    assert h.ack_of("You passed.", None) == "You passed."
    assert h.ack_of(f"{ACCEPTED}", None) == "You played `6`. You have left `5 5`."


def test_an_appended_post_still_carries_exactly_one_hand_render() -> None:
    """The appended post now holds both the PRE-play hand (in the prompt,
    stamped at the prompt's own create_at, which is when it was true) and the
    post-play remainder (in the ack, which is not a hand render at all). The
    conservation check reads the first and must not see the second."""
    appended = f"{PROMPT}\n{ACCEPTED}"

    assert h.HAND_RE.findall(appended) == ["5 5 · 6"], (
        f"exactly one hand render, and it is the prompt's; got "
        f"{h.HAND_RE.findall(appended)!r}")
    assert h.parse_hand(appended) == [5, 5, 6]
    assert h.HAND_EMPTY_RE.search(appended) is None


def test_the_appended_post_trips_no_error_detector() -> None:
    """The refusal wording rides into a post the harness scans for error text.
    It must keep reading as a refusal, not as a fault."""
    assert h.ERROR_TEXT.search(f"{PROMPT}\n{REFUSED}") is None


# --- one post per turn -----------------------------------------------------


def test_a_private_prompt_is_always_a_fresh_post() -> None:
    """The append is only safe because the NEXT turn never reuses the post it
    appended to. Private delivery never carries a message_ref on either
    platform, so every prompt is a new post and the DM grows into a log."""
    from dalmuti4.adapters import mattermost as mm
    from dalmuti4.adapters import slack as sl
    from dalmuti4.contracts import Audience, ViewIntent

    prompt = ViewIntent(kind="prompt_with_actions", audience=Audience.PRIVATE,
                        channel_id="C_DM", recipient_id="u", text=PROMPT,
                        actions=("pass",), game_version=3, message_ref="ignored")

    method, private = sl._method_for(prompt)
    assert (method, private) == ("chat.postEphemeral", True), (
        f"a private Slack intent posts anew even holding a ref; got {method!r}")

    adapter = _mm_adapter(_Recorder())
    url, _payload, verb = adapter._build_call(prompt, private=True)
    assert verb == "POST", (
        f"a private Mattermost intent posts anew even holding a ref, so no "
        f"turn ever overwrites the record of the one before it; got {verb!r}")
    assert url.endswith(mm.MATTERMOST_API_PATH) or "ephemeral" in url, url
