"""Emitted Mattermost attachments conform to the documented action schema.

# oft: test -> req~q.compatibility~1

The mirror of `tests/test_slack_block_kit_schema.py`, which has existed for
exactly this failure mode on the other platform. Its docstring names the class
precisely: "an emitted value that is structurally legal Python and structurally
ILLEGAL Block Kit ... silently, because every test in this repository injects a
fake transport and so never reaches Slack's validator." Every word of that is
true of Mattermost, and Mattermost — the primary deployment target — never got
the file. That is the Slack-first asymmetry surviving in the one place the
parity work did not look.

`tests/test_gate_dom_adapter_mattermost.py` pins the dicts the adapter
currently emits, which catches a regression against today's output. It cannot
catch a payload that is legal Python and illegal Mattermost, because it
compares the output to itself.

So this file encodes the DOCUMENTATION, not the current output. That choice is
what made it useful on its first run: it opened red on two separate rules, one
of which nobody had named.

It remains a PROXY, on exactly the terms the Slack file states: this is
Mattermost's interactive-message reference transcribed by hand, not
Mattermost's own validator. Only a real post against a real server confirms
these buttons render — and until that happens no test here can promise it.

Two kinds of rule live below, and they are labelled, because conflating them
would let an invented "platform limit" masquerade as a documented one:

  - PLATFORM rules, from Mattermost's interactive-messages reference. These are
    quoted where the wording matters.
  - APPLICATION invariants, which are this codebase's own bounds (for instance
    `presentation.MAX_PROMPT_ACTIONS`). Mattermost documents no cap on action
    or attachment counts, so asserting one as a platform rule would be a
    fabrication; asserting it as ours is a true statement about our renderer.
"""

from __future__ import annotations

import re

import pytest

from dalmuti4 import presentation
from dalmuti4.adapters import mattermost as mm
from dalmuti4.contracts import AppConfig, Audience, ViewIntent

#: PLATFORM. Verbatim from Mattermost's interactive-messages reference: "id in
#: the actions array may only consist of letters and numbers, no other
#: characters are allowed."
ACTION_ID_CHARSET = re.compile(r"\A[A-Za-z0-9]+\Z")

#: PLATFORM. Each button carries its own callback endpoint in
#: `integration.url`; that is where Mattermost POSTs the click. There is no
#: server-wide "interactive actions request URL" setting to fall back on — the
#: analogue of Slack's single Interactivity Request URL does not exist here, so
#: a button without this key has nowhere to send the press.
ACTIONS_ROUTE_SUFFIX = "/mattermost/actions"

#: APPLICATION. `presentation` never emits more play buttons than this before
#: degrading to a rank picker, so an attachment carrying more means the
#: degradation stopped working.
MAX_ACTIONS_PER_ATTACHMENT = presentation.MAX_PROMPT_ACTIONS

#: PLATFORM. Mattermost's default `MaxPostSize`. A rendered board or prompt
#: longer than this is refused by the server outright.
MAX_POST_MESSAGE_CHARS = 16383

SECRET = "attachment-schema-signing-secret"
BASE_URL = "https://mattermost.schema.test"
PUBLIC_BASE_URL = "https://dalmuti.schema.test"


def _config() -> AppConfig:
    return AppConfig(
        database_url="postgresql://unused/none", port=8123,
        enabled_platforms=("mattermost",), reminder_interval_hours=24,
        stall_threshold_hours=48, lobby_expiry_days=7,
        scheduler_tick_seconds=300, mattermost_token=SECRET,
        mattermost_url=BASE_URL)


def _attachments(actions: tuple[str, ...],
                 audience: Audience = Audience.PRIVATE) -> list[dict]:
    """The attachments a real adapter would put on the wire for `actions`.

    Routed through the adapter's own `_build_call` rather than by calling the
    renderer directly, so the payload inspected here is the one the transport
    would have been handed — props attachment included. A helper that called
    the private renderer with hand-chosen arguments could pass while the
    assembled payload was wrong.
    """
    adapter = mm.MattermostAdapter(_credentials(), _config())
    intent = ViewIntent(
        kind="turn_prompt", audience=audience, channel_id="C_SCHEMA",
        recipient_id="U_SCHEMA" if audience is Audience.PRIVATE else None,
        text="Pile: open\nYour turn:", actions=actions, game_version=1,
        game_id="G_SCHEMA")
    _url, payload, _method = adapter._build_call(
        intent, audience is Audience.PRIVATE)
    post = payload.get("post", payload)
    return list((post.get("props") or {}).get("attachments") or [])


def _credentials() -> mm.MattermostCredentials:
    """Credentials with every field this adapter needs, by keyword.

    Built through a helper so the field set is stated once. `public_base_url`
    is OUR host — where a click comes back to — and is a different host from
    `base_url`, which is the Mattermost server we post to. Conflating those two
    is how the missing callback URL happened in the first place, so the fixture
    keeps them visibly distinct.
    """
    return mm.MattermostCredentials(
        webhook_token=SECRET, bot_token="schema-bot-token", base_url=BASE_URL,
        public_base_url=PUBLIC_BASE_URL)


def assert_valid_action(action: dict) -> None:
    """One action against Mattermost's documented rules."""
    assert action.get("type") == "button", (
        f"this adapter emits only buttons: {action}")

    action_id = action.get("id")
    assert isinstance(action_id, str) and action_id, (
        f"action.id must be a non-empty string: {action}")
    assert ACTION_ID_CHARSET.match(action_id), (
        f"action.id {action_id!r} carries characters Mattermost forbids. The "
        f"reference is explicit: 'id in the actions array may only consist of "
        f"letters and numbers, no other characters are allowed.' A colon- or "
        f"underscore-separated id is legal Python and illegal Mattermost, and "
        f"no fake transport in this repository would ever say so.")

    name = action.get("name")
    assert isinstance(name, str) and name, (
        f"action.name must be a non-empty string — it is the label a screen "
        f"reader announces (req~ux.accessibility~1): {action}")

    integration = action.get("integration")
    assert isinstance(integration, dict), (
        f"action.integration must be an object: {action}")

    url = integration.get("url")
    assert isinstance(url, str) and url, (
        f"action.integration.url is missing or empty. Mattermost has no "
        f"server-wide interactive-actions endpoint — unlike Slack's single "
        f"Interactivity Request URL, EACH button carries its own callback "
        f"URL, and that is the only address the click is POSTed to. Without "
        f"it the button has nowhere to send the press and "
        f"/mattermost/actions is never reached in production: {action}")
    assert url.startswith(("http://", "https://")), (
        f"action.integration.url must be absolute so the click reaches this "
        f"deployment rather than the Mattermost server itself; got {url!r}")
    assert url.endswith(ACTIONS_ROUTE_SUFFIX), (
        f"action.integration.url must target the actions route "
        f"{ACTIONS_ROUTE_SUFFIX!r}; got {url!r}")

    context = integration.get("context")
    assert isinstance(context, dict) and context, (
        f"action.integration.context must be a non-empty object — it is the "
        f"only field Mattermost keeps confidential and echoes back verbatim, "
        f"so it carries both the command and its signature: {action}")


def assert_valid_attachments(attachments: list[dict]) -> None:
    """A whole attachment list against the documented rules."""
    assert isinstance(attachments, list) and attachments, (
        "attachments must be a non-empty list")
    for attachment in attachments:
        assert isinstance(attachment, dict), (
            f"each attachment must be an object: {attachment}")
        text = attachment.get("text")
        assert isinstance(text, str) and text, (
            f"attachment.text must be a non-empty string: {attachment}")
        assert len(text) <= MAX_POST_MESSAGE_CHARS, (
            f"attachment.text exceeds Mattermost's MaxPostSize "
            f"({MAX_POST_MESSAGE_CHARS})")
        actions = attachment.get("actions")
        assert isinstance(actions, list) and actions, (
            f"attachment.actions must be a non-empty list: {attachment}")
        assert len(actions) <= MAX_ACTIONS_PER_ATTACHMENT, (
            f"this renderer degrades to a rank picker past "
            f"{MAX_ACTIONS_PER_ATTACHMENT} actions, so an attachment carrying "
            f"{len(actions)} means that degradation stopped working")
        ids = [a.get("id") for a in actions]
        assert len(ids) == len(set(ids)), (
            f"action ids are 'per post unique' by Mattermost's own wording, "
            f"and this adapter also derives a per-button idempotency key from "
            f"the id — duplicates collapse two clicks into one: {ids}")
        for action in actions:
            assert_valid_action(action)


@pytest.mark.parametrize("actions", [
    presentation.REVOLUTION_ACTIONS,
    ("pass",),
    ("play 5:2",),
    ("play 5:2:1",),
    ("pick 7",),
    ("play 5:2:1", "pick 7", "pass"),
])
def test_emitted_attachments_satisfy_the_documented_schema(actions) -> None:
    """Every action shape this adapter emits is schema-valid.

    `REVOLUTION_ACTIONS` leads for the same reason it leads in the Slack file:
    both of its members are bare verbs carrying underscores, which is the shape
    the id charset rule rejects.
    """
    assert_valid_attachments(_attachments(tuple(actions)))


@pytest.mark.parametrize("audience", [Audience.PRIVATE, Audience.PUBLIC])
def test_both_audiences_render_valid_attachments(audience) -> None:
    """PRIVATE renders valid attachments; PUBLIC is refused outright.

    This used to compare the two `_build_call` branches directly, on the
    theory that a callback URL added to one and not the other would leave
    half the buttons dead. That PUBLIC branch no longer exists to compare:
    `_actions_to_attachments` now refuses to mint a button for a public
    intent, because every button is signed per recipient and a public one —
    signed for nobody in particular — could never be verified. No renderer
    ever produced one anyway (`render_board` and `render_announcement` both
    pass `actions=()`), so the PUBLIC case now asserts THAT refusal instead
    of a schema no public payload can reach.
    """
    if audience is Audience.PUBLIC:
        with pytest.raises(ValueError, match="public intent"):
            _attachments(("play 5:2", "pass"), audience)
        return
    assert_valid_attachments(_attachments(("play 5:2", "pass"), audience))


def test_the_validator_rejects_a_missing_callback_url() -> None:
    """The validator actually catches the defect it exists for.

    A schema check that accepted everything would pass the sweep above
    silently, which is the same failure class the sweep exists to catch. This
    is the pre-fix adapter's output, hand-built: an `integration` carrying a
    `context` and no `url`.
    """
    pre_fix = [{"text": "Your turn:", "actions": [
        {"id": "play5x2", "name": "Play 5x2", "type": "button",
         "integration": {"context": {"action": "play", "value": "5:2"}}},
    ]}]
    with pytest.raises(AssertionError, match="integration.url is missing"):
        assert_valid_attachments(pre_fix)


def test_the_validator_rejects_a_non_alphanumeric_action_id() -> None:
    """The charset rule is real and checked.

    This is the pre-fix id format — `f"{verb}:{value}"` — which is what the
    renderer emitted for every play and pick button, and what a bare
    `declare_revolution` emitted for its underscore.
    """
    pre_fix = [{"text": "Your turn:", "actions": [
        {"id": "play:5:2", "name": "Play 5x2", "type": "button",
         "integration": {"url": f"{PUBLIC_BASE_URL}{ACTIONS_ROUTE_SUFFIX}",
                         "context": {"action": "play", "value": "5:2"}}},
    ]}]
    with pytest.raises(AssertionError, match="Mattermost forbids"):
        assert_valid_attachments(pre_fix)


def test_the_validator_rejects_a_relative_callback_url() -> None:
    """A relative URL is refused even though Mattermost 5.14+ accepts one.

    Mattermost resolves a relative `integration.url` against ITSELF, which is
    the wrong host: this service is deployed separately from the Mattermost
    server. A relative URL would therefore POST the click back into Mattermost
    and the game would never see it — a failure that looks exactly like the
    missing-url one from the user's side.
    """
    pre_fix = [{"text": "Your turn:", "actions": [
        {"id": "play5x2", "name": "Play 5x2", "type": "button",
         "integration": {"url": ACTIONS_ROUTE_SUFFIX,
                         "context": {"action": "play", "value": "5:2"}}},
    ]}]
    with pytest.raises(AssertionError, match="must be absolute"):
        assert_valid_attachments(pre_fix)


def test_the_callback_path_is_a_route_the_app_actually_serves() -> None:
    """The path buttons are sent to is one `http_api` declares.

    `MATTERMOST_ACTIONS_PATH` lives in the adapter (which owns its platform's
    paths, as `MATTERMOST_API_PATH` already does) while the route table lives
    in `http_api`, and neither imports the other. Nothing but this assertion
    stops the two from drifting apart — and a drift here is silent everywhere
    else: the buttons render, the route serves, and every click 404s.
    """
    from dalmuti4 import http_api

    served = {(route.method, route.path)
              for route in http_api.declared_routes()}
    assert ("POST", mm.MATTERMOST_ACTIONS_PATH) in served, (
        f"{mm.MATTERMOST_ACTIONS_PATH!r} is the address every rendered button "
        f"POSTs to, but no such POST route is declared; served routes are "
        f"{sorted(served)!r}")


def test_every_rendered_context_round_trips_through_the_parser() -> None:
    """The fields the signature covers are the fields the command derives from.

    Mattermost echoes `context` back verbatim and nothing else, so a rendered
    button is only playable if `_parse_context` can read what the renderer
    wrote. Asserted over the DELIVERED context rather than a hand-built one:
    the inverse pair is render->parse, and checking it against a synthesized
    context would exercise the parser twice and the renderer never.
    """
    tokens = ("play 5:2", "play 5:2:1", "pick 7", "pass",
              *presentation.REVOLUTION_ACTIONS)
    for attachment in _attachments(tokens[:MAX_ACTIONS_PER_ATTACHMENT]):
        for action in attachment["actions"]:
            context = action["integration"]["context"]
            verb, args = mm._parse_context(context)
            assert verb, f"{context!r} parsed to an empty verb"
            # The signature must cover exactly what the command is derived
            # from, or a scraped context could be edited and still verify.
            # "1" matches the `game_version=1` and "G_SCHEMA" matches the
            # `game_id="G_SCHEMA"` `_attachments` renders every intent with --
            # the same reason "U_SCHEMA"/"C_SCHEMA" are literals rather than
            # reads off `context`.
            expected = mm.sign_action_context(
                str(context["action"]), str(context["value"]),
                str(context["id"]), "U_SCHEMA", "C_SCHEMA", "1", "G_SCHEMA",
                SECRET)
            assert context[mm.ACTION_SIGNATURE_FIELD] == expected, (
                f"the delivered signature must be recomputable from the "
                f"delivered fields alone: {context!r}")
            assert set(args) <= {"rank", "count", "wilds"}, (
                f"{verb} parsed unexpected args {args!r}")
