"""Gate for data.model.

Verify method: entity round trip.

# oft: test -> req~data.model~1
"""

from __future__ import annotations

from dalmuti4.contracts import AuditEvent, GameRecord, Variant
from dalmuti4.store import EventReceipt


def _lobby_record(game_id: str = "g-model") -> GameRecord:
    return GameRecord(game_id, 1, Variant.GREAT_DALMUTI, "lobby", {
        "variant": "great-dalmuti", "seats": ["p0"], "host_seat": 0,
        "round_limit": 4, "lobby_state": "open",
    })


def test_entity_round_trip(postgres) -> None:
    """A created game reloads unchanged with its declared keys and state."""
    postgres.upsert_installation("slack", "W1", "ref")
    inst = postgres.resolve_installation("slack", "W1")
    record = _lobby_record()
    postgres.create_game(record, inst, "C1",
                         EventReceipt("slack", "e-model", record.game_id, "created", ""),
                         (AuditEvent("game.created", record.game_id, "p0", "created", {}),))
    reloaded = postgres.load_game(record.game_id)
    assert reloaded.game_id == record.game_id
    assert reloaded.version == 1
    assert reloaded.variant is Variant.GREAT_DALMUTI
    assert reloaded.status == "lobby"
    assert reloaded.state["seats"] == ["p0"]


def test_cards_are_ranks_with_counts_not_instances() -> None:
    """A hand names a rank and a count, never card instances; a play resolves by
    (rank, count) — proven by the engine's own hand primitives (pure)."""
    from dalmuti4.engine.hand import count_of, remove_cards
    hand = {8: 3}                       # three 8s, by rank and count
    assert count_of(hand, 8) == 3
    after = remove_cards(hand, 8, 2)
    assert after[8] == 1                # a play by rank+count, no instance identity


def test_orphaned_game_is_terminal(postgres) -> None:
    """A game whose installation is deleted is removed (terminal), not left
    resumable (req~data.model~1, req~data.privacy~1 cascade)."""
    postgres.upsert_installation("slack", "W2", "ref")
    inst = postgres.resolve_installation("slack", "W2")
    record = _lobby_record("g-orphan")
    postgres.create_game(record, inst, "C2",
                         EventReceipt("slack", "e-orphan", record.game_id, "created", ""),
                         ())
    postgres.delete_installation(inst)
    assert postgres.load_by_channel("C2") is None  # no longer a live, resumable game
