"""Gate for rt.config.

Verify method: config load and refusal.

# oft: test -> req~rt.config~1
"""

from __future__ import annotations

import pytest

_CONFIG_ENV_VARS = (
    "DATABASE_URL", "PORT", "ENABLED_PLATFORMS", "REMINDER_INTERVAL_HOURS",
    "STALL_THRESHOLD_HOURS", "TAXATION_REMINDER_INTERVAL_HOURS",
    "TAXATION_STALL_THRESHOLD_HOURS", "LOBBY_EXPIRY_DAYS",
    "SCHEDULER_TICK_SECONDS", "SLACK_SIGNING_SECRET", "SLACK_BOT_TOKEN",
    "MATTERMOST_TOKEN", "MATTERMOST_BOT_TOKEN", "MATTERMOST_URL",
    "PUBLIC_BASE_URL", "DALMUTI_DETERMINISTIC_SEED",
    "DALMUTI_TEST_MODE",
)
"""Every var load_config reads. Cleared before each scenario so the ambient
shell/CI environment (e.g. the DB lane's exported DATABASE_URL/SLACK_*) can
never silently change which branch runs."""


def _clean_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in _CONFIG_ENV_VARS:
        monkeypatch.delenv(name, raising=False)


def _full_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """A complete, deterministic, valid environment: a known-good value for
    every var load_config reads, with nothing left to the ambient shell."""
    _clean_env(monkeypatch)
    for k, v in {
        "DATABASE_URL": "postgresql://h/db",
        "PORT": "8123",
        # "Complete" has to mean complete. ENABLED_PLATFORMS was the one var
        # this dict left to load_config's default while claiming to leave
        # nothing to the ambient environment, so every scenario built on it
        # silently asserted against whatever that default was — and broke as
        # soon as it moved to `mattermost`. Slack, because these are the
        # credentials supplied below.
        "ENABLED_PLATFORMS": "slack",
        "SLACK_SIGNING_SECRET": "s",
        "SLACK_BOT_TOKEN": "t",
        "STALL_THRESHOLD_HOURS": "2",
    }.items():
        monkeypatch.setenv(k, v)


def test_complete_environment_boots(monkeypatch: pytest.MonkeyPatch) -> None:
    """A fully specified environment produces an AppConfig.
    """
    from dalmuti4.app import load_config

    _full_env(monkeypatch)
    config = load_config()
    assert config.database_url == "postgresql://h/db"
    assert config.port == 8123


def test_unset_enabled_platforms_defaults_to_the_deployed_platform(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """With ENABLED_PLATFORMS unset, the app runs Mattermost.

    ENABLED_PLATFORMS is the one var here with a default that is a DECISION
    rather than a neutral fallback: it picks which platform a deployment
    serves. `mattermost` because that is the platform this service actually
    deploys to, so a forgotten variable yields the running system rather than
    the one the project was scaffolded against.

    Nothing checked this before, which is how every boot gate in the suite
    ended up silently depending on it — each supplied Slack credentials, set
    no platform, and passed only because the default agreed with them by
    accident. They now say `slack` outright, and this is the single place the
    default itself is asserted.
    """
    from dalmuti4.app import load_config

    _clean_env(monkeypatch)
    for k, v in {
        "DATABASE_URL": "postgresql://h/db",
        # All four Mattermost variables, because enabling the platform now
        # requires all four: the slash token that authenticates inbound
        # requests, the bot token that authorizes outbound ones, the
        # Mattermost server, and this service's own public host (which every
        # rendered button's callback URL is built from).
        "MATTERMOST_TOKEN": "mm-token",
        "MATTERMOST_BOT_TOKEN": "mm-bot-token",
        "MATTERMOST_URL": "https://mattermost.example.test",
        "PUBLIC_BASE_URL": "https://dalmuti.example.test",
    }.items():
        monkeypatch.setenv(k, v)

    assert load_config().enabled_platforms == ("mattermost",)

    # And it is only a DEFAULT: an explicit value still wins in both
    # directions, so the decision above never becomes a lock-in.
    monkeypatch.setenv("ENABLED_PLATFORMS", "slack")
    monkeypatch.setenv("SLACK_SIGNING_SECRET", "s")
    monkeypatch.setenv("SLACK_BOT_TOKEN", "t")
    assert load_config().enabled_platforms == ("slack",)

    monkeypatch.setenv("ENABLED_PLATFORMS", "slack,mattermost")
    assert load_config().enabled_platforms == ("slack", "mattermost")


def test_missing_or_unusable_value_refuses_start_by_name(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A missing, unparseable, or recognized-but-unusable value aborts
    startup naming the variable, and never falls back to a default.
    """
    from dalmuti4.app import ConfigError, load_config

    # Missing: DATABASE_URL has no default, so its absence is refused by the
    # _REQUIRED_ENV check before any AppConfig is built.
    _full_env(monkeypatch)
    monkeypatch.delenv("DATABASE_URL", raising=False)
    with pytest.raises(ConfigError) as exc:
        load_config()
    assert "DATABASE_URL" in str(exc.value)
    assert "PORT" not in str(exc.value)

    # Present but unusable: PORT is set to a value that cannot be parsed as
    # an int, a distinct clause from "missing" entirely.
    _full_env(monkeypatch)
    monkeypatch.setenv("PORT", "not-an-int")
    with pytest.raises(ConfigError) as exc2:
        load_config()
    assert "PORT" in str(exc2.value)
    assert "not-an-int" in str(exc2.value)


@pytest.mark.parametrize("port", ["-1", "0", "65536", "99999"])
def test_port_outside_tcp_range_is_refused_by_name(
    monkeypatch: pytest.MonkeyPatch, port: str,
) -> None:
    from dalmuti4.app import ConfigError, load_config

    _full_env(monkeypatch)
    monkeypatch.setenv("PORT", port)
    with pytest.raises(ConfigError) as exc:
        load_config()
    assert "PORT" in str(exc.value)
    assert port in str(exc.value)


@pytest.mark.parametrize("port", [1, 65535])
def test_port_accepts_tcp_range_boundaries(
    monkeypatch: pytest.MonkeyPatch, port: int,
) -> None:
    from dalmuti4.app import load_config

    _full_env(monkeypatch)
    monkeypatch.setenv("PORT", str(port))
    assert load_config().port == port


@pytest.mark.parametrize("omitted", [
    "MATTERMOST_TOKEN", "MATTERMOST_BOT_TOKEN", "MATTERMOST_URL",
    "PUBLIC_BASE_URL",
])
def test_each_mattermost_variable_is_refused_by_name_when_missing(
    monkeypatch: pytest.MonkeyPatch, omitted: str,
) -> None:
    """Enabling mattermost without any one of its four variables aborts,
    naming that variable and no other.

    Parameterized rather than written once because each of the four fails a
    DIFFERENT way at runtime, and a single "one of these is unset" message
    would send the operator to check all four:

      - MATTERMOST_TOKEN missing 401s every inbound slash command;
      - MATTERMOST_BOT_TOKEN missing 401s every outbound REST call;
      - MATTERMOST_URL missing leaves nowhere to post;
      - PUBLIC_BASE_URL missing leaves every rendered button with no callback
        address, so clicks go nowhere.

    The "and no other" half is the one with teeth. MATTERMOST_BOT_TOKEN must
    NOT quietly fall back to MATTERMOST_TOKEN — that fallback would boot
    cleanly and then 401 every outbound call, which is the silent-default class
    this requirement refuses outright. A run that named the wrong variable
    here, or named a variable that IS set, would be that fallback showing.
    """
    from dalmuti4.app import ConfigError, load_config

    _clean_env(monkeypatch)
    full = {
        "DATABASE_URL": "postgresql://h/db",
        "ENABLED_PLATFORMS": "mattermost",
        "MATTERMOST_TOKEN": "mm-slash-token",
        "MATTERMOST_BOT_TOKEN": "mm-bot-token",
        "MATTERMOST_URL": "https://mattermost.example.test",
        "PUBLIC_BASE_URL": "https://dalmuti.example.test",
    }
    # The complete environment boots, so the refusal below is attributable to
    # the single removed variable and nothing else.
    for k, v in full.items():
        monkeypatch.setenv(k, v)
    assert load_config().enabled_platforms == ("mattermost",)

    monkeypatch.delenv(omitted)
    with pytest.raises(ConfigError) as exc:
        load_config()
    message = str(exc.value)
    assert omitted in message, (
        f"the refusal must name {omitted}; got {message!r}")
    for other in full:
        if other != omitted and other not in ("DATABASE_URL",
                                              "ENABLED_PLATFORMS"):
            assert other not in message, (
                f"{other} IS set, so naming it sends the operator to check a "
                f"variable that is fine; got {message!r}")


@pytest.mark.parametrize("variable,bad,accepted", [
    ("MATTERMOST_URL", "mattermost.example.test", False),
    ("MATTERMOST_URL", "ftp://mattermost.example.test", False),
    ("MATTERMOST_URL", "https:///team", False),
    ("MATTERMOST_URL", "https://mattermost.example.test/team", False),
    ("MATTERMOST_URL", "https://mattermost.example.test:bad", False),
    ("MATTERMOST_URL", "https://mattermost.example.test:99999", False),
    ("MATTERMOST_URL", "https://mattermost.example.test:8443", True),
    ("PUBLIC_BASE_URL", "dalmuti.example.test", False),
    ("PUBLIC_BASE_URL", "https://dalmuti.example.test:bad", False),
    ("PUBLIC_BASE_URL", "https://dalmuti.example.test/", True),
])
def test_a_present_but_unusable_mattermost_url_is_refused_by_name(
    monkeypatch: pytest.MonkeyPatch, variable: str, bad: str,
    accepted: bool,
) -> None:
    """A URL that is PRESENT but unusable — no scheme, an unsupported scheme,
    no host, a path below the root the adapters concatenate onto, or a port
    that does not parse — must abort startup naming the variable, not boot
    into a deployment that cannot deliver (codex V44-02, port cell V45-02).
    "https://host/" stays legal: the trailing slash is the root spelled out,
    and the adapters rstrip it before concatenating; an explicit in-range
    port is legal the same way.
    """
    from dalmuti4.app import ConfigError, load_config

    _clean_env(monkeypatch)
    full = {
        "DATABASE_URL": "postgresql://h/db",
        "ENABLED_PLATFORMS": "mattermost",
        "MATTERMOST_TOKEN": "mm-slash-token",
        "MATTERMOST_BOT_TOKEN": "mm-bot-token",
        "MATTERMOST_URL": "https://mattermost.example.test",
        "PUBLIC_BASE_URL": "https://dalmuti.example.test",
    }
    for k, v in full.items():
        monkeypatch.setenv(k, v)
    monkeypatch.setenv(variable, bad)

    if accepted:
        # The spelled-out root and an explicit in-range port are the two
        # usable variants of an otherwise-checked shape.
        assert load_config().enabled_platforms == ("mattermost",)
        return
    with pytest.raises(ConfigError) as exc:
        load_config()
    assert variable in str(exc.value), (
        f"the refusal must name {variable}; got {str(exc.value)!r}")
    assert bad in str(exc.value)


def test_an_absolute_plain_http_mattermost_url_boots(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """http with a host is a usable absolute URL (the loopback and
    single-host deployments this runs on), distinct from https but accepted."""
    from dalmuti4.app import load_config

    _clean_env(monkeypatch)
    for k, v in {
        "DATABASE_URL": "postgresql://h/db",
        "ENABLED_PLATFORMS": "mattermost",
        "MATTERMOST_TOKEN": "mm-slash-token",
        "MATTERMOST_BOT_TOKEN": "mm-bot-token",
        "MATTERMOST_URL": "http://localhost:8065",
        "PUBLIC_BASE_URL": "http://localhost:8123",
    }.items():
        monkeypatch.setenv(k, v)

    assert load_config().enabled_platforms == ("mattermost",)


def test_the_two_mattermost_tokens_are_separate_variables(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """MATTERMOST_BOT_TOKEN reaches its own config field, not the slash one.

    Both fields carrying distinct values is what `build_app` needs in order to
    hand the adapter two different credentials; a `load_config` that read one
    variable into both would satisfy every "is it set" check above and still
    ship the defect.
    """
    from dalmuti4.app import load_config

    _clean_env(monkeypatch)
    for k, v in {
        "DATABASE_URL": "postgresql://h/db",
        "ENABLED_PLATFORMS": "mattermost",
        "MATTERMOST_TOKEN": "the-slash-command-token",
        "MATTERMOST_BOT_TOKEN": "the-bot-access-token",
        "MATTERMOST_URL": "https://mattermost.example.test",
        "PUBLIC_BASE_URL": "https://dalmuti.example.test",
    }.items():
        monkeypatch.setenv(k, v)

    config = load_config()
    assert config.mattermost_token == "the-slash-command-token"
    assert config.mattermost_bot_token == "the-bot-access-token"
    assert config.public_base_url == "https://dalmuti.example.test"
    assert config.mattermost_token != config.mattermost_bot_token, (
        "the inbound and outbound credentials must come from different "
        "variables — Mattermost issues two and one value cannot be both")


def test_the_taxation_window_pacing_is_its_own_configurable_pair(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The window pair defaults to 4h/24h and is overridable like every other
    interval.

    Two separate facts, and the second is why the first is asserted here
    rather than only in the pacing gate: an interval whose default lives in
    `AppConfig` and whose environment variable is read into a DIFFERENT field
    (or into nothing) boots cleanly and paces wrongly forever. The dataclass
    default and the composition root's own fallback are checked against each
    other for the same reason — two numbers for one default drift silently,
    and the one that ships is whichever the caller happened to use.
    """
    from dalmuti4.app import load_config
    from dalmuti4.contracts import AppConfig

    _full_env(monkeypatch)
    config = load_config()
    assert config.taxation_reminder_interval_hours == 4
    assert config.taxation_stall_threshold_hours == 24
    assert config.taxation_reminder_interval_hours < \
        config.taxation_stall_threshold_hours, (
            "the nudge must land before the threshold it precedes")

    bare = AppConfig(database_url="postgresql://h/db", port=8123,
                     enabled_platforms=("slack",), reminder_interval_hours=24,
                     stall_threshold_hours=48, lobby_expiry_days=7,
                     scheduler_tick_seconds=300)
    assert bare.taxation_reminder_interval_hours == \
        config.taxation_reminder_interval_hours
    assert bare.taxation_stall_threshold_hours == \
        config.taxation_stall_threshold_hours

    monkeypatch.setenv("TAXATION_REMINDER_INTERVAL_HOURS", "2")
    monkeypatch.setenv("TAXATION_STALL_THRESHOLD_HOURS", "6")
    overridden = load_config()
    assert overridden.taxation_reminder_interval_hours == 2
    assert overridden.taxation_stall_threshold_hours == 6
    assert overridden.reminder_interval_hours == 24, (
        "overriding the window pair must not reach the turn pair")


def test_no_config_value_is_parsed_and_then_ignored() -> None:
    """Every AppConfig field is read by something other than `load_config`.

    Replaces `test_timer_ordering_is_enforced`, which pinned a validation that
    `HOST_TAKEOVER_HOURS` must exceed `STALL_THRESHOLD_HOURS`. External review
    (codex P1 / kimi K-02) found `host_takeover_hours` had NO consumer in
    `src/` at all: it was parsed, validated against that inequality, and then
    read by nothing. Host escalation fires at the stall threshold, which is a
    different clock entirely — so the config table, the README and D-003 all
    promised a 72h takeover the system never honoured, and startup refused to
    boot over a relationship with zero runtime effect.

    The knob is gone. This gate generalizes the lesson rather than restating
    the old inequality: a value the composition root parses and nothing
    consumes is operator-misleading config, and this is the check that says so
    for every field at once instead of waiting for the next review to notice.
    """
    import re
    from dataclasses import fields
    from pathlib import Path

    from dalmuti4.contracts import AppConfig

    src = Path(__file__).resolve().parent.parent / "src" / "dalmuti4"
    # Everything except the composition root, which is where parsing happens —
    # a field read only there is exactly the dead-knob shape.
    consumers = "\n".join(
        path.read_text(encoding="utf-8")
        for path in sorted(src.rglob("*.py")) if path.name != "app.py")

    unread = [f.name for f in fields(AppConfig)
              if not re.search(rf"\b{re.escape(f.name)}\b", consumers)]
    assert unread == [], (
        f"{unread} are parsed by load_config and read by nothing else. A knob "
        f"an operator can set that changes no behaviour is worse than no knob "
        f"— either wire it or delete it.")


@pytest.mark.parametrize("variable", [
    "REMINDER_INTERVAL_HOURS",
    "STALL_THRESHOLD_HOURS",
    "TAXATION_REMINDER_INTERVAL_HOURS",
    "TAXATION_STALL_THRESHOLD_HOURS",
    "LOBBY_EXPIRY_DAYS",
    "SCHEDULER_TICK_SECONDS",
])
@pytest.mark.parametrize("value", ["0", "-1"])
def test_non_positive_pacing_intervals_refuse_start_by_name(
    monkeypatch: pytest.MonkeyPatch, variable: str, value: str,
) -> None:
    """A zero or negative operational interval parses but is UNUSABLE, and
    unusable refuses boot by name (ConfigError's own contract).

    Letting one through turned a config typo into production behaviour: a
    non-positive `SCHEDULER_TICK_SECONDS` makes `Event.wait` return
    immediately, busy-looping the scheduler against Postgres, and a
    non-positive stall/reminder/expiry interval stamps every fresh deadline
    already-due, so the next tick auto-acts on every awaited action — a game
    where every seat is auto-passed and every lobby expires on its first
    tick, with no human grace period at all.
    """
    from dalmuti4.app import ConfigError, load_config

    _full_env(monkeypatch)
    monkeypatch.setenv(variable, value)
    with pytest.raises(ConfigError) as exc:
        load_config()
    assert variable in str(exc.value)
    assert "positive" in str(exc.value)

    # The floor itself: 1 is the smallest usable interval and must boot.
    monkeypatch.setenv(variable, "1")
    assert load_config() is not None
