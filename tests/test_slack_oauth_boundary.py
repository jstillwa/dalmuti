"""The whole Slack install flow, over a real socket, against real PostgreSQL.

Unit tests drive `slack_oauth.handle_get` directly, and that is what pins the
decisions. This file drives the OTHER half: that `App.do_GET` actually dispatches
the two public routes, that the redirect really carries the state it minted, and
that a token obtained through the callback is the one a later delivery posts with
— the join between the store and the transport, which no in-process test covers.

The exchange is the one thing faked (`exchange=`), because Slack is not running
here. Everything else is production code: the real `App`, the real
`_DrainableHTTPServer`, the real `_make_handler`, the real migrations.
"""

from __future__ import annotations

import sys
import urllib.parse
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent / "support"))

from dalmuti4 import http_api  # noqa: E402
from dalmuti4.contracts import AppConfig, GameRecord, Variant  # noqa: E402
from dalmuti4.slack_oauth import SlackInstallations  # noqa: E402
from dalmuti4.store import Repository  # noqa: E402
from socket_harness import serving, socket_get  # noqa: E402

DB = pytest.mark.skipif(
    not __import__("os").environ.get("DATABASE_URL"),
    reason="builds a real App against real PostgreSQL (D-002)",
)

TEAM = "T_SOCKET"
OTHER = "T_SOCKET_OTHER"


def _config(repo: Repository) -> AppConfig:
    return AppConfig(
        **{**repo.config.__dict__,
           "slack_client_id": "1234.5678",
           "slack_client_secret": "s3cret",
           "public_base_url": "https://dalmuti.example.test",
           "slack_bot_token": None})


def _seam(repo: Repository, config: AppConfig, *, own_team: str | None = None,
          exchange=None) -> SlackInstallations:
    def _refuse(_code: str) -> dict:
        raise AssertionError("no exchange was expected in this test")

    return SlackInstallations(
        repo, config,
        exchange=exchange if exchange is not None else _refuse,
        auth_test=lambda: own_team)


@DB
def test_install_over_a_real_socket_redirects_and_records_the_state(
        postgres: Repository) -> None:
    """/slack/install over the wire: 302 to Slack's authorize page, a state row,
    and the cookie that binds the browser — all from `App.do_GET`, which is the
    only place a declared public route becomes a served one."""
    config = _config(postgres)
    seam = _seam(postgres, config)
    with serving(config, postgres, {}, installations=seam) as (host, port):
        status, body, headers = socket_get(
            host, port, http_api.SLACK_INSTALL_PATH)
    assert status == 302, body
    location = headers["location"]
    assert location.startswith("https://slack.com/oauth/v2/authorize?")
    state = urllib.parse.parse_qs(
        urllib.parse.urlsplit(location).query)["state"][0]
    assert f"slack-app-oauth-state={state}" in headers["set-cookie"]

    with postgres.connection() as conn:
        rows = [r[0] for r in conn.execute(
            "SELECT state FROM slack_oauth_states").fetchall()]
    assert rows == [state], (
        f"the redirect's own state is the one recorded; got {rows}")
    assert seam.consume_state(state)


@DB
def test_the_install_route_answers_503_when_no_client_pair_is_configured(
        postgres: Repository) -> None:
    """Merging with the pair absent is rollout step 1: the routes exist and
    answer honestly (503), rather than 404 as if undeclared or 501 as if
    unimplemented."""
    config = AppConfig(**{**postgres.config.__dict__,
                          "slack_client_id": None,
                          "slack_client_secret": None})
    with serving(config, postgres, {}) as (host, port):
        status, body, _headers = socket_get(
            host, port, http_api.SLACK_INSTALL_PATH)
    assert status == 503
    assert b"not configured" in body


@DB
def test_an_undeclared_get_path_is_still_404_over_the_wire(
        postgres: Repository) -> None:
    """The public dispatch must not have opened the door: a path that is not
    declared 404s, and `/slack/events` — deliberately removed as an
    unimplemented stub — is still one of them."""
    with serving(_config(postgres), postgres, {}) as (host, port):
        for path in ("/slack/events", "/definitely/not/declared"):
            status, _body, _headers = socket_get(host, port, path)
            assert status == 404, path


@DB
def test_an_installed_token_is_what_a_later_delivery_posts_with(
        postgres: Repository) -> None:
    """The join the whole plan exists for.

    A workspace installs through the callback; the row it writes holds the
    token. A delivery for that workspace's game then goes out bearing THAT
    token — not the configured one, which is empty here — which is what makes
    the game playable in a workspace the deployment was never configured for.
    """
    from dalmuti4 import http_api as api

    config = _config(postgres)
    seam = _seam(postgres, config, exchange=lambda _code: {
        "ok": True, "access_token": "xoxb-installed", "bot_user_id": "U_BOT",
        "team": {"id": TEAM, "name": "Socket Workspace"}})

    state = "state-over-the-wire"
    seam.issue_state(state)
    with serving(config, postgres, {}, installations=seam) as (host, port):
        query = urllib.parse.urlencode({"code": "c0de", "state": state})
        status, body, _headers = socket_get(
            host, port, f"{api.SLACK_OAUTH_REDIRECT_PATH}?{query}",
            {"Cookie": f"slack-app-oauth-state={state}"})
    assert status == 200, body
    assert b"Socket Workspace" in body

    installation_id = postgres.resolve_installation("slack", TEAM)
    assert installation_id is not None, "the callback wrote the installation row"
    row = postgres.load_installation(installation_id)
    assert row is not None and row.bot_token == "xoxb-installed"

    # A game in that workspace, and the token a delivery resolves for it.
    record = GameRecord(
        game_id="GAME_SOCKET", version=1, variant=Variant.GREAT_DALMUTI,
        status="active",
        state={"variant": "great-dalmuti", "seats": ["U_A"],
               "hands": {"0": {"5": 1}}, "current_seat": 0,
               "pile": {"is_open": True, "rank": 0, "count": 0,
                        "played_by_seat": -1}})
    with postgres.connection() as conn:
        conn.execute(
            "INSERT INTO games (game_id, installation_id, channel_id, variant, "
            "status, version, state) VALUES (%s, %s, 'C_SOCKET', "
            "'great-dalmuti', 'active', 1, '{}')",
            (record.game_id, installation_id))

    assert seam.token_for_game("GAME_SOCKET") == "xoxb-installed"

    sent: list[dict] = []
    from dalmuti4.adapters.slack import SlackAdapter, SlackCredentials

    adapter = SlackAdapter(
        SlackCredentials(signing_secret="s", bot_token=""), config,
        http_post=lambda url, token, payload: sent.append(
            {"url": url, "token": token}) or {"ok": True, "ts": "1.1"},
        installations=seam)
    intent = api.render_view(
        api.GameView(game_id="GAME_SOCKET", game_version=1,
                     audience_id="U_A", surface=api.Surface.HAND),
        "C_SOCKET", record)
    delivered = adapter.deliver(intent)
    assert delivered.delivered is True
    assert [call["token"] for call in sent] == ["xoxb-installed"], (
        f"the delivery must carry the token the install stored; got {sent}")


@DB
def test_a_second_workspace_install_does_not_disturb_the_first(
        postgres: Repository) -> None:
    """Two workspaces, installed through the same callback: each row holds its
    own token, and each game resolves to its own — the multi-workspace property
    the plan is named for."""
    config = _config(postgres)
    tokens = {TEAM: "xoxb-first-ws", OTHER: "xoxb-second-ws"}
    for team, token in tokens.items():
        seam = _seam(postgres, config, exchange=lambda _c, token=token,
                                                  team=team: {
            "ok": True, "access_token": token, "bot_user_id": "U_BOT",
            "team": {"id": team, "name": f"WS {team}"}})
        state = f"state-{team}"
        seam.issue_state(state)
        with serving(config, postgres, {},
                     installations=seam) as (host, port):
            query = urllib.parse.urlencode({"code": "c0de", "state": state})
            status, body, _headers = socket_get(
                host, port,
                f"{http_api.SLACK_OAUTH_REDIRECT_PATH}?{query}",
                {"Cookie": f"slack-app-oauth-state={state}"})
        assert status == 200, body

    seam = _seam(postgres, config)
    for index, (team, token) in enumerate(tokens.items()):
        game_id = f"GAME_WS_{index}"
        installation_id = postgres.resolve_installation("slack", team)
        assert installation_id is not None
        with postgres.connection() as conn:
            conn.execute(
                "INSERT INTO games (game_id, installation_id, channel_id, "
                "variant, status, version, state) VALUES (%s, %s, %s, "
                "'great-dalmuti', 'active', 1, '{}')",
                (game_id, installation_id, f"C_{index}"))
        assert seam.token_for_game(game_id) == token, (
            f"{game_id} in {team} must post with that workspace's own token")
