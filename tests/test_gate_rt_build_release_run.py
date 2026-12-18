"""Gate for rt.build-release-run.

Verify method: boot_check: spawn, health, SIGTERM.

# oft: test -> req~rt.build-release-run~1
"""

from __future__ import annotations

import json
import signal
import sys
from contextlib import contextmanager
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent / "support"))
from boot_check import free_port, spawn_app, wait_for_health  # noqa: E402


def test_entrypoint_boots_and_serves_health(app_config) -> None:
    """`python -m dalmuti4` spawns, answers health over loopback, exits 0 on
    SIGTERM — the real composed application, never an in-process proxy."""
    port = free_port()
    proc = spawn_app({"DATABASE_URL": app_config.database_url, "PORT": str(port),
                      "ENABLED_PLATFORMS": "slack",
                      "SLACK_SIGNING_SECRET": "s", "SLACK_BOT_TOKEN": "t"})
    try:
        health = wait_for_health(port)
        assert health["status"] == "live"
        assert "slack" in health.get("platforms", [])
        proc.send_signal(signal.SIGTERM)
        assert proc.wait(timeout=15) == 0
    finally:
        if proc.poll() is None:
            proc.kill()


def test_unconstructable_dependency_exits_nonzero_without_serving() -> None:
    """A dependency that cannot be constructed aborts startup naming it; health
    is never served. A well-formed but unreachable DATABASE_URL is unusable."""
    port = free_port()
    proc = spawn_app({
        "DATABASE_URL": "postgresql://127.0.0.1:1/nonexistent?connect_timeout=2",
        "PORT": str(port), "ENABLED_PLATFORMS": "slack",
        "SLACK_SIGNING_SECRET": "s", "SLACK_BOT_TOKEN": "t"})
    try:
        rc = proc.wait(timeout=30)
        assert rc == 3, "an unconstructable repository aborts startup with exit 3"
        # AssertionError specifically -- that is what wait_for_health raises
        # when health never comes up. A blind Exception would also pass if the
        # helper broke outright, which is the opposite of what this asserts.
        with pytest.raises(AssertionError):
            wait_for_health(port, deadline_seconds=1.0)
    finally:
        if proc.poll() is None:
            proc.kill()


def test_health_reports_unverified_dependencies_as_not_ready() -> None:
    """A dependency whose readiness check fails is reported not-ready, never
    omitted or assumed healthy (pure — a fake repo whose check raises)."""
    from dalmuti4.app import App

    class _NotReadyRepo:
        def is_ready(self) -> bool:
            raise RuntimeError("datastore unreachable")

    app = App(config=_MinimalConfig(), repository=_NotReadyRepo(),  # type: ignore[arg-type]
              scheduler=object(), adapters={"slack": object()})
    payload = app.health_payload()
    assert payload["ready"] is False
    assert payload["dependencies"]["repository"] is False


class _MinimalConfig:
    enabled_platforms = ("slack",)


def test_migration_connect_path_passes_a_code_owned_connect_timeout(
        monkeypatch: pytest.MonkeyPatch) -> None:
    """The boot/pre-deploy direct connects (`apply_migrations`, `schema_version`
    — both through `store._connect_redacted`) must carry the application-owned
    deadline themselves, not inherit it from a caller-supplied DSN query
    parameter. psycopg3 forwards `connect_timeout` to libpq, and an explicit
    parameter overrides a DSN-embedded value either way.
    (Review v39, codex finding: the unbounded direct connects.)"""
    from dalmuti4 import store

    seen: list[dict[str, object]] = []

    class _FakeConn:
        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

    def _spy(dsn, **kwargs):
        seen.append(kwargs)
        return _FakeConn()

    monkeypatch.setattr(store.psycopg, "connect", _spy)
    class _Cfg:
        database_url = "postgresql://example.invalid/db"

    # No connect_timeout in the DSN — the code must supply it.
    store._connect_redacted(_Cfg(), autocommit=True)
    store._connect_redacted(_Cfg(), autocommit=False)

    assert len(seen) == 2
    for kwargs in seen:
        assert kwargs["connect_timeout"] == int(store._CONNECT_TIMEOUT_SECONDS), (
            f"the direct boot/release connect must be bounded by the code-owned "
            f"deadline, not by the DSN; got {kwargs!r}")


def test_the_health_endpoint_answers_503_while_a_dependency_is_not_ready() -> None:
    """The live do_GET path: readiness is a status-line fact, not only a body
    field. A platform healthcheck keys on the HTTP status (Railway polls
    /healthz), so a not-ready app must answer 503 — a 200 with
    `"ready": false` would keep the instance classified healthy through a
    datastore outage (review v40, codex: the readiness body/status split)."""
    import threading
    import urllib.error
    import urllib.request

    from dalmuti4 import app as app_module
    from dalmuti4.app import App

    class _ToggleRepo:
        ready = False

        def is_ready(self) -> bool:
            return self.ready

    repo = _ToggleRepo()
    app = App(config=_MinimalConfig(), repository=repo,  # type: ignore[arg-type]
              scheduler=object(), adapters={"slack": object()})
    server = app_module._DrainableHTTPServer(
        ("127.0.0.1", 0), app_module._make_handler(app))
    thread = threading.Thread(target=server.serve_forever,
                              kwargs={"poll_interval": 0.02}, daemon=True)
    thread.start()
    try:
        port = server.server_address[1]
        try:
            urllib.request.urlopen(f"http://127.0.0.1:{port}/healthz",
                                   timeout=2.0)
            pytest.fail("a not-ready app must not answer 200")
        except urllib.error.HTTPError as exc:
            assert exc.code == 503
            body = json.loads(exc.read())
            assert body["ready"] is False
            assert body["dependencies"]["repository"] is False
        repo.ready = True
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/healthz",
                                    timeout=2.0) as resp:
            assert resp.status == 200
            assert json.loads(resp.read())["ready"] is True
    finally:
        server.shutdown()
        thread.join()
        server.server_close()


def test_a_migration_lock_that_never_opens_fails_within_the_budget(
        monkeypatch: pytest.MonkeyPatch) -> None:
    """An advisory lock that never opens — an orphaned migration session
    holding it after a platform kill without a FIN — must fail the release
    inside the named budget, not hang boot/pre-deploy until manual
    `pg_terminate_backend` (review v40, qwen finding: the unbounded
    `pg_advisory_lock` acquisition following the bounded connect)."""
    import time as _time

    from dalmuti4 import store

    calls: list[str] = []

    class _Rows:
        def fetchone(self):
            return (False,)

    class _Conn:
        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def execute(self, sql, params=()):
            calls.append(sql)
            return _Rows()

    monkeypatch.setattr(store.psycopg, "connect", lambda dsn, **kw: _Conn())
    monkeypatch.setattr(store, "_MIGRATION_LOCK_TIMEOUT_SECONDS", 0.4)

    class _Cfg:
        database_url = "postgresql://example.invalid/db"

    start = _time.monotonic()
    with pytest.raises(RuntimeError, match="advisory lock"):
        store.apply_migrations(_Cfg(), Path("/nonexistent"))
    assert _time.monotonic() - start < 5.0, (
        "the bounded retry loop must terminate near the budget, not hang")
    assert any("pg_try_advisory_lock" in c for c in calls), (
        "the bounded path is pg_try_advisory_lock retries; the blocking "
        "pg_advisory_lock must not appear")


def test_a_migration_lock_that_opens_still_migrates(
        monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """The bounded try-lock and the session lock_timeout are transparent to a
    migration that acquires: pending files still apply and the count is
    returned."""
    from dalmuti4 import store

    (tmp_path / "9901_pin.sql").write_text("SELECT 1")
    seen: list[str] = []

    class _Rows:
        def __init__(self, row=None):
            self._row = row

        def fetchone(self):
            return self._row

        def fetchall(self):
            return []

    class _Conn:
        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def execute(self, sql, params=()):
            seen.append(sql)
            if "pg_try_advisory_lock" in sql:
                return _Rows((True,))
            return _Rows()

        def commit(self):
            """No-op: the fake conn never opens a real transaction."""

        def rollback(self):
            """No-op: the fake conn never opens a real transaction."""

    monkeypatch.setattr(store.psycopg, "connect", lambda dsn, **kw: _Conn())

    class _Cfg:
        database_url = "postgresql://example.invalid/db"

    assert store.apply_migrations(_Cfg(), tmp_path) == 1
    assert any("lock_timeout" in s for s in seen), (
        "a migration statement's wait behind an external transaction must "
        "be bounded by the same budget via the session lock_timeout")


def test_every_pool_checkout_carries_the_code_owned_timeout(
        monkeypatch: pytest.MonkeyPatch) -> None:
    """A request-path checkout waits at most the code-owned deadline for a
    pooled connection: do_POST runs plan() — which reaches the repository —
    BEFORE the ack is written, so a checkout riding the pool's ~30s library
    default would hold a handler slot and miss the platform's ~3s ack window
    (review v41, codex). The bound lives on Repository.connection(), the one
    seam every operational method checks out through."""
    from dalmuti4 import store

    seen: list[dict[str, object]] = []

    class _FakeConn:
        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

    class _FakePool:
        @contextmanager
        def connection(self, **kwargs):
            seen.append(kwargs)
            yield _FakeConn()

    repo = store.Repository.__new__(store.Repository)
    repo.pool = _FakePool()  # type: ignore[assignment]
    with repo.connection():
        ...  # the checkout is the point; nothing to do with the conn

    assert seen == [{"timeout": store._POOL_CHECKOUT_TIMEOUT_SECONDS}], (
        f"the shared checkout must carry the code-owned timeout; got {seen!r}")
