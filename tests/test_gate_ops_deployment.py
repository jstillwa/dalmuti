"""Gate for ops.deployment.

Verify method: clean clone build and boot.

# oft: test -> req~ops.deployment~1
# oft: test -> req~dom.dalmuti4.rules-digest~1
"""

from __future__ import annotations

import shutil
import subprocess
import zipfile
from pathlib import Path

import pytest

from dalmuti4 import app


def test_build_app_applies_migrations_before_serving(monkeypatch: pytest.MonkeyPatch) -> None:
    """build_app runs pending migrations as an explicit release step, before the
    request pool connects — never lazily on first request."""
    order: list[str] = []

    def _fake_apply(config: object, migrations_dir: Path) -> int:
        assert migrations_dir.is_dir()
        assert sorted(p.name for p in migrations_dir.glob("*.sql"))[0] == "0001_initial.sql"
        order.append("migrate")
        return 3

    class _FakeRepo:
        def __init__(self, config: object) -> None:
            self.config = config
        def connect(self) -> None:
            order.append("connect")

    monkeypatch.setattr(app, "apply_migrations", _fake_apply)
    monkeypatch.setattr(app, "Repository", _FakeRepo)
    # Tolerant stub: Task 8 changes build_app to call Scheduler(config, repo,
    # reminder_sink=...), so accept any args here to stay forward-compatible.
    monkeypatch.setattr(app, "Scheduler", lambda *a, **k: object())

    config = _minimal_config()
    built = app.build_app(config)
    assert order == ["migrate", "connect"], "migrations must run before the pool connects"
    assert built.repository is not None


@pytest.mark.parametrize("platform", ["slack", "mattermost"])
def test_inbound_and_outbound_credentials_come_from_different_config_values(
        monkeypatch: pytest.MonkeyPatch, platform: str) -> None:
    """Each adapter verifies with one credential and calls out with another.

    Stated symmetrically over both platforms because the asymmetry IS the
    defect. `build_app` passed `config.mattermost_token` as BOTH
    `webhook_token` and `bot_token`, while Slack had `slack_signing_secret` and
    `slack_bot_token` separate from the start. In Mattermost those are two
    different credentials — a slash-command token that authenticates requests
    coming in, and a bot access token that authorizes REST calls going out — so
    one value in both slots means one of the two directions 401s no matter
    which value is chosen.

    No test could see it: every test in the suite constructs its own
    `MattermostCredentials` from distinct values, modelling the two-token
    reality correctly and asserting nothing about what the composition root
    produces. This is the assertion against `build_app`'s own output.

    Asserted on the credential OBJECTS rather than through a request, so it
    runs in the pure lane; `tests/test_composition_root_e2e.py` drives the same
    wiring with a real authenticated request and a real repository, and catches
    the case where the two fields are right but the wrong one goes on the wire.
    """
    monkeypatch.setattr(app, "apply_migrations", lambda config, d: 0)
    monkeypatch.setattr(app, "Repository", _StubRepo)
    monkeypatch.setattr(app, "Scheduler", lambda *a, **k: object())

    built = app.build_app(_credentialed_config(platform))
    credentials = built.adapters[platform].credentials  # type: ignore[attr-defined]
    inbound = (credentials.signing_secret if platform == "slack"
               else credentials.webhook_token)
    outbound = credentials.bot_token

    assert inbound and outbound, (
        f"{platform} must be given both credentials, got inbound={inbound!r} "
        f"outbound={outbound!r}")
    assert inbound != outbound, (
        f"{platform}'s inbound-verification credential and its outbound-API "
        f"credential are the SAME value ({inbound!r}). They are different "
        f"credentials on the platform: set the inbound one in both slots and "
        f"every outbound call 401s; set the outbound one in both and every "
        f"inbound request 401s. build_app must read them from two config "
        f"fields.")
    assert inbound == _INBOUND[platform] and outbound == _OUTBOUND[platform], (
        f"the credentials must be crossed correctly, not merely distinct: "
        f"expected inbound={_INBOUND[platform]!r} / "
        f"outbound={_OUTBOUND[platform]!r}, got {inbound!r} / {outbound!r}")


def test_migrations_dir_is_committed_and_ordered() -> None:
    """The migration artifacts ship in the package, zero-padded and ordered."""
    names = sorted(p.name for p in app.MIGRATIONS_DIR.glob("*.sql"))
    assert names == ["0001_initial.sql", "0002_lobby_games.sql",
                     "0003_installation_workspace_unique.sql",
                     "0004_board_messages.sql",
                     "0005_board_claim_time.sql",
                     "0006_game_codes.sql",
                     "0007_play_wilds.sql",
                     "0008_president_variant.sql",
                     "0009_achievements.sql",
                     "0010_prompt_messages.sql",
                     "0011_slack_oauth.sql"]


def test_clean_clone_builds_and_boots(app_config, tmp_path):
    """A clean checkout, installed from committed artifacts alone, boots and
    serves health, then exits 0 on SIGTERM. (req~ops.deployment~1)"""
    import signal
    from pathlib import Path

    import support.boot_check as bc
    import support.clean_clone as cc

    repo = Path(__file__).resolve().parent.parent
    # 1 & 2. materialize a clean checkout of committed files only, and
    # install from committed pyproject.toml + uv.lock into an isolated venv
    clone = cc.materialize_clean_clone(repo, tmp_path / "clone")
    venv_py = clone / ".venv" / "bin" / "python"
    # 3. boot the installed artifact and serve health
    port = bc.free_port()
    env = {"DATABASE_URL": app_config.database_url, "PORT": str(port),
           "ENABLED_PLATFORMS": "slack",
           "SLACK_SIGNING_SECRET": "t", "SLACK_BOT_TOKEN": "t"}
    proc = bc.spawn_installed_app(env, str(clone), str(venv_py))
    try:
        health = bc.wait_for_health(port, deadline_seconds=30.0)
        assert health["status"] == "live"
        assert "slack" in health["platforms"]
        proc.send_signal(signal.SIGTERM)
        assert proc.wait(timeout=30) == 0
    finally:
        if proc.poll() is None:
            proc.kill()


def test_wheel_ships_rules_digests_byte_identical(tmp_path) -> None:
    """The built wheel packages every vendored rules digest, at the path
    hatchling's default `packages = ["src/dalmuti4"]` packaging gives it, and
    the packaged bytes match the source copy exactly.

    D-006 ratifies this default-packaging behavior instead of an explicit
    include table specifically so there is exactly one copy of each digest;
    a byte comparison is what makes that claim checkable, since presence
    alone would still pass a truncated or stale copy sneaking into the
    wheel. (req~dom.dalmuti4.rules-digest~1)
    """
    if shutil.which("uv") is None:
        pytest.skip("uv not available on this runner")

    repo = Path(__file__).resolve().parent.parent
    out_dir = tmp_path / "dist"
    result = subprocess.run(
        ["uv", "build", "--wheel", "--out-dir", str(out_dir)],
        cwd=repo, capture_output=True, text=True, timeout=30)
    assert result.returncode == 0, result.stderr

    wheels = list(out_dir.glob("*.whl"))
    assert len(wheels) == 1, f"expected exactly one built wheel, got {wheels}"

    source_digests = sorted((repo / "src" / "dalmuti4" / "rules").glob("*.md"))
    assert source_digests, "no vendored rules digests found to verify packaging against"

    with zipfile.ZipFile(wheels[0]) as wheel:
        packaged_names = set(wheel.namelist())
        for source in source_digests:
            packaged_path = f"dalmuti4/rules/{source.name}"
            assert packaged_path in packaged_names, (
                f"{packaged_path} is missing from the wheel; D-006 requires "
                f"the vendored rules digest to ship as package data")
            packaged_bytes = wheel.read(packaged_path)
            assert packaged_bytes, f"{packaged_path} is present in the wheel but empty"
            assert packaged_bytes == source.read_bytes(), (
                f"{packaged_path} in the wheel differs from the source copy "
                f"at {source}; D-006 relies on there being exactly one copy "
                f"so the oracle and the runtime data cannot drift")


def _minimal_config():
    from dalmuti4.contracts import AppConfig
    return AppConfig(database_url="postgresql://unused/none", port=1,
                     enabled_platforms=("slack",), reminder_interval_hours=24,
                     stall_threshold_hours=48,                     lobby_expiry_days=7, scheduler_tick_seconds=300,
                     slack_signing_secret="s", slack_bot_token="t")


#: The credential each platform authenticates INBOUND requests with, and the
#: one it authorizes OUTBOUND API calls with. Four distinct values, so a
#: crossed wire names itself in the failure message rather than merely
#: comparing unequal.
_INBOUND = {"slack": "wiring-slack-signing-secret",
            "mattermost": "wiring-mm-slash-token"}
_OUTBOUND = {"slack": "xoxb-wiring-slack-bot",
             "mattermost": "wiring-mm-bot-token"}


class _StubRepo:
    """Enough Repository for build_app: construct, connect, be held."""

    def __init__(self, config: object) -> None:
        self.config = config

    def connect(self) -> None:
        return None


def _credentialed_config(platform: str):
    """A config carrying both of `platform`'s credentials, and only those.

    The other platform's fields are left None so `build_app` constructs exactly
    one adapter — which keeps the assertion about the adapter under test rather
    than about whichever one the dict happened to yield.
    """
    from dalmuti4.contracts import AppConfig

    common = dict(database_url="postgresql://unused/none", port=1,
                  enabled_platforms=(platform,), reminder_interval_hours=24,
                  stall_threshold_hours=48,                  lobby_expiry_days=7, scheduler_tick_seconds=300)
    if platform == "slack":
        return AppConfig(**common,
                         slack_signing_secret=_INBOUND["slack"],
                         slack_bot_token=_OUTBOUND["slack"])
    return AppConfig(**common,
                     mattermost_token=_INBOUND["mattermost"],
                     mattermost_bot_token=_OUTBOUND["mattermost"],
                     mattermost_url="https://mattermost.wiring.test",
                     public_base_url="https://dalmuti.wiring.test")
