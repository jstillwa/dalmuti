"""A typed play/pass/tax leaves a durable record in the acting player's DM.

A button press retires its own prompt via the interaction response: the spent
post is rewritten with the outcome appended and its controls cleared, and that
rewrite IS the durable record. A typed slash command has no message binding,
so before this its ack was an ephemeral slash response (vanishing on reload,
D-020) and the spent prompt kept its live buttons — after taking a turn the
DM said nothing about what was played.

Two halves close the gap, both asserted here: a persistent DM carrying the
outcome line (delivered through the ordinary private-view machinery) and an
in-place rewrite of the spent prompt by its stored post ref.

# oft: test -> req~q.usability~1
# oft: test -> req~ux.presentation~1
"""

from __future__ import annotations

from uuid import uuid4

from dalmuti4 import commands as c
from dalmuti4 import http_api
from dalmuti4.adapters.mattermost import MattermostAdapter, MattermostCredentials
from dalmuti4.contracts import (
    AppConfig,
    GameCommand,
    GameRecord,
    InboundRequest,
    Variant,
)

GAME_ID = uuid4().hex
TABLE_CHANNEL = "C_TABLE"


def _config() -> AppConfig:
    return AppConfig(
        database_url="postgresql://unused/none",
        port=8123,
        enabled_platforms=("mattermost",),
        reminder_interval_hours=24,
        stall_threshold_hours=48,
        lobby_expiry_days=7,
        scheduler_tick_seconds=300,
    )


def _active_game() -> dict[str, object]:
    """Two seats mid-trick, seat 0 to act, holding a legal beating set.

    `manual_pass` is True so no auto-pass cascade can follow the committed
    play and re-prompt the actor — that would replace the stored prompt row
    and these tests assert the SPENT prompt's retirement, not the cascade's.
    """
    return {
        "variant": "great-dalmuti",
        "seats": ["p0", "p1"],
        "hands": {"0": {"5": 2, "8": 1}, "1": {"6": 3}},
        "trick_state": "trick_live",
        "current_seat": 0,
        "consecutive_passes": 0,
        "seats_holding_cards": [0, 1],
        "last_seat_to_play": 1,
        "finish_order": [],
        "pile": {"is_open": False, "rank": 9, "count": 2, "played_by_seat": 1},
        "round_number": 1,
        "round_limit": 4,
        "play_sequence": 3,
        "seat_last_sequence": {"0": 1, "1": 3},
        "manual_pass": True,
    }


class FakeRepo:
    """The repository surface route() and the prompt bookkeeping touch."""

    def __init__(self) -> None:
        self.record = GameRecord(
            GAME_ID, 4, Variant.GREAT_DALMUTI, "active", _active_game()
        )
        self.config = _config()
        self.committed: GameRecord | None = None
        self.prompts: dict[tuple[str, str], object] = {}
        self.deleted_prompts: list[tuple[str, str]] = []
        self.receipts: dict[tuple[str, str], object] = {}

    # --- game aggregate ---------------------------------------------------
    def find_event_receipt(self, platform: str, event_id: str):
        return self.receipts.get((platform, event_id))

    def record_event_receipt(self, receipt) -> None:
        self.receipts.setdefault((receipt.platform, receipt.event_id), receipt)

    def load_by_channel(self, channel_id: str) -> GameRecord | None:
        return self.record if channel_id == TABLE_CHANNEL else None

    def load_game(self, game_id: str) -> GameRecord:
        return self.record

    def channel_of(self, game_id: str) -> str | None:
        return TABLE_CHANNEL if game_id == self.record.game_id else None

    def commit_turn(
        self, record, expected_version, receipt, audit_events, deadline=None, play=None, retire_board=False):
        self.record_event_receipt(receipt)
        self.committed = GameRecord(
            record.game_id,
            expected_version + 1,
            record.variant,
            record.status,
            record.state,
        )
        self.record = self.committed
        return self.committed

    def write_audit(self, event) -> None:
        return None

    def clear_deadline(self, game_id: str) -> None:
        return None

    # --- prompt bookkeeping (the rows under test) --------------------------
    def load_prompt_message(self, game_id: str, player_id: str):
        return self.prompts.get((game_id, player_id))

    def upsert_prompt_message(self, prompt) -> None:
        # The real SQL floors STRICTLY on the (version, delivered_at) pair —
        # an equal stamp does not replace; mirror it.
        current = self.prompts.get((prompt.game_id, prompt.player_id))
        if current is None or (current.game_version, current.delivered_at) < (
                prompt.game_version, prompt.delivered_at):
            self.prompts[(prompt.game_id, prompt.player_id)] = prompt

    def delete_prompt_message(self, game_id: str, player_id: str,
                               message_ref: str | None = None) -> None:
        current = self.prompts.get((game_id, player_id))
        if (message_ref is not None
                and current is not None
                and current.message_ref != message_ref):
            return  # the real SQL predicates on the ref; a stale miss is a no-op
        self.deleted_prompts.append((game_id, player_id))
        self.prompts.pop((game_id, player_id), None)


class _Prompt:
    """The store's PromptMessage shape, in memory."""

    def __init__(
        self,
        game_id: str,
        player_id: str,
        message_ref: str,
        game_version: int,
        text: str,
        delivered_at: float = 0.0,
    ) -> None:
        self.game_id = game_id
        self.player_id = player_id
        self.message_ref = message_ref
        self.game_version = game_version
        self.text = text
        self.delivered_at = delivered_at


def _adapter(calls: list[dict]) -> MattermostAdapter:
    """A Mattermost adapter whose outbound transport records every call."""

    def _record(url: str, token: str, payload: dict, http_method: str = "POST") -> dict:
        calls.append({"url": url, "payload": payload, "method": http_method})
        return {"id": f"post-{len(calls)}"}

    def _get(url: str, token: str) -> dict:
        return {"id": "bot-id"} if url.endswith("/users/me") else {}

    return MattermostAdapter(
        MattermostCredentials(
            webhook_token="tok",
            bot_token="bot",
            base_url="https://mm.test",
            public_base_url="https://svc.test",
        ),
        _config(),
        http_post=_record,
        http_get=_get,
    )


def _slash(text: str, user: str, trigger: str) -> InboundRequest:
    return InboundRequest(
        "mattermost",
        {},
        (
            f"token=tok&team_id=ws&channel_id={TABLE_CHANNEL}&user_id={user}"
            f"&command=%2Fdalmuti&text={text.replace(' ', '+')}"
            f"&trigger_id={trigger}"
        ).encode("utf-8"),
        "2026-08-21T00:00:00Z",
    )


def _drive(
    repo: FakeRepo, adapter, text: str, user: str, trigger: str
) -> http_api.HandleResult:
    result = http_api.plan(
        _slash(text, user, trigger),
        _config(),
        {"mattermost": adapter},
        "POST",
        "/mattermost/commands",
    )
    http_api.deliver_pending(result)
    return result


def test_a_typed_play_retires_the_spent_prompt_in_place() -> None:
    """The rewrite a button press gets from the interaction response: the
    stored prompt's own text plus the outcome line, its controls cleared,
    PUT by ref."""
    repo = FakeRepo()
    repo.prompts[(GAME_ID, "p0")] = _Prompt(
        GAME_ID, "p0", "post-spent", 4, "🃏 your turn — hand and buttons"
    )
    calls: list[dict] = []
    adapter = _adapter(calls)
    prior = c._repository
    c.bind_repository(repo)  # type: ignore[arg-type]
    try:
        result = _drive(repo, adapter, "play 5 2", "p0", "trig-1")
    finally:
        c.bind_repository(prior)

    assert result.spent_prompt is not None
    puts = [
        x
        for x in calls
        if x["method"] == "PUT" and x["url"].endswith("/posts/post-spent")
    ]
    assert len(puts) == 1, [x["url"] for x in calls]
    attachment = puts[0]["payload"]["props"]["attachments"][0]
    assert attachment["text"] == (
        "🃏 your turn — hand and buttons\n✅ You played `5 5`. You have left `8`."
    )
    assert "actions" not in attachment


def test_a_typed_play_also_delivers_a_durable_outcome_line() -> None:
    """Independently of the rewrite, the outcome reaches the actor's DM as a
    private message — the half that still carries the record when no prompt
    ref exists (a prompt delivered before this feature, or Slack)."""
    repo = FakeRepo()
    calls: list[dict] = []
    adapter = _adapter(calls)
    prior = c._repository
    c.bind_repository(repo)  # type: ignore[arg-type]
    try:
        _drive(repo, adapter, "play 5 2", "p0", "trig-2")
    finally:
        c.bind_repository(prior)

    # The DM chunk shape: a direct channel open plus a post carrying the ack.
    posts = [
        x["payload"]
        for x in calls
        if x["url"].endswith("/api/v4/posts") and x["method"] == "POST"
    ]
    outcomes = [
        p
        for p in posts
        if isinstance(p, dict) and "You played" in str(p.get("message", ""))
    ]
    assert outcomes, [str(p)[:80] for p in posts]


def test_a_prompt_newer_than_the_commit_is_not_rewritten() -> None:
    """The stored prompt is rewritten only when it was rendered BELOW the
    committed version — a row at or above it is not the prompt the player
    acted on (the auto-pass cascade's fresh re-prompt is the live case), and
    rewriting it would retire a live prompt."""
    repo = FakeRepo()
    # A row claiming version 99 while the game commits far below it: the
    # guard must leave it alone.
    repo.prompts[(GAME_ID, "p0")] = _Prompt(GAME_ID, "p0", "post-newer", 99, "x")
    calls: list[dict] = []
    adapter = _adapter(calls)
    prior = c._repository
    c.bind_repository(repo)  # type: ignore[arg-type]
    try:
        _drive(repo, adapter, "play 5 2", "p0", "trig-3")
    finally:
        c.bind_repository(prior)
    assert not [
        x
        for x in calls
        if x["method"] == "PUT" and x["url"].endswith("/posts/post-newer")
    ]
    # The row itself is untouched — only a GONE post clears it.
    assert (GAME_ID, "p0") not in repo.deleted_prompts


def test_a_button_press_leaves_the_prompt_path_alone() -> None:
    """A press retires its prompt through the interaction response; the typed
    follow-ups (spent_prompt + durable line) must not fire for it."""
    adapter = _adapter([])
    slash = _slash("play 5 2", "p0", "trig-6")
    from dalmuti4.contracts import GameCommand

    typed = GameCommand(
        game_id=GAME_ID,
        channel_id=TABLE_CHANNEL,
        actor_id="p0",
        verb="play",
        args={"rank": "5", "count": "2"},
        event_id="e",
        platform="mattermost",
    )

    class _Dispatch:
        denial = None
        record = None
        views: tuple = ()

    views, spent = http_api._typed_turn_followups(
        adapter, slash, typed, _Dispatch(), "✅ You played `5 5`."
    )
    assert spent is None and views == ()
    # An interaction request flips the answer for the same command shape --
    # carrying a live record, so the interaction gate (not the empty record)
    # is what suppresses the follow-ups: delete the gate and this leg fails.
    class _DispatchWithRecord:
        denial = None
        views: tuple = ()
        replayed = False
        actor_committed_version = 6
        record = GameRecord(GAME_ID, 6, Variant.GREAT_DALMUTI, "active",
                            _active_game())

    action = InboundRequest("mattermost", {}, b'{"post_id": "p"}', "t")
    views, spent = http_api._typed_turn_followups(
        adapter, action, typed, _DispatchWithRecord(), "✅"
    )
    assert spent is None and views == ()


def test_a_delivery_of_a_turn_prompt_records_its_ref_and_text() -> None:
    """The recording half: delivering a fresh TURN_PROMPT saves its post id,
    version and text, so a later typed turn knows what to rewrite."""
    repo = FakeRepo()
    calls: list[dict] = []
    adapter = _adapter(calls)
    prior = c._repository
    c.bind_repository(repo)  # type: ignore[arg-type]
    try:
        # p1's turn after p0's play: the delivered prompt is p1's.
        _drive(repo, adapter, "play 5 2", "p0", "trig-7")
    finally:
        c.bind_repository(prior)
    stored = repo.prompts.get((GAME_ID, "p1"))
    assert stored is not None
    assert stored.message_ref and stored.game_version == repo.committed.version
    assert "Your hand" in stored.text


def test_a_gone_prompt_post_is_forgotten_not_retried_forever() -> None:
    """A platform that says the stored post no longer exists clears the row,
    so the next delivered prompt re-establishes it instead of every later
    rewrite failing identically."""

    def _failing(
        url: str, token: str, payload: dict, http_method: str = "POST"
    ) -> dict:
        if http_method == "PUT":
            return {"status_code": 404, "message": "unable to find the post"}
        return {"id": f"post-{url[-3:]}"}

    def _get(url: str, token: str) -> dict:
        return {"id": "bot-id"} if url.endswith("/users/me") else {}

    adapter = MattermostAdapter(
        MattermostCredentials(
            webhook_token="tok",
            bot_token="bot",
            base_url="https://mm.test",
            public_base_url="https://svc.test",
        ),
        _config(),
        http_post=_failing,
        http_get=_get,
    )
    repo = FakeRepo()
    repo.prompts[(GAME_ID, "p0")] = _Prompt(GAME_ID, "p0", "post-gone", 4, "x")
    prior = c._repository
    c.bind_repository(repo)  # type: ignore[arg-type]
    try:
        _drive(repo, adapter, "play 5 2", "p0", "trig-8")
    finally:
        c.bind_repository(prior)
    assert (GAME_ID, "p0") in repo.deleted_prompts
    assert (GAME_ID, "p0") not in repo.prompts


def test_the_rewrite_runs_before_a_same_actor_re_prompt() -> None:
    """A committed turn can re-prompt its OWN actor in the same delivery batch
    (a typed partial `tax` re-prompts the taxed seat; an auto-pass cascade
    hands the lead back). The rewrite must read the row BEFORE the re-prompt's
    save overwrites it — otherwise the version guard skips and the post the
    player acted on keeps its live buttons."""
    repo = FakeRepo()
    repo.prompts[(GAME_ID, "p0")] = _Prompt(
        GAME_ID, "p0", "post-spent", 4, "🃏 the prompt the player acted on")
    calls: list[dict] = []
    adapter = _adapter(calls)
    committed = 5
    # The record the delivery renders from sits at the committed version, and
    # the batch's views re-prompt the SAME actor at that version — exactly the
    # shape a partial `tax` commit (or an auto-pass cascade handing the lead
    # back) produces.
    repo.record = GameRecord(GAME_ID, committed, Variant.GREAT_DALMUTI,
                             "active", _active_game())
    from dalmuti4.contracts import GameView, Surface
    result = http_api.HandleResult(
        response=None, adapter=adapter,  # type: ignore[arg-type]
        command=GameCommand(game_id=GAME_ID, channel_id=TABLE_CHANNEL,
                            actor_id="p0", verb="play",
                            args={"rank": "5", "count": "2"},
                            event_id="e-order", platform="mattermost"),
        views=(GameView(game_id=GAME_ID, game_version=committed,
                        audience_id="p0", surface=Surface.TURN_PROMPT),),
        spent_prompt=http_api.SpentPrompt(
            game_id=GAME_ID, player_id="p0",
            committed_version=committed,
            outcome_text="✅ You played `5 5`."))
    prior = c._repository
    c.bind_repository(repo)  # type: ignore[arg-type]
    try:
        http_api.deliver_pending(result)
    finally:
        c.bind_repository(prior)

    # The spent post was retired even though a same-actor re-prompt was in
    # the same batch: the rewrite read the row first.
    puts = [x for x in calls if x["method"] == "PUT"
            and x["url"].endswith("/posts/post-spent")]
    assert puts, "the spent prompt was not retired before the re-prompt saved"
    # And the row now names the FRESH post the re-prompt delivered.
    stored = repo.prompts[(GAME_ID, "p0")]
    assert stored.message_ref != "post-spent"
    assert stored.game_version == committed


def test_a_stale_gone_delete_cannot_forget_a_fresher_prompt() -> None:
    """The gone-post recovery predicates its delete on the loaded ref: a
    concurrent delivery that recorded a fresher prompt between the load and
    the failed rewrite must survive (review v21, codex#2 / kimi V21-03)."""

    def _failing(url: str, token: str, payload: dict,
                 http_method: str = "POST") -> dict:
        if http_method == "PUT":
            return {"status_code": 404, "message": "unable to find the post"}
        return {"id": "post-x"}

    def _get(url: str, token: str) -> dict:
        return {"id": "bot-id"} if url.endswith("/users/me") else {}

    adapter = MattermostAdapter(
        MattermostCredentials(webhook_token="tok", bot_token="bot",
                              base_url="https://mm.test",
                              public_base_url="https://svc.test"),
        _config(), http_post=_failing, http_get=_get)
    repo = FakeRepo()
    repo.prompts[(GAME_ID, "p0")] = _Prompt(GAME_ID, "p0", "post-gone", 4, "x")
    result = http_api.HandleResult(
        response=None, adapter=adapter,  # type: ignore[arg-type]
        command=None,
        views=(),
        spent_prompt=http_api.SpentPrompt(
            game_id=GAME_ID, player_id="p0", committed_version=5,
            outcome_text="✅ outcome"))
    prior = c._repository
    c.bind_repository(repo)  # type: ignore[arg-type]
    try:
        # The rewrite loads the gone row; a concurrent save then records a
        # FRESHER prompt before the failed PUT's delete runs. Simulate the
        # interleaving by swapping the row between load and delete.
        original_load = repo.load_prompt_message
        def _load_then_swap(game_id, player_id):
            row = original_load(game_id, player_id)
            repo.prompts[(GAME_ID, "p0")] = _Prompt(
                GAME_ID, "p0", "post-fresh", 6, "fresher prompt")
            return row
        repo.load_prompt_message = _load_then_swap  # type: ignore[method-assign]
        http_api.deliver_pending(result)
    finally:
        c.bind_repository(prior)
    # The stale delete (predicated on post-gone) missed; the fresh row lives.
    assert (GAME_ID, "p0") not in repo.deleted_prompts
    assert repo.prompts[(GAME_ID, "p0")].message_ref == "post-fresh"


def test_a_typed_revolution_answer_retires_its_declaration_prompt() -> None:
    """The declaration prompt is a TURN_PROMPT like any other, and the
    revolution verbs are deliberately typeable for the lost-prompt case — so
    a typed answer owes the same retirement (review v21, kimi V21-05)."""
    from dalmuti4.contracts import GameCommand, InboundRequest

    class _Dispatch:
        denial = None
        views: tuple = ()
        replayed = False
        actor_committed_version = 6
        record = GameRecord(GAME_ID, 6, Variant.GREAT_DALMUTI, "active",
                            _active_game())

    adapter = _adapter([])
    slash = InboundRequest("mattermost", {}, b"token=t&text=x", "t")
    typed = GameCommand(game_id="", channel_id=TABLE_CHANNEL, actor_id="p0",
                        verb="decline_revolution", args={},
                        event_id="e", platform="mattermost")
    views, spent = http_api._typed_turn_followups(
        adapter, slash, typed, _Dispatch(), "✅ You declined.")
    assert spent is not None and len(views) == 1


def test_a_denial_shaped_duplicate_emits_no_second_followups() -> None:
    """The third replay shape: a duplicate typed turn that misses the entry
    receipt check and loads the POST-commit table is denied on the fresh
    state ("not your turn"), and `_refuse`'s accepted-receipt re-read replays
    the acceptance — WITH a record (the ack names the played set) but
    `replayed=True`, so no second durable outcome DM and no second
    spent-prompt rewrite (review v22, codex#2 / kimi V22-01 / qwen V22-01).
    """
    repo = FakeRepo()
    # Post-commit table: the sibling's play moved the turn to seat 1.
    state = _active_game()
    state["current_seat"] = 1
    repo.record = GameRecord(GAME_ID, 5, Variant.GREAT_DALMUTI, "active",
                             state)

    class _Receipt:
        platform = "mattermost"
        event_id = "ev"
        game_id = GAME_ID
        outcome = "accepted"

    reads = {"n": 0}

    def _find(platform: str, event_id: str):
        # The entry check misses (the sibling has not committed yet); every
        # later re-read — the refusal-path `_event_already_accepted` — sees
        # the sibling's accepted receipt.
        reads["n"] += 1
        return None if reads["n"] == 1 else _Receipt()

    repo.find_event_receipt = _find  # type: ignore[method-assign]
    repo.record_event_receipt = lambda receipt: None  # type: ignore[method-assign]

    calls: list[dict] = []
    adapter = _adapter(calls)
    request = _slash("play 5 2", "p0", "trig-dup")
    prior = c._repository
    c.bind_repository(repo)  # type: ignore[arg-type]
    try:
        result = http_api.plan(request, _config(), {"mattermost": adapter},
                               "POST", "/mattermost/commands")
    finally:
        c.bind_repository(prior)

    # The ack replays the acceptance and still names the played set...
    import json as _json
    ack = _json.loads(result.response.body)["text"]
    assert ack.startswith("✅ You played `5 5`"), ack
    # ...but the replay carries no follow-ups: no durable outcome view was
    # appended and no spent prompt was built.
    assert result.spent_prompt is None
    assert result.views == (), result.views


def test_the_platform_clock_outranks_skewed_local_clocks() -> None:
    """Same-version deliveries visible in A-then-B order, but stamped by
    processes with skewed clocks (A's replica runs fast): the row must still
    name B, because the PLATFORM server's own timestamp — one authority for
    every replica — is the ordering token, not either process's wall clock
    (review v24, codex#1)."""
    from dalmuti4.contracts import GameView, Surface

    repo = FakeRepo()
    repo.record = GameRecord(GAME_ID, 5, Variant.GREAT_DALMUTI, "active",
                             _active_game())
    class _SkewedAdapter:
        """A delivers before B on the PLATFORM clock, but A's process clock
        runs fast — its local stamp is the later one."""
        calls = 0

        def deliver(self, intent):
            self.calls += 1
            order = 1000.0 if self.calls == 1 else 2000.0
            return type("R", (), {
                "delivered": True,
                "message_ref": f"post-{order:.0f}",
                "delivered_order": order,
            })()

    import dalmuti4.http_api as http
    time_module = http.time
    adapter = _SkewedAdapter()
    # Two same-version prompt deliveries, each capturing its "local" clock at
    # completion — skewed so the FIRST delivery's local stamp is the later one.
    stamps = [9000.0, 1000.0]
    view_a = GameView(game_id=GAME_ID, game_version=5, audience_id="p0",
                      surface=Surface.TURN_PROMPT)
    view_b = GameView(game_id=GAME_ID, game_version=5, audience_id="p0",
                      surface=Surface.TURN_PROMPT)
    prior = c._repository
    c.bind_repository(repo)  # type: ignore[arg-type]
    try:
        http.time = type("T", (), {"time": staticmethod(
            lambda: stamps.pop(0))})  # type: ignore[assignment]
        http._deliver_views_for_channel(adapter, (view_a,), TABLE_CHANNEL)
        http._deliver_views_for_channel(adapter, (view_b,), TABLE_CHANNEL)
    finally:
        http.time = time_module
        c.bind_repository(prior)
    stored = repo.prompts[(GAME_ID, "p0")]
    assert stored.message_ref == "post-2000", (
        "the row must name the platform-later post (B) even though A's "
        f"skewed local clock stamped later; got {stored.message_ref}")


def test_an_equal_platform_stamp_does_not_replace_the_row() -> None:
    """Two same-version posts sharing one platform millisecond, saved in
    inverted order (the NEWER visible post saves first): the equal stamp
    cannot prove the older challenger is newer, so the row keeps the
    first-saved — the newer visible post (review v25, codex#1)."""
    from dalmuti4.contracts import GameView, Surface

    repo = FakeRepo()
    repo.record = GameRecord(GAME_ID, 5, Variant.GREAT_DALMUTI, "active",
                             _active_game())

    class _TiedAdapter:
        """Both deliveries share one platform stamp; the NEWER visible post
        (post-newer) saves FIRST, the older one saves last."""
        calls = 0

        def deliver(self, intent):
            _TiedAdapter.calls += 1
            ref = "post-newer" if _TiedAdapter.calls == 1 else "post-older"
            return type("R", (), {
                "delivered": True, "message_ref": ref,
                "delivered_order": 5000.0,
            })()

    adapter = _TiedAdapter()
    view = GameView(game_id=GAME_ID, game_version=5, audience_id="p0",
                    surface=Surface.TURN_PROMPT)
    prior = c._repository
    c.bind_repository(repo)  # type: ignore[arg-type]
    try:
        http_api._deliver_views_for_channel(adapter, (view,), TABLE_CHANNEL)
        http_api._deliver_views_for_channel(adapter, (view,), TABLE_CHANNEL)
    finally:
        c.bind_repository(prior)
    stored = repo.prompts[(GAME_ID, "p0")]
    assert stored.message_ref == "post-newer", (
        "an equal stamp must not replace: the row keeps the newer visible "
        f"post that saved first; got {stored.message_ref}")


def test_the_accepted_residual_pins_the_mirror_ordering() -> None:
    """The OTHER equal-stamp save ordering (the older visible post saves
    first, the newer saves second): a same-millisecond inverted pair is
    unresolvable by any token this system holds, so the strict floor keeps
    the first-saved — the OLDER post here. This pin states the accepted
    residual deliberately rather than leaving it unstated (review v26,
    codex#1): the loss is bounded to which of two identical-content posts a
    later typed turn retires; the un-retired post's buttons refuse stale."""
    from dalmuti4.contracts import GameView, Surface

    repo = FakeRepo()
    repo.record = GameRecord(GAME_ID, 5, Variant.GREAT_DALMUTI, "active",
                             _active_game())

    class _TiedAdapter:
        calls = 0

        def deliver(self, intent):
            _TiedAdapter.calls += 1
            ref = "post-older" if _TiedAdapter.calls == 1 else "post-newer"
            return type("R", (), {
                "delivered": True, "message_ref": ref,
                "delivered_order": 5000.0,
            })()

    adapter = _TiedAdapter()
    view = GameView(game_id=GAME_ID, game_version=5, audience_id="p0",
                    surface=Surface.TURN_PROMPT)
    prior = c._repository
    c.bind_repository(repo)  # type: ignore[arg-type]
    try:
        http_api._deliver_views_for_channel(adapter, (view,), TABLE_CHANNEL)
        http_api._deliver_views_for_channel(adapter, (view,), TABLE_CHANNEL)
    finally:
        c.bind_repository(prior)
    stored = repo.prompts[(GAME_ID, "p0")]
    assert stored.message_ref == "post-older", (
        "the accepted residual: an equal stamp keeps the first-saved post "
        "even when the newer visible one saved second — unresolvable within "
        "one platform millisecond")


def test_a_stale_era_row_is_not_re_retired() -> None:
    """The DM-to-ephemeral transition shape: the row still names a prompt from
    an old version while every successor delivered ephemerally (recording
    nothing). The rewrite must require the row at EXACTLY the acted-on version
    (`committed - 1`) — the old below-the-commit guard would PUT the long-dead
    post with each new outcome line forever (review v27, qwen V27-01)."""
    repo = FakeRepo()
    # The game is far past the era the row was recorded in.
    repo.prompts[(GAME_ID, "p0")] = _Prompt(
        GAME_ID, "p0", "post-old-era", 4, "prompt from v4")
    state = _active_game()
    state["current_seat"] = 0
    repo.record = GameRecord(GAME_ID, 10, Variant.GREAT_DALMUTI, "active",
                             state)
    calls: list[dict] = []
    adapter = _adapter(calls)
    request = _slash("play 5 2", "p0", "trig-stale-era")
    prior = c._repository
    c.bind_repository(repo)  # type: ignore[arg-type]
    try:
        result = http_api.plan(request, _config(), {"mattermost": adapter},
                               "POST", "/mattermost/commands")
        http_api.deliver_pending(result)
    finally:
        c.bind_repository(prior)
    # The play committed at 11; the row is at 4 — not the acted-on prompt.
    assert not [x for x in calls if x["method"] == "PUT"
                and x["url"].endswith("/posts/post-old-era")], (
        "a stale-era row must not be re-retired on every typed turn")
    # The durable outcome line still carries the record.
    import json as _json
    assert any("You played" in _json.dumps(x["payload"]) for x in calls)


def _cascade_game() -> dict[str, object]:
    """Default settings (manual_pass off): seat 0's typed play of the
    unbeatable single `1` forces the auto-pass cascade over seat 1, the
    trick closes, and the lead returns — the actor's own commit is the FIRST
    of two bumps the request makes."""
    state = _active_game()
    state["hands"] = {"0": {"1": 1, "8": 1}, "1": {"6": 3}}
    state["manual_pass"] = False
    # An OPEN pile: seat 0 leads the unbeatable single `1` (leading need not
    # match any count), seat 1 holds nothing that beats it, and the cascade
    # forces the pass.
    state["pile"] = {"is_open": True, "rank": 0, "count": 0,
                     "played_by_seat": -1}
    return state


def test_the_cascade_shape_still_retires_the_acted_on_prompt() -> None:
    """The DEFAULT-settings shape: a typed play whose auto-pass cascade adds
    version bumps after the actor's own commit. The SpentPrompt must key on
    the ACTOR'S commit (load+1), not the post-cascade record (load+2) — the
    exact guard keyed on the final record silently skipped the retirement
    (review v28, codex#1 / kimi F-01 / qwen V28-01)."""
    repo = FakeRepo()
    state = _cascade_game()
    repo.record = GameRecord(GAME_ID, 5, Variant.GREAT_DALMUTI, "active",
                             state)
    # The row names the prompt seat 0 acted on, rendered at the loaded
    # version 5.
    repo.prompts[(GAME_ID, "p0")] = _Prompt(
        GAME_ID, "p0", "post-spent", 5, "🃏 the prompt seat 0 acted on")
    calls: list[dict] = []
    adapter = _adapter(calls)
    request = _slash("play 1 1", "p0", "trig-cascade")
    prior = c._repository
    c.bind_repository(repo)  # type: ignore[arg-type]
    try:
        result = http_api.plan(request, _config(), {"mattermost": adapter},
                               "POST", "/mattermost/commands")
        http_api.deliver_pending(result)
    finally:
        c.bind_repository(prior)
    # The cascade ran: the request committed more than one version.
    assert repo.committed.version >= 7, (
        "the fixture must produce a cascade (the actor's commit is not the "
        f"request's last); got version {repo.committed.version}")
    # ...and the acted-on post was still retired.
    puts = [x for x in calls if x["method"] == "PUT"
            and x["url"].endswith("/posts/post-spent")]
    assert puts, "the actor's own commit version must drive the guard"


def test_the_tax_second_picker_residual_is_pinned() -> None:
    """Accepted residual (named on SpentPrompt): in a multi-seat taxation
    window, a seat typing its pick after another seat's intervening pick has
    its picker row at the window's version, one below its load version — the
    exact guard skips the retirement rather than risk the stale-era
    re-retire. The old picker's buttons refuse stale; the durable outcome
    line still records the pick (review v28, qwen V28-01 path 2)."""
    from dalmuti4.contracts import GameCommand

    # Seat 1's picker row at the window version 5; seat 0's pick committed 6.
    repo = FakeRepo()
    state = _active_game()
    state["hands"] = {"0": {"1": 2}, "1": {"12": 4}}
    state["taxation_window"] = {"0": 0, "1": 2}
    state["taxation_chosen"] = {"0": ["1"]}
    repo.record = GameRecord(GAME_ID, 6, Variant.GREAT_DALMUTI, "active",
                             state)
    repo.prompts[(GAME_ID, "p1")] = _Prompt(
        GAME_ID, "p1", "picker-post", 5, "🃏 seat 1's picker from the window")
    calls: list[dict] = []
    adapter = _adapter(calls)
    typed = GameCommand(game_id=GAME_ID, channel_id=TABLE_CHANNEL,
                        actor_id="p1", verb="tax", args={"rank": "12"},
                        event_id="e-tax-second", platform="mattermost")
    slash = InboundRequest("mattermost", {}, b"token=t&text=x", "t")

    class _Dispatch:
        denial = None
        views: tuple = ()
        replayed = False
        actor_committed_version = 7  # loaded 6, committed 7
        record = repo.record

    views, spent = http_api._typed_turn_followups(
        adapter, slash, typed, _Dispatch(), "✅ Tax sent.")
    assert spent is not None
    prior = c._repository
    c.bind_repository(repo)  # type: ignore[arg-type]
    try:
        http_api.deliver_pending(http_api.HandleResult(
            response=None, adapter=adapter, command=typed, views=views,  # type: ignore[arg-type]
            spent_prompt=spent))
    finally:
        c.bind_repository(prior)
    assert not [x for x in calls if x["method"] == "PUT"
                and x["url"].endswith("/posts/picker-post")], (
        "the window-version row is one below the load version: the exact "
        "guard deliberately skips it (the stale-era re-retire risk)")
    # The durable outcome line still carries the record.
    assert any("Tax sent" in str(x["payload"]) for x in calls)


def test_the_escalated_leads_returned_typed_turn_retires_its_prompt() -> None:
    """The escalation commit moves the version while the stalled lead still
    holds the turn, and it is the one version bump that bypasses route's view
    assembly — so the escalation delivery itself re-issues the lead's prompt
    at the committed version. Without the re-prompt the lead's row sits one
    version behind the table and the typed answer they eventually give skips
    its in-place retirement (review v29, qwen V29-02)."""
    from dalmuti4 import pacing
    from dalmuti4.contracts import Deadline

    repo = FakeRepo()
    state = _active_game()
    state["host_seat"] = 0  # set, so the escalation has something to unset
    repo.record = GameRecord(GAME_ID, 5, Variant.GREAT_DALMUTI, "active",
                             state)
    # The lead's prompt row as it stood when they stalled, at version 5.
    repo.prompts[(GAME_ID, "p0")] = _Prompt(
        GAME_ID, "p0", "post-before-escalation", 5, "🃏 the stalled lead's prompt")

    sunk: list[tuple[tuple, str]] = []
    sched = pacing.Scheduler(
        _config(), repo=repo,  # type: ignore[arg-type]
        view_sink=lambda views, channel: sunk.append((views, channel)))
    work = pacing.DueWork(
        record=repo.record,
        deadline=Deadline(game_id=GAME_ID, game_version=5, awaiting_seat=0,
                          reminder_due_at="2026-01-01T00:00:00Z",
                          stall_due_at="2026-01-01T00:00:00Z",
                          reminders_sent=2),
        action=pacing.AutoAction.ESCALATE_TO_HOST, send_reminder=False)

    calls: list[dict] = []
    adapter = _adapter(calls)
    prior = c._repository
    c.bind_repository(repo)  # type: ignore[arg-type]
    try:
        # The tick escalates: the host-unset commit lands at 6 and the sink
        # receives the announcement PLUS the lead's re-prompt at 6.
        sched._escalate_to_host(work, repo, "2026-01-02T00:00:00Z")
        assert len(sunk) == 1
        re_prompt = [v for v in sunk[0][0]
                     if v.surface.value == "turn_prompt"]
        assert re_prompt and re_prompt[0].audience_id == "p0", (
            "the escalation delivery must re-issue the stalled lead's prompt")
        assert re_prompt[0].game_version == 6, (
            "the re-prompt must carry the committed version")
        # The re-prompt's delivery re-records the row at 6 — the healing the
        # fix exists for.
        http_api._deliver_views_for_channel(adapter, sunk[0][0],
                                            TABLE_CHANNEL)
        assert repo.prompts[(GAME_ID, "p0")].game_version == 6, (
            "the re-prompt delivery must re-record the row at the committed "
            "version")

        # The lead returns and types their play: the command loads 6, commits
        # 7, and the guard wants the row at 6 — the re-recorded row — so the
        # retirement fires instead of silently skipping.
        result = http_api.plan(_slash("play 5 2", "p0", "trig-escalated"),
                               _config(), {"mattermost": adapter}, "POST",
                               "/mattermost/commands")
        http_api.deliver_pending(result)
    finally:
        c.bind_repository(prior)

    assert repo.committed.version == 7, "the typed play committed exactly once"
    ref = repo.prompts[(GAME_ID, "p0")].message_ref
    puts = [x for x in calls if x["method"] == "PUT"
            and x["url"].endswith(f"/posts/{ref}")]
    assert puts, "the re-recorded row must let the guard retire the spent prompt"
    text = puts[0]["payload"]["props"]["attachments"][0]["text"]
    assert "You played" in text


def test_the_escalation_race_residual_is_pinned() -> None:
    """Accepted residual (named on SpentPrompt): the host-escalation commit
    moves the table while the stalled lead still holds the turn, and the
    re-prompt's row save happens best-effort AFTER that commit. A lead
    typing from the old prompt in between has their row one version below
    the load — the exact guard skips the retirement. The answered prompt's
    buttons refuse stale, the durable outcome line still lands, and the row
    heals at the LEAD's next recorded prompt (review v30, codex#2)."""
    from dalmuti4.contracts import Surface

    repo = FakeRepo()
    # The escalation committed out-of-band (V 5 -> 6) WITHOUT the re-prompt
    # delivery having re-recorded the row: the lead still holds the turn.
    repo.prompts[(GAME_ID, "p0")] = _Prompt(
        GAME_ID, "p0", "post-old-prompt", 5, "🃏 the pre-escalation prompt")
    state = _active_game()  # current_seat 0, manual_pass True: one clean bump
    repo.record = GameRecord(GAME_ID, 6, Variant.GREAT_DALMUTI, "active",
                             state)
    calls: list[dict] = []
    adapter = _adapter(calls)
    request = _slash("play 5 2", "p0", "trig-escalation-race")
    prior = c._repository
    c.bind_repository(repo)  # type: ignore[arg-type]
    try:
        result = http_api.plan(request, _config(), {"mattermost": adapter},
                               "POST", "/mattermost/commands")
        http_api.deliver_pending(result)
    finally:
        c.bind_repository(prior)

    # Loaded 6, committed 7: the guard wants the row at 6, finds 5 — the
    # answered prompt is NOT retired (its buttons refuse stale on press).
    assert not [x for x in calls if x["method"] == "PUT"
                and x["url"].endswith("/posts/post-old-prompt")], (
        "a row one below the load version is the escalation-race shape the "
        "exact guard deliberately skips")
    # The durable outcome line still carries the record of the turn.
    assert any(v.surface is Surface.RULES and "You played" in (v.text or "")
               for v in result.views), (
        "the durable outcome view must ride the delivered views even when "
        "the in-place rewrite skips")


def test_a_prompt_view_is_checked_against_a_fresh_read_not_the_batch_cache() -> None:
    """The escalation shape that crosses a commit INSIDE one delivery batch:
    the announcement delivers first, the lead commits V+2 in another thread
    before the batch reaches their re-prompt, and the prompt view (rendered
    for the escalation commit's V+1) must be discarded against a FRESH record
    read — the batch-cached V+1 would pass the stale guard, deliver a
    dead-prompt post, and record its row at a version the table has left
    (review v31, codex#1)."""
    from dalmuti4.contracts import GameView, Surface

    repo = FakeRepo()
    # The escalation commit's record: version 6, seat 0 holds the turn.
    state = _active_game()
    repo.record = GameRecord(GAME_ID, 6, Variant.GREAT_DALMUTI, "active",
                             state)
    calls: list[dict] = []

    class _CommittingTransport:
        """Serves the announcement, then simulates the lead committing V+2
        in another thread while the platform call is in flight."""

        def __init__(self) -> None:
            self.announcement_delivered = False

        def __call__(self, url: str, token: str, payload: dict,
                     http_method: str = "POST") -> dict:
            calls.append({"url": url, "payload": payload,
                          "method": http_method})
            if not self.announcement_delivered:
                self.announcement_delivered = True
                # The lead's typed play lands on another thread: the durable
                # record advances to 7 while this batch is mid-delivery.
                repo.record = GameRecord(GAME_ID, 7, Variant.GREAT_DALMUTI,
                                         "active", state)
            return {"id": f"post-{len(calls)}"}

    def _get(url: str, token: str) -> dict:
        return {"id": "bot-id"} if url.endswith("/users/me") else {}

    adapter = MattermostAdapter(
        MattermostCredentials(webhook_token="tok", bot_token="bot",
                              base_url="https://mm.test",
                              public_base_url="https://svc.test"),
        _config(), http_post=_CommittingTransport(), http_get=_get)
    # The escalation's own mixed batch: announcement first, then the lead's
    # re-prompt rendered for the escalation commit's version 6.
    views = (
        GameView(game_id=GAME_ID, game_version=6, audience_id="channel",
                 surface=Surface.ANNOUNCEMENT,
                 text="The host controls became claimable."),
        GameView(game_id=GAME_ID, game_version=6, audience_id="p0",
                 surface=Surface.TURN_PROMPT),
    )
    prior = c._repository
    c.bind_repository(repo)  # type: ignore[arg-type]
    try:
        http_api._deliver_views_for_channel(adapter, views, TABLE_CHANNEL)
    finally:
        c.bind_repository(prior)

    # The announcement still delivered.
    assert any("host controls became claimable" in str(x["payload"])
               for x in calls), "the announcement must deliver"
    # The stale prompt did NOT: no direct-channel open for p0's DM beyond the
    # announcement's single post, and no post carrying the prompt's words.
    prompt_posts = [x for x in calls
                    if "Your turn" in str(x["payload"])]
    assert not prompt_posts, (
        "a prompt rendered for V+1 against a table now at V+2 must be "
        "discarded on the fresh read")
    dm_opens = [x for x in calls if isinstance(x["payload"], list)]
    assert not dm_opens, "no DM should be opened for a discarded prompt"
    # And no prompt row was recorded at the superseded version.
    assert (GAME_ID, "p0") not in repo.prompts, (
        "no prompt row may be saved for a discarded stale prompt")


def test_a_board_view_older_than_the_prompt_refreshed_record_is_skipped(
) -> None:
    """Render/save version consistency: a TURN_PROMPT's fresh read can
    refresh the batch cache to a record NEWER than a later BOARD view's
    stamp — the board's text would then render from the newer state while
    the intent and the stored row keep the older version, letting a later
    same-version board pass the stored-message guard and regress the
    platform message. The mismatched board is skipped; the matching prompt
    still delivers (review v32, codex#2)."""
    from dalmuti4.contracts import GameView, Surface

    repo = FakeRepo()
    state = _active_game()
    # The table sits at V+1 (6): the prompt's fresh read observes it there,
    # matches the prompt's own V+1 stamp, delivers, and refreshes the batch
    # cache to 6 — while the trailing board view still carries its earlier
    # commit's V (5) stamp.
    repo.record = GameRecord(GAME_ID, 6, Variant.GREAT_DALMUTI, "active",
                             state)

    calls: list[dict] = []
    adapter = _adapter(calls)
    prompt_view = GameView(game_id=GAME_ID, game_version=6, audience_id="p0",
                           surface=Surface.TURN_PROMPT)
    board_view = GameView(game_id=GAME_ID, game_version=5,
                          audience_id="channel", surface=Surface.BOARD)
    prior = c._repository
    c.bind_repository(repo)  # type: ignore[arg-type]
    try:
        http_api._deliver_views_for_channel(
            adapter, (prompt_view, board_view), TABLE_CHANNEL)
    finally:
        c.bind_repository(prior)

    import json as _json
    # The prompt matched its fresh read and delivered: one DM post.
    dm_posts = [x for x in calls
                if x["method"] == "POST" and x["url"].endswith("/api/v4/posts")
                and isinstance(x["payload"], dict)
                and x["payload"].get("channel_id") != TABLE_CHANNEL]
    assert len(dm_posts) == 1, [x["url"] for x in calls]
    assert "Your turn" in _json.dumps(dm_posts[0]["payload"])
    # The stale-stamped board was NOT delivered: nothing posted to the table.
    board_posts = [x for x in calls
                   if x["method"] == "POST"
                   and x["url"].endswith("/api/v4/posts")
                   and isinstance(x["payload"], dict)
                   and x["payload"].get("channel_id") == TABLE_CHANNEL]
    assert not board_posts, (
        "a board whose record moved past its stamp must not publish newer "
        "text under the older version")
    # The delivered prompt row carries the fresh version, not the board's.
    stored = repo.prompts.get((GAME_ID, "p0"))
    assert stored is not None and stored.game_version == 6


def test_a_transient_prompt_read_fault_skips_only_the_prompt() -> None:
    """A prompt whose fresh read faults transiently is skipped alone: the
    failed load answers None for THAT view and never writes None into the
    batch cache, so the trailing board still loads, renders and delivers —
    a poisoned cache would have skipped every later same-game surface too
    (review v32, codex#1)."""
    from dalmuti4.contracts import GameView, Surface

    repo = FakeRepo()
    repo.record = GameRecord(GAME_ID, 6, Variant.GREAT_DALMUTI, "active",
                             _active_game())
    calls: list[dict] = []
    # The prompt is the batch's first view, so its fresh read is the first
    # load: it faults; the board's own batch-cache load (the second read)
    # answers normally. A repo double that faults on the FIRST read and
    # recovers afterwards distinguishes the two loads whichever order a
    # future change performs them in.
    reads = {"n": 0}
    real_load_game = repo.load_game

    def _faulting_load(game_id: str) -> GameRecord:
        reads["n"] += 1
        if reads["n"] == 1:
            raise RuntimeError("transient read fault")
        return real_load_game(game_id)

    repo.load_game = _faulting_load  # type: ignore[method-assign]
    adapter = _adapter(calls)
    views = (
        GameView(game_id=GAME_ID, game_version=6, audience_id="p0",
                 surface=Surface.TURN_PROMPT),
        GameView(game_id=GAME_ID, game_version=6, audience_id="channel",
                 surface=Surface.BOARD),
    )
    prior = c._repository
    c.bind_repository(repo)  # type: ignore[arg-type]
    try:
        http_api._deliver_views_for_channel(adapter, views, TABLE_CHANNEL)
    finally:
        c.bind_repository(prior)

    # The prompt was skipped, not delivered against a guessed-at record.
    assert not [x for x in calls if "Your turn" in str(x["payload"])], (
        "a prompt whose fresh read faulted must be skipped, not delivered")
    assert not [x for x in calls if isinstance(x["payload"], list)], (
        "no DM may be opened for a skipped prompt")
    assert (GAME_ID, "p0") not in repo.prompts, (
        "no prompt row may be recorded for a skipped prompt")
    # The board still delivered: the fault poisoned neither the cache nor
    # the batch.
    board_posts = [x for x in calls
                   if x["method"] == "POST"
                   and x["url"].endswith("/api/v4/posts")
                   and not isinstance(x["payload"], list)
                   and x["payload"].get("channel_id") == TABLE_CHANNEL]
    assert board_posts, (
        "the trailing board must still load and deliver after the prompt's "
        "own read faulted")
    assert reads["n"] == 4, (
        "the prompt's fresh read, the board's batch read, the board's own "
        "staleness read, and the behind-landing correction's live re-read — "
        "every state-derived surface reads the table fresh now")


def test_a_state_derived_announcement_behind_the_record_is_skipped() -> None:
    """The version guard is one rule for the whole class of state-derived
    surfaces — not a per-surface patch: a text-less ANNOUNCEMENT rendered
    from a record the prompt's fresh read advanced past its own view is
    skipped, exactly like the board (review v34, kimi#1 / codex v33#3)."""
    from dalmuti4.contracts import GameView, Surface

    repo = FakeRepo()
    base = GameRecord(GAME_ID, 5, Variant.GREAT_DALMUTI, "active",
                      _active_game())
    repo.record = base
    repo.prompts[(GAME_ID, "p0")] = _Prompt(GAME_ID, "p0", "post-old", 4, "x")

    # The commit lands BETWEEN the prompt's fresh read and the announcement's
    # cache read: the fresh read answers v5 (the prompt delivers), and the
    # cache-refresh the same read performs lands AFTER the commit, so the
    # announcement sees v6 while carrying a v5 view.
    from dataclasses import replace as _r
    advanced = _r(base, version=6)
    delivered = {"calls": 0}

    def _load(game_id):
        # The PROMPT branch's fresh read (the only load it performs): v5.
        # Every later cache read by other surfaces must observe the commit.
        if delivered["calls"] == 0:
            return base
        repo.record = advanced
        return advanced

    repo.load_game = _load  # type: ignore[method-assign]

    class _AdvancingAdapter:
        def deliver(self, intent):
            delivered["calls"] += 1
            return type("R", (), {"delivered": True,
                                  "message_ref": f"post-{delivered['calls']}"})()

    adapter = _AdvancingAdapter()
    prompt = GameView(game_id=GAME_ID, game_version=5, audience_id="p0",
                      surface=Surface.TURN_PROMPT)
    announcement = GameView(game_id=GAME_ID, game_version=5,
                            audience_id="channel",
                            surface=Surface.ANNOUNCEMENT)
    prior = c._repository
    c.bind_repository(repo)  # type: ignore[arg-type]
    try:
        http_api._deliver_views_for_channel(
            adapter, (prompt, announcement), TABLE_CHANNEL)
    finally:
        c.bind_repository(prior)
    # The prompt delivered (it matched its fresh read); the state-derived
    # announcement at the old version was skipped, not rendered from v6
    # state under a v5 stamp.
    assert delivered["calls"] == 1, (
        "only the prompt may deliver; the v5 announcement against a v6 "
        "record must be skipped")


def test_a_verbatim_outcome_dm_delivers_when_the_table_advanced() -> None:
    """A RULES view carrying its own text — the typed-turn durable outcome
    DM, the batch's LAST delivery — prints words minted at commit time, so
    it delivers even when a mid-batch commit advanced the record past its
    version (review v35, kimi#3 / qwen#1 / codex#2): the version skip is
    scoped to the state-derived surfaces, and the moving commit re-appends
    its own views, never the earlier actor's outcome line."""
    from dataclasses import replace as _r

    from dalmuti4.contracts import GameView, Surface

    repo = FakeRepo()
    base = GameRecord(GAME_ID, 5, Variant.GREAT_DALMUTI, "active",
                      _active_game())
    repo.record = base
    advanced = _r(base, version=6)
    loads = {"n": 0}

    def _load(game_id):
        loads["n"] += 1
        # The prompt's fresh read answers v5 (it delivers); the outcome
        # DM's staleness read observes the mid-batch commit: v6.
        if loads["n"] == 1:
            return base
        repo.record = advanced
        return advanced

    repo.load_game = _load  # type: ignore[method-assign]

    delivered: list[str] = []

    class _Recorder:
        def deliver(self, intent):
            delivered.append(intent.text)
            return type("R", (), {"delivered": True,
                                  "message_ref": f"post-{len(delivered)}"})()

    prompt = GameView(game_id=GAME_ID, game_version=5, audience_id="p0",
                      surface=Surface.TURN_PROMPT)
    outcome = GameView(game_id=GAME_ID, game_version=5, audience_id="p0",
                       surface=Surface.RULES,
                       text="You played 5. You have left 8.")
    prior = c._repository
    c.bind_repository(repo)  # type: ignore[arg-type]
    try:
        http_api._deliver_views_for_channel(
            _Recorder(), (prompt, outcome), TABLE_CHANNEL)
    finally:
        c.bind_repository(prior)
    assert len(delivered) == 2 and "You played 5." in delivered[1], (
        "the durable outcome line is committed text — it must land even "
        "though the table moved to v6 before its turn in the batch")


def test_a_text_carrying_announcement_delivers_when_the_table_advanced() -> None:
    """An ANNOUNCEMENT carrying its own text renders it verbatim — the
    renderer never reads the record — so it delivers on a newer table for
    the same reason the outcome DM does (review v35, kimi#3): only a
    text-less announcement derives standings from state and skips."""
    from dataclasses import replace as _r

    from dalmuti4.contracts import GameView, Surface

    repo = FakeRepo()
    base = GameRecord(GAME_ID, 5, Variant.GREAT_DALMUTI, "active",
                      _active_game())
    repo.record = base
    advanced = _r(base, version=6)
    loads = {"n": 0}

    def _load(game_id):
        loads["n"] += 1
        if loads["n"] == 1:
            return base
        repo.record = advanced
        return advanced

    repo.load_game = _load  # type: ignore[method-assign]

    delivered: list[str] = []

    class _Recorder:
        def deliver(self, intent):
            delivered.append(intent.text)
            return type("R", (), {"delivered": True,
                                  "message_ref": f"post-{len(delivered)}"})()

    prompt = GameView(game_id=GAME_ID, game_version=5, audience_id="p0",
                      surface=Surface.TURN_PROMPT)
    notice = GameView(game_id=GAME_ID, game_version=5, audience_id="channel",
                      surface=Surface.ANNOUNCEMENT,
                      text="The host escalated the stalled seat.")
    prior = c._repository
    c.bind_repository(repo)  # type: ignore[arg-type]
    try:
        http_api._deliver_views_for_channel(
            _Recorder(), (prompt, notice), TABLE_CHANNEL)
    finally:
        c.bind_repository(prior)
    assert len(delivered) == 2 and "escalated" in delivered[1], (
        "a fixed announcement is committed text — a newer table must not "
        "silently drop it")


def test_a_settle_notice_hand_delivers_when_the_table_advanced() -> None:
    """A HAND carrying its own note (a taxation settle notice — the only
    message telling a defaulted player which cards the system sent on
    their behalf) delivers on a newer table: the note is verbatim
    committed text and nothing re-issues it, while the cards half renders
    from the loop's FRESH record either way (review v36, kimi#1)."""
    from dataclasses import replace as _r

    from dalmuti4.contracts import GameView, Surface

    repo = FakeRepo()
    base = GameRecord(GAME_ID, 5, Variant.GREAT_DALMUTI, "active",
                      _active_game())
    repo.record = base
    advanced = _r(base, version=6)
    loads = {"n": 0}

    def _load(game_id):
        loads["n"] += 1
        if loads["n"] == 1:
            return base
        repo.record = advanced
        return advanced

    repo.load_game = _load  # type: ignore[method-assign]

    delivered: list[str] = []

    class _Recorder:
        def deliver(self, intent):
            delivered.append(intent.text)
            return type("R", (), {"delivered": True,
                                  "message_ref": f"post-{len(delivered)}"})()

    prompt = GameView(game_id=GAME_ID, game_version=5, audience_id="p0",
                      surface=Surface.TURN_PROMPT)
    notice = GameView(game_id=GAME_ID, game_version=5, audience_id="p1",
                      surface=Surface.HAND,
                      text="Taxation settled: the system sent 2 sixes for you.")
    prior = c._repository
    c.bind_repository(repo)  # type: ignore[arg-type]
    try:
        http_api._deliver_views_for_channel(
            _Recorder(), (prompt, notice), TABLE_CHANNEL)
    finally:
        c.bind_repository(prior)
    assert len(delivered) == 2 and "sixes" in delivered[1], (
        "a settle note is committed text — a newer table must not silently "
        "drop it")


def test_a_game_deleted_mid_batch_stops_the_rest_of_the_batch() -> None:
    """A game deleted between two views of one batch — `load_game`
    answering KeyError, the store's gone-game shape — skips every later
    view, verbatim ones included: none renders from the batch cache
    (review v35, codex#3). A transient fault still fails open; a confirmed
    deletion fails closed."""
    from dalmuti4.contracts import GameView, Surface

    repo = FakeRepo()
    base = GameRecord(GAME_ID, 5, Variant.GREAT_DALMUTI, "active",
                      _active_game())
    repo.record = base
    delivered = {"calls": 0}

    def _load(game_id):
        if delivered["calls"] == 0:
            return base
        raise KeyError(f"no game {game_id!r}")

    repo.load_game = _load  # type: ignore[method-assign]

    class _Recorder:
        def deliver(self, intent):
            delivered["calls"] += 1
            return type("R", (), {"delivered": True,
                                  "message_ref": f"post-{delivered['calls']}"})()

    prompt = GameView(game_id=GAME_ID, game_version=5, audience_id="p0",
                      surface=Surface.TURN_PROMPT)
    hand = GameView(game_id=GAME_ID, game_version=5, audience_id="p0",
                    surface=Surface.HAND)
    board = GameView(game_id=GAME_ID, game_version=5, audience_id="channel",
                     surface=Surface.BOARD)
    notice = GameView(game_id=GAME_ID, game_version=5, audience_id="channel",
                      surface=Surface.ANNOUNCEMENT,
                      text="The host escalated the stalled seat.")
    prior = c._repository
    c.bind_repository(repo)  # type: ignore[arg-type]
    try:
        http_api._deliver_views_for_channel(
            _Recorder(), (prompt, hand, board, notice), TABLE_CHANNEL)
    finally:
        c.bind_repository(prior)
    assert delivered["calls"] == 1, (
        "the game is gone — the hand, the board, and even the verbatim "
        "announcement must skip, not render from the batch's cached record")


def test_a_hand_view_behind_the_record_is_skipped() -> None:
    """A hand view's cards render from the table NOW, so the version guard
    covers HAND exactly as it covers the board and a text-less announcement:
    a hand whose table moved past its stamp is skipped rather than dealt
    from newer state under the older version (review v35, the missing cell
    of kimi#1 / qwen#1 / codex#2)."""
    from dataclasses import replace as _r
    from dalmuti4.contracts import GameView, Surface

    repo = FakeRepo()
    base = GameRecord(GAME_ID, 5, Variant.GREAT_DALMUTI, "active",
                      _active_game())
    repo.record = base
    loads = {"n": 0}

    def _load(game_id):
        loads["n"] += 1
        # The cache-priming read answers the hand's own version; the FRESH
        # read the guard performs observes the commit that moved the table.
        return base if loads["n"] == 1 else _r(base, version=6)

    repo.load_game = _load  # type: ignore[method-assign]

    class _Recorder:
        def deliver(self, intent):
            raise AssertionError(
                "a hand whose table moved past its stamp must not deliver")

    hand = GameView(game_id=GAME_ID, game_version=5, audience_id="p0",
                    surface=Surface.HAND)
    prior = c._repository
    c.bind_repository(repo)  # type: ignore[arg-type]
    try:
        http_api._deliver_views_for_channel(
            _Recorder(), (hand,), TABLE_CHANNEL)
    finally:
        c.bind_repository(prior)


def test_a_prompt_of_a_deleted_game_skips_without_a_render_error() -> None:
    """A deleted game's prompt skips SILENTLY: the gone sentinel is a
    confirmed deletion, not a render fault, so no `delivery.render_error`
    event is logged for it — the same fail-closed skip the non-prompt
    sites apply (review v35, codex#3's prompt leg)."""
    from dalmuti4 import telemetry
    from dalmuti4.contracts import GameView, Surface

    repo = FakeRepo()
    repo.record = GameRecord(GAME_ID, 5, Variant.GREAT_DALMUTI, "active",
                             _active_game())

    def _load(game_id):
        raise KeyError(f"no game {game_id!r}")

    repo.load_game = _load  # type: ignore[method-assign]

    events: list[str] = []
    real_log_event = telemetry.log_event
    telemetry.log_event = lambda e, f: events.append(e)  # type: ignore[assignment]

    class _Recorder:
        def deliver(self, intent):
            raise AssertionError(
                "a prompt whose game is deleted must not deliver")

    prompt = GameView(game_id=GAME_ID, game_version=5, audience_id="p0",
                      surface=Surface.TURN_PROMPT)
    prior = c._repository
    c.bind_repository(repo)  # type: ignore[arg-type]
    try:
        http_api._deliver_views_for_channel(
            _Recorder(), (prompt,), TABLE_CHANNEL)
    finally:
        telemetry.log_event = real_log_event  # type: ignore[assignment]
        c.bind_repository(prior)
    assert not events, (
        "a confirmed deletion is a silent skip, not a render fault")
