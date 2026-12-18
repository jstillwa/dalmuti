"""Gate for data.migration.

Verify method: forward and back.
Skeletal by design at Phase 6: each function names the invariant it
will enforce once the node's body is filled.

# oft: test -> req~data.migration~1
"""

from __future__ import annotations

import os

import pytest

from dalmuti4.migrate import MIGRATIONS_DIR
from dalmuti4.store import apply_migrations, schema_version

pytestmark = pytest.mark.skipif(
    not os.environ.get("DATABASE_URL"),
    reason="requires DATABASE_URL (real PostgreSQL, D-002); skipped on the pure lane",
)


def test_each_migration_applies_forward(app_config: object) -> None:
    """Applying migrations to a fresh database records each version, and a
    second run applies nothing (idempotent)."""
    import psycopg

    from dalmuti4.contracts import AppConfig

    assert isinstance(app_config, AppConfig)
    # apply_migrations is idempotent and the workflow reuses one persistent
    # Postgres container across tasks, so the schema may already be migrated
    # by the time this test runs. Reset to empty first so this test always
    # exercises a genuine from-empty forward apply.
    with psycopg.connect(app_config.database_url, autocommit=True) as _c:
        _c.execute("DROP SCHEMA public CASCADE; CREATE SCHEMA public;")
    first = apply_migrations(app_config, MIGRATIONS_DIR)
    assert first >= 1
    assert schema_version(app_config) == first
    second = apply_migrations(app_config, MIGRATIONS_DIR)
    assert second == 0, "a re-run applies nothing already recorded"
    assert schema_version(app_config) == first


def test_migration_0003_enforces_workspace_uniqueness(app_config: object) -> None:
    """Migration 0003 brings the schema to version >= 3 and adds the UNIQUE
    (platform, workspace_id) on installations that lazy self-install upserts
    against: a duplicate (platform, workspace_id) is rejected."""
    import psycopg

    from dalmuti4.contracts import AppConfig

    assert isinstance(app_config, AppConfig)
    apply_migrations(app_config, MIGRATIONS_DIR)
    assert schema_version(app_config) >= 3, "0003 is applied"

    # autocommit=False so the whole probe (both inserts) rolls back and no rows
    # leak into the shared schema.
    with psycopg.connect(app_config.database_url) as conn:
        conn.execute(
            "INSERT INTO installations (installation_id, platform, workspace_id, "
            "bot_token_ref) VALUES ('u-a', 'slack', 'W-unique-probe', 'ref')"
        )
        raised = False
        try:
            conn.execute(
                "INSERT INTO installations (installation_id, platform, "
                "workspace_id, bot_token_ref) "
                "VALUES ('u-b', 'slack', 'W-unique-probe', 'ref')"
            )
        except psycopg.errors.UniqueViolation:
            raised = True
        conn.rollback()
    assert raised, (
        "0003's UNIQUE (platform, workspace_id) must reject a duplicate pair"
    )


def test_concurrent_migrators_serialize_and_each_file_applies_once(
        app_config: object) -> None:
    """Two processes racing `apply_migrations` apply each file exactly once.

    The named race is `numReplicas > 1`: Railway's preDeploy runs once per
    DEPLOY, but every replica then runs `build_app -> apply_migrations`
    concurrently on boot. Without a lock both read `applied` before either
    commits, both compute the same `pending` list, and the loser's `CREATE
    TABLE` (or its duplicate `schema_migrations` PK insert) raises -- which
    aborts that replica's boot.

    Threads on independent connections are a faithful stand-in: the guard is a
    Postgres advisory lock held on the connection, and psycopg connections are
    not shared between the two threads here.

    The lock must be session-scoped (`pg_advisory_lock`), NOT
    `pg_advisory_xact_lock`: `apply_migrations` commits between files, and a
    transaction-scoped lock would release at the first commit and expose the
    remaining files to the same race.
    """
    import threading

    import psycopg

    from dalmuti4.contracts import AppConfig

    assert isinstance(app_config, AppConfig)
    file_count = len(list(MIGRATIONS_DIR.glob("*.sql")))
    assert file_count >= 1, "there must be migrations to race over"
    with psycopg.connect(app_config.database_url, autocommit=True) as _c:
        _c.execute("DROP SCHEMA public CASCADE; CREATE SCHEMA public;")

    counts: list[int] = []
    errors: list[BaseException] = []
    start = threading.Barrier(2)

    def migrator() -> None:
        try:
            start.wait(timeout=10)
            counts.append(apply_migrations(app_config, MIGRATIONS_DIR))
        except Exception as exc:  # noqa: BLE001 - recorded, then asserted on
            # Broad on purpose: the unguarded race raises whatever Postgres
            # happened to lose (UniqueViolation on the schema_migrations PK, or
            # on pg_type_typname_nsp_index from the non-atomic CREATE TABLE IF
            # NOT EXISTS). The assertion is that NOTHING raises, so narrowing
            # this would let a different failure escape into a thread nobody
            # reads and pass the test by silence.
            errors.append(exc)

    threads = [threading.Thread(target=migrator) for _ in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=60)

    assert errors == [], f"neither migrator may raise, got {errors!r}"
    assert sum(counts) == file_count, (
        f"each of the {file_count} migration files must be applied exactly "
        f"once across both migrators, got {counts!r}"
    )
    assert schema_version(app_config) == max(
        int(p.name.split("_", 1)[0]) for p in MIGRATIONS_DIR.glob("*.sql"))


def test_failed_migration_leaves_a_known_version(app_config: object, tmp_path: object) -> None:
    """A migration that fails to apply leaves the schema at the last good
    version rather than half-applied."""
    from pathlib import Path

    import psycopg

    from dalmuti4.contracts import AppConfig

    assert isinstance(app_config, AppConfig)
    good = apply_migrations(app_config, MIGRATIONS_DIR)
    before = schema_version(app_config)
    broken = Path(str(tmp_path)) / "9999_broken.sql"
    broken.write_text("CREATE TABLE oops (;", encoding="utf-8")
    # psycopg.Error, not a blind Exception: a bare `raises(Exception)` also
    # passes when the call fails for a reason that has nothing to do with the
    # broken SQL -- a NameError from a typo in this test would satisfy it.
    with pytest.raises(psycopg.Error):
        apply_migrations(app_config, Path(str(tmp_path)))
    assert schema_version(app_config) == before, (
        "a failed migration must not advance the recorded version"
    )
    assert good >= 0
