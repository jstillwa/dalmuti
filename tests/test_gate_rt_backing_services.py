"""Gate for rt.backing-services.

Verify method: resource swap.

# oft: test -> req~rt.backing-services~1
"""

from __future__ import annotations

import os
from urllib.parse import urlsplit
from dataclasses import replace
from pathlib import Path

import pytest

from conftest import _test_config
from dalmuti4 import commands
from dalmuti4.contracts import AppConfig, AuditEvent, GameCommand, GameRecord, Variant

_DB2 = os.environ.get("DATABASE_URL_2")

_LOOPBACK = {"localhost", "127.0.0.1", "::1", "0.0.0.0"}


def _endpoint(url: str) -> tuple[str, int]:
    """The instance a URL connects to, canonicalized: an omitted port is
    PostgreSQL's default 5432, and the loopback spellings are one address.
    Broader DNS/CNAME aliasing stays out of scope — the predicate guards the
    duplicated/shortcut shapes a maintainer actually writes."""
    parts = urlsplit(url)
    try:
        port = parts.port or 5432
    except ValueError:
        # A malformed port is not a distinct instance of anything — fail the
        # swap pair loudly rather than crash the gate with a bare traceback.
        return (f"malformed:{url}", -1)
    host = (parts.hostname or "").lower()
    if host in _LOOPBACK:
        host = "127.0.0.1"
    return host, port


def _distinct_instances(url_a: str, url_b: str) -> bool:
    """Whether two URLs name distinct backing instances.

    The gate's only admission predicate beyond presence: a duplicated second
    URL — or the same instance spelled two ways (default port omitted,
    loopback aliases) — must fail the swap proof, not pass it twice over the
    same server.
    """
    return _endpoint(url_a) != _endpoint(url_b)


def test_the_distinctness_predicate_itself() -> None:
    """Same host:port pairs are not distinct instances, whatever the database
    or credentials say; a different port is. Pure unit pin — no database."""
    assert not _distinct_instances(
        "postgresql://u:p@db1:5432/a", "postgresql://u:p@db1:5432/b")
    assert not _distinct_instances(
        "postgresql://u:p@db1:5432/a", "postgresql://u:p@db1:5432/a")
    # The same instance spelled two ways (codex F49-01): the omitted default
    # port, and the loopback aliases, are one endpoint.
    assert not _distinct_instances(
        "postgresql://u:p@db1/a", "postgresql://u:p@db1:5432/a")
    assert not _distinct_instances(
        "postgresql://u:p@localhost:5432/a", "postgresql://u:p@127.0.0.1:5432/a")
    assert _distinct_instances(
        "postgresql://u:p@db1:5432/a", "postgresql://u:p@db1:5433/a")
    assert _distinct_instances(
        "postgresql://u:p@localhost/a", "postgresql://u:p@db2:5432/a")
    # A malformed port answers an unmatchable endpoint: identical malformed
    # URLs are not distinct (the gate's assert fails them loudly), and a
    # malformed one beside a good one is distinct, so the gate proceeds and
    # the malformed lane's round trip fails on its own.
    assert not _distinct_instances("postgresql://u:p@db1:bad/a",
                                   "postgresql://u:p@db1:bad/a")
    assert _distinct_instances("postgresql://u:p@db1:bad/a",
                               "postgresql://u:p@db1:5432/a")


_MIGRATIONS = Path(__file__).resolve().parent.parent / "src" / "dalmuti4" / "migrations"


@pytest.mark.skipif(
    not (os.environ.get("DATABASE_URL") and _DB2),
    reason="requires DATABASE_URL + DATABASE_URL_2 (two PostgreSQL instances, D-002)",
)
def test_repository_contract_holds_across_configured_instances() -> None:
    """The same repository round trip — create a game, load it back by
    channel, and confirm its event receipt — passes against two distinct
    configured backing instances with no code change.

    is_ready() alone would only prove connectivity, not that the contract
    holds: a round trip through create_game/load_by_channel/find_event_receipt
    exercises the games, event_receipts, and audit_log tables together (the
    one atomic unit create_game writes), so a second instance missing a
    migration or diverged schema fails this loudly rather than passing a bare
    ping.
    """

    from dalmuti4.store import EventReceipt, Repository, apply_migrations

    base = _test_config()
    assert base is not None

    assert _distinct_instances(base.database_url, _DB2), (  # type: ignore[arg-type]
        "the two URLs resolve to the same host:port — a duplicated "
        "DATABASE_URL_2 would certify the swap property against ONE "
        "instance; fail loudly instead of passing green")

    for url in (base.database_url, _DB2):
        cfg = replace(base, database_url=url)
        apply_migrations(cfg, _MIGRATIONS)
        repo = Repository(cfg)
        repo.connect()
        repo.truncate_all()
        try:
            assert repo.is_ready() is True

            installation_id = repo.upsert_installation("slack", "W-swap", "ref")
            state = {"seats": ["p0"], "round_limit": None}
            record = GameRecord("G-swap", 1, Variant.GREAT_DALMUTI, "lobby", state)
            receipt = EventReceipt("slack", "E-swap", "G-swap", "accepted", "")
            audit = AuditEvent("game.created", "G-swap", "p0", "accepted", {})

            created = repo.create_game(
                record, installation_id, "C-swap", receipt, (audit,))
            assert created.version == 1
            assert created.state == state

            loaded = repo.load_by_channel("C-swap")
            assert loaded is not None
            assert loaded.game_id == "G-swap"
            assert loaded.state == state

            found = repo.find_event_receipt("slack", "E-swap")
            assert found is not None and found.outcome == "accepted"
        finally:
            # Leave both instances clean — this test is the only caller that
            # touches DATABASE_URL_2, and its residue must not affect reruns.
            repo.truncate_all()
            repo.close()


def _router_config() -> AppConfig:
    """A minimal AppConfig so the fake repo can answer route()'s `repo.config`
    read: a play that doesn't end the round stamps a next-turn pacing
    deadline from the configured hours before route() ever reaches
    commit_turn (route()'s `writes_deadline` / `pacing.next_deadline` step)."""
    return AppConfig(
        database_url="postgresql://unused/none", port=8123,
        enabled_platforms=("slack",), reminder_interval_hours=24,
        stall_threshold_hours=48, lobby_expiry_days=7,
        scheduler_tick_seconds=300,
    )


def _two_seat_state() -> dict[str, object]:
    """A trick_open state for two seats, each holding a low card plus a
    padding pair: seat 0's play at rank 5 doesn't empty its hand, so the
    round stays open and route() reaches the commit path rather than a
    round-boundary one."""
    return {
        "variant": "great-dalmuti",
        "seats": ["p0", "p1"],
        "hands": {"0": {"5": 1, "9": 2}, "1": {"6": 1, "9": 2}},
        "trick_state": "trick_open",
        "current_seat": 0,
        "consecutive_passes": 0,
        "seats_holding_cards": [0, 1],
        "last_seat_to_play": None,
        "finish_order": [],
        "pile": {"is_open": True, "rank": 0, "count": 0, "played_by_seat": -1},
    }


class _DownRepo:
    """A repository backing one routable active game whose commit_turn always
    faults with a generic (non-VersionConflict) exception — standing in for
    an unreachable datastore, the case route()'s bare `except Exception:` around
    `repo.commit_turn` guards against.

    Tracks every call a successful or conflicted commit would also make
    (write_audit, clear_deadline), so the test can prove none of them fired.
    """

    def __init__(self) -> None:
        self.config = _router_config()
        self.commit_attempts = 0
        self.write_audit_calls: list[object] = []
        self.clear_deadline_calls: list[str] = []

    def find_event_receipt(self, platform: str, event_id: str) -> None:
        return None

    def load_by_channel(self, channel_id: str) -> GameRecord:
        return GameRecord("G1", 1, Variant.GREAT_DALMUTI, "active",
                          _two_seat_state())

    def commit_turn(self, record: GameRecord, expected_version: int,
                    receipt: object, audit_events: tuple,
                    deadline: object = None, play: object = None,
                    retire_board: bool = False) -> GameRecord:
        self.commit_attempts += 1
        raise RuntimeError("datastore down")

    def write_audit(self, event: object) -> None:
        self.write_audit_calls.append(event)

    def clear_deadline(self, game_id: str) -> None:
        self.clear_deadline_calls.append(game_id)


def test_datastore_unavailable_is_a_transient_failure() -> None:
    """An unreachable datastore yields a transient-failure denial and no
    state change.

    Drives a legal `play` through the real commands.route() against a repo
    double whose commit_turn always faults generically (not VersionConflict,
    so this lands in commands.py's except-Exception branch rather than the
    "table has moved" one just above it). Asserts both halves of the
    requirement: the denial text, and that nothing was persisted — no audit
    write, no deadline clear, and an empty Dispatch.audit tuple (this branch
    writes no audit, unlike the VersionConflict branch beside it).
    """
    prior = commands._repository
    repo = _DownRepo()
    commands.bind_repository(repo)  # type: ignore[arg-type]
    try:
        dispatch = commands.route(
            GameCommand(game_id="G1", channel_id="C1", actor_id="p0",
                        verb="play",
                        args={"seat": "0", "rank": "5", "count": "1"},
                        event_id="E-down", platform="slack"))

        assert repo.commit_attempts == 1, (
            "the scenario must actually reach commit_turn, not fail earlier"
        )
        assert dispatch.denial is not None
        assert "temporary problem" in dispatch.denial
        assert "saving" in dispatch.denial
        assert dispatch.audit == (), (
            "the generic-exception branch writes no audit (unlike the "
            "VersionConflict branch above it)"
        )
        assert repo.write_audit_calls == [], "no audit was persisted"
        assert repo.clear_deadline_calls == [], (
            "a failed commit never reaches the post-commit deadline clear"
        )
    finally:
        commands.bind_repository(prior)


def test_a_datastore_outage_is_visible_to_the_operator(capsys) -> None:
    """A datastore outage must leave a trace an operator can find.

    The user is told "a temporary problem prevented saving"; before this the
    operator was told nothing at all -- no audit, no log line, no counter --
    while every sibling branch of route() emits one. An outage that only the
    player can see is an outage nobody pages on.

    The trace is deliberately a LOG LINE plus a COUNTER, not an audit event.
    `repo.write_audit` targets the very datastore that just failed, so an
    audit-based fix would raise inside the handler in exactly the outage case
    it exists to report. `telemetry.log_event` writes to stdout, which works
    whether or not Postgres does.

    This asserts alongside `test_datastore_unavailable_is_a_transient_failure`,
    which pins `dispatch.audit == ()` and `write_audit_calls == []`; both stay
    true, and must -- they are what makes the log-and-counter shape the correct
    one rather than merely a convenient one.
    """
    import json

    from dalmuti4 import telemetry

    prior = commands._repository
    repo = _DownRepo()
    commands.bind_repository(repo)  # type: ignore[arg-type]
    telemetry.reset()
    try:
        capsys.readouterr()
        dispatch = commands.route(
            GameCommand(game_id="G1", channel_id="C1", actor_id="p0",
                        verb="play",
                        args={"seat": "0", "rank": "5", "count": "1"},
                        event_id="E-down-obs", platform="slack"))
        captured = capsys.readouterr().out
    finally:
        commands.bind_repository(prior)

    assert dispatch.denial is not None and "temporary problem" in dispatch.denial
    assert repo.write_audit_calls == [], (
        "the fix must not write an audit -- that targets the failed datastore"
    )

    lines = [json.loads(line) for line in captured.splitlines() if line.strip()]
    matching = [ln for ln in lines if ln.get("event") == "commit.failed"]
    assert len(matching) == 1, (
        f"exactly one commit.failed log line, got {lines!r}")
    entry = matching[0]
    assert entry["game_id"] == "G1"
    assert entry["verb"] == "play"
    assert "RuntimeError" in str(entry["error"]), (
        "the operator needs the exception TYPE to tell an outage from a bug")

    assert telemetry.snapshot().datastore_failures == 1, (
        "the outage must advance a counter /healthz exposes, so it is alertable "
        "without log search"
    )


def test_a_datastore_outage_creating_a_game_is_visible_too(capsys) -> None:
    """The `create` path has the identical silent-failure branch.

    `repo.create_game` raising generically returns "a temporary problem
    prevented creating the game" with no audit, no log and no counter, exactly
    as `commit_turn` did. It shares the counter -- an operator alerting on a
    datastore outage does not care which verb hit it first -- and is
    distinguished by the log line's `event`.
    """
    import json

    from dalmuti4 import telemetry

    class _DownOnCreate(_DownRepo):
        def load_by_channel(self, channel_id: str):
            return None

        def resolve_installation(self, platform: str, workspace_id: str) -> str:
            return "I1"

        def create_game(self, record, installation_id, channel_id, receipt,
                        audit_events, deadline=None):
            raise RuntimeError("datastore down")

    prior = commands._repository
    repo = _DownOnCreate()
    commands.bind_repository(repo)  # type: ignore[arg-type]
    telemetry.reset()
    try:
        capsys.readouterr()
        dispatch = commands.route(
            GameCommand(game_id="", channel_id="C1", actor_id="p0",
                        verb="create",
                        args={"variant": "great-dalmuti", "workspace_id": "W1"},
                        event_id="E-create-down", platform="slack"))
        captured = capsys.readouterr().out
    finally:
        commands.bind_repository(prior)

    assert dispatch.denial is not None
    assert "temporary problem" in dispatch.denial
    assert repo.write_audit_calls == [], "no audit against the failed datastore"

    lines = [json.loads(line) for line in captured.splitlines() if line.strip()]
    matching = [ln for ln in lines if ln.get("event") == "create.failed"]
    assert len(matching) == 1, (
        f"exactly one create.failed log line, got {lines!r}")
    assert "RuntimeError" in str(matching[0]["error"])
    assert telemetry.snapshot().datastore_failures == 1


def test_a_datastore_outage_during_self_install_is_transient_not_a_500() -> None:
    """The pre-route lazy self-install must fail like every other datastore
    fault: acknowledge, tell the player it is transient, change nothing.

    A signed, workspace-bearing command reaches `upsert_installation` BEFORE
    `commands.route()`, so an unreachable datastore there used to raise
    straight through `plan()` into `do_POST`'s catch-all — a raw 500 — while
    every route-level fault already answered with the transient-failure ack
    the backing-service obstacle requires. The operator trace mirrors the
    route-level branches: a log line plus the `datastore_failures` counter,
    deliberately not an audit, because the audit sink IS the datastore that
    just failed.
    """
    import sys

    sys.path.insert(0, str(Path(__file__).resolve().parent / "support"))
    from http_support import build_config, slack_adapter, slack_request, slash_body

    from dalmuti4 import http_api, telemetry

    class _DownInstallRepo:
        def __init__(self) -> None:
            self.installs = 0

        def upsert_installation(self, platform: str, workspace_id: str,
                                token_ref: str) -> None:
            self.installs += 1
            raise RuntimeError("datastore down")

        def find_event_receipt(self, platform: str, event_id: str):
            raise AssertionError(
                "route() must not run when the self-install already failed")

    telemetry.reset()
    repo = _DownInstallRepo()
    prior = commands._repository
    commands.bind_repository(repo)  # type: ignore[arg-type]
    try:
        response = http_api.handle(
            slack_request(slash_body(text="create great-dalmuti")),
            build_config(), {"slack": slack_adapter()},
            "POST", "/slack/commands")
    finally:
        commands.bind_repository(prior)

    assert repo.installs == 1, "the scenario must actually reach the install"
    assert response.status == 200, (
        f"a datastore fault must be acknowledged, not surfaced as an "
        f"internal error; got {response.status}")
    assert b"temporary problem" in response.body, (
        f"the player is told the failure is transient; got {response.body!r}")
    assert telemetry.snapshot().datastore_failures == 1, (
        "the outage must be visible to the operator via the counter")


def test_a_datastore_outage_inside_route_is_transient_not_a_500() -> None:
    """route()'s OWN datastore touches must fail transiently at the boundary.

    The self-install canary shields workspace-bearing traffic in the
    steady-state outage, but a workspace-less Mattermost action skips it by
    pinned design, and any request can meet a fault that begins mid-flight —
    both then hit route()'s unguarded surfaces (the entry receipt read,
    `load_by_channel`, the refusal-path audit writes) and answered a raw
    500 with no counter and no log line. The narrow guard around `route()`
    in `plan()` now answers every such raise with the same transient shape
    the commit and self-install branches already had. Two cells pinned: a
    READ fault (the entry receipt) and a refusal-path AUDIT-WRITE fault.
    """
    import sys

    sys.path.insert(0, str(Path(__file__).resolve().parent / "support"))
    from http_support import build_config, slack_adapter, slack_request, slash_body

    from dalmuti4 import http_api, telemetry

    class _ReadDownRepo:
        def upsert_installation(self, platform, workspace_id, token_ref):
            pass  # the canary passes; the fault begins mid-request

        def find_event_receipt(self, platform, event_id):
            raise RuntimeError("datastore down at the entry receipt read")

    class _AuditDownRepo:
        def upsert_installation(self, platform, workspace_id, token_ref):
            # The canary passes here too: this repo's fault is the audit write
            # below, so the self-install must succeed for the request to reach
            # it.
            pass

        def find_event_receipt(self, platform, event_id):
            return None

        def write_audit(self, event):
            raise RuntimeError("datastore down at the refusal audit write")

    for repo, text in ((_ReadDownRepo(), "create great-dalmuti"),
                       (_AuditDownRepo(), "frobnicate")):
        telemetry.reset()
        prior = commands._repository
        commands.bind_repository(repo)  # type: ignore[arg-type]
        try:
            response = http_api.handle(
                slack_request(slash_body(text=text)),
                build_config(), {"slack": slack_adapter()},
                "POST", "/slack/commands")
        finally:
            commands.bind_repository(prior)

        assert response.status == 200, (
            f"{type(repo).__name__}: a datastore fault must be acknowledged, "
            f"not surfaced as an internal error; got {response.status}")
        assert b"temporary problem" in response.body, (
            f"{type(repo).__name__}: the player is told the failure is "
            f"transient; got {response.body!r}")
        assert telemetry.snapshot().datastore_failures == 1, (
            f"{type(repo).__name__}: the outage must reach the operator's "
            f"counter")
