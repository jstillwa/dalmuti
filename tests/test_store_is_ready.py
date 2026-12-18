"""Pure-lane unit check for Repository.is_ready's fast-fail pool checkout.

is_ready backs /healthz, which must report not-ready PROMPTLY on a datastore
outage rather than block on the pool's default (~30s) checkout timeout while
every connection is unavailable. The load-bearing behavior is the SHORT timeout
is_ready passes to the pool checkout, which is assertable without a real
database — so this runs on the pure lane, unlike the DB-gated repository gate.

# oft: test -> req~rt.build-release-run~1
"""

from __future__ import annotations

from dalmuti4.contracts import AppConfig
from dalmuti4.store import _POOL_CHECKOUT_TIMEOUT_SECONDS, Repository


def _config() -> AppConfig:
    return AppConfig(
        database_url="postgresql://unused/none", port=8123,
        enabled_platforms=("slack",), reminder_interval_hours=24,
        stall_threshold_hours=48, lobby_expiry_days=7,
        scheduler_tick_seconds=300,
    )


class _UnavailablePool:
    """A pool whose checkout always fails, recording the timeout it was asked
    for, so is_ready's fast-fail path runs with no database."""

    def __init__(self) -> None:
        self.timeout: float | None = None

    def connection(self, timeout: float | None = None) -> object:
        self.timeout = timeout
        raise RuntimeError("pool has no connection to hand out")


def test_is_ready_fails_fast_with_a_short_checkout_timeout() -> None:
    """On an outage is_ready returns False and used a short checkout timeout,
    so /healthz never hangs waiting out the pool's default timeout."""
    repo = Repository(_config())
    pool = _UnavailablePool()
    repo.pool = pool  # type: ignore[assignment]

    assert repo.is_ready() is False
    assert pool.timeout == _POOL_CHECKOUT_TIMEOUT_SECONDS, (
        "is_ready must ride the same short checkout bound as every checkout"
    )
    assert pool.timeout is not None and pool.timeout <= 5.0, (
        "the readiness checkout timeout must be short (fast-fail)"
    )


def test_is_ready_is_false_when_the_pool_is_unopened() -> None:
    """With no pool opened yet, is_ready is False without touching a pool."""
    repo = Repository(_config())
    assert repo.pool is None
    assert repo.is_ready() is False
