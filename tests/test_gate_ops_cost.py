"""Gate for ops.cost.

Verify method: idle footprint — no polling loop between turns.

# oft: test -> req~ops.cost~1
"""

from __future__ import annotations

import time
from dataclasses import replace

from dalmuti4.contracts import AppConfig
from dalmuti4.pacing import Scheduler


def _config() -> AppConfig:
    """A pure-lane AppConfig: no real database is dialed, so this needs no
    DATABASE_URL and runs on every lane (unlike the shared `app_config`
    fixture, which skips without a real PostgreSQL per D-002)."""
    return AppConfig(
        database_url="postgresql://unused/none", port=8123,
        enabled_platforms=("slack",), reminder_interval_hours=24,
        stall_threshold_hours=48, lobby_expiry_days=7,
        scheduler_tick_seconds=300,
    )


class _NoWorkRepo:
    """A repo with nothing due, instrumented with a scan counter so a
    regression to busy-looping shows up as a call count, not just a timing
    hunch."""

    def __init__(self, config: AppConfig) -> None:
        self.config = config
        self.scans = 0

    def games_with_due_deadlines(self, now: str) -> tuple:
        self.scans += 1
        return ()


def test_service_idles_between_turns() -> None:
    """req~ops.cost~1: between turns the scheduler waits on its stop event for
    the configured tick interval rather than busy-waiting, so an idle game
    costs nothing.

    Drives the real thread through `start()`/`stop()` rather than calling
    `tick_once` directly — `tick_once` never touches `_loop` or
    `self.running`, so it cannot exercise the mechanism the requirement is
    actually about: `_loop`'s interruptible
    `self._stop.wait(self.config.scheduler_tick_seconds)`. A short tick
    keeps the observation window fast; the margins below are wide (orders of
    magnitude, not tight bounds) so a slow CI box does not make this flaky.
    """
    tick_seconds = 3.0
    config = replace(_config(), scheduler_tick_seconds=int(tick_seconds))
    repo = _NoWorkRepo(config)
    sched = Scheduler(config, repo=repo)

    assert sched.running is False
    sched.start()
    try:
        assert sched.running is True, "start() must launch the tick thread"

        # Idle-footprint assertion: with nothing due, `_loop` scans once (the
        # immediate catch-up pass on start) and then parks on `_stop.wait`
        # for the full tick — it must NOT keep calling back into the repo. A
        # busy `while True: tick_once()` regression would run many hundreds
        # of scans in this window; an honest idle wait runs at most a
        # couple.
        time.sleep(0.3)
        assert repo.scans <= 2, (
            f"expected the scheduler to idle between ticks (<=2 scans in "
            f"0.3s against a {tick_seconds}s tick); saw {repo.scans} scans, "
            f"which looks like a busy loop rather than an interruptible wait"
        )
    finally:
        stop_started = time.monotonic()
        stopped = sched.stop(timeout_seconds=5.0)
        stop_elapsed = time.monotonic() - stop_started

    # Interrupt assertion: this is the one that actually pins `_stop.wait`
    # being interruptible rather than a plain sleep. `stop()` is called well
    # inside the tick interval (the loop is parked in its wait at this
    # point), so an interruptible wait wakes and joins in a small fraction
    # of a second; a non-interruptible sleep-alike would instead block
    # until the remaining tick elapses (~2.7s here). The threshold below
    # gives a wide margin either way while still catching that regression.
    assert stopped is True, "stop() must join the tick thread within the timeout"
    assert sched.running is False
    assert stop_elapsed < tick_seconds / 2, (
        f"stop() took {stop_elapsed:.3f}s to join against a {tick_seconds}s "
        f"tick -- the wait does not look interruptible"
    )
