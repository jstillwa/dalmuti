"""Shared test fixtures and the real enumerations the gates parameterize over.

The helpers here are filled rather than stubbed on purpose: a gate that claims
to run "per clause" or "per platform" must derive that list from the artifact,
not from a hand-copied literal that silently drifts.

The conventions a test must satisfy live beside the fakes and fixtures they
constrain, under `tests/support/contracts/`: fake fidelity per platform,
fixture-producer parity, and private-message selection.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
from collections.abc import Iterator
from functools import lru_cache
from pathlib import Path
from typing import TYPE_CHECKING

import pytest

from dalmuti4.contracts import AppConfig, Surface, Variant

if TYPE_CHECKING:
    from dalmuti4.store import Repository

PROJECT_ROOT = Path(__file__).resolve().parent.parent
DECOMP = PROJECT_ROOT / "decomposition"
RULES_DIR = PROJECT_ROOT / "src" / "dalmuti4" / "rules"

CLAUSE_HEADING = re.compile(r"^#{3,4}\s+((?:GD|PR)-\d+[a-z]?)\s*\|", re.M)


def digest_clause_ids(digest_name: str) -> tuple[str, ...]:
    """Every clause id defined by a vendored digest.

    This is the enumeration req~q.rules-fidelity~1's coverage gate runs over.
    """
    text = (RULES_DIR / digest_name).read_text(encoding="utf-8")
    return tuple(CLAUSE_HEADING.findall(text))


def all_clause_ids() -> tuple[str, ...]:
    return digest_clause_ids("dalmuti.md") + digest_clause_ids("president.md")


def manifest() -> dict:
    return json.loads((DECOMP / "manifest.json").read_text(encoding="utf-8"))


def feature_ids() -> tuple[str, ...]:
    """Every headline feature, from the manifest."""
    return tuple(f["id"] for f in manifest().get("features", []))


@lru_cache(maxsize=1)
def collectable_node_ids() -> frozenset[str]:
    """Every `tests/<file>.py::<name>` node id pytest can actually collect.

    One nested `--collect-only` run, cached for the session because it is the
    single most expensive thing in the pure lane and two gates now want it.

    Keyed on the FULL node id, file path included — never a bare function name.
    `name in collected` would pass a citation naming the wrong file as long as
    some same-named function exists anywhere, and this repo has real collisions
    — the per-platform adapter gates mirror each other by design, so
    tests/test_gate_dom_adapter_slack.py::test_board_posts_first_then_updates_in_place
    and
    tests/test_gate_dom_adapter_mattermost.py::test_board_posts_first_then_updates_in_place
    are two different tests sharing one name. Both the exact collected id and the id with
    any `[param]` suffix stripped are included, so a citation written against
    the bare function name of a parametrized test still resolves without
    matching by name alone.

    The subprocess deliberately does NOT inherit DATABASE_URL. `--collect-only`
    never executes a fixture body, so `truncate_all()` cannot run regardless,
    but dropping it means no collection run can ever be the thing that reaches
    for a live database.
    """
    env = {k: v for k, v in os.environ.items() if k != "DATABASE_URL"}
    env["PYTHONPATH"] = str(PROJECT_ROOT / "src")
    collected = subprocess.run(
        [sys.executable, "-m", "pytest", "--collect-only", "-q",
         str(PROJECT_ROOT / "tests")],
        capture_output=True, text=True, cwd=PROJECT_ROOT, env=env,
    ).stdout

    ids: set[str] = set()
    for line in collected.splitlines():
        line = line.strip()
        if "::" not in line or line.startswith("="):
            continue
        file_part, _, node_part = line.partition("::")
        if not file_part.startswith("tests/") or " " in node_part:
            continue
        ids.add(f"{file_part}::{node_part}")
        ids.add(f"{file_part}::{node_part.split('[', 1)[0]}")
    return frozenset(ids)


PLATFORMS = ("slack", "mattermost")
"""Every shipped platform. req~q.compatibility~1's gate is parameterized over
this, so a single-platform test can never satisfy it."""

VARIANTS = tuple(variant.value for variant in Variant)
"""Every shipped ruleset. Rule gates run per variant for the same reason.

DERIVED from `contracts.Variant`, not hand-copied. A hand-written literal is a
second source of truth that drifts silently: a new variant added to the enum
would simply never be gated, and nothing would say so."""

SURFACES = tuple(surface.value for surface in Surface)
"""Every rendered surface of req~ux.presentation~1, derived from
`contracts.Surface` for the reason above — and it HAD drifted. The literal
listed four surfaces and the enum has five; `rules` was added to the enum and
never to this tuple, so all three gates parameterized over it silently skipped
the rules surface while reading as though they covered everything."""


@pytest.fixture(autouse=True)
def fresh_rate_limit_budget() -> None:
    """Give every test the full per-workspace inbound rate budget.

    `http_api._RATE_STATE` is module-level and counts per fixed wall-clock
    minute, so within one process every test that drives `handle()` against the
    same workspace spends from one 120-request budget — and the tests reusing
    `http_support.slash_body`'s default `T_WORKSPACE` sit a few requests below
    that cliff, where whichever test happens to run last is shed. Clearing the
    map is the whole reset: counting is per fixed window, so an absent entry is
    indistinguishable from a window's first request.

    Held under the limiter's own lock, because a boundary test's
    `ThreadingHTTPServer` may still be draining a request as the next test
    starts. Imported lazily so the pure lane's conftest keeps importing nothing
    heavier than `contracts` at module scope.

    Tests that assert the limit BINDS are unaffected: each spends its whole
    budget within one test body, which is exactly what a fresh budget makes
    reproducible.
    """
    from dalmuti4 import http_api

    with http_api._RATE_LOCK:
        http_api._RATE_STATE.clear()


@pytest.fixture
def project_root() -> Path:
    return PROJECT_ROOT


@pytest.fixture
def boot_env() -> dict[str, str]:
    """Environment sufficient for the composition root to start.

    Used by the boot and deployment gates, which spawn the real entrypoint
    rather than an in-process proxy (req~rt.build-release-run~1).
    """
    return {
        "DATABASE_URL": "postgresql://localhost/dalmuti4_test",
        # Stated explicitly rather than left to load_config's default. These
        # gates supply Slack credentials and assert on a Slack deployment, so
        # the platform they boot must be their own choice — not whatever the
        # default happens to be. (It is `mattermost` now, and a boot env that
        # rode the default started demanding MATTERMOST_* the moment it moved.)
        "ENABLED_PLATFORMS": "slack",
        "SLACK_SIGNING_SECRET": "test-secret",
        "SLACK_BOT_TOKEN": "xoxb-test",
        "PORT": "8123",
    }


def _test_config() -> AppConfig | None:
    """An AppConfig pointing at the test database, or None when DATABASE_URL is
    unset. `dalmuti4.contracts` is a plain-dataclass module (no psycopg), so
    importing `AppConfig` at module scope keeps the pure lane free of the
    driver import that only `dalmuti4.store` pulls in."""
    url = os.environ.get("DATABASE_URL")
    if not url:
        return None
    return AppConfig(
        database_url=url,
        port=8123,
        enabled_platforms=("slack",),
        reminder_interval_hours=24,
        stall_threshold_hours=48,
        lobby_expiry_days=7,
        scheduler_tick_seconds=300,
    )


@pytest.fixture
def app_config() -> AppConfig:
    config = _test_config()
    if config is None:
        pytest.skip("requires DATABASE_URL (real PostgreSQL, D-002)")
    return config


@pytest.fixture
def postgres(app_config: AppConfig) -> Iterator[Repository]:
    """A connected Repository against a migrated, truncated test database.

    Truncates all data tables before each test for isolation; the concurrent-
    commit test (which needs two real committed transactions) uses this same
    clean slate and cleans up after itself.
    """
    from dalmuti4.store import Repository, apply_migrations

    migrations = Path(__file__).resolve().parent.parent / "src" / "dalmuti4" / "migrations"
    apply_migrations(app_config, migrations)
    repo = Repository(app_config)
    repo.connect()
    repo.truncate_all()
    try:
        yield repo
    finally:
        repo.close()
