"""Gate for dom.dalmuti4.repository.

Verify method: crud contract against real PostgreSQL.
Skeletal by design at Phase 6: each function names the invariant it
will enforce once the node's body is filled.

# oft: test -> req~dom.dalmuti4.repository~1
"""

from __future__ import annotations

import json
import os
from dataclasses import replace

import psycopg
import pytest

from dalmuti4.contracts import AppConfig, AuditEvent, GameRecord, Variant
from dalmuti4.store import (
    BoardMessage,
    EventReceipt,
    GameCodeTaken,
    GameExists,
    Repository,
    VersionConflict,
)

pytestmark = pytest.mark.skipif(
    not os.environ.get("DATABASE_URL"),
    reason="requires DATABASE_URL (real PostgreSQL, D-002); skipped on the pure lane",
)


def _record(state: dict[str, object] | None = None, version: int = 1) -> GameRecord:
    return GameRecord(
        game_id="G1",
        version=version,
        variant=Variant.GREAT_DALMUTI,
        status="active",
        state=state if state is not None else {"turn": 0},
    )


def _seed_installation(repo: Repository, installation_id: str = "I1",
                       platform: str = "slack", workspace_id: str = "W1") -> str:
    """Insert one installation row and return its id, so tests that only need
    a valid installation_id foreign key don't have to seed a whole game."""
    with repo.connection() as conn:
        conn.execute(
            "INSERT INTO installations (installation_id, platform, workspace_id, "
            "bot_token_ref) VALUES (%s, %s, %s, 'ref')",
            (installation_id, platform, workspace_id),
        )
    return installation_id


def _lobby_record(game_id: str = "G1",
                  state: dict[str, object] | None = None) -> GameRecord:
    return GameRecord(
        game_id=game_id,
        version=1,
        variant=Variant.GREAT_DALMUTI,
        status="lobby",
        state=state if state is not None else {"seats": ["p0"], "round_limit": None},
    )


def _seed_active_game(repo: Repository, state: dict[str, object]) -> None:
    with repo.connection() as conn:
        conn.execute(
            "INSERT INTO installations (installation_id, platform, workspace_id, "
            "bot_token_ref) VALUES ('I1', 'slack', 'W1', 'ref')"
        )
        conn.execute(
            "INSERT INTO games (game_id, installation_id, channel_id, variant, "
            "status, version, round_limit, state) "
            "VALUES ('G1', 'I1', 'C1', 'great-dalmuti', 'active', 1, NULL, %s)",
            (json.dumps(state),),
        )


def test_state_round_trips_with_string_keyed_hands(postgres: Repository) -> None:
    """load_game returns the exact state that was stored, keeping hands
    str-keyed."""
    state = {"hands": {"0": {"5": 1, "9": 2}}, "current_seat": 0}
    _seed_active_game(postgres, state)
    record = postgres.load_game("G1")
    assert record.version == 1
    assert record.variant is Variant.GREAT_DALMUTI
    assert record.state == state
    assert record.state["hands"] == {"0": {"5": 1, "9": 2}}


def test_load_by_channel_returns_the_one_active_game(postgres: Repository) -> None:
    _seed_active_game(postgres, {"current_seat": 0})
    record = postgres.load_by_channel("C1")
    assert record is not None and record.game_id == "G1"
    assert postgres.load_by_channel("C-none") is None


def test_load_by_channel_returns_a_lobby_game(postgres: Repository) -> None:
    """load_by_channel returns a 'lobby' status game too, not only 'active' —
    a lobby occupies the channel and must be loadable for join/leave/start/
    cancel."""
    installation_id = _seed_installation(postgres)
    postgres.create_game(
        _lobby_record(state={"seats": ["p0"], "round_limit": None}),
        installation_id, "C-lobby",
        EventReceipt("slack", "E-lobby", "G1", "accepted", ""), (),
    )
    record = postgres.load_by_channel("C-lobby")
    assert record is not None
    assert record.game_id == "G1"
    assert record.status == "lobby"


def test_a_short_code_is_stored_and_resolves_either_way(
        postgres: Repository) -> None:
    """The token in a typed play resolves against real SQL: by short code,
    however it was capitalized, and by hex id — which must keep working
    forever, because every prompt printed one into DM history."""
    installation_id = _seed_installation(postgres)
    postgres.create_game(
        replace(_lobby_record(), game_code="ace351"),
        installation_id, "C-code",
        EventReceipt("slack", "E-code", "G1", "accepted", ""), (),
    )

    assert postgres.load_by_channel("C-code").game_code == "ace351", (
        "the code must survive the round trip through every record read")
    for token in ("ace351", "ACE351", "Ace351", "G1"):
        found = postgres.load_live_game(token)
        assert found is not None and found.game_id == "G1", token
    assert postgres.load_live_game("zzz999") is None


def test_two_live_games_cannot_share_a_code(postgres: Repository) -> None:
    """`one_live_game_code` is the real guarantee — `mint_game_code`'s
    pre-check cannot see a creation racing it. The loser is told loudly, with
    its own exception, so route retries instead of showing a player a refusal
    about a vanity column."""
    installation_id = _seed_installation(postgres)
    postgres.create_game(
        replace(_lobby_record(), game_code="ace351"), installation_id, "C-a",
        EventReceipt("slack", "E-a", "G1", "accepted", ""), (),
    )

    with pytest.raises(GameCodeTaken):
        postgres.create_game(
            replace(_lobby_record(game_id="G2"), game_code="ace351"),
            installation_id, "C-b",
            EventReceipt("slack", "E-b", "G2", "accepted", ""), (),
        )


def test_a_dead_games_code_is_released_to_the_next_game(
        postgres: Repository) -> None:
    """Uniqueness is scoped to LIVE games so the namespace stays small enough
    to stay memorable. The other half of that bargain: once a game ends, its
    code stops resolving and the next game may take it."""
    installation_id = _seed_installation(postgres)
    postgres.create_game(
        replace(_lobby_record(), game_code="ace351"), installation_id, "C-a",
        EventReceipt("slack", "E-a", "G1", "accepted", ""), (),
    )
    with postgres.connection() as conn:
        conn.execute("UPDATE games SET status = 'complete' WHERE game_id = 'G1'")

    assert postgres.load_live_game("ace351") is None, (
        "an ended game must stop answering to its own code")
    postgres.create_game(
        replace(_lobby_record(game_id="G2"), game_code="ace351"),
        installation_id, "C-b",
        EventReceipt("slack", "E-b", "G2", "accepted", ""), (),
    )
    assert postgres.load_live_game("ace351").game_id == "G2"


def test_a_game_with_no_code_is_stored_and_never_collides(
        postgres: Repository) -> None:
    """A code must never be able to fail a game's creation, so a mint that
    gave up inserts NULL — and the partial index ignores NULLs, so any number
    of codeless games coexist."""
    installation_id = _seed_installation(postgres)
    for n, channel in ((1, "C-a"), (2, "C-b")):
        postgres.create_game(
            _lobby_record(game_id=f"G{n}"), installation_id, channel,
            EventReceipt("slack", f"E-{n}", f"G{n}", "accepted", ""), (),
        )

    assert postgres.load_by_channel("C-a").game_code is None
    assert postgres.load_by_channel("C-b").game_code is None


def test_resolve_installation_returns_id_or_none(postgres: Repository) -> None:
    """A seeded (platform, workspace_id) resolves to its installation_id; an
    absent pair resolves to None."""
    installation_id = _seed_installation(
        postgres, installation_id="I-resolve", platform="slack",
        workspace_id="W-resolve",
    )
    assert postgres.resolve_installation("slack", "W-resolve") == installation_id
    assert postgres.resolve_installation("slack", "W-absent") is None
    assert postgres.resolve_installation("mattermost", "W-resolve") is None


def test_upsert_installation_creates_and_is_idempotent(postgres: Repository) -> None:
    """upsert_installation lazily creates one installation row, returns a
    deterministic id, and a second call with the same (platform, workspace_id)
    returns the same id and adds no duplicate row."""
    first = postgres.upsert_installation("slack", "W-upsert", "config:slack")
    assert first == "slack:W-upsert", "the fresh-insert id is deterministic"
    assert postgres.resolve_installation("slack", "W-upsert") == first

    second = postgres.upsert_installation("slack", "W-upsert", "config:slack-2")
    assert second == first, "a repeat upsert returns the same id (idempotent)"

    with postgres.connection() as conn:
        count = conn.execute(
            "SELECT count(*) FROM installations "
            "WHERE platform = 'slack' AND workspace_id = 'W-upsert'"
        ).fetchone()[0]
    assert count == 1, "no duplicate installation row was inserted"


def test_upsert_installation_coexists_with_a_pre_seeded_row(
        postgres: Repository) -> None:
    """When a row already exists for (platform, workspace_id) — e.g. a hand
    seed with its own installation_id — upsert returns that stored id and adds
    no row: ON CONFLICT DO UPDATE never rewrites the primary key, so existing
    seeds and lazy install coexist under the new UNIQUE (platform,
    workspace_id)."""
    _seed_installation(postgres, installation_id="seeded-1", platform="slack",
                       workspace_id="W-seed")
    returned = postgres.upsert_installation("slack", "W-seed", "config:slack")
    assert returned == "seeded-1", "the pre-seeded installation_id is preserved"

    with postgres.connection() as conn:
        count = conn.execute(
            "SELECT count(*) FROM installations WHERE workspace_id = 'W-seed'"
        ).fetchone()[0]
    assert count == 1, "the seeded row was updated in place, not duplicated"


def test_create_game_inserts_a_lobby_game_with_receipt_and_audit(
        postgres: Repository) -> None:
    """create_game inserts a new lobby game, its event receipt, and its
    audit(s) atomically; load_by_channel/find_event_receipt/audit_log all see
    the result."""
    installation_id = _seed_installation(postgres)
    state = {"seats": ["p0"], "host_seat": 0, "round_limit": 5}
    record = _lobby_record(state=state)
    receipt = EventReceipt("slack", "E-create", "G1", "accepted", "")
    audit = AuditEvent("game.created", "G1", "p0", "accepted", {})

    created = postgres.create_game(
        record, installation_id, "C-create", receipt, (audit,))
    assert created.version == 1
    assert created.status == "lobby"
    assert created.state == state

    loaded = postgres.load_by_channel("C-create")
    assert loaded is not None
    assert loaded.game_id == "G1"
    assert loaded.version == 1
    assert loaded.status == "lobby"
    assert loaded.state == state

    found = postgres.find_event_receipt("slack", "E-create")
    assert found is not None and found.outcome == "accepted"

    with postgres.connection() as conn:
        row = conn.execute(
            "SELECT event, actor_id, outcome FROM audit_log WHERE game_id = %s",
            ("G1",),
        ).fetchone()
    assert row == ("game.created", "p0", "accepted")


def test_create_game_is_atomic(postgres: Repository) -> None:
    """create_game folds the game INSERT, the receipt, and the audits into
    ONE transaction on ONE pooled connection: if the audit write fails, the
    whole unit rolls back and NO game row is inserted."""
    installation_id = _seed_installation(postgres)

    class FailingAuditRepo(Repository):
        def _write_audit_sql(self, conn: object, event: object) -> None:  # type: ignore[override]
            raise RuntimeError("simulated datastore failure during audit")

    failing = FailingAuditRepo(postgres.config)
    failing.connect()
    try:
        with pytest.raises(RuntimeError):
            failing.create_game(
                _lobby_record(), installation_id, "C-atomic",
                EventReceipt("slack", "E-atomic-create", "G1", "accepted", ""),
                (AuditEvent("game.created", "G1", "p0", "accepted", {}),),
            )
        assert postgres.load_by_channel("C-atomic") is None, (
            "the failed audit rolled back the game insert too"
        )
        assert postgres.find_event_receipt("slack", "E-atomic-create") is None, (
            "the failed audit rolled back the receipt too"
        )
        with postgres.connection() as conn:
            count = conn.execute(
                "SELECT count(*) FROM games WHERE game_id = 'G1'"
            ).fetchone()[0]
        assert count == 0, "no game row may survive a rolled-back create_game"
    finally:
        failing.close()


def test_second_live_game_in_channel_is_refused(postgres: Repository) -> None:
    """A channel already holding a live (lobby or active) game refuses a
    second create_game: GameExists is raised, naming the channel, and the
    first game is left intact."""
    installation_id = _seed_installation(postgres)
    first_state = {"seats": ["p0"], "round_limit": None}
    postgres.create_game(
        _lobby_record(game_id="G1", state=first_state), installation_id,
        "C-dupe", EventReceipt("slack", "E-first", "G1", "accepted", ""), (),
    )

    with pytest.raises(GameExists):
        postgres.create_game(
            _lobby_record(game_id="G2", state={"seats": ["p1"]}),
            installation_id, "C-dupe",
            EventReceipt("slack", "E-second", "G2", "accepted", ""), (),
        )

    record = postgres.load_by_channel("C-dupe")
    assert record is not None
    assert record.game_id == "G1"
    assert record.state == first_state
    assert record.version == 1
    # The refused game_id must not have been left behind by a partial write.
    with postgres.connection() as conn:
        count = conn.execute(
            "SELECT count(*) FROM games WHERE game_id = 'G2'"
        ).fetchone()[0]
    assert count == 0


def test_create_game_duplicate_game_id_is_not_mislabeled_as_gameexists(
    postgres: Repository,
) -> None:
    """A duplicate game_id in a DIFFERENT channel violates the games.game_id
    PRIMARY KEY, not the one_live_game_per_channel index — create_game must
    not mislabel that as GameExists, and the original game must be intact."""
    installation_id = _seed_installation(postgres)
    first_state = {"seats": ["p0"], "round_limit": None}
    postgres.create_game(
        _lobby_record(game_id="G-dup", state=first_state), installation_id,
        "C-a", EventReceipt("slack", "E-first", "G-dup", "accepted", ""), (),
    )

    with pytest.raises(psycopg.errors.UniqueViolation) as excinfo:
        postgres.create_game(
            _lobby_record(game_id="G-dup", state={"seats": ["p1"]}),
            installation_id, "C-b",
            EventReceipt("slack", "E-second", "G-dup", "accepted", ""), (),
        )
    assert not isinstance(excinfo.value, GameExists)

    record = postgres.load_by_channel("C-a")
    assert record is not None
    assert record.game_id == "G-dup"
    assert record.state == first_state
    assert record.version == 1
    # The second channel must not have gained a live game from the refused write.
    assert postgres.load_by_channel("C-b") is None


def test_connect_is_ready_and_close_are_idempotent(postgres: Repository) -> None:
    """A connected repository answers is_ready; close is safe to call twice."""
    assert postgres.is_ready() is True
    postgres.close()
    assert postgres.is_ready() is False
    postgres.close()  # idempotent


def test_optimistic_commit_rejects_stale_version(postgres: Repository) -> None:
    """Committing against a moved version raises VersionConflict and writes
    nothing.
    """
    _seed_active_game(postgres, {"n": 0})
    record = postgres.load_game("G1")
    assert record.version == 1

    # First commit succeeds and moves the version to 2.
    committed = postgres.commit_game(
        GameRecord("G1", 1, Variant.GREAT_DALMUTI, "active", {"n": 1}), 1
    )
    assert committed.version == 2

    # A second commit still holding version 1 must be refused, writing nothing.
    with pytest.raises(VersionConflict):
        postgres.commit_game(
            GameRecord("G1", 1, Variant.GREAT_DALMUTI, "active", {"n": 99}), 1
        )
    assert postgres.load_game("G1").state == {"n": 1}, (
        "the losing commit must not have written its state"
    )


def test_commit_turn_is_atomic_whole_or_nothing(postgres: Repository) -> None:
    """commit_turn folds the game update, the receipt, and the audits into ONE
    transaction on ONE pooled connection: if a later write in that unit fails,
    the earlier game update and receipt roll back with it — nothing persists."""
    _seed_active_game(postgres, {"n": 0})
    assert postgres.load_game("G1").version == 1

    class FailingAuditRepo(Repository):
        """A datastore fault during the audit write, injected at the SQL helper
        commit_turn actually calls."""
        def _write_audit_sql(self, conn: object, event: object) -> None:  # type: ignore[override]
            raise RuntimeError("simulated datastore failure during audit")

    failing = FailingAuditRepo(postgres.config)
    failing.connect()
    try:
        with pytest.raises(RuntimeError):
            failing.commit_turn(
                GameRecord("G1", 1, Variant.GREAT_DALMUTI, "active", {"n": 42}), 1,
                EventReceipt("slack", "E-atomic", "G1", "accepted", ""),
                (AuditEvent("command.accepted", "G1", "p0", "accepted", {}),),
            )
        record = postgres.load_game("G1")
        assert record.version == 1, "the failed audit rolled back the version bump"
        assert record.state == {"n": 0}, "the failed audit rolled back the state write"
        assert postgres.find_event_receipt("slack", "E-atomic") is None, (
            "the failed audit rolled back the receipt too (no D-010 hole)"
        )
    finally:
        failing.close()


def test_concurrent_commits_yield_exactly_one_winner(
        app_config: AppConfig) -> None:
    """Two concurrent commits at the same version: one succeeds, one
    conflicts, no lost update."""
    import threading

    setup = Repository(app_config)
    setup.connect()
    setup.truncate_all()
    _seed_active_game(setup, {"n": 0})
    setup.close()

    barrier = threading.Barrier(2)
    outcomes: list[str] = []
    lock = threading.Lock()

    def racer(value: int) -> None:
        repo = Repository(app_config)
        repo.connect()
        barrier.wait()
        try:
            repo.commit_game(
                GameRecord("G1", 1, Variant.GREAT_DALMUTI, "active", {"n": value}), 1
            )
            with lock:
                outcomes.append("won")
        except VersionConflict:
            with lock:
                outcomes.append("conflict")
        finally:
            repo.close()

    threads = [threading.Thread(target=racer, args=(v,)) for v in (1, 2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert sorted(outcomes) == ["conflict", "won"], (
        f"exactly one commit must win the version race, got {outcomes}"
    )
    check = Repository(app_config)
    check.connect()
    winner_state = check.load_game("G1").state
    assert winner_state in ({"n": 1}, {"n": 2})
    assert check.load_game("G1").version == 2
    check.truncate_all()
    check.close()


def test_one_pool_serves_many_concurrent_commits_without_corruption(
        postgres: Repository) -> None:
    """Many threads committing distinct games through ONE pooled Repository all
    succeed: the pool hands each thread its own connection, so concurrent
    do_POST threads never corrupt a shared one (the whole point of the pool)."""
    import threading

    game_count = 20  # exceeds max_size (10), so threads also contend for the pool
    with postgres.connection() as conn:
        conn.execute(
            "INSERT INTO installations (installation_id, platform, workspace_id, "
            "bot_token_ref) VALUES ('I1', 'slack', 'W1', 'ref')"
        )
        for i in range(game_count):
            conn.execute(
                "INSERT INTO games (game_id, installation_id, channel_id, variant, "
                "status, version, round_limit, state) "
                "VALUES (%s, 'I1', %s, 'great-dalmuti', 'active', 1, NULL, %s)",
                (f"G{i}", f"C{i}", json.dumps({"n": 0})),
            )

    barrier = threading.Barrier(game_count)
    errors: list[BaseException] = []
    lock = threading.Lock()

    def committer(i: int) -> None:
        barrier.wait()  # release all threads at once for maximum contention
        try:
            postgres.commit_turn(
                GameRecord(f"G{i}", 1, Variant.GREAT_DALMUTI, "active", {"n": i}), 1,
                EventReceipt("slack", f"E{i}", f"G{i}", "accepted", ""),
                (AuditEvent("command.accepted", f"G{i}", "p0", "accepted", {}),),
            )
        except BaseException as exc:  # noqa: BLE001 - record any thread failure
            with lock:
                errors.append(exc)

    threads = [threading.Thread(target=committer, args=(i,))
               for i in range(game_count)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert errors == [], f"no thread may error against the shared pool, got {errors!r}"
    for i in range(game_count):
        record = postgres.load_game(f"G{i}")
        assert record.version == 2, f"G{i} must be committed exactly once"
        assert record.state == {"n": i}, f"G{i} state must not be cross-wired"
        assert postgres.find_event_receipt("slack", f"E{i}") is not None


def test_event_receipt_makes_redelivery_idempotent(postgres: Repository) -> None:
    """A recorded event id returns its prior outcome without re-applying."""
    assert postgres.find_event_receipt("slack", "E1") is None
    postgres.record_event_receipt(
        EventReceipt("slack", "E1", "G1", "accepted", "2026-07-22T00:00:00Z")
    )
    found = postgres.find_event_receipt("slack", "E1")
    assert found is not None and found.outcome == "accepted"
    # A second record of the same key is a no-op, not a duplicate row / error.
    postgres.record_event_receipt(
        EventReceipt("slack", "E1", "G1", "accepted", "2026-07-22T00:01:00Z")
    )
    assert postgres.find_event_receipt("slack", "E1").outcome == "accepted"


def test_due_deadlines_are_computed_from_stored_absolute_times(
        postgres: Repository) -> None:
    """Deadline selection uses stored timestamps, not elapsed ticks."""
    _seed_active_game(postgres, {"n": 0})
    with postgres.connection() as conn:
        conn.execute(
            "INSERT INTO deadlines (game_id, game_version, awaiting_seat, "
            "reminder_due_at, stall_due_at, reminders_sent) VALUES "
            "('G1', 1, 0, '2026-07-22T00:00:00Z', '2026-07-23T00:00:00Z', 0)"
        )
    due = postgres.games_with_due_deadlines("2026-07-22T12:00:00Z")
    assert [r.game_id for r in due] == ["G1"]
    not_yet = postgres.games_with_due_deadlines("2026-07-21T00:00:00Z")
    assert not_yet == ()


def test_a_dead_game_with_a_surviving_deadline_is_not_scanned(
        postgres: Repository) -> None:
    """A cancelled or completed game is excluded from the due-deadline scan.

    `clear_deadline` is best-effort and runs AFTER the commit that ends a game,
    so a crash or a restart between the two leaves a deadlines row pointing at a
    dead game. `cancel` of an ACTIVE game preserves `trick_state`/`current_seat`,
    so without a status predicate every subsequent tick classifies the corpse as
    an awaited turn and writes one audit row per tick — forever. The scan is
    where that has to stop: `route`'s game_mismatch guard only fires when a NEW
    live game has taken the channel, which is a different (rarer) case.
    """
    _seed_active_game(postgres, {"current_seat": 0})
    with postgres.connection() as conn:
        conn.execute(
            "INSERT INTO deadlines (game_id, game_version, awaiting_seat, "
            "reminder_due_at, stall_due_at, reminders_sent) VALUES "
            "('G1', 1, 0, '2026-07-22T00:00:00Z', '2026-07-23T00:00:00Z', 0)"
        )
    assert [r.game_id for r in postgres.games_with_due_deadlines(
        "2026-07-22T12:00:00Z")] == ["G1"], "an active game must still be scanned"

    for dead_status in ("cancelled", "complete"):
        with postgres.connection() as conn:
            conn.execute("UPDATE games SET status = %s WHERE game_id = 'G1'",
                         (dead_status,))
        assert postgres.games_with_due_deadlines("2026-07-22T12:00:00Z") == (), (
            f"a {dead_status} game must not be scanned even though its deadline "
            "row survived"
        )


def test_a_reminder_bump_cannot_clobber_a_deadline_written_since_the_scan(
        postgres: Repository) -> None:
    """A stale reminder bump must not overwrite a fresher deadline.

    `_send_reminder` builds its bump from the deadline the SCAN read, and
    `_upsert_deadline_sql` has no version predicate, so the whole stale tuple
    replaced the fresh one -- `awaiting_seat`, `stall_due_at` and all. The
    consequence is worse than degraded pacing: the surviving row no longer
    describes the live turn, so the awaited player is never reminded AND never
    auto-passed. The game is stuck until a human commits, which is precisely
    what stall protection exists to cover for.

    Guarded on `game_version`, which is what changes when a turn commits.
    `bump_reminder` reports whether it wrote, so the caller can decline to
    deliver a nudge derived from a turn that has already moved on.
    """
    from dalmuti4.contracts import Deadline

    _seed_active_game(postgres, {"current_seat": 0})
    scanned = Deadline("G1", 1, awaiting_seat=0,
                       reminder_due_at="2026-07-22T00:00:00Z",
                       stall_due_at="2026-07-23T00:00:00Z", reminders_sent=0)
    postgres.upsert_deadline(scanned)

    # A turn commits between the scan and the bump: seat 1 now holds it, at
    # version 2, with a fresh clock.
    fresh = Deadline("G1", 2, awaiting_seat=1,
                     reminder_due_at="2026-07-25T00:00:00Z",
                     stall_due_at="2026-07-26T00:00:00Z", reminders_sent=0)
    postgres.upsert_deadline(fresh)

    stale_bump = replace(scanned, reminders_sent=1,
                         reminder_due_at="2026-07-23T00:00:00Z")
    assert postgres.bump_reminder(stale_bump) is False, (
        "a bump naming a superseded version must report that it wrote nothing"
    )
    stored = postgres.load_deadline("G1")
    assert stored == fresh, (
        f"the fresh deadline must survive the stale bump untouched, got {stored!r}"
    )

    # The same bump against the CURRENT version still works -- the guard must
    # not break the ordinary path it sits on.
    live_bump = replace(fresh, reminders_sent=1,
                        reminder_due_at="2026-07-26T00:00:00Z")
    assert postgres.bump_reminder(live_bump) is True
    assert postgres.load_deadline("G1") == live_bump

    # The bump is an EXCLUSIVE slot claim, not just a same-turn check: a
    # second claimer arriving with the same pre-bump snapshot (an overlapping
    # tick, or a second replica) must lose, because the stored count has
    # already advanced past its continuity predicate. A version-only guard
    # let both claim the slot and both deliver — duplicate DMs for one
    # reminder interval.
    assert postgres.bump_reminder(live_bump) is False, (
        "two claims of one reminder slot must produce exactly one winner")
    assert postgres.load_deadline("G1") == live_bump

    # A game with no deadline row at all reports False rather than raising.
    postgres.clear_deadline("G1")
    assert postgres.bump_reminder(live_bump) is False


def test_platform_of_resolves_a_games_owning_platform(
        postgres: Repository) -> None:
    """A game's platform comes from its installation, with no new column.

    The outbound sinks use this to deliver a board only to the platform that
    hosts the game. `board_messages` is keyed by game_id alone, so a fanout to a
    second platform got `channel_not_found` back, which matches the gone-marker
    and DELETES the shared row -- after which the owning platform posts a
    duplicate board.

    An unknown game resolves to None, which callers must read as "deliver the
    old way", never as "deliver nowhere".
    """
    _seed_active_game(postgres, {"current_seat": 0})   # installation I1, slack
    assert postgres.platform_of("G1") == "slack"
    assert postgres.platform_of("no-such-game") is None


def test_privacy_erasure_anonymizes_seats_and_deletes_installations(
        postgres: Repository) -> None:
    _seed_active_game(postgres, {"seats": ["p0", "p1"]})
    changed = postgres.anonymize_player("p0", "I1")
    assert changed >= 1
    assert postgres.load_game("G1").state["seats"] == ["anonymized", "p1"]
    assert postgres.anonymize_player("nobody", "I1") == 0
    deleted = postgres.delete_installation("I1")
    assert deleted >= 1
    assert postgres.load_by_channel("C1") is None


def test_lead_sequences_number_the_rounds_tricks(
        postgres: Repository) -> None:
    """Every lead opens a trick, so the round's lead sequences ARE the
    numbering basis — the standing trick's number is their count, and a
    row's trick number is the count of lead sequences at or below its own.
    Scoped to one round: a lead in another round (or another game) does not
    count."""
    _seed_active_game(postgres, {"seats": ["p0", "p1"]})
    with postgres.connection() as conn:
        conn.execute(
            "INSERT INTO plays (game_id, round_number, sequence, seat_index, "
            "action, rank, count, wilds) VALUES "
            "('G1', 1, 1, 0, 'lead', 6, 1, 0), "
            "('G1', 1, 2, 1, 'pass', NULL, 0, 0), "
            "('G1', 1, 3, 0, 'lead', 8, 1, 0), "
            "('G1', 2, 1, 1, 'lead', 9, 1, 0)")

    assert postgres.lead_sequences("G1", 1) == (1, 3)
    assert postgres.lead_sequences("G1", 2) == (1,)
    assert postgres.lead_sequences("G1", 3) == ()


def test_lead_sequences_refuse_to_number_a_legacy_round(
        postgres: Repository) -> None:
    """A round always opens with a lead, so a round whose FIRST row is not
    one predates the log recording leads: its surviving lead rows cannot
    number the standing trick (an unknown count of unlogged tricks precedes
    them), and the only honest answer is None — the prompt renders
    un-numbered rather than confidently wrong (review v43, codex #4)."""
    _seed_active_game(postgres, {"seats": ["p0", "p1"]})
    with postgres.connection() as conn:
        conn.execute(
            "INSERT INTO plays (game_id, round_number, sequence, seat_index, "
            "action, rank, count, wilds) VALUES "
            "('G1', 1, 1, 0, 'play', 6, 1, 0), "
            "('G1', 1, 2, 1, 'play', 7, 1, 0), "
            "('G1', 1, 3, 0, 'lead', 8, 1, 0)")

    assert postgres.lead_sequences("G1", 1) is None


def test_plays_from_anchors_at_the_start_and_reports_the_cut(
        postgres: Repository) -> None:
    """The recap window is anchored at its first row of interest (the seat's
    watermark), so the cap drops the NEWEST rows and never the marked one —
    the marker survives however much play accumulates, and the truncation
    flag lets the renderer mark the elision instead of overclaiming the
    window (review v43, codex #2 / kimi #2 / qwen #3)."""
    _seed_active_game(postgres, {"seats": ["p0", "p1"]})
    with postgres.connection() as conn:
        conn.execute(
            "INSERT INTO plays (game_id, round_number, sequence, seat_index, "
            "action, rank, count, wilds) VALUES "
            + ", ".join(f"('G1', 1, {s}, {s % 2}, 'play', 6, 1, 0)"
                        for s in range(1, 16)))

    rows, cut = postgres.plays_from("G1", 1, 0, limit=12)
    assert [int(p.sequence) for p in rows] == list(range(1, 13))
    assert cut is True

    rows, cut = postgres.plays_from("G1", 1, 5, limit=12)
    assert [int(p.sequence) for p in rows] == list(range(6, 16))
    assert cut is False


def test_board_message_round_trips_without_touching_game_version(
        postgres: Repository) -> None:
    """The board's platform message id persists so the next board updates in
    place; recording a delivery is not a turn, so it never bumps the game's
    version (req~ux.presentation~1's in-place board)."""
    from dalmuti4.store import BoardMessage

    installation_id = _seed_installation(postgres)
    record = postgres.create_game(
        _lobby_record(), installation_id, "C1",
        EventReceipt("slack", "E-board", "G1", "accepted", ""), (),
    )
    before = postgres.load_game(record.game_id).version

    assert postgres.load_board_message(record.game_id) is None

    postgres.upsert_board_message(BoardMessage(
        game_id=record.game_id, channel_id="C1",
        message_ref="1700000000.000100", game_version=3))
    stored = postgres.load_board_message(record.game_id)
    assert stored is not None
    assert stored.message_ref == "1700000000.000100"
    assert stored.game_version == 3

    # A later board replaces the row rather than accumulating one per turn.
    postgres.upsert_board_message(BoardMessage(
        game_id=record.game_id, channel_id="C1",
        message_ref="1700000000.000100", game_version=4))
    assert postgres.load_board_message(record.game_id).game_version == 4

    assert postgres.load_game(record.game_id).version == before

    # Recovery: the row can be forgotten so a board whose message was deleted
    # on the platform re-posts instead of failing to update it forever. The
    # clear is idempotent and, like the upsert, is not a turn.
    postgres.delete_board_message(record.game_id)
    assert postgres.load_board_message(record.game_id) is None
    postgres.delete_board_message(record.game_id)  # no stored board: a no-op
    assert postgres.load_game(record.game_id).version == before


def test_a_board_row_cannot_be_regressed_to_an_older_version(
        postgres: Repository) -> None:
    """A slower older board delivery must not overwrite a newer stored one.

    The stale guard in `_deliver_views_for_channel` is check-then-act: it reads
    the row, renders, calls the platform, and only then writes. Two overlapping
    deliveries can both pass the read and land out of order, saving v5's
    message_ref over v6's.

    Ratified as the LESSER half of this finding: the effect is transient and
    self-healing -- the row still points at a real message, and the next board
    view at a higher version corrects it. The floor is added because it costs
    one SQL clause, not because the regression was urgent. The half that is NOT
    self-healing is the duplicate first post, covered by `claim_board_slot`.
    """
    _seed_active_game(postgres, {"current_seat": 0})
    postgres.upsert_board_message(BoardMessage("G1", "C1", "MSG-V6", 6))

    postgres.upsert_board_message(BoardMessage("G1", "C1", "MSG-V5", 5))
    assert postgres.load_board_message("G1") == BoardMessage(
        "G1", "C1", "MSG-V6", 6), "an older delivery must not regress the row"

    postgres.upsert_board_message(BoardMessage("G1", "C1", "MSG-V7", 7))
    assert postgres.load_board_message("G1").message_ref == "MSG-V7", (
        "a newer delivery must still be recorded -- the floor must not freeze "
        "the row")


def test_a_signed_rank_token_logs_the_rank_the_engine_accepted(
        postgres: Repository) -> None:
    """int("+3") commits rank 3 — the play log's gate must agree with the
    engine's parse, or the dispute record writes NULL for a legal spelling and
    every rank-conditional badge silently loses the play (qwen v51 #2)."""
    from dalmuti4 import commands as cmd_mod
    from dalmuti4.contracts import GameCommand

    _seed_active_game(postgres, {
        "variant": "great-dalmuti", "seats": ["p0", "p1"],
        "hands": {"0": {"3": 2}, "1": {"4": 1}},
        "trick_state": "trick_open", "current_seat": 0,
        "consecutive_passes": 0, "seats_holding_cards": [0, 1],
        "last_seat_to_play": None, "finish_order": [],
        "pile": {"is_open": True, "rank": 0, "count": 0,
                 "played_by_seat": -1},
        "round_number": 1, "round_limit": 4, "play_sequence": 0,
        "seat_last_sequence": {}})
    prior = cmd_mod._repository
    cmd_mod.bind_repository(postgres)
    try:
        cmd_mod.route(GameCommand(
            verb="play", actor_id="p0", channel_id="C1",
            platform="slack", event_id="E-plus", game_id="G1",
            args={"rank": "+3", "count": "2", "seat": "0"}))
    finally:
        cmd_mod.bind_repository(prior)
    plays, _cut = postgres.plays_from("G1", 1, 0)
    assert len(plays) == 1 and plays[0].rank == 3, (
        f"the signed rank logs the rank the engine accepted: {plays!r}")

    # The underscore spelling: int("1_3") is 13, so the engine accepts it —
    # and the log gate mirrors int(), so the row records 13 (qwen v52 #3).
    with postgres.connection() as conn:  # a second game, G2
        conn.execute(
            "INSERT INTO games (game_id, installation_id, channel_id, "
            "variant, status, version, round_limit, state) "
            "VALUES ('G2', 'I1', 'C2', 'great-dalmuti', 'active', 1, NULL, "
            "%s)",
            (json.dumps({
                "variant": "great-dalmuti", "seats": ["p0", "p1"],
                "hands": {"0": {"13": 1}, "1": {"4": 1}},
                "trick_state": "trick_open", "current_seat": 0,
                "consecutive_passes": 0, "seats_holding_cards": [0, 1],
                "last_seat_to_play": None, "finish_order": [],
                "pile": {"is_open": True, "rank": 0, "count": 0,
                         "played_by_seat": -1},
                "round_number": 1, "round_limit": 4, "play_sequence": 0,
                "seat_last_sequence": {}}),))
    cmd_mod.bind_repository(postgres)
    try:
        under = cmd_mod.route(GameCommand(
            verb="play", actor_id="p0", channel_id="C2",
            platform="slack", event_id="E-underscore", game_id="G2",
            args={"rank": "1_3", "count": "1", "seat": "0"}))
    finally:
        cmd_mod.bind_repository(prior)
    assert under.denial is None, (
        f"the engine accepts the spelling: {under.denial}")
    plays, _cut = postgres.plays_from("G2", 1, 0)
    assert len(plays) == 1 and plays[0].rank == 13, (
        f"the underscore spelling logs the rank int() produced: {plays!r}")

def test_a_claim_winner_save_resolves_its_sentinel_after_a_mid_save_bump(
        postgres: Repository) -> None:
    """The claim winner posts its first board while a second commit bumps the
    game in the check-to-save window: its save must still resolve the claim
    sentinel (the games-version guard admits the sentinel-resolution arm),
    or the takeover path re-posts a second board beside the first — the exact
    two-boards hazard claim_board_slot exists to prevent (qwen v52 #5)."""
    from dalmuti4.store import BoardMessage

    _seed_active_game(postgres, {"current_seat": 0})
    assert postgres.claim_board_slot("G1", "C1", 1), "the first claim wins"
    with postgres.connection() as conn:  # a second join's commit, mid-POST
        conn.execute("UPDATE games SET version = version + 1 "
                     "WHERE game_id = 'G1'")
    postgres.upsert_board_message(BoardMessage(
        game_id="G1", channel_id="C1", message_ref="M-won", game_version=1))
    board = postgres.load_board_message("G1")
    assert board is not None and board.message_ref == "M-won", (
        "the winner's save resolves its own sentinel — the guard admits the "
        f"claim-resolution arm: {board!r}")

def test_the_round_boundarys_board_retirement_is_atomic_with_the_commit(
        postgres: Repository) -> None:
    """No reader can observe the post-boundary version while the retired row
    still names the old ref: the delete rides the SAME transaction as the
    version bump (kimi/qwen v57 — a trailing best-effort delete left a
    commit-to-delete gap every board reader could trust a lying row through,
    and a lost delete entrenched the retired post as the new round's live
    board). The commit either lands both facts or neither."""
    from dalmuti4.commands import _commit_turn_and_badges
    from dalmuti4.store import EventReceipt
    from dalmuti4.store import BoardMessage, VersionConflict

    _seed_active_game(postgres, {"current_seat": 0})
    postgres.upsert_board_message(BoardMessage(
        game_id="G1", channel_id="C1", message_ref="M-old",
        game_version=1))
    record = postgres.load_game("G1")

    committed, _claims = _commit_turn_and_badges(
        postgres, replace(record, version=2), record.version,
        EventReceipt("slack", "E-boundary", "G1", "accepted", ""),
        (), None, None, (), retire_board=True)

    assert committed.version == 2
    assert postgres.load_board_message("G1") is None, (
        "the retirement is atomic with the version bump")
    # And an aborted boundary leaves BOTH facts untouched: the row survives
    # with its ref when the CAS loses. The new row claims fresh (no row
    # exists post-retirement) at the live version.
    assert postgres.claim_board_slot("G1", "C1", 2)
    try:
        _commit_turn_and_badges(
            postgres, replace(record, state=dict(record.state, n=99)),
            record.version,
            EventReceipt("slack", "E-lost", "G1", "accepted", ""),
            (), None, None, (), retire_board=True)
    except VersionConflict:
        pass
    board = postgres.load_board_message("G1")
    assert board is not None and board.message_ref == "", (
        "a lost boundary race rolls the retirement back with the turn — no "
        f"half-commit: {board!r}")

def test_a_stale_generation_save_cannot_poison_a_new_claim(
        postgres: Repository) -> None:
    """A save from a DELETED generation must not ride a new claim window: the
    sentinel is stamped with its claim's version, so a save older than the
    current claim is not admitted — it cannot overwrite the new sentinel with
    the previous round's ref and lock a duplicate in (qwen v53 #2)."""
    from dalmuti4.store import BoardMessage

    _seed_active_game(postgres, {"current_seat": 0})
    with postgres.connection() as conn:  # the round boundary
        conn.execute("UPDATE games SET version = version + 1 "
                     "WHERE game_id = 'G1'")
    postgres.delete_board_message("G1")
    assert postgres.claim_board_slot("G1", "C1", 2), "the new round claims"

    postgres.upsert_board_message(BoardMessage(
        game_id="G1", channel_id="C1", message_ref="M-stale",
        game_version=1))  # the deleted generation's save, landing late
    board = postgres.load_board_message("G1")
    assert board is not None and board.message_ref == "", (
        "a stale save may not resolve or poison the new claim's sentinel: "
        f"{board!r}")

    postgres.upsert_board_message(BoardMessage(
        game_id="G1", channel_id="C1", message_ref="M-won",
        game_version=2))  # the winner's own save
    board = postgres.load_board_message("G1")
    assert board is not None and board.message_ref == "M-won", (
        f"the winner's save resolves its own claim: {board!r}")

def test_a_stale_board_save_cannot_resurrect_a_deleted_row(
        postgres: Repository) -> None:
    """The round boundary deletes the board row so the next board posts fresh
    — an older save still in flight (it passed its checks, was parked in the
    platform call, and returned after the delete) must not re-insert the old
    version into the empty slot: the insert arm's games-version guard writes
    nothing once the game has moved past the save's version (codex F51-02)."""
    from dalmuti4.store import BoardMessage

    _seed_active_game(postgres, {"current_seat": 0})
    board = BoardMessage(game_id="G1", channel_id="C1",
                         message_ref="M-old", game_version=1)
    postgres.upsert_board_message(board)
    assert postgres.load_board_message("G1") is not None

    with postgres.connection() as conn:  # the round boundary's own commit
        conn.execute("UPDATE games SET version = version + 1 "
                     "WHERE game_id = 'G1'")
    postgres.delete_board_message("G1")

    postgres.upsert_board_message(board)  # the stale save returns last
    assert postgres.load_board_message("G1") is None, (
        "a save older than the game must not resurrect the deleted row")

def test_only_one_concurrent_delivery_claims_a_games_first_board(
        postgres: Repository) -> None:
    """When no board row exists yet, exactly one delivery may post the first.

    Two overlapping deliveries both read None from `_load_board`, both render
    with no `message_ref`, and both POST a new board -- permanent litter, two
    boards in the channel for the rest of the game. A version floor cannot fix
    this: both are at the same version and neither row exists to compare
    against. Reachable in a lobby, where the first board comes from the first
    `join` and a second `join` can land a few hundred ms later.

    `claim_board_slot` is the atomic gate: an `INSERT ... ON CONFLICT DO
    NOTHING RETURNING` decides a single winner BEFORE the platform call.

    It stamps the claim's own version, so the save guard admits only this
    claim's winner, and so a claimer that then fails to deliver self-heals:
    the row carries an empty `message_ref`, which renders as a fresh post.
    """
    _seed_active_game(postgres, {"current_seat": 0})

    assert postgres.claim_board_slot("G1", "C1", 1) is True
    assert postgres.claim_board_slot("G1", "C1", 1) is False, (
        "the second concurrent delivery must lose the claim and not post")

    claimed = postgres.load_board_message("G1")
    assert claimed is not None and claimed.message_ref == "", (
        "a claimed-but-undelivered slot carries no message id, so it renders "
        "as a fresh post rather than an update of nothing")

    # The winner's delivery records the real id over the sentinel.
    postgres.upsert_board_message(BoardMessage("G1", "C1", "MSG-FIRST", 5))
    assert postgres.load_board_message("G1") == BoardMessage(
        "G1", "C1", "MSG-FIRST", 5)

    # Once a real board exists the claim is closed for good.
    assert postgres.claim_board_slot("G1", "C1", 1) is False


def test_a_committed_turn_records_its_play_atomically(postgres: Repository) -> None:
    """The play log is written inside the turn's own transaction.

    `plays` has existed since migration 0001 and was dead in both directions:
    `append_play` had no caller and nothing ever read the table. The turn
    summary needs that history, and it must be written with the turn rather
    than after it — a crash between the two would leave a play that happened
    with no record, or a record of one that did not.

    Asserted through `commit_turn` rather than `append_play`, because the
    atomicity is the point: a test that called `append_play` directly would
    pass with the commit-site wiring deleted.
    """
    from dalmuti4.store import Play

    _seed_active_game(postgres, {"current_seat": 0})
    record = postgres.load_game("G1")
    play = Play(game_id="G1", round_number=1, sequence=1, seat_index=0,
                action="play", rank=5, count=2, played_at="")

    postgres.commit_turn(
        replace(record, state={"current_seat": 1}), record.version,
        EventReceipt("mattermost", "E-play-1", "G1", "accepted", ""),
        (AuditEvent("command.accepted", "G1", "p0", "accepted", {}),),
        play=play)

    with postgres.connection() as conn:
        rows = conn.execute(
            "SELECT round_number, sequence, seat_index, action, rank, count "
            "FROM plays WHERE game_id = 'G1' ORDER BY sequence").fetchall()
    assert rows == [(1, 1, 0, "play", 5, 2)], f"got {rows!r}"

    # A commit that supplies no play writes no row, so every existing caller
    # is unaffected.
    record = postgres.load_game("G1")
    postgres.commit_turn(
        replace(record, state={"current_seat": 2}), record.version,
        EventReceipt("mattermost", "E-play-2", "G1", "accepted", ""), ())
    with postgres.connection() as conn:
        count = conn.execute(
            "SELECT count(*) FROM plays WHERE game_id = 'G1'").fetchone()[0]
    assert count == 1, "a play-less commit must add no row"


def test_a_failed_commit_records_no_play(postgres: Repository) -> None:
    """The play row rolls back with the turn.

    A version conflict is the ordinary way a commit loses a race. The play row
    must not survive it, or the log would show a turn that never happened.
    """
    from dalmuti4.store import Play

    _seed_active_game(postgres, {"current_seat": 0})
    record = postgres.load_game("G1")
    play = Play(game_id="G1", round_number=1, sequence=1, seat_index=0,
                action="pass", rank=None, count=0, played_at="")

    with pytest.raises(VersionConflict):
        postgres.commit_turn(
            replace(record, state={"current_seat": 1}),
            record.version + 5,                      # a version nobody holds
            EventReceipt("mattermost", "E-lost", "G1", "accepted", ""),
            (), play=play)

    with postgres.connection() as conn:
        count = conn.execute(
            "SELECT count(*) FROM plays WHERE game_id = 'G1'").fetchone()[0]
    assert count == 0, "a rolled-back turn must leave no play row"


def test_plays_from_returns_the_rounds_window_from_the_anchor(
        postgres: Repository) -> None:
    """The recap reads its window anchored, bounded, and in order.

    Scoped to the ROUND because a play from the previous round describes a
    table that no longer exists. Bounded with the OLDEST rows kept from the
    anchor: the anchor is the reading seat's own last turn, the oldest row
    of interest and the one the recap marks, so the cap drops the NEWEST
    rows and says so through the cut flag rather than overclaiming.
    """
    from dalmuti4.store import Play

    _seed_active_game(postgres, {"current_seat": 0})
    rows = [
        Play("G1", 1, 1, 0, "play", 5, 2, ""),
        Play("G1", 1, 2, 1, "pass", None, 0, ""),
        Play("G1", 1, 3, 2, "play", 3, 2, ""),
        Play("G1", 2, 1, 0, "play", 9, 1, ""),   # a LATER round
    ]
    for play in rows:
        postgres.append_play(play)

    missed, cut = postgres.plays_from("G1", round_number=1, from_sequence=1)
    assert [(p.sequence, p.seat_index, p.action) for p in missed] == [
        (2, 1, "pass"), (3, 2, "play")], f"got {missed!r}"
    assert cut is False, "a window that dropped nothing must not claim a cut"

    empty, cut = postgres.plays_from("G1", 1, 3)
    assert empty == () and cut is False, (
        "a seat that has missed nothing gets nothing")
    later, _ = postgres.plays_from("G1", 2, 0)
    assert [p.sequence for p in later] == [1], (
        "a later round's plays are scoped to that round")

    # The bound is real, and it keeps the OLDEST rows from the anchor: the
    # anchor is the recap's own marked row, so the cap drops the newest and
    # reports the elision instead of silently narrowing the window.
    for seq in range(4, 30):
        postgres.append_play(Play("G1", 1, seq, 0, "pass", None, 0, ""))
    capped, cut = postgres.plays_from("G1", 1, from_sequence=0, limit=5)
    assert len(capped) == 5 and cut is True
    assert [p.sequence for p in capped] == [1, 2, 3, 4, 5], (
        f"the cap must keep the oldest from the anchor and stay ascending; "
        f"got {[p.sequence for p in capped]!r}")


@pytest.mark.skipif(
    not os.environ.get("DATABASE_URL"),
    reason="exercises the reconciler's scan query against PostgreSQL (D-002)",
)
def test_live_games_missing_deadlines_finds_only_rowless_live_games(
        postgres: Repository) -> None:
    """The boot reconciler's scan: live games with no deadlines row, exactly.

    A game WITH a row is excluded (steady state needs no reconcile), and an
    ended game is excluded whether or not a row survives it — reviving a
    cancelled game's pacing would re-arm the scan against a state every
    classifier treats as absorbing.
    """
    from dalmuti4.contracts import Deadline

    _seed_active_game(postgres, {"current_seat": 0})  # G1, no deadline row
    with postgres.connection() as conn:  # type: ignore[attr-defined]
        conn.execute(
            "INSERT INTO games (game_id, installation_id, channel_id, variant, "
            "status, version, state) VALUES "
            "('G2', 'I1', 'C2', 'great-dalmuti', 'active', 1, '{}'), "
            "('G3', 'I1', 'C3', 'great-dalmuti', 'cancelled', 1, '{}')"
        )
    postgres.upsert_deadline(Deadline(
        "G2", 1, awaiting_seat=0,
        reminder_due_at="2026-07-22T00:00:00Z",
        stall_due_at="2026-07-23T00:00:00Z", reminders_sent=0))

    missing = postgres.live_games_missing_deadlines()

    assert [r.game_id for r in missing] == ["G1"], (
        f"exactly the rowless LIVE game is reconcile work; got "
        f"{[r.game_id for r in missing]}")


def test_boot_reconciles_future_version_mismatch_without_clobbering_current_row(
        postgres: Repository) -> None:
    """A stale future clock is repair work now, not when its old time matures."""
    from dalmuti4 import app as app_module
    from dalmuti4 import pacing
    from dalmuti4.contracts import Deadline

    _seed_active_game(postgres, {"seats": ["p0", "p1"], "current_seat": 1,
                                 "trick_state": "trick_live"})
    with postgres.connection() as conn:
        conn.execute("UPDATE games SET version = 2 WHERE game_id = 'G1'")
    stale = Deadline("G1", 1, awaiting_seat=0,
                     reminder_due_at="2026-09-01T00:00:00Z",
                     stall_due_at="2026-09-02T00:00:00Z", reminders_sent=4)
    postgres.upsert_deadline(stale)
    now = "2026-08-10T00:00:00Z"

    with postgres.connection() as conn:
        old_due_only_count = conn.execute(
            "SELECT count(*) FROM games g JOIN deadlines d "
            "ON d.game_id = g.game_id WHERE g.status IN ('lobby', 'active') "
            "AND (d.reminder_due_at <= %s OR d.stall_due_at <= %s)",
            (now, now),
        ).fetchone()[0]
    assert old_due_only_count == 0, "premise: both stale clocks are future"
    assert [r.game_id for r in postgres.games_with_due_deadlines(now)] == ["G1"]
    mismatches = postgres.live_games_with_mismatched_deadlines()
    assert [(record.game_id, version) for record, version in mismatches] == [
        ("G1", 1)]

    assert app_module._reconcile_missing_deadlines(postgres, now) == 1
    repaired = postgres.load_deadline("G1")
    assert repaired == Deadline(
        "G1", 2, awaiting_seat=1,
        reminder_due_at="2026-08-11T00:00:00Z",
        stall_due_at="2026-08-12T00:00:00Z", reminders_sent=0)

    outdated_repair = pacing.next_deadline(
        postgres.load_game("G1"), "2026-08-20T00:00:00Z", postgres.config)
    assert postgres.replace_stale_deadline(1, outdated_repair) is False
    assert postgres.load_deadline("G1") == repaired, (
        "a captured stale-version repair must not replace the current row")


def test_guarded_deadline_writes_yield_to_a_racing_commits_row(
        postgres: Repository) -> None:
    """The reconciler's insert and the tick's stale-row repair both defer to
    a row a racing commit owns.

    `insert_deadline_if_missing` writes only into absence — a concurrently
    serving replica's commit between the rowless scan and this write keeps
    its own fused row. `replace_stale_deadline` swaps a trailing row only
    while the stored version is STILL the stale one, so the repair can never
    clobber the row a commit just fused.
    """
    from dalmuti4.contracts import Deadline

    _seed_active_game(postgres, {"current_seat": 0})

    reconciled = Deadline("G1", 3, awaiting_seat=0,
                          reminder_due_at="2026-07-22T00:00:00Z",
                          stall_due_at="2026-07-23T00:00:00Z",
                          reminders_sent=0)
    assert postgres.insert_deadline_if_missing(reconciled) is True
    assert postgres.load_deadline("G1") == reconciled

    racer = replace(reconciled, game_version=4,
                    reminder_due_at="2026-07-25T00:00:00Z")
    assert postgres.insert_deadline_if_missing(racer) is False, (
        "an existing row must win against the reconciler's insert")
    assert postgres.load_deadline("G1") == reconciled

    repaired = replace(reconciled, game_version=9,
                       stall_due_at="2026-07-30T00:00:00Z")
    assert postgres.replace_stale_deadline(3, repaired) is True
    assert postgres.load_deadline("G1") == repaired
    assert postgres.replace_stale_deadline(3, reconciled) is False, (
        "a repair keyed on a version the row has left must write nothing")
    assert postgres.load_deadline("G1") == repaired


def test_clear_deadline_if_version_removes_only_the_scanned_row(
        postgres: Repository) -> None:
    """The predicated clear deletes the row it was read from, and yields to
    a fresher row a racing commit folded — the discipline every other
    scan-built deadline write already carries."""
    from dalmuti4.contracts import Deadline

    _seed_active_game(postgres, {"current_seat": 0})
    fresh = Deadline("G1", 5, awaiting_seat=1,
                     reminder_due_at="2026-07-22T00:00:00Z",
                     stall_due_at="2026-07-24T00:00:00Z", reminders_sent=0)
    postgres.upsert_deadline(fresh)

    assert postgres.clear_deadline_if_version("G1", 4) is False, (
        "a clear keyed on the scanned version must miss the fresher row")
    assert postgres.load_deadline("G1") == fresh

    assert postgres.clear_deadline_if_version("G1", 5) is True
    assert postgres.load_deadline("G1") is None
    assert postgres.clear_deadline_if_version("G1", 5) is False, (
        "an absent row reports False rather than raising")


def test_prompt_message_round_trips_without_touching_game_version(
    postgres: Repository,
) -> None:
    """A player's DM turn-prompt post id, version and text persist so a TYPED
    play/pass/tax can rewrite the spent prompt in place; recording a delivery
    is not a turn, so it never bumps the game's version."""
    from dalmuti4.store import PromptMessage

    installation_id = _seed_installation(postgres)
    record = postgres.create_game(
        _lobby_record(),
        installation_id,
        "C1",
        EventReceipt("slack", "E-prompt", "G1", "accepted", ""),
        (),
    )
    before = postgres.load_game(record.game_id).version

    assert postgres.load_prompt_message(record.game_id, "p0") is None

    live = postgres.load_game(record.game_id).version
    postgres.upsert_prompt_message(
        PromptMessage(
            game_id=record.game_id,
            player_id="p0",
            message_ref="post-1",
            game_version=live,
            text="🃏 Game — your turn…",
            delivered_at=1.0,
        )
    )
    stored = postgres.load_prompt_message(record.game_id, "p0")
    assert stored is not None
    assert (stored.message_ref, stored.game_version, stored.text) == (
        "post-1",
        live,
        "🃏 Game — your turn…",
    )

    # A re-prompt replaces the row rather than accumulating one per turn.
    postgres.upsert_prompt_message(
        PromptMessage(
            game_id=record.game_id,
            player_id="p0",
            message_ref="post-2",
            game_version=live,
            text="re-prompt",
            delivered_at=2.0,
        )
    )
    assert postgres.load_prompt_message(record.game_id, "p0").message_ref == "post-2"

    # A second player's prompt is a SEPARATE row: one live prompt per player.
    postgres.upsert_prompt_message(
        PromptMessage(
            game_id=record.game_id,
            player_id="p1",
            message_ref="post-3",
            game_version=live,
            text="other seat",
            delivered_at=1.0,
        )
    )
    assert postgres.load_prompt_message(record.game_id, "p0").message_ref == "post-2"
    assert postgres.load_prompt_message(record.game_id, "p1").message_ref == "post-3"

    assert postgres.load_game(record.game_id).version == before

    # Recovery: forgetting a gone post is idempotent and is not a turn.
    postgres.delete_prompt_message(record.game_id, "p0")
    assert postgres.load_prompt_message(record.game_id, "p0") is None
    postgres.delete_prompt_message(record.game_id, "p0")  # no row: a no-op
    assert postgres.load_game(record.game_id).version == before


def test_a_prompt_row_cannot_be_regressed_to_an_older_version(
    postgres: Repository,
) -> None:
    """A slower older prompt delivery must not overwrite a newer stored one —
    the same check-then-act race the board's version floor guards, answered
    the same way: the upsert refuses to regress."""
    from dalmuti4.store import PromptMessage

    installation_id = _seed_installation(postgres)
    record = postgres.create_game(
        _lobby_record(),
        installation_id,
        "C1",
        EventReceipt("slack", "E-prompt2", "G1", "accepted", ""),
        (),
    )
    live = postgres.load_game(record.game_id).version
    postgres.upsert_prompt_message(
        PromptMessage(
            game_id=record.game_id,
            player_id="p0",
            message_ref="new",
            game_version=live,
            text="v6",
            delivered_at=1.0,
        )
    )
    postgres.upsert_prompt_message(
        PromptMessage(
            game_id=record.game_id,
            player_id="p0",
            message_ref="old",
            game_version=live,
            text="v5",
            delivered_at=0.5,
        )
    )
    stored = postgres.load_prompt_message(record.game_id, "p0")
    assert stored is not None
    assert (stored.message_ref, stored.game_version) == ("new", live)


def test_a_same_version_prompt_reissue_replaces_the_stored_ref(
        postgres: Repository) -> None:
    """Prompts are post-per-delivery: a same-version re-issue (`status`
    re-send, a reminder at an unchanged version) is a FRESH post of identical
    content, and the row must follow the post the player can actually see —
    a STRICTLY later delivery stamp replaces, where the board's floor compares
    versions alone (review v21, kimi V21-01; made strict in v25)."""
    from dalmuti4.store import PromptMessage

    installation_id = _seed_installation(postgres)
    record = postgres.create_game(
        _lobby_record(), installation_id, "C1",
        EventReceipt("slack", "E-prompt-reissue", "G1", "accepted", ""), (),
    )
    live = postgres.load_game(record.game_id).version
    postgres.upsert_prompt_message(PromptMessage(
        game_id=record.game_id, player_id="p0", message_ref="post-first",
        game_version=live, text="prompt", delivered_at=1.0))
    postgres.upsert_prompt_message(PromptMessage(
        game_id=record.game_id, player_id="p0", message_ref="post-reissued",
        game_version=live, text="prompt", delivered_at=2.0))
    stored = postgres.load_prompt_message(record.game_id, "p0")
    assert stored is not None and stored.message_ref == "post-reissued"
    # An OLDER delivery still cannot regress the row.
    postgres.upsert_prompt_message(PromptMessage(
        game_id=record.game_id, player_id="p0", message_ref="post-stale",
        game_version=live, text="prompt", delivered_at=0.5))
    assert postgres.load_prompt_message(record.game_id, "p0").message_ref == "post-reissued"


def test_a_predicated_prompt_delete_misses_a_fresher_row(
        postgres: Repository) -> None:
    """The gone-post recovery passes the loaded ref so a delete can never
    forget a prompt a concurrent delivery recorded after the load (review
    v21, codex#2 / kimi V21-03)."""
    from dalmuti4.store import PromptMessage

    installation_id = _seed_installation(postgres)
    record = postgres.create_game(
        _lobby_record(), installation_id, "C1",
        EventReceipt("slack", "E-prompt-del", "G1", "accepted", ""), (),
    )
    live = postgres.load_game(record.game_id).version
    postgres.upsert_prompt_message(PromptMessage(
        game_id=record.game_id, player_id="p0", message_ref="post-fresh",
        game_version=live, text="prompt", delivered_at=1.0))
    # The stale caller still holds the ref it loaded: the delete misses.
    postgres.delete_prompt_message(record.game_id, "p0", "post-gone")
    assert postgres.load_prompt_message(record.game_id, "p0") is not None
    # The matching ref deletes; the unpredicated form still works for callers
    # that have no row to compare (and is idempotent).
    postgres.delete_prompt_message(record.game_id, "p0", "post-fresh")
    assert postgres.load_prompt_message(record.game_id, "p0") is None
    postgres.delete_prompt_message(record.game_id, "p0")


def test_anonymize_player_erases_the_prompt_rows(
        postgres: Repository) -> None:
    """A player's recorded DM prompts name them in the rendered roster text;
    erasure deletes the rows alongside the other per-player tables (review
    v21, kimi V21-06)."""
    from dalmuti4.store import PromptMessage

    installation_id = _seed_installation(postgres)
    record = postgres.create_game(
        _lobby_record(), installation_id, "C1",
        EventReceipt("slack", "E-prompt-anon", "G1", "accepted", ""), (),
    )
    live = postgres.load_game(record.game_id).version
    postgres.upsert_prompt_message(PromptMessage(
        game_id=record.game_id, player_id="p0", message_ref="post-1",
        game_version=live, text="🃏 seats: p0 …", delivered_at=1.0))
    postgres.anonymize_player("p0", "I1")
    assert postgres.load_prompt_message(record.game_id, "p0") is None


def test_anonymize_player_erases_other_recipients_prompt_rows(
        postgres: Repository) -> None:
    """Every delivered TURN prompt embeds the roster, so ANOTHER player's
    stored row names the erased player too; erasure deletes the
    roster-bearing prompt rows of a game that seated them — otherwise the
    typed-turn rewrite would put the erased id back into the recipient's DM
    (review v29, codex#1 / kimi F-01 / qwen V29-01)."""
    from dalmuti4.store import PromptMessage

    installation_id = _seed_installation(postgres)
    record = postgres.create_game(
        _lobby_record(state={"seats": ["p0", "p1"], "round_limit": None}),
        installation_id, "C1",
        EventReceipt("slack", "E-prompt-anon-2", "G1", "accepted", ""), (),
    )
    live = postgres.load_game(record.game_id).version
    postgres.upsert_prompt_message(PromptMessage(
        game_id=record.game_id, player_id="p0", message_ref="post-p0",
        game_version=live, text="🃏 1. you · 2. p0 …", delivered_at=1.0))
    postgres.upsert_prompt_message(PromptMessage(
        game_id=record.game_id, player_id="p1", message_ref="post-p1",
        game_version=live, text="🃏 1. p0 · 2. you …", delivered_at=1.0))

    postgres.anonymize_player("p0", "I1")

    # The recipient's row — the one the rewrite would republish — is gone,
    # and so is the erased player's own.
    assert postgres.load_prompt_message(record.game_id, "p1") is None
    assert postgres.load_prompt_message(record.game_id, "p0") is None


def test_anonymize_player_spares_picker_rows_that_name_nobody(
        postgres: Repository) -> None:
    """A taxation picker is a TURN_PROMPT row whose text carries the picker
    words and the recipient's own hand, a revolution prompt one of fixed
    choice text — neither carries the roster, so both name nobody and
    erasure spares them: deleting them would strand the recipient's
    in-place prompt retirement on their next typed answer
    (review v30, codex#1)."""
    from dalmuti4.store import PromptMessage

    installation_id = _seed_installation(postgres)
    record = postgres.create_game(
        _lobby_record(state={"seats": ["p0", "p1", "p2"], "round_limit": None}),
        installation_id, "C1",
        EventReceipt("slack", "E-prompt-anon-3", "G1", "accepted", ""), (),
    )
    live = postgres.load_game(record.game_id).version
    # p2's roster-bearing row names p0 and must go — a THIRD recipient, so
    # the row is not overwritten by p1's picker below (one row per player).
    postgres.upsert_prompt_message(PromptMessage(
        game_id=record.game_id, player_id="p2", message_ref="post-roster",
        game_version=live, text="🃏 1. p0 · 2. p1 · 3. you …", delivered_at=1.0))
    # p1's picker row names only p1's own cards — no p0 anywhere.
    postgres.upsert_prompt_message(PromptMessage(
        game_id=record.game_id, player_id="p1", message_ref="post-picker",
        game_version=live, text="🔁 Send a card down — rank 5: choose two",
        delivered_at=2.0))
    postgres.upsert_prompt_message(PromptMessage(
        game_id=record.game_id, player_id="p0", message_ref="post-p0",
        game_version=live, text="🃏 your turn", delivered_at=3.0))

    postgres.anonymize_player("p0", "I1")

    # The roster-bearing row is gone; the picker survives (its text names
    # nobody erased); the player-keyed delete still takes the erased
    # player's own rows regardless of text.
    assert postgres.load_prompt_message(record.game_id, "p2") is None, (
        "the roster-bearing row names p0 and must be erased")
    roster_row = postgres.load_prompt_message(record.game_id, "p1")
    assert roster_row is not None and roster_row.message_ref == "post-picker", (
        "the picker row carries no roster and must survive erasure")
    assert postgres.load_prompt_message(record.game_id, "p0") is None


def test_anonymize_player_anonymizes_standings_and_bumps_version(
        postgres: Repository) -> None:
    """Standings entries are objects with a `player_id` — the end-of-game
    surface renders them — so erasure rewrites the entry's `player_id` alone
    (rounds, finishes and points stay) and bumps the game's version in the
    same statement: a turn already in flight against the pre-erasure version
    fails its CAS instead of writing the pre-erasure identity back
    (review v35, codex #1)."""
    standings = [
        {"player_id": "p0", "rounds_played": 2, "finishes": [1, 2],
         "points": 7},
        {"player_id": "p1", "rounds_played": 2, "finishes": [2, 1],
         "points": 5},
    ]
    _seed_active_game(postgres, {"seats": ["p0", "p1"],
                                 "standings": standings})
    pre = postgres.load_game("G1")

    postgres.anonymize_player("p0", "I1")

    after = postgres.load_game("G1")
    assert after.state["standings"][0]["player_id"] == "anonymized"
    assert after.state["standings"][0]["points"] == 7, (
        "the entry's record survives; only the identity goes")
    assert after.state["standings"][1]["player_id"] == "p1", (
        "other players' entries are untouched")
    assert after.version == pre.version + 1, (
        "the rewrite bumps the version atomically with the state write")
    with pytest.raises(VersionConflict):
        postgres.commit_game(
            replace(pre, state={**pre.state, "seats": ["p0", "p1"]}),
            pre.version)
    assert postgres.load_game("G1").state["seats"][0] == "anonymized", (
        "an in-flight pre-erasure commit must not restore the identity")


def test_anonymize_player_erases_left_game_prompt_rows(
        postgres: Repository) -> None:
    """A game the player LEFT no longer lists them in `seats`, but its
    `standings` still name them — and other recipients' roster-bearing
    prompt rows with it. The erasure predicate matches standings as well as
    seats, so those rows are deleted and the standings entry anonymized
    (review v35, codex #1)."""
    from dalmuti4.store import PromptMessage

    installation_id = _seed_installation(postgres)
    record = postgres.create_game(
        _lobby_record(state={
            "seats": ["p1"],
            "standings": [
                {"player_id": "p0", "rounds_played": 1, "finishes": [1],
                 "points": 3},
                {"player_id": "p1", "rounds_played": 1, "finishes": [2],
                 "points": 1},
            ],
            "round_limit": None}),
        installation_id, "C1",
        EventReceipt("slack", "E-prompt-left", "G1", "accepted", ""), (),
    )
    live = postgres.load_game(record.game_id).version
    postgres.upsert_prompt_message(PromptMessage(
        game_id=record.game_id, player_id="p1", message_ref="post-left",
        game_version=live, text="🃏 1. p0 · 2. you …", delivered_at=1.0))

    postgres.anonymize_player("p0", "I1")

    assert postgres.load_prompt_message(record.game_id, "p1") is None, (
        "the left game's roster-bearing row names p0 and must be erased")
    after = postgres.load_game(record.game_id)
    assert after.state["standings"][0]["player_id"] == "anonymized"
    assert after.state["seats"] == ["p1"], (
        "the rewrite touches no seat it does not own")


def test_erasure_locks_the_games_before_the_deletes_so_a_racing_fold_cannot_recreate_rows(
        postgres: Repository, app_config: AppConfig) -> None:
    """The erasure takes the affected games' row locks BEFORE any child-row
    delete, in the same order a turn commit takes them (games first, fold
    after). A turn that holds the games lock through its fold therefore
    commits its fold BEFORE the erasure's deletes run, and the per-player
    rows a racing fold inserts are swept — nothing survives the erasure,
    and the delete-first shape's inverted lock order (erasure holding
    per-player row locks while waiting on games) cannot deadlock
    (review v37, codex F37-02 / kimi #1 / qwen #1)."""
    import threading
    import time

    _seed_active_game(postgres, {"seats": ["p0", "p1"]})
    with postgres.connection() as conn:
        # A pre-existing stats row: the delete-first shape locked it before
        # blocking on the games row, which is what deadlocked the racing
        # turn's fold.
        conn.execute(
            "INSERT INTO player_stats (installation_id, player_id) "
            "VALUES ('I1', 'p0')")

    turn = psycopg.connect(app_config.database_url)
    watcher = psycopg.connect(app_config.database_url)
    try:
        turn.execute(
            "UPDATE games SET version = version + 1 "
            "WHERE game_id = 'G1' AND version = 1")  # the turn's CAS lock

        errors: list[BaseException] = []

        def erase() -> None:
            try:
                postgres.anonymize_player("p0", "I1")
            except Exception as exc:  # the race may abort either side
                errors.append(exc)

        eraser = threading.Thread(target=erase)
        eraser.start()
        # Wait until the erasure is parked on the games lock (FOR UPDATE
        # cannot be granted beside the turn's CAS lock).
        deadline = time.monotonic() + 10.0
        while time.monotonic() < deadline:
            waiting = watcher.execute(
                "SELECT count(*) FROM pg_locks WHERE NOT granted").fetchone()
            if waiting and int(waiting[0]) > 0:
                break
            time.sleep(0.02)
        # The turn's fold: a first-claim badge and the stats upsert, in the
        # same transaction as its held games lock.
        turn.execute(
            "INSERT INTO player_achievements (installation_id, player_id, key) "
            "VALUES ('I1', 'p0', 'first_crown')")
        turn.execute(
            "UPDATE player_stats SET stats = '{\"games\": 1}'::jsonb "
            "WHERE installation_id = 'I1' AND player_id = 'p0'")
        turn.commit()
        eraser.join(timeout=30.0)

        assert not errors, f"the erasure must not fail against a racing turn: {errors}"
        assert not eraser.is_alive(), "the erasure must complete, not deadlock"
        with postgres.connection() as conn:
            stats = conn.execute(
                "SELECT count(*) FROM player_stats "
                "WHERE installation_id = 'I1' AND player_id = 'p0'").fetchone()
            claims = conn.execute(
                "SELECT count(*) FROM player_achievements "
                "WHERE installation_id = 'I1' AND player_id = 'p0'").fetchone()
        assert int(stats[0]) == 0, (
            "a fold that committed before the erasure's deletes ran must "
            "still be swept: no stats row may survive")
        assert int(claims[0]) == 0, (
            "a first-claim badge inserted by the racing turn must not "
            "survive the erasure")
    finally:
        turn.close()
        watcher.close()


def test_the_erasure_sweep_takes_any_roster_row_in_the_captured_game_set(
        postgres: Repository) -> None:
    """The sweep's roster-text leg drives off the game ids captured at the
    FOR UPDATE head — the same set the head delete uses — so every
    roster-bearing row naming the erased player in those games is gone when
    the erasure returns, whichever recipient owns it. The captured-set
    drive also matters for the mid-erasure insert window: an insert for a
    captured game blocks on the prompt→games foreign key (its KEY SHARE
    conflicts with the erasure's FOR UPDATE) until the erasure commits, so
    a mid-window insert cannot land ahead of the sweep — it commits after
    and is the family's documented at-rest residual, permanently below the
    typed-turn rewrite's exact-version guard (review v38, codex #2 / kimi
    #1 / qwen #1 / glm #2)."""

    _seed_active_game(postgres, {"seats": ["p0", "p1", "p2"]})
    with postgres.connection() as conn:
        conn.execute(
            "INSERT INTO prompt_messages (game_id, player_id, message_ref, "
            "game_version, text, delivered_at) VALUES "
            "('G1', 'p1', 'r1', 1, 'roster says p0 and p1', 1.0), "
            "('G1', 'p2', 'r2', 1, 'roster says p0 and p1 and p2', 1.0)")

    changed = postgres.anonymize_player("p0", "I1")

    assert changed == 1
    with postgres.connection() as conn:
        rows = conn.execute(
            "SELECT count(*) FROM prompt_messages "
            "WHERE game_id = 'G1' AND text LIKE '%%p0%%'").fetchone()
    assert int(rows[0]) == 0, (
        "every roster-bearing row naming the erased player in the captured "
        "game set is deleted — head leg and sweep leg alike")


def test_erasure_is_scoped_to_one_installation_under_a_shared_player_id(
        postgres: Repository) -> None:
    """Durable identity is installation-scoped (migration 0009 keys the
    lifetime tables `(installation_id, player_id)` because a bare platform id
    collides across same-platform installations), so erasing a player in ONE
    installation leaves a same-id stranger's rows, seats and prompt rows in
    every other installation untouched (review v37, codex F37-03 / kimi #2 /
    qwen #3)."""
    from dalmuti4.store import PromptMessage

    _seed_installation(postgres, "I1", "slack", "W1")
    _seed_installation(postgres, "I2", "slack", "W2")
    for installation, game_id, channel in (("I1", "G1", "C1"),
                                           ("I2", "G2", "C2")):
        record = postgres.create_game(
            _lobby_record(game_id=game_id, state={
                "seats": ["p0", "p1"], "round_limit": None}),
            installation, channel,
            EventReceipt("slack", f"E-{game_id}", game_id, "accepted", ""), ())
        live = postgres.load_game(record.game_id).version
        postgres.upsert_prompt_message(PromptMessage(
            game_id=record.game_id, player_id="p0", message_ref=f"post-{game_id}",
            game_version=live, text="🃏 your move", delivered_at=1.0))
        with postgres.connection() as conn:
            conn.execute(
                "INSERT INTO player_stats (installation_id, player_id, stats) "
                "VALUES (%s, 'p0', '{\"games\": 3}'::jsonb)", (installation,))
            conn.execute(
                "INSERT INTO player_achievements (installation_id, player_id, key) "
                "VALUES (%s, 'p0', 'first_crown')", (installation,))

    changed = postgres.anonymize_player("p0", "I1")

    assert changed == 1, "only the named installation's game is rewritten"
    assert postgres.load_game("G1").state["seats"] == ["anonymized", "p1"]
    assert postgres.load_game("G2").state["seats"] == ["p0", "p1"], (
        "the stranger's seats are not this erasure's to rewrite")
    assert postgres.load_prompt_message("G1", "p0") is None
    assert postgres.load_prompt_message("G2", "p0") is not None, (
        "the stranger's prompt rows survive")
    with postgres.connection() as conn:
        mine = conn.execute(
            "SELECT count(*) FROM player_stats "
            "WHERE installation_id = 'I1' AND player_id = 'p0'").fetchone()
        theirs = conn.execute(
            "SELECT count(*) FROM player_stats "
            "WHERE installation_id = 'I2' AND player_id = 'p0'").fetchone()
        claims = conn.execute(
            "SELECT count(*) FROM player_achievements "
            "WHERE installation_id = 'I2' AND player_id = 'p0'").fetchone()
    assert int(mine[0]) == 0
    assert int(theirs[0]) == 1, "the stranger's lifetime stats survive"
    assert int(claims[0]) == 1, "the stranger's badge claims survive"


def test_a_commit_whose_receipt_already_exists_aborts_as_a_replay(
        postgres: Repository) -> None:
    """The commit's own receipt insert is the duplicate-event backstop: the
    entry receipt check is check-then-act, and a concurrent duplicate that
    passes it and reloads the post-commit table would otherwise commit a
    SECOND change under the same event id (review v22, codex#1 / kimi V22-02
    / qwen V22-02). The insert is loud inside the commit: a pre-existing
    receipt rolls the game write back and raises VersionConflict, which the
    router replays as the acceptance."""
    from dalmuti4.store import VersionConflict

    installation_id = _seed_installation(postgres)
    record = postgres.create_game(
        _lobby_record(), installation_id, "C1",
        EventReceipt("slack", "E-dup-commit", "G1", "accepted", ""), (),
    )
    state = dict(record.state)
    state["round_limit"] = 6
    bumped = GameRecord(record.game_id, record.version, record.variant,
                        record.status, state)
    # The sibling delivery already recorded this event's accepted receipt.
    postgres.record_event_receipt(EventReceipt(
        "slack", "E-dup-commit", record.game_id, "accepted", ""))
    with pytest.raises(VersionConflict):
        postgres.commit_turn(
            bumped, record.version,
            EventReceipt("slack", "E-dup-commit", record.game_id,
                         "accepted", ""), ())
    # The game write rolled back with the receipt conflict: version and
    # round_limit are the sibling's.
    after = postgres.load_game(record.game_id)
    assert after.version == record.version
    assert after.state.get("round_limit", 4) != 6


def test_a_later_delivered_same_version_prompt_wins_the_row(
        postgres: Repository) -> None:
    """Two same-version deliveries racing: the row must name the post
    delivered LAST, ordered by the delivery clock — the older delivery's
    late save cannot regress the row (review v22, codex#3)."""
    from dalmuti4.store import PromptMessage

    installation_id = _seed_installation(postgres)
    record = postgres.create_game(
        _lobby_record(), installation_id, "C1",
        EventReceipt("slack", "E-prompt-race", "G1", "accepted", ""), (),
    )
    live = postgres.load_game(record.game_id).version
    # The newer delivery saves first; the older one's save lands after it.
    postgres.upsert_prompt_message(PromptMessage(
        game_id=record.game_id, player_id="p0", message_ref="post-newer",
        game_version=live, text="prompt", delivered_at=20.0))
    postgres.upsert_prompt_message(PromptMessage(
        game_id=record.game_id, player_id="p0", message_ref="post-older",
        game_version=live, text="prompt", delivered_at=10.0))
    stored = postgres.load_prompt_message(record.game_id, "p0")
    assert stored is not None and stored.message_ref == "post-newer"


def test_an_equal_delivery_stamp_does_not_replace_the_stored_ref(
        postgres: Repository) -> None:
    """The strict pair floor at the SQL level (not only the mirrored fake):
    a same-version challenger whose delivery stamp EQUALS the stored row's
    does not replace it — the residual policy for a same-millisecond
    inverted pair (review v26, qwen V26-01)."""
    from dalmuti4.store import PromptMessage

    installation_id = _seed_installation(postgres)
    record = postgres.create_game(
        _lobby_record(), installation_id, "C1",
        EventReceipt("slack", "E-prompt-tie", "G1", "accepted", ""), (),
    )
    live = postgres.load_game(record.game_id).version
    postgres.upsert_prompt_message(PromptMessage(
        game_id=record.game_id, player_id="p0", message_ref="post-first",
        game_version=live, text="prompt", delivered_at=7.0))
    postgres.upsert_prompt_message(PromptMessage(
        game_id=record.game_id, player_id="p0", message_ref="post-second",
        game_version=live, text="prompt", delivered_at=7.0))
    stored = postgres.load_prompt_message(record.game_id, "p0")
    assert stored is not None and stored.message_ref == "post-first"


def test_a_prompt_save_for_a_version_the_game_has_left_writes_nothing(
        postgres: Repository) -> None:
    """The write is version-conditioned against the live game row: a commit
    landing between a delivery's staleness check and its row save makes the
    save a no-op, atomically, for every delivery path at once (review v34,
    codex#1 — the root fix for the delivery-window race family)."""
    from dalmuti4.store import PromptMessage

    installation_id = _seed_installation(postgres)
    record = postgres.create_game(
        _lobby_record(), installation_id, "C1",
        EventReceipt("slack", "E-prompt-vcond", "G1", "accepted", ""), (),
    )
    # The game has advanced past version 4; a save naming 4 must not write.
    postgres.upsert_prompt_message(PromptMessage(
        game_id=record.game_id, player_id="p0", message_ref="post-late",
        game_version=4, text="prompt", delivered_at=1.0))
    assert postgres.load_prompt_message(record.game_id, "p0") is None
    # A save naming the LIVE version writes as before.
    postgres.upsert_prompt_message(PromptMessage(
        game_id=record.game_id, player_id="p0", message_ref="post-live",
        game_version=record.version, text="prompt", delivered_at=2.0))
    stored = postgres.load_prompt_message(record.game_id, "p0")
    assert stored is not None and stored.message_ref == "post-live"


def test_named_game_tokens_are_bound_to_the_callers_installation(
        postgres: Repository) -> None:
    """A game token is an identifier, never a capability.

    Two installations deliberately share one raw actor id. Installation A
    carries real hazardous targets: a current-turn game whose private hand is
    distinctive, and a live taxation window whose picker can mutate it. A
    deliberately UNSCOPED load returns each target and the ordinary role gate
    authorizes the shared id — proving the fixture would leak/commit without
    the installation predicate. Installation B's named status/play/tax all
    refuse before rendering or mutation; the same calls from A still work.
    """
    from random import Random

    from dalmuti4 import commands as cmd_mod, http_api
    from dalmuti4.contracts import GameCommand, Surface
    from dalmuti4.engine import game as engine_game

    ia = _seed_installation(postgres, installation_id="I-A", platform="slack",
                            workspace_id="W-A")
    ib = _seed_installation(postgres, installation_id="I-B", platform="slack",
                            workspace_id="W-B")

    play_state: dict[str, object] = {
        "variant": "great-dalmuti", "seats": ["shared", "a-opponent"],
        # The three 12s are the private leak canary. The legal play below uses
        # one 5 and leaves the game active.
        "hands": {"0": {"5": 2, "12": 3}, "1": {"6": 3}},
        "trick_state": "trick_open", "current_seat": 0,
        "consecutive_passes": 0, "seats_holding_cards": [0, 1],
        "last_seat_to_play": None, "finish_order": [],
        "pile": {"is_open": True, "rank": 0, "count": 0,
                 "played_by_seat": -1},
        "round_number": 1, "round_limit": 4, "play_sequence": 0,
        "seat_last_sequence": {}, "manual_pass": True,
    }
    postgres.create_game(
        GameRecord("G-PLAY", 1, Variant.GREAT_DALMUTI, "active",
                   play_state, "ace351"),
        ia, "C-A-PLAY",
        EventReceipt("slack", "E-A-PLAY", "G-PLAY", "accepted", ""), ())

    started = {"variant": "great-dalmuti",
               "seats": ["t0", "t1", "t2", "t3"],
               "lobby_state": "started", "host_seat": 0, "round_limit": 4,
               "taxation_choice": True}
    dealt = engine_game.deal_new_game(started, Random(7))
    completed = dict(dealt, finish_order=[2, 0, 3, 1], current_seat=None)
    tax_state = engine_game.advance_to_next_round(completed, Random(11))
    owing_seat = int(next(iter(tax_state["taxation_window"])))
    tax_seats = list(tax_state["seats"])
    tax_seats[owing_seat] = "shared"
    tax_state = dict(tax_state, seats=tax_seats)
    tax_rank = int(next(iter(tax_state["hands"][str(owing_seat)])))
    postgres.create_game(
        GameRecord("G-TAX", 1, Variant.GREAT_DALMUTI, "active",
                   tax_state, "tax353"),
        ia, "C-A-TAX",
        EventReceipt("slack", "E-A-TAX", "G-TAX", "accepted", ""), ())

    # Installation B has the SAME raw actor id, so a bare-id authorization
    # check cannot distinguish the stranger once a global load returned A.
    postgres.create_game(
        replace(_lobby_record(game_id="G-B", state={"seats": ["shared"],
                                                     "round_limit": None}),
                game_code="bee352"),
        ib, "C-B", EventReceipt("slack", "E-B", "G-B", "accepted", ""), ())

    assert postgres.load_live_game("ace351", ia).game_id == "G-PLAY"
    assert postgres.load_live_game("ace351", ib) is None
    assert postgres.load_live_game("G-PLAY", ib) is None
    # Minting's only global reader still sees the deployment-wide namespace.
    assert postgres.load_live_game("ace351").game_id == "G-PLAY"

    cross_commands = {
        "status": GameCommand(
            game_id="", channel_id="C-DM", actor_id="shared", verb="status",
            args={"game_id": "ace351", "workspace_id": "W-B"},
            event_id="E-cross-status", platform="slack"),
        "play": GameCommand(
            game_id="", channel_id="C-DM", actor_id="shared", verb="play",
            args={"game_id": "ace351", "workspace_id": "W-B",
                  "rank": "5", "count": "1"},
            event_id="E-cross-play", platform="slack"),
        "tax": GameCommand(
            game_id="", channel_id="C-DM", actor_id="shared", verb="tax",
            args={"game_id": "tax353", "workspace_id": "W-B",
                  "rank": str(tax_rank)},
            event_id="E-cross-tax", platform="slack"),
    }

    class _OldUnscopedRepo:
        """The pre-fix repository seam: installation is resolved, then ignored.

        Commit methods capture the changed record and raise before writing, so
        the control proves the old global path WOULD leak/mutate without
        corrupting the fixture the scoped assertions exercise next.
        """

        def __init__(self) -> None:
            self.captured: list[GameRecord] = []

        def __getattr__(self, name: str):
            return getattr(postgres, name)

        def load_live_game(self, token: str,
                           installation_id: str | None = None,
                           ) -> GameRecord | None:
            return postgres.load_live_game(token)  # deliberately global

        def commit_turn(self, record, expected_version, receipt, audit_events,
                        deadline=None, play=None, retire_board=False):
            self.captured.append(record)
            raise RuntimeError("stop before the unscoped control writes")

        def commit_turn_with_stats(
                self, record, expected_version, receipt, audit_events,
                deadline=None, play=None, deltas=(), retire_board=False):
            return self.commit_turn(
                record, expected_version, receipt, audit_events,
                deadline=deadline, play=play, retire_board=retire_board)

    prior = cmd_mod._repository
    control = _OldUnscopedRepo()
    cmd_mod.bind_repository(control)  # type: ignore[arg-type]
    try:
        # Deliberate old-path control: global load + bare-id authorization
        # leaks A's distinctive private hand to B's caller.
        control_status = cmd_mod.route(replace(
            cross_commands["status"], event_id="E-control-status"))
        assert control_status.denial is None and control_status.views
        leaked = http_api.render_view(
            control_status.views[0], "C-A-PLAY", postgres.load_game("G-PLAY"))
        assert "12 12 12" in leaked.text, (
            "the old unscoped lookup discloses A's private hand")

        # And the same global load reaches real mutation-capable states: route
        # applies each command and reaches the commit seam with changed state.
        for verb, game_id in (("play", "G-PLAY"), ("tax", "G-TAX")):
            before = postgres.load_game(game_id)
            start = len(control.captured)
            dispatch = cmd_mod.route(replace(
                cross_commands[verb], event_id=f"E-control-{verb}"))
            assert dispatch.transient and len(control.captured) == start + 1, (
                f"the old unscoped {verb} path reaches the commit seam")
            assert control.captured[-1].state != before.state, (
                f"the old unscoped {verb} path mutates A's game state")
    finally:
        cmd_mod.bind_repository(prior)

    cmd_mod.bind_repository(postgres)
    try:
        play_before = postgres.load_game("G-PLAY")
        tax_before = postgres.load_game("G-TAX")
        for verb, command in cross_commands.items():
            assert cmd_mod._load_target_game(postgres, command) is None
            dispatch = cmd_mod.route(command)
            assert dispatch.denial is not None and not dispatch.views, (
                f"cross-installation {verb} refuses before private rendering "
                f"or mutation: {dispatch!r}")
            receipt = postgres.find_event_receipt("slack", command.event_id)
            assert receipt is None or receipt.outcome != "accepted", (
                f"cross-installation {verb} records no accepted receipt")
        assert postgres.load_game("G-PLAY") == play_before
        assert postgres.load_game("G-TAX") == tax_before
        assert postgres.plays_from("G-PLAY", 1, 0) == ((), False)

        same_status = replace(
            cross_commands["status"],
            args={"game_id": "ace351", "workspace_id": "W-A"},
            event_id="E-same-status")
        status_dispatch = cmd_mod.route(same_status)
        assert status_dispatch.denial is None and status_dispatch.views, (
            "same-installation named status still reissues the private prompt")
        assert status_dispatch.views[0].surface is Surface.TURN_PROMPT
        status_intent = http_api.render_view(
            status_dispatch.views[0], "C-A-PLAY", postgres.load_game("G-PLAY"))
        assert "12 12 12" in status_intent.text, (
            "the control proves the named status would disclose A's distinct "
            "private hand under an unscoped load")

        same_play = replace(
            cross_commands["play"],
            args={"game_id": "ace351", "workspace_id": "W-A",
                  "rank": "5", "count": "1"},
            event_id="E-same-play")
        play_dispatch = cmd_mod.route(same_play)
        assert play_dispatch.denial is None
        assert postgres.load_game("G-PLAY").version == play_before.version + 1
        plays, _cut = postgres.plays_from("G-PLAY", 1, 0)
        assert len(plays) == 1 and plays[0].rank == 5

        same_tax = replace(
            cross_commands["tax"],
            args={"game_id": "tax353", "workspace_id": "W-A",
                  "rank": str(tax_rank)},
            event_id="E-same-tax")
        tax_dispatch = cmd_mod.route(same_tax)
        assert tax_dispatch.denial is None
        tax_after = postgres.load_game("G-TAX")
        assert tax_after.version == tax_before.version + 1
        assert str(owing_seat) in tax_after.state.get("taxation_chosen", {}), (
            "same-installation named tax still persists the pick")
    finally:
        cmd_mod.bind_repository(prior)

