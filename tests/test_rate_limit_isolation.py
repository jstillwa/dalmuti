"""The per-workspace rate-limit budget is per test, not per process.

`http_api._RATE_STATE` is module-level and windowed on wall-clock minutes, so
without an inter-test reset every test in a process that drives `handle()`
against the same workspace spends from one shared 120-request budget — and the
tests reusing `http_support.slash_body`'s default `T_WORKSPACE` sit a handful of
requests below that cliff. The two tests below each spend two thirds of the
budget on ONE workspace in ONE window: together they exceed it, so they pass
only because `conftest.fresh_rate_limit_budget` clears the state between them.

They are a guard, not a gate — no requirement asks for this behavior; the
suite's freedom from a cross-test rate-limit flake does.
"""

from __future__ import annotations

import sys
from collections.abc import Iterator
from pathlib import Path

import pytest

from dalmuti4 import commands
from dalmuti4.http_api import (
    RATE_LIMIT_PER_WORKSPACE_PER_MINUTE,
    handle,
    rate_limited,
)

sys.path.insert(0, str(Path(__file__).resolve().parent / "support"))
from http_support import (  # noqa: E402
    FakeRepo,
    build_config,
    slack_adapter,
    slack_request,
    slash_body,
)

WORKSPACE = "T_shared_budget"
NOW = "2000000"
"""A fixed epoch: every call below falls in one window, so nothing here depends
on when the suite runs or on the limiter's own window rollover."""

SPEND = RATE_LIMIT_PER_WORKSPACE_PER_MINUTE * 2 // 3
"""Two thirds of the budget each, so the pair overspends a shared one."""


@pytest.fixture
def bound_fake_repo() -> Iterator[FakeRepo]:
    """Bind a fake Repository for the router, restoring the prior binding after
    so the process-wide binding never leaks between tests."""
    prior = commands._repository
    repo = FakeRepo(build_config())
    commands.bind_repository(repo)
    try:
        yield repo
    finally:
        commands.bind_repository(prior)


def _spend_two_thirds_of_the_budget() -> None:
    for n in range(SPEND):
        assert rate_limited(WORKSPACE, NOW) is False, (
            f"request {n + 1} of {SPEND} was shed, so this test began with a "
            f"budget another test had already spent")


def test_a_first_test_spends_most_of_one_workspace_budget() -> None:
    _spend_two_thirds_of_the_budget()


def test_b_the_next_test_gets_that_budget_back(
        bound_fake_repo: FakeRepo) -> None:
    """The same workspace, the same window, a fresh budget.

    Ends at the HTTP boundary the flake actually surfaces at: a signed request
    from this workspace must be served, not shed, after a sibling test has
    spent most of a process-shared budget on it.
    """
    _spend_two_thirds_of_the_budget()

    request = slack_request(slash_body(team_id=WORKSPACE), received_at=NOW)
    response = handle(request, build_config(), {"slack": slack_adapter()},
                      "POST", "/slack/commands")
    assert response.status == 200, (
        f"the HTTP boundary answered {response.status}; a 429 means the "
        f"rate-limit budget carried over from another test")
    assert len(bound_fake_repo.created) == 1, (
        "the request must have reached the router, not been shed before it")
