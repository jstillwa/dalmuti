"""Gate for rt.processes-stateless.

Verify method: restart between interactions.

Three tests, together covering both `load_by_channel` call sites route() has
(the `create`-path pre-check, and the general load used by every other verb):

* `test_restart_between_interactions_changes_nothing` (DB lane) proves the
  Repository/connection layer holds no session state — discarding and
  rebuilding it mid-sequence, against real PostgreSQL, commits the exact same
  outcome as a no-restart control.
* `test_no_game_state_survives_in_process_memory` (pure lane) proves
  commands.route()'s create-path load is re-read on every
  interaction: state mutated between two calls is observed by the second,
  not shadowed by a cached first answer.
* `test_general_load_path_is_not_cached` (DB lane) proves the same for the
  general load that join/leave/start/cancel/play/pass/etc.
  all route through — the site the other two tests never independently
  exercise twice for the same channel with a mutation in between.

# oft: test -> req~rt.processes-stateless~1
"""

from __future__ import annotations

import sys
from pathlib import Path

from dalmuti4.contracts import GameCommand


def _seed_installation(repo: object, installation_id: str = "I1",
                       workspace_id: str = "W1") -> None:
    with repo.connection() as conn:  # type: ignore[attr-defined]
        conn.execute(
            "INSERT INTO installations (installation_id, platform, workspace_id, "
            "bot_token_ref) VALUES (%s, 'slack', %s, 'ref')",
            (installation_id, workspace_id),
        )


def _create(channel: str, event: str) -> None:
    from dalmuti4 import commands
    dispatch = commands.route(GameCommand(
        game_id="", channel_id=channel, actor_id="p0", verb="create",
        args={"variant": "great-dalmuti", "workspace_id": "W1"},
        event_id=event, platform="slack"))
    assert dispatch.denial is None, dispatch.denial


def _join(channel: str, event: str) -> None:
    from dalmuti4 import commands
    dispatch = commands.route(GameCommand(
        game_id="", channel_id=channel, actor_id="p1", verb="join",
        args={}, event_id=event, platform="slack"))
    assert dispatch.denial is None, dispatch.denial


def test_restart_between_interactions_changes_nothing(postgres) -> None:
    """Two interactions separated by a rebuilt Repository match the no-restart
    control.

    `postgres` is one connected Repository against a migrated, truncated test
    database. The control lane drives create -> join for one channel through
    that single Repository with no interruption. The restart lane drives the
    same two commands for a second channel, but interaction A's Repository is
    closed and discarded before interaction B is driven through a brand-new
    Repository reconnected to the same database — the strongest restart
    simulation available in-process (a real process restart's lifecycle is
    covered separately by Task 3's subprocess boot test, not here). Both lanes
    use the same actors and commands, and the persisted state carries no
    channel-specific field, so the two final states are directly comparable.

    This proves the datastore/connection layer holds no session state: if
    anything about interaction A survived only in the closed Repository's pool
    or connection, the restart lane's outcome would diverge from the control's.
    It does not prove commands.route() itself is free of an in-process cache
    independent of the Repository object — that is
    `test_no_game_state_survives_in_process_memory`'s job.
    """
    from dalmuti4 import commands
    from dalmuti4.store import Repository

    config = postgres.config
    _seed_installation(postgres)

    prior = commands._repository
    try:
        # Control: both interactions through the SAME repository/connection,
        # no restart in between.
        commands.bind_repository(postgres)
        _create("C-control", "E-control-create")
        _join("C-control", "E-control-join")
        control_state = postgres.load_by_channel("C-control")

        # Restart lane: interaction A through one Repository, which is then
        # closed and discarded; interaction B through a brand-new Repository
        # reconnected to the same database. Each Repository's own try/finally
        # guarantees its pool is closed even if the interaction it drives
        # raises — the exact failure mode this gate exists to catch must not
        # also leak a connection pool.
        repo_a = Repository(config)
        repo_a.connect()
        try:
            commands.bind_repository(repo_a)
            _create("C-restart", "E-restart-create")
        finally:
            repo_a.close()

        repo_b = Repository(config)
        repo_b.connect()
        try:
            commands.bind_repository(repo_b)
            _join("C-restart", "E-restart-join")
            restarted_state = repo_b.load_by_channel("C-restart")
        finally:
            repo_b.close()
    finally:
        commands.bind_repository(prior)

    assert control_state is not None and restarted_state is not None
    assert restarted_state.status == control_state.status == "lobby"
    assert restarted_state.version == control_state.version == 2
    assert restarted_state.state == control_state.state, (
        "the rebuilt-Repository lane must commit the exact same state as the "
        "no-restart control — proof that nothing beyond the datastore's own "
        "durable rows carried the interaction forward"
    )


def test_no_game_state_survives_in_process_memory() -> None:
    """Every routed interaction reads state from the store, not a cache.

    Drives two `create` commands for the same channel through the real
    `commands.route()`, against a `FakeRepo` (support/http_support.py) whose
    `load_by_channel` is wrapped to count calls. Both interactions land on
    route()'s create-path load — the second `create` in a
    channel is exactly the case that pre-check exists to catch. Between the
    two calls, the fake's answer is mutated directly (no route() call
    involved) to simulate the first create's effect having landed in the
    store: the channel now holds a live game.

    This is a stronger proof than counting calls alone: a route() that cached
    the first (empty-channel) answer would let the second `create` through,
    since a call-count assertion by itself can't tell a live re-read from a
    cache that still happens to return a fresh-looking count. Asserting the
    SECOND interaction's outcome reflects the newly-mutated state — a denial,
    where a cached answer would have allowed a second game — is what actually
    falls over if anything is cached.

    Does not exercise the general-path load (used by
    join/leave/start/cancel/play/pass/etc.) — no scenario here or in
    `test_restart_between_interactions_changes_nothing` reads that site twice
    for the same channel with an intervening mutation, so a cache scoped to
    :405 alone would slip past both. `test_general_load_path_is_not_cached`
    below closes that gap.
    """
    sys.path.insert(0, str(Path(__file__).resolve().parent / "support"))
    import http_support as h

    from dalmuti4 import commands
    from dalmuti4.contracts import GameRecord, Variant

    # Subclasses the existing FakeRepo (create-path only) rather than one of
    # the three near-identical route()-general-path doubles already in this
    # repo (test_gate_dom_command_router.py's ConflictingRepo and
    # LimitlessRoundEndRepo, test_gate_rt_backing_services.py's _DownRepo, all
    # shaped around a working commit_turn). This test needs neither authorize
    # nor commit_turn — only a `load_by_channel` answer it can swap between
    # calls — which is exactly FakeRepo's existing surface (its settable
    # `existing_channel` attribute below), so reusing it via a 3-line counting
    # override is a better fit than adapting one of those three or writing a
    # fourth full route()-general-path double from scratch.
    class _Spy(h.FakeRepo):
        loads = 0

        def load_by_channel(self, ch):
            _Spy.loads += 1
            return super().load_by_channel(ch)

    repo = _Spy(h.build_config())
    prior = commands._repository
    commands.bind_repository(repo)  # type: ignore[arg-type]
    try:
        first = commands.route(GameCommand(
            game_id="", channel_id="C-spy", actor_id="p0", verb="create",
            args={"variant": "great-dalmuti", "workspace_id": "W1"},
            event_id="E-first", platform="slack"))
        assert first.denial is None, first.denial
        assert _Spy.loads == 1, (
            "the first interaction must read the channel from the store"
        )

        # Mutate the store's answer directly: the channel now has a live game,
        # exactly what a second create right after the first would see.
        repo.existing_channel = GameRecord(
            "G-spy", 1, Variant.GREAT_DALMUTI, "lobby",
            {"seats": ["p0"], "host_seat": 0})

        second = commands.route(GameCommand(
            game_id="", channel_id="C-spy", actor_id="p1", verb="create",
            args={"variant": "great-dalmuti", "workspace_id": "W1"},
            event_id="E-second", platform="slack"))

        assert _Spy.loads == 2, (
            "load_by_channel must be called again on the second interaction "
            "— a cache would short-circuit the second call and leave this at 1"
        )
        assert second.denial is not None and "already has a game" in second.denial, (
            "the second interaction must observe the state written between "
            "calls, not a cached pre-mutation answer — proof there is no cache"
        )
    finally:
        commands.bind_repository(prior)


def test_general_load_path_is_not_cached(postgres) -> None:
    """The general routed-command load (every join, leave,
    start, cancel, play, pass, hand, and rules command reads through it) is
    re-read on every interaction, mirroring
    `test_no_game_state_survives_in_process_memory`'s proof for the
    create-path load at :349 — but at the site that test and
    `test_restart_between_interactions_changes_nothing` never independently
    exercise twice for the same channel with a mutation in between, so a
    cache scoped to :405 alone would slip past both of them silently.

    Wraps the REAL `Repository.load_by_channel` in a call-counting subclass
    (`_SpyRepository(Repository)` — not a fake surface, since the point is to
    prove the actual production authorize/apply_command/commit_turn chain
    sees fresh state) and drives two `cancel` commands for the same lobby
    through `commands.route()`, against real PostgreSQL. Between the two
    calls, `host_seat` is flipped directly via SQL — bypassing route()
    entirely — from p0 (present) to null (absent):

    * 1st cancel (actor p1, host present): authorize's HOST rule denies a
      non-host while a host is present.
    * 2nd cancel (actor p1, host now absent): the same rule allows any
      seated player once `host_seat` is None (the lobby.cancel /
      authorize "an absent host never strands a lobby" carve-out).

    The 2nd call can only succeed if route()'s :405 read observed the
    freshly-written `null` rather than a cached `host_seat=0` — a cache
    would keep denying it. The call-count assertion alone would not catch a
    cache that still increments a counter but returns a stale answer; the
    outcome flip is what actually falls over.
    """
    from dalmuti4 import commands
    from dalmuti4.store import Repository

    class _SpyRepository(Repository):
        loads = 0

        def load_by_channel(self, channel_id):
            _SpyRepository.loads += 1
            return super().load_by_channel(channel_id)

    _seed_installation(postgres, "I-405", "W-405")
    repo = _SpyRepository(postgres.config)
    repo.connect()
    prior = commands._repository
    try:
        commands.bind_repository(repo)
        created = commands.route(GameCommand(
            game_id="", channel_id="C-405", actor_id="p0", verb="create",
            args={"variant": "great-dalmuti", "workspace_id": "W-405"},
            event_id="E-405-create", platform="slack"))
        assert created.denial is None, created.denial
        joined = commands.route(GameCommand(
            game_id="", channel_id="C-405", actor_id="p1", verb="join",
            args={}, event_id="E-405-join", platform="slack"))
        assert joined.denial is None, joined.denial

        loads_before = _SpyRepository.loads

        first = commands.route(GameCommand(
            game_id="", channel_id="C-405", actor_id="p1", verb="cancel",
            args={}, event_id="E-405-cancel-1", platform="slack"))
        assert first.denial is not None and "host" in first.denial.lower(), (
            f"a non-host cancel must be denied while the host is present, "
            f"got {first.denial!r}"
        )
        assert _SpyRepository.loads == loads_before + 1, (
            "the first cancel must read the channel from the store"
        )

        # Mutate the store directly (no route() call involved): the host
        # seat is cleared, simulating the host having left by some other
        # path.
        with repo.connection() as conn:
            conn.execute(
                "UPDATE games SET state = jsonb_set(state, '{host_seat}', "
                "'null') WHERE channel_id = %s",
                ("C-405",),
            )

        second = commands.route(GameCommand(
            game_id="", channel_id="C-405", actor_id="p1", verb="cancel",
            args={}, event_id="E-405-cancel-2", platform="slack"))

        assert _SpyRepository.loads == loads_before + 2, (
            "load_by_channel must be called again on the second interaction "
            "— a cache would short-circuit the second call and leave this "
            "one short"
        )
        assert second.denial is None, (
            f"a seated player must be allowed to cancel once the host is "
            f"absent — denial {second.denial!r} means the second "
            f"interaction observed a cached host_seat rather than the "
            f"freshly-written null"
        )
    finally:
        commands.bind_repository(prior)
        repo.close()
