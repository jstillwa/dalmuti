"""Gate for data.persistence.

Verify method: concurrency and atomicity.

# oft: test -> req~data.persistence~1
"""

from __future__ import annotations

import pytest

from dalmuti4.contracts import GameRecord, Variant
from dalmuti4.store import EventReceipt, Repository, VersionConflict


def _seed_active(postgres, game_id: str = "g-persist") -> GameRecord:
    postgres.upsert_installation("slack", "Wp", "ref")
    inst = postgres.resolve_installation("slack", "Wp")
    record = GameRecord(game_id, 1, Variant.GREAT_DALMUTI, "active",
                        {"variant": "great-dalmuti", "seats": ["p0", "p1"],
                         "current_seat": 0})
    postgres.create_game(record, inst, "Cp",
                         EventReceipt("slack", "seed", game_id, "created", ""), ())
    return postgres.load_game(game_id)


def test_concurrent_mutations_no_lost_update(postgres) -> None:
    """Two commits at the same version produce exactly one winner; the loser gets
    a VersionConflict and no write occurs."""
    base = _seed_active(postgres)
    first = GameRecord(base.game_id, base.version, base.variant, "active",
                       {**base.state, "current_seat": 1})
    postgres.commit_turn(first, base.version,
                         EventReceipt("slack", "c1", base.game_id, "accepted", ""), ())
    stale = GameRecord(base.game_id, base.version, base.variant, "active",
                       {**base.state, "current_seat": 0})
    with pytest.raises(VersionConflict):
        postgres.commit_turn(stale, base.version,
                             EventReceipt("slack", "c2", base.game_id, "accepted", ""), ())
    assert postgres.load_game(base.game_id).state["current_seat"] == 1  # winner stands


def test_state_survives_restart(postgres, app_config) -> None:
    """Committed state round-trips across a fresh Repository (a process restart)."""
    base = _seed_active(postgres, "g-restart")
    # `hands` and `pile` are added here (not in `_seed_active`, which other tests
    # in this file also use) so this test actually asks the writer to carry every
    # field Finding 6b names — not just `seats`, which the seed already had.
    # Hands are str-seat -> str-rank -> count (`engine_game.deal_new_game`'s
    # "hands are str-keyed" postcondition); pile is the single active
    # pile-of-a-kind (the `"pile"` dict `deal_new_game` writes and
    # `engine_game.apply_command` updates).
    expected_state = {
        **base.state,
        "current_seat": 1,
        "hands": {"0": {"5": 1, "9": 2}, "1": {"7": 2}},
        "pile": {"is_open": False, "rank": 5, "count": 2, "played_by_seat": 0},
    }
    postgres.commit_turn(
        GameRecord(base.game_id, base.version, base.variant, "active", expected_state),
        base.version, EventReceipt("slack", "r1", base.game_id, "accepted", ""), ())
    fresh = Repository(app_config)
    fresh.connect()
    try:
        reloaded = fresh.load_game("g-restart")
        # Whole-mapping equality, not one key: a serializer that dropped `seats`,
        # `hands` or `pile` passed the old single-scalar assertion. Two other tests
        # reach the PRODUCTION Jsonb writer across a reconnect — test_gate_q_reliability
        # routes a real `play` through commands.route -> commit_turn and reloads on a
        # fresh Repository, and test_gate_dom_repository does a deep comparison — but
        # each asserts a NAMED set of keys (the first) or writes with raw json.dumps
        # rather than the production writer (the second). What is unique here is
        # whole-mapping equality over the production writer: no key can be dropped
        # without failing, including one no assertion in the suite names.
        assert reloaded.state == expected_state, (
            "a restart must recover every field of the committed state")
    finally:
        fresh.close()


def test_duplicate_event_replays_recorded_outcome(postgres) -> None:
    """An event id with an existing receipt is found; the caller applies nothing."""
    base = _seed_active(postgres, "g-dup")
    postgres.commit_turn(
        GameRecord(base.game_id, base.version, base.variant, "active", base.state),
        base.version, EventReceipt("slack", "dup-1", base.game_id, "accepted", ""), ())
    assert postgres.find_event_receipt("slack", "dup-1") is not None
    assert postgres.find_event_receipt("slack", "never") is None


def test_partial_write_is_never_observable(postgres) -> None:
    """A version conflict rolls the whole commit back — the receipt is not
    written either, so the mutation is one atomic transaction."""
    base = _seed_active(postgres, "g-atomic")
    postgres.commit_turn(
        GameRecord(base.game_id, base.version, base.variant, "active", base.state),
        base.version, EventReceipt("slack", "win", base.game_id, "accepted", ""), ())
    with pytest.raises(VersionConflict):
        postgres.commit_turn(
            GameRecord(base.game_id, base.version, base.variant, "active", base.state),
            base.version,
            EventReceipt("slack", "loser-receipt", base.game_id, "accepted", ""), ())
    # The loser's receipt must NOT have been written (whole-transaction rollback).
    assert postgres.find_event_receipt("slack", "loser-receipt") is None
