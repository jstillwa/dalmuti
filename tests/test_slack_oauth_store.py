"""The Slack OAuth store seam against real PostgreSQL, and the scheduler path.

Two things only a real database can prove:

* the new SQL — the token columns, the ON CONFLICT upsert that a reinstall
  depends on, the state bind's expiry judged by the DATABASE clock, and the
  state table being swept rather than growing;
* that a game in workspace A is posted with A's token and one in workspace B
  with B's, through the same delivery path the scheduler uses.

The `postgres` fixture is the DB lane's; every test here skips on the pure lane.
"""

from __future__ import annotations

import pytest

from dalmuti4.contracts import CONFIG_TOKEN_REF, AppConfig
from dalmuti4.slack_oauth import STATE_TTL_SECONDS, SlackInstallations
from dalmuti4.store import Installation, Repository

pytestmark = pytest.mark.skipif(
    not __import__("os").environ.get("DATABASE_URL"),
    reason="requires DATABASE_URL (real PostgreSQL, D-002)",
)


def _config(repo: Repository, **overrides: object) -> AppConfig:
    values = {
        "slack_signing_secret": "s",
        "slack_client_id": "1234.5678",
        "slack_client_secret": "s3cret",
        "public_base_url": "https://dalmuti.example.test",
    }
    values.update(overrides)
    return AppConfig(**{**repo.config.__dict__, **values})


def _seed_game(repo: Repository, game_id: str, workspace_id: str) -> str:
    """One active game in `workspace_id`, created the ordinary way."""
    installation_id = repo.upsert_installation("slack", workspace_id,
                                               CONFIG_TOKEN_REF)
    with repo.connection() as conn:
        conn.execute(
            "INSERT INTO games (game_id, installation_id, channel_id, variant, "
            "status, version, state) VALUES (%s, %s, %s, 'great-dalmuti', "
            "'active', 1, '{}')", (game_id, installation_id, f"C-{game_id}"))
    return installation_id


def test_migration_0011_adds_the_oauth_columns_and_the_state_table(
        postgres: Repository) -> None:
    """The three token columns exist with the right defaults, and the state
    table exists — the schema half of the plan, asserted rather than assumed."""
    with postgres.connection() as conn:
        columns = {
            row[0]: (row[1], row[2], row[3]) for row in conn.execute(
                "SELECT column_name, data_type, is_nullable, "
                "COALESCE(column_default, '') FROM information_schema.columns "
                "WHERE table_name = 'installations'").fetchall()
        }
        states = conn.execute(
            "SELECT to_regclass('public.slack_oauth_states')").fetchone()[0]
    assert columns["bot_token"][1] == "YES", "bot_token is nullable (v1 rows)"
    assert columns["bot_user_id"][1] == "YES"
    assert columns["is_active"][0] == "boolean"
    assert columns["is_active"][1] == "NO"
    assert "true" in columns["is_active"][2].lower()
    assert states == "slack_oauth_states"


def test_a_v1_row_reads_as_active_and_tokenless(postgres: Repository) -> None:
    """An installation created by the old upsert keeps working: it is active,
    and it holds no token of its own."""
    installation_id = postgres.upsert_installation("slack", "W-v1", "ref")
    row = postgres.load_installation(installation_id)
    assert row is not None
    assert row.bot_token is None
    assert row.is_active is True
    assert row.bot_token is None, "a v1 row holds no token of its own"


def test_saving_a_token_writes_it_and_a_reinstall_overwrites_it(
        postgres: Repository) -> None:
    """`ON CONFLICT DO UPDATE` on the REAL constraint: one row per workspace,
    and the second install replaces the first token rather than adding a row."""
    first = postgres.save_slack_installation("W-oauth", "xoxb-first", "U_BOT")
    assert first == "slack:W-oauth"
    row = postgres.load_installation(first)
    assert row is not None and row.bot_token == "xoxb-first"
    assert row.bot_token_ref == "oauth:slack"
    assert row.is_active is True

    second = postgres.save_slack_installation("W-oauth", "xoxb-second", "U_NEW")
    assert second == first, "the same installation is updated in place"
    with postgres.connection() as conn:
        rows = conn.execute(
            "SELECT bot_token, bot_user_id FROM installations "
            "WHERE platform = 'slack' AND workspace_id = 'W-oauth'").fetchall()
    assert rows == [("xoxb-second", "U_NEW")], (
        f"a reinstall replaces the token and adds no row; got {rows}")


def test_a_reinstall_clears_a_tombstone(postgres: Repository) -> None:
    """Reinstalling revives an installation Slack had declared dead."""
    installation_id = postgres.save_slack_installation("W-revive", "xoxb-old",
                                                       None)
    postgres.deactivate_slack_token("xoxb-old")
    row = postgres.load_installation(installation_id)
    assert row is not None and row.is_active is False

    postgres.save_slack_installation("W-revive", "xoxb-new", None)
    row = postgres.load_installation(installation_id)
    assert row is not None and row.is_active is True
    assert row.bot_token == "xoxb-new"


def test_the_lazy_self_install_does_not_relabel_an_oauth_row(
        postgres: Repository) -> None:
    """The pre-route self-install runs on every verified command. It must not
    rewrite an OAuth row's reference — the row would then look like a
    config-token install and the fallback scoping would have nothing to trust."""
    installation_id = postgres.save_slack_installation("W-keep", "xoxb-real",
                                                       "U_BOT")
    postgres.upsert_installation("slack", "W-keep", CONFIG_TOKEN_REF)
    row = postgres.load_installation(installation_id)
    assert row is not None
    assert row.bot_token == "xoxb-real"
    assert row.bot_token_ref == "oauth:slack", (
        "a row holding a real token keeps naming OAuth as its source")
    assert postgres.upsert_installation("slack", "W-fresh",
                                        CONFIG_TOKEN_REF) == "slack:W-fresh"


def test_the_state_bind_is_single_use_and_expires_on_the_database_clock(
        postgres: Repository) -> None:
    """Consumed once, and refused once aged — judged in SQL, so the app's clock
    cannot disagree with the database's about whether a state is live."""
    postgres.issue_slack_oauth_state("state-live", STATE_TTL_SECONDS)
    assert postgres.consume_slack_oauth_state("state-live", STATE_TTL_SECONDS)
    assert not postgres.consume_slack_oauth_state("state-live", STATE_TTL_SECONDS)

    postgres.issue_slack_oauth_state("state-old", STATE_TTL_SECONDS)
    with postgres.connection() as conn:
        conn.execute(
            "UPDATE slack_oauth_states SET created_at = "
            "now() - make_interval(secs => %s) WHERE state = 'state-old'",
            (STATE_TTL_SECONDS + 1,))
    assert not postgres.consume_slack_oauth_state("state-old", STATE_TTL_SECONDS)


def test_the_state_table_is_swept_by_the_next_issue(postgres: Repository) -> None:
    """No cron and no unbounded growth: issuing a state deletes every aged row."""
    with postgres.connection() as conn:
        for index in range(3):
            conn.execute(
                "INSERT INTO slack_oauth_states (state, created_at) VALUES "
                "(%s, now() - make_interval(secs => %s))",
                (f"aged-{index}", STATE_TTL_SECONDS + index + 1))
    postgres.issue_slack_oauth_state("state-new", STATE_TTL_SECONDS)
    with postgres.connection() as conn:
        remaining = [row[0] for row in conn.execute(
            "SELECT state FROM slack_oauth_states ORDER BY state").fetchall()]
    assert remaining == ["state-new"], (
        f"every aged row is swept by the insert; got {remaining}")


def test_each_workspaces_game_resolves_to_its_own_token(
        postgres: Repository) -> None:
    """The product risk: two installations, two tokens. The scheduler resolves
    per game at post time, so A posts with A's and B with B's — and a
    tombstoned workspace's game resolves to nothing, which fails the delivery
    instead of posting as somebody else."""
    postgres.save_slack_installation("W-alpha", "xoxb-alpha", "U_A")
    postgres.save_slack_installation("W-beta", "xoxb-beta", "U_B")
    _seed_game(postgres, "GAME_ALPHA", "W-alpha")
    _seed_game(postgres, "GAME_BETA", "W-beta")
    _seed_game(postgres, "GAME_DEAD", "W-dead")
    postgres.save_slack_installation("W-dead", "xoxb-dead", None)
    postgres.deactivate_slack_workspace("W-dead")

    seam = SlackInstallations(postgres, _config(postgres),
                              auth_test=lambda: "W-alpha")
    assert seam.token_for_game("GAME_ALPHA") == "xoxb-alpha"
    assert seam.token_for_game("GAME_BETA") == "xoxb-beta"
    assert seam.token_for_game("GAME_DEAD") is None


def test_a_tombstoned_workspace_is_skipped_by_the_scheduler_scan(
        postgres: Repository) -> None:
    """`games_with_due_deadlines` joins the tombstone, so a dead workspace's
    games are never classified as owed work again — the retry loop that would
    otherwise run forever stops at the query."""
    _seed_game(postgres, "GAME_LIVE", "W-live")
    _seed_game(postgres, "GAME_DEAD", "W-dead")
    postgres.save_slack_installation("W-dead", "xoxb-dead", None)
    with postgres.connection() as conn:
        conn.execute(
            "INSERT INTO deadlines (game_id, game_version, awaiting_seat, "
            "reminder_due_at, stall_due_at) VALUES "
            "('GAME_LIVE', 1, 0, now() - interval '1 hour', "
            "now() - interval '1 hour'), "
            "('GAME_DEAD', 1, 0, now() - interval '1 hour', "
            "now() - interval '1 hour')")

    now = "2999-01-01T00:00:00Z"
    before = {r.game_id for r in postgres.games_with_due_deadlines(now)}
    assert before >= {"GAME_LIVE", "GAME_DEAD"}

    postgres.deactivate_slack_workspace("W-dead")
    after = {r.game_id for r in postgres.games_with_due_deadlines(now)}
    assert "GAME_LIVE" in after
    assert "GAME_DEAD" not in after, (
        "a tombstoned workspace's games are no longer owed work")


def test_the_config_token_fallback_is_scoped_to_its_own_workspace(
        postgres: Repository) -> None:
    """A v1 row with no token uses the config token — but only the workspace the
    config token belongs to resolves it; a foreign one gets nothing."""
    _seed_game(postgres, "GAME_OWN", "W-own")
    _seed_game(postgres, "GAME_FOREIGN", "W-foreign")
    seam = SlackInstallations(
        postgres, _config(postgres, slack_bot_token="xoxb-config"),
        auth_test=lambda: "W-own")
    assert seam.token_for_game("GAME_OWN") == "xoxb-config"
    assert seam.token_for_game("GAME_FOREIGN") is None

    assert seam.decision("W-own").token_ref == CONFIG_TOKEN_REF
    assert seam.decision("W-foreign").token_ref is None


def test_an_oauth_install_is_found_and_deleted_through_the_sdk_interface(
        postgres: Repository) -> None:
    """`find_bot` / `delete_bot` against real SQL: the interface slack_sdk
    defines, realized on dalmuti's own table, and a tombstone is invisible to
    `find_bot` while the row survives for the games that key on it."""
    postgres.save_slack_installation("W-sdk", "xoxb-sdk", "U_BOT")
    seam = SlackInstallations(postgres, _config(postgres),
                              auth_test=lambda: "W-sdk")

    bot = seam.find_bot(enterprise_id=None, team_id="W-sdk")
    assert bot is not None and bot.bot_token == "xoxb-sdk"
    assert bot.bot_user_id == "U_BOT"

    seam.delete_bot(enterprise_id=None, team_id="W-sdk")
    assert seam.find_bot(enterprise_id=None, team_id="W-sdk") is None
    row = postgres.load_installation("slack:W-sdk")
    assert row is not None and row.is_active is False, (
        "the row survives a tombstone: the games it owns key on it")

    assert seam.find_bot(enterprise_id=None, team_id="W-unknown") is None
    assert seam.find_bot(enterprise_id=None, team_id="W-sdk",
                         is_enterprise_install=True) is None


def test_the_installation_of_a_game_is_readable(postgres: Repository) -> None:
    """`installation_of_game` is the one read the token seam keys on, and it
    answers the workspace's row rather than a neighbour's."""
    _seed_game(postgres, "GAME_X", "W-x")
    _seed_game(postgres, "GAME_Y", "W-y")
    postgres.save_slack_installation("W-x", "xoxb-x", "U_X")
    row = postgres.installation_of_game("GAME_X")
    assert row is not None and row.workspace_id == "W-x"
    assert row.bot_token == "xoxb-x"
    assert postgres.installation_of_game("no-such-game") is None


def test_a_dead_token_tombstones_exactly_its_own_row(
        postgres: Repository) -> None:
    """Two workspaces, one dead token: only the row holding it is tombstoned."""
    postgres.save_slack_installation("W-a", "xoxb-a", "U_A")
    postgres.save_slack_installation("W-b", "xoxb-b", "U_B")
    assert postgres.deactivate_slack_token("xoxb-a") == 1
    a = postgres.load_installation("slack:W-a")
    b = postgres.load_installation("slack:W-b")
    assert a is not None and a.is_active is False
    assert b is not None and b.is_active is True
    assert postgres.deactivate_slack_token("xoxb-unknown") == 0


def test_the_whole_row_is_read_back_with_its_token(
        postgres: Repository) -> None:
    """`Installation` carries the token fields, so a reader never has to go
    back to the table for them."""
    postgres.save_slack_installation("W-full", "xoxb-full", "U_FULL")
    row = postgres.load_installation("slack:W-full")
    assert isinstance(row, Installation)
    assert (row.platform, row.workspace_id) == ("slack", "W-full")
    assert (row.bot_token, row.bot_user_id, row.is_active) == (
        "xoxb-full", "U_FULL", True)
    assert row.installed_at.endswith("Z")
