"""Gate for sec.errors-logging.

Verify method: log scrubbing.

# oft: test -> req~sec.errors-logging~1
"""

from __future__ import annotations

import json

import pytest

from dalmuti4 import telemetry
from dalmuti4.contracts import AuditEvent


def test_security_events_are_logged(capsys: pytest.CaptureFixture[str]) -> None:
    """An audit event emits a single structured JSON line to stdout."""
    telemetry.audit(AuditEvent("command.denied", "G1", "p0", "denied",
                               {"verb": "start"}))
    line = capsys.readouterr().out.strip().splitlines()[-1]
    record = json.loads(line)
    assert record["event"] == "audit.command.denied"
    assert record["game_id"] == "G1" and record["outcome"] == "denied"


def test_secrets_and_hands_never_appear_in_records() -> None:
    """Signing secrets, bot tokens and hand contents are redacted by key."""
    scrubbed = telemetry.scrub({
        "bot_token": "xoxb-secret", "signing_secret": "shh",
        "hands": {"0": {"5": 1}}, "actor_id": "p0", "verb": "play",
    })
    assert scrubbed["bot_token"] == telemetry.REDACTED
    assert scrubbed["signing_secret"] == telemetry.REDACTED
    assert scrubbed["hands"] == telemetry.REDACTED
    assert scrubbed["actor_id"] == "p0" and scrubbed["verb"] == "play"


def test_scrub_reaches_nested_records() -> None:
    scrubbed = telemetry.scrub({"detail": {"token": "s", "ok": 1}})
    assert scrubbed["detail"]["token"] == telemetry.REDACTED
    assert scrubbed["detail"]["ok"] == 1


def test_scrub_redacts_secrets_and_hands_nested_in_lists() -> None:
    """A secret or hand hidden inside a list of dicts must not leak."""
    scrubbed = telemetry.scrub({
        "players": [{"hand": {"11": 3}}, {"hand": {"7": 2}}],
    })
    for player in scrubbed["players"]:
        assert player["hand"] == telemetry.REDACTED

    scrubbed_tokens = telemetry.scrub({
        "sessions": [{"token": "s1"}, {"token": "s2"}],
    })
    for session in scrubbed_tokens["sessions"]:
        assert session["token"] == telemetry.REDACTED

    scrubbed_benign = telemetry.scrub({"seats": ["p0", "p1"]})
    assert scrubbed_benign["seats"] == ["p0", "p1"]


def test_a_boot_failure_never_prints_the_database_password() -> None:
    """A driver error that quotes the DSN must not publish it.

    `Repository.connect`'s message is what a failed boot prints to the deploy
    log -- retained, and readable by anyone with access to the project. psycopg
    errors quote what they were handed (`invalid dsn: ...`, `invalid URI query
    parameter` on a conninfo it echoes), so `f"...: {exc}"` could put
    DATABASE_URL's password there.

    Redaction happens at the message, NOT by routing it through
    `telemetry.scrub`, which is what the review proposed. `scrub` matches KEY
    NAMES against `_SECRET_KEYS`; the key on this path is `"error"`, so it
    passes the value through untouched -- a no-op, asserted below so the wrong
    fix cannot be reintroduced as if it worked.
    """
    from dalmuti4 import telemetry
    from dalmuti4.store import REDACTED_DSN, redact_dsn

    dsn = "postgresql://dalmuti:hunter2@db.internal:5432/dalmuti4"
    quoted = f'invalid dsn: "{dsn}" could not be parsed'

    cleaned = redact_dsn(quoted, dsn)
    assert "hunter2" not in cleaned, f"the password survived: {cleaned!r}"
    assert dsn not in cleaned
    assert REDACTED_DSN in cleaned
    assert "invalid dsn" in cleaned, (
        "the diagnosis must survive -- an operator still has to know WHY boot "
        "failed")

    # A driver that reformatted the URL rather than echoing it verbatim.
    reformatted = redact_dsn(
        "connection to postgres://admin:s3cret@other.host/db failed", dsn)
    assert "s3cret" not in reformatted, reformatted

    # The rejected fix, pinned as the no-op it is.
    assert telemetry.scrub({"error": quoted}) == {"error": quoted}, (
        "telemetry.scrub matches key names, not values -- it cannot redact a "
        "DSN sitting in the VALUE under the key 'error'")


def test_migration_and_schema_version_failures_never_carry_the_dsn(
        monkeypatch) -> None:
    """The two release/boot-time direct connects sit OUTSIDE the pool's
    redaction boundary, and their exceptions are logged raw by
    `boot.construction_error` (app.main) and `migrate.failed` (migrate.main).

    `Repository.connect` redacts; these run BEFORE it — `build_app` migrates
    first, and the release step never builds a pool at all — so a driver that
    quotes the conninfo it was handed published DATABASE_URL's password to the
    retained deploy log through either sink. Same exposure class as the boot
    test above, one function away.
    """
    from pathlib import Path

    import psycopg

    from dalmuti4 import store
    from dalmuti4.contracts import AppConfig

    dsn = "postgresql://dalmuti:hunter2@db.internal:5432/dalmuti4"
    config = AppConfig(
        database_url=dsn, port=8123, enabled_platforms=("slack",),
        reminder_interval_hours=24, stall_threshold_hours=48,
        lobby_expiry_days=7, scheduler_tick_seconds=300)

    def _refuse(conninfo, *args, **kwargs):
        raise psycopg.OperationalError(
            f'connection to "{conninfo}" failed: no route to host')

    monkeypatch.setattr(psycopg, "connect", _refuse)

    import pytest

    with pytest.raises(RuntimeError) as migrated:
        store.apply_migrations(config, Path("src/dalmuti4/migrations"))
    assert "hunter2" not in str(migrated.value), str(migrated.value)
    assert dsn not in str(migrated.value)
    assert "no route to host" in str(migrated.value), (
        "the diagnosis must survive redaction")

    with pytest.raises(RuntimeError) as versioned:
        store.schema_version(config)
    assert "hunter2" not in str(versioned.value), str(versioned.value)
    assert dsn not in str(versioned.value)
