"""A real authenticated request, through the adapter `build_app` itself built.

# oft: test -> req~ops.deployment~1
# oft: test -> req~sec.authn~1

Every other test in this repository builds its own adapter. That is the blind
spot two shipped defects hid in, and closing it is what this file is for.

The two halves never met. The real-entrypoint gates (`test_gate_rt_build.py`,
`test_gate_rt_disposability.py`, `test_gate_ops_deployment.py`) spawn
`python -m dalmuti4` through the real `build_app` — and then only probe
`/healthz`; the one POST among them is a deliberately half-sent body used to
park a handler thread, which asserts nothing about the response and reaches no
adapter at all. Every test that sends a *complete* request constructs the
adapter itself. `support/socket_harness.serving`'s own docstring is precise
about which side of the line it is on: the App is built "the way `build_app`
wires one" — the way, not by.

So `build_app` could construct a third object neither half ever saw, and did:
it passed `config.mattermost_token` as BOTH `webhook_token` and `bot_token`,
while every test constructed `MattermostCredentials(webhook_token=TOKEN,
bot_token="mm-bot")` — modelling the two-token reality correctly and asserting
nothing about what production produces. In Mattermost those are different
credentials: the slash-command token authenticates requests coming IN, and a
bot access token authorizes REST calls going OUT. One value cannot be both. Set
the slash token and every outbound post 401s; set the bot token and every
inbound slash command 401s.

The assertion that catches it is the second one below — that the outbound call
carried the OUTBOUND credential. It passed for Slack, which has had two config
vars all along, and failed for Mattermost, which is why it is written
symmetrically over both platforms rather than for the one that was broken.

DB lane by necessity, not by preference: `build_app` applies migrations and
opens the pool before it returns, so there is no way to construct the real
composition root without a real database. Marked `@DB` accordingly — and the
lane count is checked, because a composition-root gate that silently skips
reads as coverage while providing none.
"""

from __future__ import annotations

import contextlib
import os
import sys
from collections.abc import Iterator
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent / "support"))
from http_support import slack_request, slash_body  # noqa: E402

DB = pytest.mark.skipif(
    not os.environ.get("DATABASE_URL"),
    reason="build_app applies migrations and connects a real pool before it "
           "returns, so the real composition root cannot be built without a "
           "real database (D-002)",
)

#: The credential each platform authenticates INBOUND requests with.
INBOUND_CREDENTIAL = {
    "slack": "composition-root-slack-signing-secret",
    "mattermost": "composition-root-mm-slash-token",
}

#: The credential each platform authorizes OUTBOUND API calls with. Distinct
#: from the inbound one by construction — that distinctness is the whole
#: subject of `test_the_built_adapter_sends_the_outbound_credential`, and a
#: fixture that reused one value for both could not state it.
OUTBOUND_CREDENTIAL = {
    "slack": "xoxb-composition-root-slack-bot",
    "mattermost": "composition-root-mm-bot-token",
}

#: Where an authenticated slash command enters, per platform.
COMMAND_PATH = {
    "slack": "/slack/commands",
    "mattermost": "/mattermost/commands",
}

#: Every variable `load_config` reads, cleared before each scenario so the DB
#: lane's own exported SLACK_*/DATABASE_URL cannot decide which branch runs.
#: The same list `test_gate_rt_config` keeps, plus the two this plan adds.
_CONFIG_ENV_VARS = (
    "DATABASE_URL", "PORT", "ENABLED_PLATFORMS", "REMINDER_INTERVAL_HOURS",
    "STALL_THRESHOLD_HOURS", "TAXATION_REMINDER_INTERVAL_HOURS",
    "TAXATION_STALL_THRESHOLD_HOURS", "LOBBY_EXPIRY_DAYS",
    "SCHEDULER_TICK_SECONDS", "SLACK_SIGNING_SECRET", "SLACK_BOT_TOKEN",
    "MATTERMOST_TOKEN", "MATTERMOST_BOT_TOKEN", "MATTERMOST_URL",
    "PUBLIC_BASE_URL", "DALMUTI_DETERMINISTIC_SEED", "DALMUTI_TEST_MODE",
)


def _environment(platform: str, database_url: str) -> dict[str, str]:
    """The environment a deployment of `platform` actually sets.

    Written as environment variables and fed through `load_config` rather than
    hand-constructing an `AppConfig`, because the wiring under test spans BOTH
    steps: which env var reaches which config field, and which config field
    reaches which credential slot. An `AppConfig` built by hand here would skip
    the first half and could not catch a var that is read into the wrong field
    — or, as with `MATTERMOST_BOT_TOKEN` before this plan, not read at all.
    """
    env = {
        "DATABASE_URL": database_url,
        "PORT": "8123",
        "ENABLED_PLATFORMS": platform,
    }
    if platform == "slack":
        env["SLACK_SIGNING_SECRET"] = INBOUND_CREDENTIAL["slack"]
        env["SLACK_BOT_TOKEN"] = OUTBOUND_CREDENTIAL["slack"]
    else:
        env["MATTERMOST_TOKEN"] = INBOUND_CREDENTIAL["mattermost"]
        env["MATTERMOST_BOT_TOKEN"] = OUTBOUND_CREDENTIAL["mattermost"]
        env["MATTERMOST_URL"] = "https://mattermost.composition.test"
        env["PUBLIC_BASE_URL"] = "https://dalmuti.composition.test"
    return env


@contextlib.contextmanager
def _composition_root(monkeypatch: pytest.MonkeyPatch, database_url: str,
                      platform: str, sent: list[dict]) -> Iterator[object]:
    """The real `App`, from the real `load_config` and the real `build_app`.

    The outbound transport is replaced at each adapter module's
    `_default_http_post` attribute — the fallback an adapter binds in its own
    `__init__` — rather than passed in, because `build_app` constructs its
    adapters with no `http_post` argument at all. Injecting one here would
    substitute the very construction call this file exists to observe.

    The pool `build_app` opens is closed on the way out. It is a SECOND pool
    against the database the `postgres` fixture is already holding, so leaving
    it open would leak a connection per test.
    """
    from dalmuti4 import app as app_module
    from dalmuti4.adapters import mattermost as mattermost_module
    from dalmuti4.adapters import slack as slack_module

    for name in _CONFIG_ENV_VARS:
        monkeypatch.delenv(name, raising=False)
    for name, value in _environment(platform, database_url).items():
        monkeypatch.setenv(name, value)

    def _record(url: str, token: str, payload: dict,
                http_method: str = "POST") -> dict:
        sent.append({"url": url, "token": token, "payload": payload,
                     "method": http_method})
        if url.endswith("/auth.test"):
            # A fake Slack has to answer `auth.test`, because the real app calls
            # it at boot to learn which workspace its configured token serves.
            # Without an answer the config-token fallback is fail-closed (it
            # serves no known workspace), and a fake that models Slack as
            # refusing to say would be modelling an outage, not Slack.
            return {"ok": True, "team_id": "T_ROOT"}
        # Both platforms' `_call` read an id off a successful reply: Slack's
        # `ts`, Mattermost's `id`. Returning both keeps this one recorder
        # usable for either without pretending to be a platform-specific fake.
        return {"ok": True, "ts": "1700000000.000100", "id": "post-1"}

    monkeypatch.setattr(
        slack_module, "_default_http_post",
        lambda url, token, payload: _record(url, token, payload))
    monkeypatch.setattr(mattermost_module, "_default_http_post", _record)

    app = app_module.build_app(app_module.load_config())
    try:
        yield app
    finally:
        with contextlib.suppress(Exception):
            app.repository.close()


def _slash_request(platform: str, text: str, user: str, channel: str,
                   nonce: int):
    """One authenticated slash command, in the platform's own shape.

    Authenticated the way the platform really does it, so the acceptance
    assertion means something: Slack over an HMAC signature of the raw body,
    Mattermost by the shared slash token carried in the form. Both are
    computed from `INBOUND_CREDENTIAL`, never from whatever the adapter happens
    to hold — a test that signed with the adapter's own credential would accept
    either wiring and prove nothing.

    `nonce` varies `trigger_id`, which both adapters mix into the derived
    idempotency key. Two commands sharing one would derive the same event id
    and `commands.route`'s receipt check would replay the first instead of
    applying the second — silently, and with no view to deliver.
    """
    from dalmuti4.contracts import InboundRequest

    fields = dict(text=text, user_id=user, channel_id=channel,
                  team_id="T_ROOT", trigger_id=f"trig-{nonce}")
    if platform == "slack":
        return slack_request(slash_body(**fields),
                             secret=INBOUND_CREDENTIAL["slack"])
    return InboundRequest(
        platform="mattermost",
        headers={"content-type": "application/x-www-form-urlencoded"},
        body=slash_body(token=INBOUND_CREDENTIAL["mattermost"],
                        post_id="", **fields),
        received_at="2026-08-03T00:00:00Z",
    )


@DB
@pytest.mark.parametrize("platform", ["slack", "mattermost"])
def test_the_built_adapter_accepts_a_real_authenticated_command(
        postgres, monkeypatch: pytest.MonkeyPatch, platform: str) -> None:
    """A genuine platform request authenticates against `build_app`'s adapter.

    The half that fails when the INBOUND credential is wired wrong. It passes
    today for both platforms and is here as the other side of the vice: a fix
    that made the outbound assertion below pass by feeding the bot token into
    `webhook_token` would 401 here, so neither credential can be quietly
    satisfied at the other's expense.
    """
    from dalmuti4 import http_api

    channel = f"C_ROOT_{platform.upper()}"
    sent: list[dict] = []
    with _composition_root(monkeypatch, postgres.config.database_url,
                           platform, sent) as app:
        app.repository.upsert_installation(platform, "T_ROOT", "ref")
        response = http_api.handle(
            _slash_request(platform, "create great-dalmuti", "U_ROOT",
                           channel, 1),
            app.config, app.adapters, "POST", COMMAND_PATH[platform])

        assert response.status != 401, (
            f"a correctly-signed {platform} command was refused by the adapter "
            f"build_app constructed. Every test that sends a complete request "
            f"builds its own adapter, so this is the only place a mismatch "
            f"between the two is visible; got {response.body!r}")
        assert response.status == 200, (
            f"expected the command to be acknowledged, got {response.status} "
            f"with body {response.body!r}")


@DB
@pytest.mark.parametrize("platform", ["slack", "mattermost"])
def test_the_built_adapter_sends_the_outbound_credential(
        postgres, monkeypatch: pytest.MonkeyPatch, platform: str) -> None:
    """The outbound call carries the OUTBOUND credential, not the inbound one.

    This is the assertion the file exists for, and the one that was red for
    Mattermost: `build_app` passed `config.mattermost_token` as both
    `webhook_token` and `bot_token`, so every REST call went out bearing the
    slash-command token and Mattermost would have answered 401 to all of them —
    no prompts, no board, no hands. Slack passed unchanged throughout, which is
    exactly why the check is parameterized over both: the asymmetry between the
    platforms IS the defect, and a Mattermost-only test would have read as a
    Mattermost quirk rather than as parity that had been lost.

    Asserted over the token every recorded call actually carried, not over the
    credential object, because a `MattermostCredentials` with two correct fields
    and a `_call` that sent the wrong one would satisfy the weaker check.
    """
    from dalmuti4 import http_api

    channel = f"C_ROOT_OUT_{platform.upper()}"
    sent: list[dict] = []
    with _composition_root(monkeypatch, postgres.config.database_url,
                           platform, sent) as app:
        app.repository.upsert_installation(platform, "T_ROOT", "ref")
        # `create` opens a lobby and emits NO view — the first thing worth
        # showing a channel is a roster, so the board arrives with the first
        # `join`. Both are driven here because the outbound call is the subject
        # and a create alone would give the recorder nothing to hold.
        #
        # `handle` (not `plan`) because it performs the outbound delivery
        # inline — the production path defers it until after the ack, which is
        # a latency ordering, not a different call.
        for nonce, (text, user) in enumerate(
                (("create great-dalmuti", "U_ROOT"), ("join", "U_GUEST"))):
            http_api.handle(
                _slash_request(platform, text, user, channel, nonce),
                app.config, app.adapters, "POST", COMMAND_PATH[platform])

    assert sent, (
        f"a create+join on {platform} must produce at least one outbound "
        f"platform call for this test to have anything to inspect; the "
        f"recorder saw none, so the assertion below would pass vacuously")
    tokens = {call["token"] for call in sent}
    assert tokens == {OUTBOUND_CREDENTIAL[platform]}, (
        f"{platform}'s outbound calls must all bear the OUTBOUND credential "
        f"({OUTBOUND_CREDENTIAL[platform]!r}). Got {sorted(tokens)!r}. If the "
        f"inbound credential ({INBOUND_CREDENTIAL[platform]!r}) appears here, "
        f"build_app is feeding one config value into both credential slots — "
        f"the real platform answers 401 to every outbound call in that state.")
    assert INBOUND_CREDENTIAL[platform] not in tokens, (
        "the inbound-verification credential must never leave this process on "
        "an outbound request")


def test_this_gate_runs_rather_than_skips() -> None:
    """The DB lane really executes the gates above.

    A composition-root gate that silently skips is worse than none: it reads as
    coverage on a count that never ran it. This is deliberately NOT `@DB`, so
    it executes in both lanes and states which one it is in — the pure lane
    records the skip honestly, the DB lane proves the marker did not
    accidentally exclude the very tests it guards.
    """
    if not os.environ.get("DATABASE_URL"):
        pytest.skip("pure lane: the composition-root gates are DB-only by "
                    "necessity and are asserted to RUN in the DB lane")
    assert not DB.args[0], (
        "DATABASE_URL is set, so the @DB marker must not be skipping the "
        "composition-root gates in this lane")
