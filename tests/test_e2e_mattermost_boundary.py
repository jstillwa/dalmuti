"""Mattermost's boundary e2e: a real socket, the real app, a real payload.

The 2026-07-31 10-check run recorded that Mattermost had no boundary e2e at
all, while `test_gate_if_api_contract.py`'s
`test_recorded_fixtures_match_declared_shapes` (via its
`_assert_declared_but_unserved` helper) asserted the route was "declared but
unserved (401)" by passing an empty adapters dict — a docstring stale
relative to the shipped adapter.

DB lane: drives the real command router against real PostgreSQL (the source of
truth), through a real App/`_DrainableHTTPServer` pair — the same production
socket, handler and wire serialization `test_walking_skeleton_e2e.py`'s Slack
driver exercises, and now literally the same harness
(`support/socket_harness.py`) rather than a second inline copy of it — with a
real MattermostAdapter whose only fake is the outbound transport (so the
delivered payloads are captured instead of hitting the network).

# oft: test -> req~q.compatibility~1
"""

from __future__ import annotations

import itertools
import json
import re
import sys
import time
import urllib.parse
from dataclasses import replace
from pathlib import Path

from dalmuti4 import commands
from dalmuti4.app import _DrainableHTTPServer

sys.path.insert(0, str(Path(__file__).resolve().parent / "support"))
from http_support import slash_body  # noqa: E402
from socket_harness import JSON_HEADERS, serving, socket_post  # noqa: E402

from dalmuti4.adapters.mattermost import (  # noqa: E402
    ACTION_SIGNATURE_FIELD,
    MATTERMOST_USERS_BY_IDS_PATH,
    MattermostAdapter,
    MattermostCredentials,
)
from dalmuti4.contracts import AppConfig  # noqa: E402

TOKEN = "mm-boundary-shared-token"
BASE_URL = "https://mm.example.test"
PUBLIC_BASE_URL = "https://dalmuti.example.test"
"""OUR host, deliberately a different domain from `BASE_URL`. It is where a
rendered button's own `integration.url` points, and the click below is POSTed
to the path taken FROM that delivered URL rather than to a hardcoded one."""


def _config(app_config: AppConfig) -> AppConfig:
    return replace(app_config, enabled_platforms=("mattermost",),
                   mattermost_token=TOKEN, mattermost_url=BASE_URL,
                   deterministic_seed=None)


def _adapter(config: AppConfig, sent: list[dict]) -> MattermostAdapter:
    """A real adapter whose only fake is the outbound transport.

    Each delivered post gets a DISTINCT id, recorded on the `sent` entry
    alongside the payload, because that is what a real interactive callback
    carries back as its `post_id`. It no longer feeds the action idempotency
    key: `_derive_action_event_id` derives that from SIGNED fields only
    (action id, channel, recipient, game version), precisely because `post_id`
    is unsigned and a captured context replayed with a mutated one used to
    mint a fresh key at will. Distinct ids are kept here anyway because that
    is what a real Mattermost server actually returns, and because the two
    clicks this file drives are on DIFFERENT buttons (a picker, then a play)
    — the button id, not the post id, is what makes their event ids differ,
    the same distinction the Mattermost gate's distinct-event-ids test rules
    out at the unit level, arriving here through the delivered post instead.
    """
    post_ids = itertools.count(1)

    def _post(url: str, token: str, payload: dict,
              http_method: str = "POST") -> dict | list:
        post_id = f"post-{next(post_ids)}"
        sent.append({"url": url, "payload": payload, "method": http_method,
                     "post_id": post_id})
        if url.endswith(MATTERMOST_USERS_BY_IDS_PATH):
            # A real server answers this with a LIST of users, and the adapter
            # ignores anything else — so returning a post object made this fake
            # quietly incapable of exercising id->@mention substitution at all.
            # The username is derived from the id so a test can predict it
            # without carrying a fixture table.
            return [{"id": str(i), "username": f"player-{str(i)[:4]}"}
                    for i in payload]
        return {"id": post_id}

    def _get(url: str, token: str) -> dict:
        # Serving `/users/me` is what makes the DIRECT-DM path (D-020's
        # primary) exercisable: without it the bot-id lookup fails and every
        # private delivery falls through to the ephemeral fallback, so the
        # harness would pin the fallback's shape instead of the primary's.
        return {"id": "bot-id"}
    return MattermostAdapter(
        MattermostCredentials(webhook_token=TOKEN, bot_token="mm-bot",
                              base_url=BASE_URL,
                              public_base_url=PUBLIC_BASE_URL),
        config, http_post=_post, http_get=_get)


def _events():
    return itertools.count()


def _slash(text: str, user: str, ch: str, ev: int) -> bytes:
    # slash_body is the platform-neutral form-body builder http_support
    # provides; Mattermost's own fields (`token`, `post_id`) are supplied as
    # overrides rather than reinventing the encoding.
    return slash_body(token=TOKEN, text=text, user_id=user, channel_id=ch,
                      team_id="T_MM", trigger_id=f"trig-{ev}", post_id="")


def _interaction(context: dict, user: str, ch: str, post_id: str) -> bytes:
    """Build the JSON body Mattermost POSTs when a user clicks a button.

    A different shape from a slash command's flat form — a JSON object, and
    one carrying NO `token` and no Authorization header, because Mattermost
    sends neither on an interactive-action callback. `context` is the only
    confidential thing it echoes back, which is why the adapter signs it and
    why this helper takes it whole from a delivered button rather than
    composing one.
    """
    return json.dumps({
        "user_id": user,
        "channel_id": ch,
        "team_id": "T_MM",
        "post_id": post_id,
        "type": "interactive_message",
        "context": context,
    }).encode("utf-8")


def _post_of(entry: dict) -> dict:
    """The post a delivered private entry carries, in either delivery shape.

    The ephemeral call nests it under `post`; a direct-DM delivery (the
    primary, D-020) posts it bare. Reading both is what lets the same
    helpers serve either era of the harness without callers caring.
    """
    return entry["payload"].get("post") or entry["payload"]


def _dm_posts(entries: list[dict]) -> list[tuple[str | None, dict]]:
    """The DM-delivered posts among `entries`, each tagged with its recipient.

    A DM delivery opens the direct channel first; the fake transport answers
    that call with the same distinct id it records on the entry, and the DM's
    posts carry it as their `channel_id` — which is what distinguishes them
    from the public board posts interleaved in the same `sent` log.
    """
    tagged: list[tuple[str | None, dict]] = []
    dm_channel: str | None = None
    dm_user: str | None = None
    for entry in entries:
        payload = entry["payload"]
        if isinstance(payload, list):
            dm_channel = entry["post_id"]
            dm_user = next((str(u) for u in payload if u != "bot-id"), None)
        elif (isinstance(payload, dict) and entry["method"] == "POST"
                and entry["url"].endswith("/api/v4/posts")
                and dm_channel and payload.get("channel_id") == dm_channel):
            tagged.append((dm_user, entry))
    return tagged


def _buttons(entry: dict) -> list[dict]:
    """The interactive buttons a delivered private post carries, if any.

    Total: the payload builder attaches `props` only when the intent has
    actions, so a correctly-addressed prompt for a seat with no legal reply has
    no `props` key at all. Answering `[]` rather than raising is what lets a
    caller assert on the PRESENCE of such a prompt without demanding buttons it
    was never owed.
    """
    props = _post_of(entry).get("props") or {}
    attachments = props.get("attachments") or []
    return list(attachments[0].get("actions") or []) if attachments else []


def _text_of(entry: dict) -> str:
    """The words a delivered ephemeral post carries, from either shape.

    Mirrors the adapter's own reader: an ACTIONABLE post blanks `message` and
    puts its words in `props.attachments[].text`, because Mattermost draws both
    and setting both rendered every prompt twice; a post with no actions keeps
    them in `message` and has no `props` at all. A caller matching on CONTENT
    has to read both shapes or it silently misses one of them — an action-less
    badge notice, for instance, lives entirely in `message`.
    """
    post = _post_of(entry)
    parts = [str(attachment.get("text") or "")
             for attachment in ((post.get("props") or {}).get("attachments") or ())]
    parts.append(str(post.get("message") or ""))
    return "\n".join(part for part in parts if part)


def test_a_code_named_command_still_delivers_its_views(postgres) -> None:
    """FIX 8b, at the seam that dropped them.

    `route` normalizes a typed CODE to the game's id — correctly, and pinned by
    its own tests — but it does so with `dataclasses.replace`, which returns a
    NEW command. `plan()` then handed its own PRE-ROUTE reference to the
    delivery path, so `_delivery_channel` looked the game up by the code, found
    nothing (the real query is `WHERE game_id = %s`), and SUPPRESSED every view
    of the turn while the ack claimed success.

    Live consequence: a code-named play committed, the board edit and the next
    seat's prompt were dropped, and the channel showed the pre-play table for
    hours while the game looked alive.

    Entered at the HTTP HANDLER with a real slash payload, because that is the
    only altitude that can see it: every unit test called `route` directly, or
    asserted on `dispatch.command`, and route's half was never the broken half.
    The assertion is that the outbound POST is actually RECORDED by the
    transport — a suppressed delivery makes no call at all, so presence of the
    call is the whole test.
    """
    config = _config(postgres.config)
    postgres.config = config
    postgres.upsert_installation("mattermost", "T_MM", "ref")
    commands.bind_repository(postgres)
    ev = _events()
    ch = "C_MM_CODE"
    players = ["chrwr8te17r63pqh6ohb6pohjw", "3mgxxc116bddzk55bxy49yw75e",
               "9kqz2rt5v8m41cj7ndhpb0wsxe", "7bytl3sq6ea92kf0mvzcrn48du"]

    sent: list[dict] = []
    adapters = {"mattermost": _adapter(config, sent)}
    servers: list[_DrainableHTTPServer] = []
    with serving(config, postgres, adapters,
                 on_start=servers.append) as (host, port):
        def _post(path: str, body: bytes) -> tuple[int, bytes]:
            return socket_post(host, port, path, body)

        assert _post("/mattermost/commands",
                     _slash("create great-dalmuti", players[0], ch,
                            next(ev)))[0] == 200
        for user in players[1:]:
            assert _post("/mattermost/commands",
                         _slash("join", user, ch, next(ev)))[0] == 200
        assert _post("/mattermost/commands",
                     _slash("start", players[0], ch, next(ev)))[0] == 200
        for thread in servers[0].inflight_threads():
            thread.join(timeout=10)

        record = postgres.load_by_channel(ch)
        code = record.game_code
        assert code, "premise: the game must hold a code to be named by one"
        seat = int(record.state["current_seat"])
        actor = record.state["seats"][seat]
        # An open pile accepts any single card the seat holds, so one card of
        # any held rank is a legal lead without needing a seeded deal. The
        # WEAKEST (highest, GD-028) rank on purpose: a lone rank 1 is
        # unbeatable, so leading it makes route's no-legal-play cascade sweep
        # every other seat and REOPEN the pile — which is a correct game and a
        # useless fixture, since the assertions below want an ordinary
        # mid-trick commit.
        rank = sorted(int(r) for r in record.state["hands"][str(seat)])[-1]
        before = record.version

        # A code-named STATUS: its whole answer is a re-issued prompt, which is
        # exactly what the live report saw vanish ("re-sent to your DM" —
        # nothing landed).
        sent.clear()
        assert _post("/mattermost/commands",
                     _slash(f"status {code}", actor, ch, next(ev)))[0] == 200
        for thread in servers[0].inflight_threads():
            thread.join(timeout=10)
        assert sent, (
            f"a code-named status delivered NOTHING; its prompt re-issue was "
            f"suppressed at the delivery seam (code {code!r})")

        # A code-named PLAY: the commit persists either way, so the defect is
        # visible only in whether the board edit and the next prompt go out.
        sent.clear()
        assert _post("/mattermost/commands",
                     _slash(f"play {rank} 1 {code}", actor, ch,
                            next(ev)))[0] == 200
        for thread in servers[0].inflight_threads():
            thread.join(timeout=10)

    # Asserted from the append-only play LOG, not from the pile: whatever the
    # cascade does to the trick afterwards, the row for this play is the durable
    # record that it was applied.
    frozen = postgres.load_by_channel(ch)
    logged, _cut = postgres.plays_from(frozen.game_id,
                                       int(frozen.state.get("round_number", 1) or 1),
                                       0, limit=50)
    assert any(row.rank == rank for row in logged), (
        f"premise: the play must have committed — the defect is in delivery, "
        f"not in routing; log holds "
        f"{[(r.action, r.rank, r.count) for r in logged]}")
    assert frozen.version > before, "the commit must have advanced the version"
    assert sent, (
        f"a code-named play committed and delivered NOTHING: this is the frozen "
        f"board and the missing turn prompt, reproduced (code {code!r})")

    # The stall clock is INDEPENDENT of delivery: the deadline is folded into
    # `commit_turn`'s own transaction, and delivery is a best-effort step after
    # it. Asserted here because the frozen game raised the opposite suspicion —
    # that the suppressed delivery had also cost the turn its deadline and left
    # nothing able to rescue the table.
    deadline = postgres.load_deadline(frozen.game_id)
    assert deadline is not None, (
        "a committed turn must carry the deadline a later stall check reads, "
        "whether or not its views were delivered")
    assert deadline.awaiting_seat == frozen.state["current_seat"], (
        f"the deadline must await the seat the table is actually on; got "
        f"{deadline.awaiting_seat!r} against {frozen.state['current_seat']!r}")


def test_a_status_ack_over_the_real_socket_names_players_not_ids(
        postgres) -> None:
    """The FIX 8a defect, at the boundary it was observed at.

    `presentation` leaves platform user ids in its output on purpose — it knows
    players only by the opaque `actor_id` it was handed — and the Mattermost
    adapter turns them into @mentions. It did that only inside `deliver`, so the
    board named people while `status`, whose whole answer returns SYNCHRONOUSLY
    as the slash response, printed 26-character ids at the player. Observed
    live:  "▶️ Turn: chrwr8te17r63pqh6ohb6pohjw".

    Driven over the real socket with real 26-character ids, because the unit
    lane cannot see the difference between the two paths: both call the same
    renderer, and only one of them used to substitute.
    """
    config = _config(postgres.config)
    postgres.config = config
    postgres.upsert_installation("mattermost", "T_MM", "ref")
    commands.bind_repository(postgres)
    ev = _events()
    ch = "C_MM_STATUS"
    # A real Mattermost id: 26 lower-case alphanumerics, which is exactly what
    # `_USER_ID_PATTERN` matches and what the live report carried.
    host_id = "chrwr8te17r63pqh6ohb6pohjw"
    others = ["3mgxxc116bddzk55bxy49yw75e", "9kqz2rt5v8m41cj7ndhpb0wsxe",
              "7bytl3sq6ea92kf0mvzcrn48du"]

    sent: list[dict] = []
    adapters = {"mattermost": _adapter(config, sent)}
    servers: list[_DrainableHTTPServer] = []
    with serving(config, postgres, adapters,
                 on_start=servers.append) as (host, port):
        def _post(path: str, body: bytes) -> tuple[int, bytes]:
            return socket_post(host, port, path, body)

        status, _ = _post("/mattermost/commands",
                          _slash("create great-dalmuti", host_id, ch, next(ev)))
        assert status == 200
        for user in others:
            status, _ = _post("/mattermost/commands",
                              _slash("join", user, ch, next(ev)))
            assert status == 200
        # STARTED, not a lobby: a lobby's turn line names nobody and its seats
        # hold no cards, so a status there carries no id at all and would prove
        # nothing about substitution.
        status, _ = _post("/mattermost/commands",
                          _slash("start", host_id, ch, next(ev)))
        assert status == 200

        status, body = _post("/mattermost/commands",
                             _slash("status", host_id, ch, next(ev)))

    assert status == 200
    ack = json.loads(body)["text"]
    assert f"@player-{host_id[:4]}" in ack, (
        f"the ack must name the player the fake server resolved; got {ack!r}")
    assert not re.search(r"\b[a-z0-9]{26}\b", ack), (
        f"no 26-character platform id may reach a player on ANY path; got "
        f"{ack!r}")


def test_a_status_ack_after_a_restart_still_names_players_not_ids(
        postgres) -> None:
    """The live regression, end to end: a restart empties the mention cache.

    The cache that primes ack-time mention resolution lives in adapter
    memory, and every deploy builds a fresh adapter — so the first `status`
    after a restart answered with raw 26-character ids even though the game
    was deep into round two and every seat had long since been named on the
    board. Swapping in a fresh adapter behind the running server is the
    harness's restart: same game, same fake server, empty caches.
    """
    config = _config(postgres.config)
    postgres.config = config
    postgres.upsert_installation("mattermost", "T_MM", "ref")
    commands.bind_repository(postgres)
    ev = _events()
    ch = "C_MM_RESTART"
    host_id = "chrwr8te17r63pqh6ohb6pohjw"
    others = ["3mgxxc116bddzk55bxy49yw75e", "9kqz2rt5v8m41cj7ndhpb0wsxe",
              "7bytl3sq6ea92kf0mvzcrn48du"]

    sent: list[dict] = []
    adapters = {"mattermost": _adapter(config, sent)}
    servers: list[_DrainableHTTPServer] = []
    with serving(config, postgres, adapters,
                 on_start=servers.append) as (host, port):
        def _post(path: str, body: bytes) -> tuple[int, bytes]:
            return socket_post(host, port, path, body)

        assert _post("/mattermost/commands",
                     _slash("create great-dalmuti", host_id, ch,
                            next(ev)))[0] == 200
        for user in others:
            assert _post("/mattermost/commands",
                         _slash("join", user, ch, next(ev)))[0] == 200
        assert _post("/mattermost/commands",
                     _slash("start", host_id, ch, next(ev)))[0] == 200
        for thread in servers[0].inflight_threads():
            thread.join(timeout=10)

        # RESTART: a fresh adapter instance with empty caches takes over the
        # same game — the state every deploy leaves behind.
        adapters["mattermost"] = _adapter(config, sent)

        status, body = _post("/mattermost/commands",
                             _slash("status", host_id, ch, next(ev)))

    assert status == 200
    ack = json.loads(body)["text"]
    assert not re.search(r"\b[a-z0-9]{26}\b", ack), (
        f"the first status after a restart must still name the players; "
        f"raw ids reached the table: {ack!r}")
    for user in (host_id, *others):
        assert f"@player-{user[:4]}" in ack, (
            f"every seat's id must resolve through the ack's own lookup; "
            f"{user!r} did not; got {ack!r}")


def test_a_real_mattermost_slash_command_over_a_real_socket_drives_a_real_game(
        postgres) -> None:
    """A real HTTP POST, over a real loopback socket, into the app's own
    `_DrainableHTTPServer`/handler — the same production wiring
    `test_walking_skeleton_e2e.py`'s real-socket Slack test drives — carrying a
    signed-with-the-shared-token Mattermost slash payload.

    `create` -> `join` x3 -> `start`, then the delivered private turn prompt is
    asserted on CONTENT (the real rendered pile line and real play/pick
    buttons), not merely on presence: a stub render or a dropped delivery call
    would leave the payload empty or generic, and a presence-only assertion
    cannot tell the difference.
    """
    config = _config(postgres.config)
    postgres.config = config
    postgres.upsert_installation("mattermost", "T_MM", "ref")
    commands.bind_repository(postgres)
    ev = _events()
    ch = "C_MM_TABLE"

    sent: list[dict] = []
    adapters = {"mattermost": _adapter(config, sent)}

    # `serving` only yields (host, port); the setup-thread join below needs the
    # live server itself (the same registry `serving`'s own teardown joins), so
    # `on_start` captures it from inside the contextmanager.
    servers: list[_DrainableHTTPServer] = []
    with serving(config, postgres, adapters,
                 on_start=servers.append) as (host, port):
        def _post(path: str, body: bytes) -> tuple[int, bytes]:
            return socket_post(host, port, path, body)

        status, body = _post(
            "/mattermost/commands",
            _slash("create great-dalmuti", "U0", ch, next(ev)))
        assert status == 200
        # Prefix, then the code separately: the code is minted per game, so an
        # equality here would pin a value that changes every run. Both halves
        # are asserted, so a dropped confirmation and a dropped code each fail.
        create_ack = json.loads(body)["text"]
        assert create_ack.startswith(
            "✅ Game opened in this channel. Others can now join."), (
            "the ack must carry the REAL confirmation text, not a placeholder, "
            f"under the accepted marker every dispatched outcome leads with; "
            f"got {create_ack!r}")
        assert re.search(r" Game code: [a-z]{2,3}\d{3}\.$", create_ack), (
            f"a created game hands the player its short code, which is the one "
            f"moment they can act on it; got {create_ack!r}")

        for user in ("U1", "U2", "U3"):
            status, _ = _post(
                "/mattermost/commands", _slash("join", user, ch, next(ev)))
            assert status == 200

        # Setup's own deliveries must be off the wire before `start` is
        # measured against them, exactly as the Slack real-socket driver does.
        for setup_thread in servers[0].inflight_threads():
            setup_thread.join(timeout=10)
        baseline = len(sent)

        status, body = _post(
            "/mattermost/commands", _slash("start", "U0", ch, next(ev)))
        assert status == 200
        assert json.loads(body)["text"] == "✅ The game has started."

        # The delivered private turn prompt for the LEADER (the dealt
        # current_seat, D-031) is the direct-DM post the deliver-after-ack tail
        # produces; poll for it rather than assuming it landed synchronously
        # with the ack response, since do_POST writes and flushes the ack
        # BEFORE calling deliver_pending.
        dealt = postgres.load_by_channel(ch)
        leader = str(dealt.state["seats"][int(dealt.state["current_seat"])])

        def _start_prompts() -> list[dict]:
            return [entry for user, entry in _dm_posts(sent[baseline:])
                    if user == leader]

        deadline = time.monotonic() + 10.0
        while not _start_prompts() and time.monotonic() < deadline:
            time.sleep(0.05)
        prompts = _start_prompts()
        assert prompts, (
            "do_POST must call deliver_pending for a Mattermost adapter too — "
            "removing that call, or narrowing it to Slack only, must fail "
            "THIS test over the real socket, not just leave it silently green")

        prompt_entry = prompts[-1]
        # The prompt text rides in the ATTACHMENT, not the post message: the
        # message is deliberately blank when an attachment carries the text,
        # because Mattermost draws both and setting both rendered every prompt
        # twice. Read it where it actually lives.
        prompt_text = (_post_of(prompt_entry)["props"]
                       ["attachments"][0]["text"])
        assert prompt_text != "It's your turn.", (
            "the placeholder must be gone")
        # The real pile line every fresh turn prompt opens with — proof the
        # delivered text is the ACTUAL render, not an empty or generic stand-in.
        assert "Pile: open" in prompt_text, (
            f"the delivered prompt must carry the real rendered pile line; "
            f"got {prompt_text!r}")
        attachments = _post_of(prompt_entry)["props"]["attachments"]
        buttons = attachments[0]["actions"]
        assert buttons, "the prompt must render the seat's legal plays as buttons"
        assert all(b["id"].startswith(("play", "pick")) for b in buttons), (
            "every rendered button must carry a verb the adapter can parse")


def test_a_rendered_button_drives_a_real_play_through_the_actions_route(
        postgres) -> None:
    """A Mattermost button click reaches the game through `/mattermost/actions`,
    over a real socket, and an unsigned one is refused there.

    This is the end-to-end proof of the fix commit `435024f` shipped. Before
    it, `verify` demanded a token on every inbound request and Mattermost sends
    none on an interactive callback, so EVERY button press answered 401 — a
    defect no unit test could have surfaced, because each half (the renderer
    that writes the signature, the verifier that reads it) was individually
    plausible. What makes this a proof rather than a restatement is where the
    `context` comes from: it is lifted verbatim off the button the run actually
    DELIVERED, never synthesized and never hand-signed here. A renderer that
    stopped signing, or signed something the verifier does not recompute, fails
    this test at the socket.

    Two clicks, because the render is two-step and they differ in kind:

    - The first prompt for a fresh great-dalmuti hand is a rank PICKER (the
      hand's legal leads exceed `MAX_PROMPT_ACTIONS`). `pick` is a read-only
      query verb: it re-renders a narrowed prompt and commits nothing, so the
      game version must NOT move.
    - The second click is the `play`, and its effect on the persisted version
      is what proves the payload reached the game rather than being acked and
      dropped — a 200 alone would be returned either way.
    """
    config = _config(postgres.config)
    postgres.config = config
    postgres.upsert_installation("mattermost", "T_MM", "ref")
    commands.bind_repository(postgres)
    ev = _events()
    ch = "C_MM_ACTIONS"

    sent: list[dict] = []
    adapters = {"mattermost": _adapter(config, sent)}

    with serving(config, postgres, adapters) as (host, port):
        def _command(text: str, user: str) -> int:
            status, _ = socket_post(host, port, "/mattermost/commands",
                                    _slash(text, user, ch, next(ev)))
            return status

        def _click(button: dict, post_id: str, clicker: str = "U0",
                   context: dict | None = None) -> tuple[int, bytes]:
            """Press a delivered button, at the address IT carries.

            The target path is taken from the button's own
            `integration.url` — never from a path typed here. That is what
            makes this an end-to-end proof rather than a restatement: a
            renderer that emitted no `url`, a relative one, or one pointing
            at a route this app does not serve fails HERE, at the socket,
            because there would be nothing to POST to. Hardcoding
            "/mattermost/actions" would keep passing while every real button
            went nowhere, which is precisely the state this test was in
            before — it proved the route serves a click correctly, and could
            not prove a real button would ever arrive.

            The URL is asserted ABSOLUTE before its path is used. Mattermost
            resolves a relative `integration.url` against itself, so a
            relative one would send the press back into the chat server and
            never reach the game — a failure indistinguishable from a missing
            URL from the player's side, and one that stripping to `.path`
            would otherwise paper over.

            `context` overrides what is sent, for the forgery case below;
            by default the button's own context goes back verbatim, exactly
            as Mattermost echoes it. `clicker` is the envelope's user — the
            RECIPIENT the button's signature binds (the round-one leader is
            a random seat, D-031, so no seat is hard-coded).
            """
            integration = button["integration"]
            url = integration.get("url")
            assert isinstance(url, str) and url, (
                f"the delivered button carries no callback URL, so a real "
                f"click would have nowhere to go: {button!r}")
            target = urllib.parse.urlsplit(url)
            assert target.scheme in ("http", "https") and target.netloc, (
                f"the callback URL must be absolute — Mattermost resolves a "
                f"relative one against ITSELF, which is the wrong host; got "
                f"{url!r}")
            body = _interaction(
                integration["context"] if context is None else context,
                clicker, ch, post_id)
            return socket_post(host, port, target.path, body, JSON_HEADERS)

        def _await_prompt(user: str, since: int) -> dict | None:
            """The TURN PROMPT delivered to `user` since `since`, once it lands.

            Deliberately does NOT require buttons: `deliver_pending` runs after
            the ack, so this polls, and the post-play prompt for the next seat
            legitimately carries none.

            Matched by content, not by position. A player's private messages
            after a play are not all prompts — a badge the play earned is
            delivered to its earner as an action-less DM after the prompt views,
            and the turn can legitimately come back to the actor via the
            auto-pass cascade, so the actor's own unlock notice can be the last
            message addressed to them. Returning `addressed[-1]` handed that
            notice back as "the prompt", which failed at 00:00 UTC when a first
            play earns The Night Watch. "Your turn" is the signature:
            `presentation._prompt_header` leads every shape of the prompt with
            it and documents that as load-bearing, because the live harness
            classifies a DM the same way.
            """
            deadline = time.monotonic() + 10.0
            while time.monotonic() < deadline:
                prompts = [entry for recipient, entry
                           in _dm_posts(sent[since:])
                           if recipient == user
                           and "Your turn" in _text_of(entry)]
                if prompts:
                    return prompts[-1]
                time.sleep(0.05)
            return None

        assert _command("create great-dalmuti", "U0") == 200
        for user in ("U1", "U2", "U3"):
            assert _command("join", user) == 200
        baseline = len(sent)
        assert _command("start", "U0") == 200

        # The leader is the dealt current_seat (D-031), drawn from the
        # unseeded SystemRandom — read it, never assume seat 0.
        dealt = postgres.load_by_channel(ch)
        leader = str(dealt.state["seats"][int(dealt.state["current_seat"])])

        opening = _await_prompt(leader, baseline)
        assert opening is not None, (
            "starting the game must deliver a private turn prompt to the "
            "leading seat over the socket path before a click can be tested")
        picker = _buttons(opening)
        assert picker, "the opening turn prompt must render buttons to click"
        assert picker[0]["id"].startswith("pick"), (
            f"a fresh great-dalmuti lead is expected to exceed "
            f"MAX_PROMPT_ACTIONS and render a rank picker; got "
            f"{picker[0]['id']!r}")

        # --- click one: the picker, a read-only query verb -----------------
        version_before_pick = postgres.load_by_channel(ch).version
        before_pick = len(sent)
        status, body = _click(picker[0], opening["post_id"], clicker=leader)
        assert status == 200, (
            f"a button this adapter rendered must authenticate at "
            f"/mattermost/actions — a 401 here is the shipped defect "
            f"returning; got {status} with body {body!r}")

        narrowed = _await_prompt(leader, before_pick)
        assert narrowed is not None, (
            "clicking a picker must deliver a narrowed prompt")
        assert postgres.load_by_channel(ch).version == version_before_pick, (
            "a pick is a read-only query verb — it must re-render without "
            "committing, so the version must NOT move")

        plays = [b for b in _buttons(narrowed) if b["id"].startswith("play")]
        assert plays, (
            f"the narrowed prompt must offer directly playable buttons, never "
            f"another picker; got {[b['id'] for b in _buttons(narrowed)]!r}")

        # --- click two: the play, the mutating one -------------------------
        played_button = plays[0]
        played_context = played_button["integration"]["context"]
        version_before_play = postgres.load_by_channel(ch).version
        before_play = len(sent)
        status, body = _click(played_button, narrowed["post_id"], clicker=leader)
        assert status == 200, (
            f"the actions route must serve a signed play over the wire; got "
            f"{status} with body {body!r}")

        deadline = time.monotonic() + 10.0
        while (postgres.load_by_channel(ch).version == version_before_play
               and time.monotonic() < deadline):
            time.sleep(0.05)
        record = postgres.load_by_channel(ch)
        assert record.version > version_before_play, (
            "the play click must reach the game and commit — a 200 alone "
            "would also be returned by a route that acked and dropped it")

        # `pacing.notify_turn` addresses the seat NOW DUE TO ACT, not the one
        # that just played. Since D-022's auto-pass cascade, the deal (drawn
        # from SystemRandom above, deliberately unseeded) picks between two
        # legitimate outcomes: normally the turn advances to another seat,
        # who is prompted to beat the closed pile; but when NO other seat
        # holds a legal reply, the cascade passes them all, the trick closes,
        # and the leader plays the next one — the turn is back on the leader
        # with an OPEN pile. Asserting `next_user != leader` unconditionally
        # made this test fail on any deal where the leader's opener was
        # unbeatable; CI rolled that deal, locally it passed, and the product
        # was right both times.
        next_user = list(record.state["seats"])[int(record.state["current_seat"])]
        pile_open = bool((record.state.get("pile") or {}).get("is_open", False))
        if next_user == leader:
            assert pile_open, (
                "the turn may return to the seat that just played ONLY via "
                "the auto-pass cascade closing the trick — a closed pile "
                "with the turn unmoved means the play did not advance the "
                "table")
        follow_up = _await_prompt(next_user, before_play)
        assert follow_up is not None, (
            f"the play must deliver a private prompt to the seat now due to "
            f"act ({next_user}); got recipients "
            f"{[s['payload'].get('user_id') for s in sent[before_play:]]!r}")
        # Content, not presence: `presentation._pile_line` renders "Pile to
        # beat: `N` — N×rank R, played by @x" while the pile this play closed
        # still stands, and the
        # open-pile lead line once a cascade swept the trick. Either way the
        # rendered prompt must reflect the committed pile rather than a stale
        # render or an echoed ack. The rank is shuffle-dependent and is
        # deliberately not pinned.
        # Read through `_text_of`, which knows both shapes: this prompt carries
        # buttons only when the seat has a legal reply, and the two cases put
        # the words in different places.
        message = _text_of(follow_up)
        expected_line = ("Pile: open" if pile_open
                         else "Current Trick (")
        assert expected_line in message, (
            f"the prompt after a play must carry the real pile line "
            f"({expected_line!r}); got {message!r}")

        # --- teeth: the same context, unsigned, is refused -----------------
        # The ONLY difference from the click that just succeeded is the missing
        # `sig`. Everything else — the verb, the value, the button id, the post
        # id, the actor, the channel — is byte-identical, so a 401 here can
        # only be attributed to the signature check. This is the assertion that
        # would have caught the shipped defect from the other direction: a
        # verify that waved unsigned callbacks through to avoid the 401 would
        # pass every assertion above and fail this one.
        unsigned = {k: v for k, v in played_context.items()
                    if k != ACTION_SIGNATURE_FIELD}
        assert ACTION_SIGNATURE_FIELD in played_context, (
            "the delivered button must have carried a signature at all, or the "
            "refusal below proves nothing")
        version_before_forgery = postgres.load_by_channel(ch).version
        status, _ = _click(played_button, narrowed["post_id"],
                           clicker=leader, context=unsigned)
        assert status == 401, (
            f"an interactive callback whose context carries no signature must "
            f"be refused before any game logic runs; got {status}")
        assert postgres.load_by_channel(ch).version == version_before_forgery, (
            "the refused callback must not have reached the game at all")
