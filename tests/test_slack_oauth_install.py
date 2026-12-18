"""Slack multi-workspace OAuth: the install routes, the state bind, the tokens.

The plan this pins is `.project/Plans/PLAN-2026-10-23-Dalmuti-Multi-Workspace-Slack-OAuth.md`
in the infra repo. One test per behaviour it enumerates in §4, numbered in the
test names so the two lists can be read side by side.

Where a test asserts "no outbound call", the injected exchange RAISES, so a
regression that calls out fails loudly instead of passing on a fake that returns
a plausible body.

Everything here drives the REAL `SlackInstallations` against a two-page fake
repository rather than a fake seam: the seam's whole job is the decisions
(which token, which state, which workspace), so a fake seam would test the
tests. The DB lane (`tests/test_slack_oauth_store.py`) then pins the same seam
against real SQL.
"""

from __future__ import annotations

import sys
import urllib.parse
from dataclasses import dataclass, field
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent / "support"))
from http_support import build_config  # noqa: E402

from dalmuti4 import http_api, slack_oauth  # noqa: E402
from dalmuti4.adapters.slack import SlackAdapter, SlackCredentials  # noqa: E402
from dalmuti4.contracts import (  # noqa: E402
    CONFIG_TOKEN_REF,
    OAUTH_TOKEN_REF,
    AppConfig,
)
from dalmuti4.contracts import (  # noqa: E402
    Audience,
    GameRecord,
    GameView,
    Surface,
    Variant,
)
from dalmuti4.store import Installation  # noqa: E402

TEAM = "T_WORKSPACE"
OTHER_TEAM = "T_OTHER"
STATE = "state-abc"


@dataclass
class FakeInstallRepo:
    """The store surface `SlackInstallations` uses, in memory.

    Two pages: the token seam and the state bind. Both are the real decisions —
    what a fake here must NOT do is decide anything, so every method is a
    literal transcription of the SQL in `store.py`.
    """

    installs: dict[str, Installation] = field(default_factory=dict)
    states: dict[str, float] = field(default_factory=dict)
    games: dict[str, str] = field(default_factory=dict)  # game_id -> workspace
    now: float = 1_000_000.0

    def _install(self, workspace_id: str) -> Installation | None:
        return self.installs.get(f"slack:{workspace_id}")

    def issue_slack_oauth_state(self, state: str, ttl_seconds: int) -> None:
        self.states = {k: v for k, v in self.states.items()
                       if v > self.now - ttl_seconds}
        self.states[state] = self.now

    def consume_slack_oauth_state(self, state: str, ttl_seconds: int) -> bool:
        stamp = self.states.get(state)
        if stamp is None or stamp <= self.now - ttl_seconds:
            return False
        del self.states[state]
        return True

    def save_slack_installation(self, workspace_id: str, bot_token: str,
                                bot_user_id: str | None) -> str:
        installation_id = f"slack:{workspace_id}"
        self.installs[installation_id] = Installation(
            installation_id=installation_id, platform="slack",
            workspace_id=workspace_id, bot_token_ref=OAUTH_TOKEN_REF,
            installed_at="2026-10-23T00:00:00Z", bot_token=bot_token,
            bot_user_id=bot_user_id, is_active=True)
        return installation_id

    def find_slack_installation(self, workspace_id: str) -> Installation | None:
        row = self._install(workspace_id)
        if row is None or not row.is_active or not row.bot_token:
            return None
        return row

    def installation_of_game(self, game_id: str) -> Installation | None:
        workspace_id = self.games.get(game_id)
        return None if workspace_id is None else self._install(workspace_id)

    def deactivate_slack_token(self, bot_token: str) -> int:
        changed = 0
        for key, row in list(self.installs.items()):
            if row.bot_token == bot_token:
                self.installs[key] = _with_active(row, False)
                changed += 1
        return changed

    def deactivate_slack_workspace(self, workspace_id: str) -> int:
        row = self._install(workspace_id)
        if row is None:
            return 0
        self.installs[row.installation_id] = _with_active(row, False)
        return 1


def _with_active(row: Installation, active: bool) -> Installation:
    return Installation(
        installation_id=row.installation_id, platform=row.platform,
        workspace_id=row.workspace_id, bot_token_ref=row.bot_token_ref,
        installed_at=row.installed_at, bot_token=row.bot_token,
        bot_user_id=row.bot_user_id, is_active=active)


def _config(**overrides: object) -> AppConfig:
    base = build_config()
    values = {
        "slack_client_id": "1234.5678",
        "slack_client_secret": "s3cret",
        "public_base_url": "https://dalmuti.example.test",
    }
    values.update(overrides)
    return AppConfig(**{**base.__dict__, **values})


def _seam(repo: FakeInstallRepo, *, own_team: str | None = TEAM,
          exchange: object = None, config: AppConfig | None = None,
          ) -> slack_oauth.SlackInstallations:
    def _refuse(_code: str) -> dict:
        raise AssertionError("no outbound exchange was expected here")

    return slack_oauth.SlackInstallations(
        repo, config if config is not None else _config(),
        exchange=exchange if exchange is not None else _refuse,  # type: ignore[arg-type]
        auth_test=lambda: own_team)


def _reset_public_rate() -> None:
    with slack_oauth._PUBLIC_RATE_LOCK:
        slack_oauth._PUBLIC_RATE_STATE.clear()


@pytest.fixture(autouse=True)
def fresh_public_budget() -> None:
    """Every test gets a full public-route budget.

    The limiter is module-level and counts per fixed wall-clock minute, so
    without this every test after the tenth against the same IP would be shed.
    """
    _reset_public_rate()
    yield
    _reset_public_rate()


def _get(installations: object, path: str,
         headers: dict[str, str] | None = None,
         client_ip: str = "203.0.113.9") -> http_api.HttpResponse | None:
    return slack_oauth.handle_get(path, slack_oauth.parse_query(path),
                                  headers or {}, client_ip, installations)


def _cookie(state: str = STATE) -> dict[str, str]:
    return {"cookie": f"slack-app-oauth-state={state}"}


def _redirect_path(**params: str) -> str:
    query = urllib.parse.urlencode(params)
    return f"{http_api.SLACK_OAUTH_REDIRECT_PATH}?{query}"


# --- 1. /slack/install ------------------------------------------------------


def test_install_answers_503_unconfigured_and_302_with_state_and_cookie() -> None:
    """Unconfigured is 503 (the method exists, the feature is not ready here);
    configured is a 302 carrying both the state row and the cookie."""
    repo = FakeInstallRepo()
    unconfigured = _seam(repo, config=_config(slack_client_id=None))
    response = _get(unconfigured, http_api.SLACK_INSTALL_PATH)
    assert response is not None and response.status == 503
    assert repo.states == {}, (
        "an unconfigured deployment must not mint a state it cannot complete")

    configured = _seam(repo)
    response = _get(configured, http_api.SLACK_INSTALL_PATH)
    assert response is not None and response.status == 302
    location = response.headers["Location"]
    assert location.startswith("https://slack.com/oauth/v2/authorize?")
    parsed = urllib.parse.parse_qs(urllib.parse.urlsplit(location).query)
    state = parsed["state"][0]
    assert parsed["client_id"] == ["1234.5678"]
    assert parsed["redirect_uri"] == [
        "https://dalmuti.example.test/slack/oauth_redirect"]
    assert parsed["scope"] == [",".join(slack_oauth.BOT_SCOPES)]
    assert f"slack-app-oauth-state={state}" in response.headers["Set-Cookie"]
    assert "Secure" in response.headers["Set-Cookie"]
    assert "HttpOnly" in response.headers["Set-Cookie"]
    assert repo.states == {state: repo.now}, (
        "the server-side half of the double bind must be recorded")


def test_install_scopes_match_the_app_manifest() -> None:
    """The authorize URL asks for exactly the scopes the manifest declares.

    A drift here is silent: Slack grants what it is asked for and the extra
    scope is simply never used (or the missing one makes a delivery fail at
    runtime). The manifest is the app's own declaration, so it is the authority.
    """
    import json

    manifest = json.loads(
        (Path(__file__).resolve().parent.parent / "slack-manifest.json")
        .read_text(encoding="utf-8"))
    assert sorted(manifest["oauth_config"]["scopes"]["bot"]) == sorted(
        slack_oauth.BOT_SCOPES)
    assert manifest["oauth_config"]["redirect_urls"] == [
        "https://dalmuti.example.com/slack/oauth_redirect"]


# --- 2. cancelled -----------------------------------------------------------


def test_a_cancelled_install_answers_200_and_consumes_the_state() -> None:
    """Slack sends `error=access_denied` when the user declines. That is a 200
    page, and the state is CONSUMED — a cancelled install must not leave a
    replayable state behind."""
    repo = FakeInstallRepo()
    seam = _seam(repo)
    _get(seam, http_api.SLACK_INSTALL_PATH)
    (state,) = tuple(repo.states)

    response = _get(seam, _redirect_path(error="access_denied", state=state),
                    _cookie(state))
    assert response is not None and response.status == 200
    assert repo.states == {}, "the state must be consumed by the cancellation"


# --- 3./4./9. the state bind ------------------------------------------------


def test_a_state_from_another_browser_cannot_complete_the_install() -> None:
    """The cookie double-submit: a state minted in the attacker's browser is
    not completable in the victim's, so the callback answers 400 and the
    exchange never runs."""
    repo = FakeInstallRepo()
    seam = _seam(repo)
    response = _get(seam, _redirect_path(code="c0de", state=STATE),
                    {"cookie": "slack-app-oauth-state=someone-elses"})
    assert response is not None and response.status == 400
    assert b"could not be verified" in response.body
    assert b"invalid_browser" in response.body
    assert repo.states == {}, (
        "a browser-mismatched state is not consumed: the legitimate browser "
        "may still complete the install it started")


def test_an_unknown_or_expired_state_is_refused_by_the_database_clock() -> None:
    """Expiry is judged by the SQL clock, and a state past it is simply not
    there — unknown and expired are the same answer, which is what makes a
    replayed state find nothing."""
    repo = FakeInstallRepo()
    seam = _seam(repo)
    seam.issue_state(STATE)
    # Ageed past the TTL, as a real backdated row would be.
    repo.states[STATE] = repo.now - slack_oauth.STATE_TTL_SECONDS - 1
    response = _get(seam, _redirect_path(code="c0de", state=STATE),
                    _cookie(STATE))
    assert response is not None and response.status == 400
    assert repo.states == {STATE: repo.now - slack_oauth.STATE_TTL_SECONDS - 1} or \
        repo.states == {}, "the expired row is refused either way"

    unknown = _get(seam, _redirect_path(code="c0de", state="never-issued"),
                   _cookie("never-issued"))
    assert unknown is not None and unknown.status == 400


def test_a_replayed_state_is_refused() -> None:
    """Single use: the second callback with the same state finds nothing."""
    repo = FakeInstallRepo()
    calls: list[str] = []

    def _exchange(code: str) -> dict:
        calls.append(code)
        return {"ok": True, "access_token": "xoxb-new", "bot_user_id": "U_BOT",
                "team": {"id": TEAM, "name": "Acme"}}

    seam = _seam(repo, exchange=_exchange)
    seam.issue_state(STATE)
    first = _get(seam, _redirect_path(code="c0de", state=STATE), _cookie(STATE))
    assert first is not None and first.status == 200
    second = _get(seam, _redirect_path(code="c0de", state=STATE), _cookie(STATE))
    assert second is not None and second.status == 400
    assert calls == ["c0de"], "the code is exchanged exactly once"


# --- 5. reinstall -----------------------------------------------------------


def test_a_reinstall_replaces_the_stored_token() -> None:
    """`ON CONFLICT DO UPDATE`: a second install for the same workspace
    overwrites the token instead of accumulating a second row."""
    repo = FakeInstallRepo()
    repo.installs[f"slack:{TEAM}"] = Installation(
        installation_id=f"slack:{TEAM}", platform="slack", workspace_id=TEAM,
        bot_token_ref=CONFIG_TOKEN_REF, installed_at="2026-01-01T00:00:00Z",
        bot_token="xoxb-old", bot_user_id=None, is_active=False)

    seam = _seam(repo, exchange=lambda _c: {
        "ok": True, "access_token": "xoxb-new", "bot_user_id": "U_BOT",
        "team": {"id": TEAM, "name": "Acme"}})
    seam.issue_state(STATE)
    response = _get(seam, _redirect_path(code="c0de", state=STATE), _cookie(STATE))
    assert response is not None and response.status == 200
    assert len(repo.installs) == 1, "a reinstall must not add a second row"
    row = repo.installs[f"slack:{TEAM}"]
    assert row.bot_token == "xoxb-new"
    assert row.bot_token_ref == OAUTH_TOKEN_REF
    assert row.is_active is True, "a reinstall clears the tombstone"


# --- 6. transport failure ---------------------------------------------------


def test_a_transport_failure_answers_502_consumes_the_state_and_says_restart() -> None:
    """A hung or broken Slack is a 502 with an instruction, never a raw 500 —
    and the state is gone, because a single-use code could not be retried
    anyway."""
    repo = FakeInstallRepo()

    def _boom(_code: str) -> dict:
        raise TimeoutError("the read operation timed out")

    seam = _seam(repo, exchange=_boom)
    seam.issue_state(STATE)
    response = _get(seam, _redirect_path(code="c0de", state=STATE), _cookie(STATE))
    assert response is not None and response.status == 502
    assert b"/slack/install" in response.body
    assert repo.states == {}, "the state is consumed before the exchange"


# --- 7. ok:false ------------------------------------------------------------


def test_an_ok_false_reply_is_a_400_with_no_row_and_a_logged_failure() -> None:
    """Slack's own refusal (an expired code, a wrong secret) answers 400, writes
    no installation, and logs Slack's error STRING — never the code or the
    secret."""
    from dalmuti4 import telemetry

    repo = FakeInstallRepo()
    seam = _seam(repo, exchange=lambda _c: {"ok": False,
                                            "error": "invalid_code"})
    seam.issue_state(STATE)
    events: list[tuple[str, dict]] = []
    prior = telemetry.log_event
    telemetry.log_event = lambda event, fields=None: events.append(
        (event, fields or {}))  # type: ignore[assignment]
    try:
        response = _get(seam, _redirect_path(code="c0de", state=STATE),
                        _cookie(STATE))
    finally:
        telemetry.log_event = prior

    assert response is not None and response.status == 400
    assert repo.installs == {}, "a refused install writes no row"
    assert ("slack.oauth_failed", {"error": "invalid_code"}) in events
    assert all("c0de" not in str(fields) and "s3cret" not in str(fields)
               for _event, fields in events), (
        "the failure log must carry neither the code nor the client secret")


# --- 8. success -------------------------------------------------------------


def test_a_successful_install_stores_the_nested_team_id_and_never_renders_the_token() -> None:
    """`oauth.v2.access` nests the workspace under `team`. The row is keyed on
    that nested id, and the confirmation page names the workspace without ever
    printing the token."""
    repo = FakeInstallRepo()
    seam = _seam(repo, exchange=lambda _c: {
        "ok": True, "access_token": "xoxb-secret-token", "bot_user_id": "U_BOT",
        "team": {"id": TEAM, "name": "Acme <script>"}})
    seam.issue_state(STATE)
    response = _get(seam, _redirect_path(code="c0de", state=STATE), _cookie(STATE))

    assert response is not None and response.status == 200
    row = repo.installs[f"slack:{TEAM}"]
    assert row.bot_token == "xoxb-secret-token"
    assert row.bot_user_id == "U_BOT"
    body = response.body.decode("utf-8")
    assert "xoxb-secret-token" not in body, "the token is never rendered"
    assert "Acme &lt;script&gt;" in body, (
        "the workspace name comes back from Slack and must be escaped")
    assert "<script>" not in body
    assert "/dalmuti create" in body


def test_a_top_level_team_id_alone_does_not_satisfy_the_parser() -> None:
    """`oauth.v2.access` has no top-level `team_id`. A body shaped that way is
    not an install this app can key on, so it is refused rather than stored
    under a workspace id that does not exist."""
    repo = FakeInstallRepo()
    seam = _seam(repo, exchange=lambda _c: {
        "ok": True, "access_token": "xoxb-t", "team_id": TEAM})
    seam.issue_state(STATE)
    response = _get(seam, _redirect_path(code="c0de", state=STATE), _cookie(STATE))
    assert response is not None and response.status == 400
    assert repo.installs == {}


def test_an_enterprise_install_is_refused_with_a_clear_message() -> None:
    """An org-wide install has no single workspace to post into. The callback
    refuses it cleanly rather than storing a token under no workspace."""
    repo = FakeInstallRepo()
    for reply in ({"ok": True, "access_token": "xoxb-t", "team": None,
                   "is_enterprise_install": True},
                  {"ok": True, "access_token": "xoxb-t", "team": {"id": None}}):
        seam = _seam(repo, exchange=lambda _c, reply=reply: reply)
        seam.issue_state(STATE)
        response = _get(seam, _redirect_path(code="c0de", state=STATE),
                        _cookie(STATE))
        assert response is not None and response.status == 400
        assert b"single workspace" in response.body
    assert repo.installs == {}


def test_a_rotating_token_response_is_refused_rather_than_stored() -> None:
    """`refresh_token`/`expires_in` in the reply means token rotation was turned
    on in the app's settings. Nothing here can refresh such a token, so it is
    refused — a configuration regression, not a token to keep."""
    repo = FakeInstallRepo()
    seam = _seam(repo, exchange=lambda _c: {
        "ok": True, "access_token": "xoxb-t", "refresh_token": "xoxe-r",
        "expires_in": 43200, "team": {"id": TEAM, "name": "Acme"}})
    seam.issue_state(STATE)
    response = _get(seam, _redirect_path(code="c0de", state=STATE), _cookie(STATE))
    assert response is not None and response.status == 400
    assert b"rotating" in response.body
    assert repo.installs == {}


def test_success_is_announced_with_the_workspace_id() -> None:
    """`slack.oauth_installed` carries the team id: without it an operator can
    see THAT an install happened but not WHOSE, which is the monitoring gap."""
    from dalmuti4 import telemetry

    repo = FakeInstallRepo()
    seam = _seam(repo, exchange=lambda _c: {
        "ok": True, "access_token": "xoxb-t", "bot_user_id": "U_BOT",
        "team": {"id": TEAM, "name": "Acme"}})
    seam.issue_state(STATE)
    events: list[tuple[str, dict]] = []
    prior = telemetry.log_event
    telemetry.log_event = lambda event, fields=None: events.append(
        (event, fields or {}))  # type: ignore[assignment]
    try:
        _get(seam, _redirect_path(code="c0de", state=STATE), _cookie(STATE))
    finally:
        telemetry.log_event = prior
    assert ("slack.oauth_installed", {"team_id": TEAM}) in events


# --- 10. scheduler resolution (the product risk) ---------------------------


def test_two_workspaces_each_post_with_their_own_token() -> None:
    """The scheduler's shape: two installations, two tokens. A delivery for a
    game in workspace A carries A's token and B's carries B's; a tombstoned
    installation's game resolves to NO token, so its delivery fails instead of
    posting into a workspace that uninstalled the app."""
    repo = FakeInstallRepo()
    repo.save_slack_installation(TEAM, "xoxb-team-a", "U_A")
    repo.save_slack_installation(OTHER_TEAM, "xoxb-team-b", "U_B")
    repo.games = {"GAME_A": TEAM, "GAME_B": OTHER_TEAM, "GAME_DEAD": "T_DEAD"}
    repo.save_slack_installation("T_DEAD", "xoxb-dead", None)
    repo.deactivate_slack_workspace("T_DEAD")

    seam = _seam(repo)
    assert seam.token_for_game("GAME_A") == "xoxb-team-a"
    assert seam.token_for_game("GAME_B") == "xoxb-team-b"
    assert seam.token_for_game("GAME_DEAD") is None, (
        "a tombstoned workspace's game resolves to no token, so the delivery "
        "fails rather than posting with a credential that is gone")
    assert seam.token_for_game("GAME_UNKNOWN") is None


def test_a_delivery_with_no_token_fails_loudly_and_calls_nothing_out() -> None:
    """The adapter's `_call` demands a token. A game whose workspace holds none
    reports `delivered=False` and performs NO outbound call, so a missing
    installation can never be mistaken for a successful post."""
    sent: list[dict] = []

    def _post(url: str, token: str, payload: dict) -> dict:
        sent.append({"url": url, "token": token})
        return {"ok": True, "ts": "1.1"}

    adapter = SlackAdapter(
        SlackCredentials(signing_secret="s", bot_token="xoxb-config"), _config(),
        http_post=_post, installations=_seam(FakeInstallRepo()))

    record = GameRecord(
        game_id="GAME_A", version=1, variant=Variant.GREAT_DALMUTI,
        status="active", state={"variant": "great-dalmuti", "seats": ["U_A"],
                                "hands": {"0": {"5": 1}}, "current_seat": 0,
                                "pile": {"is_open": True, "rank": 0,
                                         "count": 0, "played_by_seat": -1}})
    intent = http_api.render_view(
        GameView(game_id="GAME_A", game_version=1, audience_id="U_A",
                 surface=Surface.HAND), "C1", record)
    assert intent.audience is Audience.PRIVATE

    delivered = adapter.deliver(intent)
    assert delivered.delivered is False
    assert "no bot token" in str(delivered.error)
    assert sent == [], "no outbound call happens without a token"


# --- 11. fallback scoping ---------------------------------------------------


def test_the_config_token_answers_only_for_its_own_workspace() -> None:
    """A workspace with no row whose id is NOT the config token's team gets a
    "install Dalmuti here" answer, never the config token. The decision is the
    seam's, and it is what `http_api.plan`'s self-install branch obeys."""
    repo = FakeInstallRepo()
    seam = _seam(repo, own_team=TEAM)

    own = seam.decision(TEAM)
    assert own.installed is False
    assert own.token_ref == CONFIG_TOKEN_REF, (
        "the config token's own workspace still self-installs, as v1 did")

    foreign = seam.decision(OTHER_TEAM)
    assert foreign.installed is False
    assert foreign.token_ref is None, (
        "a foreign workspace must never be handed the config token: Slack "
        "refuses it, and the lost post reaches nobody")

    # An UNRESOLVABLE own team is treated as foreign — the fail-closed answer.
    unresolvable = _seam(FakeInstallRepo(), own_team=None).decision(TEAM)
    assert unresolvable.token_ref is None


def test_an_installed_workspace_is_left_alone_by_the_self_install() -> None:
    """A verified request from a workspace that already installed through OAuth
    writes nothing: relabelling its row as a config-token install would replace
    the token the workspace actually granted."""
    repo = FakeInstallRepo()
    repo.save_slack_installation(OTHER_TEAM, "xoxb-real", "U_B")
    decision = _seam(repo, own_team=TEAM).decision(OTHER_TEAM)
    assert decision.installed is True
    assert decision.token_ref is None


def test_the_token_seam_scopes_the_config_token_to_its_own_row() -> None:
    """`token_for_game`: a row with its own token uses it; a row with no token
    of its own falls back to the config token ONLY when it self-installed under
    the config reference."""
    repo = FakeInstallRepo()
    repo.games = {"GAME_MM": TEAM}
    repo.installs[f"slack:{TEAM}"] = Installation(
        installation_id=f"slack:{TEAM}", platform="mattermost",
        workspace_id=TEAM, bot_token_ref=CONFIG_TOKEN_REF,
        installed_at="2026-01-01T00:00:00Z", bot_token=None,
        is_active=True)
    seam = _seam(repo, config=_config(slack_bot_token="xoxb-config"))
    assert seam.token_for_game("GAME_MM") == "xoxb-config"

    # A row installed through OAuth always uses ITS OWN token.
    repo.save_slack_installation(TEAM, "xoxb-own", "U_A")
    assert seam.token_for_game("GAME_MM") == "xoxb-own"

    # And with no configured token, a tokenless row resolves to nothing.
    repo.installs[f"slack:{TEAM}"] = _with_token(repo.installs[f"slack:{TEAM}"],
                                                 None)
    bare = _seam(repo, config=_config(slack_bot_token=None))
    assert bare.token_for_game("GAME_MM") is None


def _with_token(row: Installation, token: str | None) -> Installation:
    return Installation(
        installation_id=row.installation_id, platform=row.platform,
        workspace_id=row.workspace_id, bot_token_ref=row.bot_token_ref,
        installed_at=row.installed_at, bot_token=token,
        bot_user_id=row.bot_user_id, is_active=row.is_active)


def test_a_foreign_workspace_is_told_to_install_rather_than_served() -> None:
    """Through the real `plan`: a verified command from a workspace the config
    token does not belong to is acknowledged with the install instruction and
    never routed — nothing is created for a workspace the app cannot post in."""
    from dalmuti4 import commands as commands_module

    repo = FakeInstallRepo()
    repo.games = {}
    seam = _seam(repo, own_team=TEAM)
    adapter = SlackAdapter(
        SlackCredentials(signing_secret="s", bot_token="xoxb-config"),
        _config(), http_post=lambda *a: {"ok": True, "ts": "1.1"},
        installations=seam)

    routed: list[object] = []
    prior_route, prior_repo = commands_module.route, commands_module._repository
    commands_module.route = lambda command: routed.append(command)  # type: ignore[assignment]
    commands_module.bind_repository(repo)  # type: ignore[arg-type]
    try:
        from http_support import slack_request, slash_body

        response = http_api.handle(
            slack_request(slash_body(text="create great-dalmuti",
                                     team_id=OTHER_TEAM), secret="s"),
            _config(), {"slack": adapter}, "POST", "/slack/commands")
    finally:
        commands_module.route = prior_route  # type: ignore[assignment]
        commands_module.bind_repository(prior_repo)  # type: ignore[arg-type]

    assert response.status == 200
    assert b"/slack/install" in response.body, (
        f"a foreign workspace is pointed at the install route; got "
        f"{response.body!r}")
    assert routed == [], "no dispatch for a workspace the app cannot post in"
    assert repo.installs == {}, "and no row invented for it either"


# --- 12. rate limit --------------------------------------------------------


def test_the_public_routes_are_rate_limited_per_client_ip() -> None:
    """N requests past the bound are shed with 429, and the shed request does no
    datastore work at all — the limit runs before the checkout, which is the
    whole point of it."""
    repo = FakeInstallRepo()
    seam = _seam(repo)
    for _ in range(slack_oauth.PUBLIC_REQUESTS_PER_MINUTE):
        response = _get(seam, http_api.SLACK_INSTALL_PATH, client_ip="198.51.100.7")
        assert response is not None and response.status == 302
    over = _get(seam, http_api.SLACK_INSTALL_PATH, client_ip="198.51.100.7")
    assert over is not None and over.status == 429
    assert over.headers["Retry-After"] == "60"

    # A different client is unaffected — the counter is per IP.
    other = _get(seam, http_api.SLACK_INSTALL_PATH, client_ip="198.51.100.8")
    assert other is not None and other.status == 302


def test_shedding_happens_before_any_state_is_minted() -> None:
    """A shed request must not mint a state: the limit is the first thing the
    route does, so a flood cannot grow the state table at all."""
    minted: list[str] = []

    class _CountingRepo(FakeInstallRepo):
        def issue_slack_oauth_state(self, state: str, ttl_seconds: int) -> None:
            minted.append(state)
            super().issue_slack_oauth_state(state, ttl_seconds)

    seam = _seam(_CountingRepo())
    for _ in range(slack_oauth.PUBLIC_REQUESTS_PER_MINUTE):
        _get(seam, http_api.SLACK_INSTALL_PATH, client_ip="192.0.2.5")
    before = len(minted)
    _get(seam, http_api.SLACK_INSTALL_PATH, client_ip="192.0.2.5")
    assert len(minted) == before, "a 429 must not mint a state"
    assert before == slack_oauth.PUBLIC_REQUESTS_PER_MINUTE


def test_the_state_table_does_not_grow_without_bound() -> None:
    """Aged rows are swept by the insert that mints the next state, so the table
    is capped at (install rate x 600s) with no cron — the DoS the unbounded
    table would have been."""
    repo = FakeInstallRepo()
    seam = _seam(repo)
    for index in range(3):
        repo.now = 1_000_000.0 + index * (slack_oauth.STATE_TTL_SECONDS + 1)
        _reset_public_rate()  # the rate limit is not the subject here
        _get(seam, http_api.SLACK_INSTALL_PATH, client_ip="192.0.2.6")
    assert len(repo.states) == 1, (
        f"only the live state survives an insert after the others aged out; "
        f"got {sorted(repo.states)}")


# --- 13. dead-token deactivation ------------------------------------------


def test_a_dead_token_tombstones_the_installation_and_stops_its_games() -> None:
    """Slack answering `account_inactive` marks the installation inactive, after
    which its games resolve to no token — so the scheduler stops retrying into a
    workspace that uninstalled the app."""
    repo = FakeInstallRepo()
    repo.save_slack_installation(TEAM, "xoxb-dead", "U_A")
    repo.games = {"GAME_A": TEAM}
    seam = _seam(repo)
    adapter = SlackAdapter(
        SlackCredentials(signing_secret="s", bot_token=""), _config(),
        http_post=lambda *a: {"ok": False, "error": "account_inactive"},
        installations=seam)

    assert seam.token_for_game("GAME_A") == "xoxb-dead"
    result = adapter.deliver(_a_private_hand("GAME_A"))
    assert result.delivered is False
    assert result.error == "account_inactive"

    assert repo.installs[f"slack:{TEAM}"].is_active is False, (
        "a dead token must tombstone its installation")
    assert seam.token_for_game("GAME_A") is None, (
        "and the next tick resolves no token for its games")


@pytest.mark.parametrize("error", sorted(
    {"invalid_auth", "account_inactive", "token_revoked"}))
def test_every_dead_token_verdict_tombstones(error: str) -> None:
    """The dead-token set is all three of Slack's verdicts, not just the one the
    docs scope to bot tokens: a token Slack refuses is dead whatever its kind."""
    repo = FakeInstallRepo()
    repo.save_slack_installation(TEAM, "xoxb-dead", "U_A")
    repo.games = {"GAME_A": TEAM}
    seam = _seam(repo)
    adapter = SlackAdapter(
        SlackCredentials(signing_secret="s", bot_token=""), _config(),
        http_post=lambda *a: {"ok": False, "error": error},
        installations=seam)
    adapter.deliver(_a_private_hand("GAME_A"))
    assert repo.installs[f"slack:{TEAM}"].is_active is False


def test_a_transient_error_does_not_tombstone() -> None:
    """A rate limit or a transport fault is NOT a dead token: tombstoning on one
    would silence a workspace whose next attempt would have succeeded."""
    repo = FakeInstallRepo()
    repo.save_slack_installation(TEAM, "xoxb-live", "U_A")
    repo.games = {"GAME_A": TEAM}
    seam = _seam(repo)
    adapter = SlackAdapter(
        SlackCredentials(signing_secret="s", bot_token=""), _config(),
        http_post=lambda *a: {"ok": False, "error": "ratelimited"},
        installations=seam)
    adapter.deliver(_a_private_hand("GAME_A"))
    assert repo.installs[f"slack:{TEAM}"].is_active is True
    assert seam.token_for_game("GAME_A") == "xoxb-live"


def test_a_dead_token_is_announced_for_the_operator() -> None:
    """`slack.token_dead` is the trace: the delivery failure alone would look
    like any other refused post."""
    from dalmuti4 import telemetry

    repo = FakeInstallRepo()
    repo.save_slack_installation(TEAM, "xoxb-dead", "U_A")
    repo.games = {"GAME_A": TEAM}
    seam = _seam(repo)
    adapter = SlackAdapter(
        SlackCredentials(signing_secret="s", bot_token=""), _config(),
        http_post=lambda *a: {"ok": False, "error": "token_revoked"},
        installations=seam)
    events: list[tuple[str, dict]] = []
    prior = telemetry.log_event
    telemetry.log_event = lambda event, fields=None: events.append(
        (event, fields or {}))  # type: ignore[assignment]
    try:
        adapter.deliver(_a_private_hand("GAME_A"))
    finally:
        telemetry.log_event = prior
    assert ("slack.token_dead", {"error": "token_revoked"}) in events


def _a_private_hand(game_id: str):
    """A deliverable private HAND intent for `game_id`, rendered the real way."""
    record = GameRecord(
        game_id=game_id, version=1, variant=Variant.GREAT_DALMUTI,
        status="active", state={"variant": "great-dalmuti", "seats": ["U_A"],
                                "hands": {"0": {"5": 1}}, "current_seat": 0,
                                "pile": {"is_open": True, "rank": 0,
                                         "count": 0, "played_by_seat": -1}})
    return http_api.render_view(
        GameView(game_id=game_id, game_version=1, audience_id="U_A",
                 surface=Surface.HAND), "C1", record)


def test_the_real_exchange_maps_a_slack_refusal_to_a_400_not_a_502() -> None:
    """The SDK raises `SlackApiError` for `ok: false`, so the seam must turn a
    REFUSAL into the ordinary error body.

    Without this, every expired code and every revoked install reaches the
    player as "Slack could not be reached" — a 502 blaming the network for a
    decision Slack made. Found live: a bogus code against the deployed app
    answered 502. The seam has no injected exchange here, so this drives the
    real `exchange_code` against a stubbed SDK client.
    """
    from slack_sdk.errors import SlackApiError

    repo = FakeInstallRepo()
    seam = slack_oauth.SlackInstallations(repo, _config(), auth_test=lambda: TEAM)

    class _Response:
        data = {"ok": False, "error": "invalid_code"}

    class _Client:
        def __init__(self, **_kwargs: object) -> None:
            pass

        def oauth_v2_access(self, **_kwargs: object) -> object:
            raise SlackApiError("boom", _Response())

    import slack_sdk.web as sdk_web
    prior = sdk_web.WebClient
    sdk_web.WebClient = _Client  # type: ignore[assignment]
    slack_oauth.WebClient = _Client  # type: ignore[assignment]
    try:
        body = seam.exchange_code("bogus")
    finally:
        sdk_web.WebClient = prior  # type: ignore[assignment]
        slack_oauth.WebClient = prior  # type: ignore[assignment]

    assert body == {"ok": False, "error": "invalid_code"}, (
        f"a refusal must come back as a body, not a raise; got {body!r}")

    # And a genuine transport fault still raises, so the route can answer 502.
    class _Broken:
        def __init__(self, **_kwargs: object) -> None:
            pass

        def oauth_v2_access(self, **_kwargs: object) -> object:
            raise TimeoutError("read timed out")

    slack_oauth.WebClient = _Broken  # type: ignore[assignment]
    try:
        with pytest.raises(TimeoutError):
            seam.exchange_code("bogus")
    finally:
        slack_oauth.WebClient = prior  # type: ignore[assignment]


def test_the_exchange_reads_the_sdk_responses_data_not_iterates_it() -> None:
    """`exchange_code` must read `SlackResponse.data`, not `dict(response)`.

    `SlackResponse` implements `__iter__` for CURSOR PAGINATION, so `dict()`
    over it iterates its own key STRINGS and raises "dictionary update sequence
    element #0 has length 1; 2 is required". Every real exchange would then be
    a 502 — which is exactly what the live install produced, because the other
    tests inject `exchange=` and never construct the SDK's own response object.

    Built from the REAL `SlackResponse` type, so a change in how the SDK exposes
    its body fails here rather than in production.
    """
    from slack_sdk.web.slack_response import SlackResponse

    repo = FakeInstallRepo()
    seam = slack_oauth.SlackInstallations(repo, _config(), auth_test=lambda: TEAM)
    body = {"ok": True, "access_token": "xoxb-real", "bot_user_id": "U_BOT",
            "team": {"id": TEAM, "name": "Acme"}}
    response = SlackResponse(
        client=None, http_verb="POST", api_url="https://slack.com/api/oauth.v2.access",
        req_args={}, data=body, headers={}, status_code=200)

    class _Client:
        def __init__(self, **_kwargs: object) -> None:
            pass

        def oauth_v2_access(self, **_kwargs: object) -> SlackResponse:
            return response

    prior = slack_oauth.WebClient
    slack_oauth.WebClient = _Client  # type: ignore[assignment]
    try:
        assert seam.exchange_code("c0de") == body, (
            "the exchange must return the decoded body")
    finally:
        slack_oauth.WebClient = prior  # type: ignore[assignment]

    # And the whole route works off it: a real response object installs.
    seam.issue_state(STATE)
    slack_oauth.WebClient = _Client  # type: ignore[assignment]
    try:
        answered = _get(seam, _redirect_path(code="c0de", state=STATE),
                        _cookie(STATE))
    finally:
        slack_oauth.WebClient = prior  # type: ignore[assignment]
    assert answered is not None and answered.status == 200, (
        f"a real SlackResponse must install, not 502; got "
        f"{answered.status if answered else None} "
        f"{answered.body if answered else b''!r}")
    assert repo.installs[f"slack:{TEAM}"].bot_token == "xoxb-real"
