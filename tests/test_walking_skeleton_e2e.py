"""Walking skeleton: a signed Slack request enters at http_api.handle, flows
through verify -> parse -> route -> render -> deliver, and the RENDERED reply the
player sees is asserted — including a play submitted by feeding a button the
run actually DELIVERED back through the boundary as a block action, verbatim,
never a synthesized action_id. A fresh great-dalmuti hand is over the button
budget, so this walks both picker steps: click the rendered rank picker, assert
the narrowed reply is directly playable (never another picker), then click the
delivered play button and assert the game advanced.

DB lane: drives the real command router against real PostgreSQL (the source of
truth), with a real SlackAdapter whose only fake is the outbound transport (so
the rendered payloads are captured instead of hitting the network).

# oft: test -> req~ux.presentation~1
# oft: test -> req~q.compatibility~1
"""

from __future__ import annotations

import itertools
import json
import sys
import time
import urllib.parse
from pathlib import Path

from dalmuti4 import commands
from dalmuti4.app import _DrainableHTTPServer
from dalmuti4.http_api import handle, plan, deliver_pending

sys.path.insert(0, str(Path(__file__).resolve().parent / "support"))
from http_support import slack_request, slash_body  # noqa: E402
from socket_harness import serving, socket_post  # noqa: E402

from dalmuti4.adapters.slack import SlackAdapter, SlackCredentials  # noqa: E402
from dalmuti4.contracts import AppConfig  # noqa: E402


def _config(app_config: AppConfig) -> AppConfig:
    from dataclasses import replace
    return replace(app_config, enabled_platforms=("slack",),
                   slack_signing_secret="skeleton-secret", slack_bot_token="xoxb-test",
                   deterministic_seed=None)


def _adapter(config: AppConfig, sent: list[dict]) -> SlackAdapter:
    def _post(url: str, token: str, payload: dict) -> dict:
        sent.append({"url": url, "payload": payload})
        return {"ok": True, "ts": "1.1"}
    return SlackAdapter(SlackCredentials("skeleton-secret", "xoxb-test"), config,
                        http_post=_post)


def _events():
    return itertools.count()


def _slash(text: str, user: str, ch: str, ev: int) -> bytes:
    return slash_body(text=text, user_id=user, channel_id=ch, team_id="T_WS",
                      trigger_id=f"trig-{ev}")


def _socket_post(host: str, port: int, path: str,
                 body: bytes) -> tuple[int, bytes]:
    """POST a signed Slack body over a real loopback socket.

    The socket mechanics live in `support/socket_harness.socket_post`, shared
    with Mattermost's boundary e2e; what stays here is the SIGNING, which is
    Slack's own authentication rule and nothing the harness should know.

    `signed.headers` carries the SAME mixed-case names a real Slack request
    would, sent verbatim over the wire — unlike the tests that hand a dict
    straight to `plan`/`handle`, which never exercise `do_POST`'s own
    lower-casing of header names.
    """
    signed = slack_request(body, secret="skeleton-secret")
    return socket_post(host, port, path, signed.body, signed.headers)


def _interaction(action_id: str, value: str, user: str, ch: str,
                 ev: int) -> bytes:
    """Build a Slack `block_actions` interaction body.

    Slack sends interactions as a form whose single `payload` field holds
    urlencoded JSON — a different shape from a slash command's flat form, and
    the reason the interactive route needs its own boundary coverage rather
    than inheriting the slash path's.
    """
    interaction = {
        "type": "block_actions", "user": {"id": user}, "channel": {"id": ch},
        "team": {"id": "T_WS"}, "trigger_id": f"trig-click-{ev}",
        "actions": [{"action_id": action_id, "value": value}],
    }
    return urllib.parse.urlencode(
        {"payload": json.dumps(interaction)}).encode("utf-8")


def test_signed_requests_drive_a_playable_prompt_and_button_click(postgres) -> None:
    config = _config(postgres.config)
    postgres.config = config
    postgres.upsert_installation("slack", "T_WS", "ref")
    commands.bind_repository(postgres)
    ev = _events()
    ch = "C_TABLE"

    def post(text: str, user: str, sent: list[dict]) -> None:
        req = slack_request(_slash(text, user, ch, next(ev)), secret="skeleton-secret")
        handle(req, config, {"slack": _adapter(config, sent)}, "POST", "/slack/commands")

    # create -> join x3 -> start, all as signed slash commands through the boundary.
    post("create great-dalmuti", "U0", [])
    post("join", "U1", [])
    post("join", "U2", [])
    post("join", "U3", [])
    start_sent: list[dict] = []
    post("start", "U0", start_sent)

    # The delivered turn prompt for the LEADER carries REAL actionable content —
    # action buttons rendered from the seat's legal plays — not the old
    # "It's your turn." placeholder. A fresh great-dalmuti hand has many legal
    # leads (over the button budget), so the prompt renders the rank-PICKER;
    # either a "play"- or "pick"-prefixed button proves the render seam is wired.
    # The leader is the dealt current_seat (D-031) — read, not assumed.
    game = postgres.load_by_channel(ch)
    leader_seat = int(game.state["current_seat"])  # type: ignore[arg-type]
    leader = str(game.state["seats"][leader_seat])  # type: ignore[index]
    assert game.status == "active"
    prompts = [s for s in start_sent
               if s["payload"].get("user") == leader and "blocks" in s["payload"]]
    assert prompts, "the leader must receive a private prompt carrying action buttons"
    payload = prompts[-1]["payload"]
    assert payload["text"] != "It's your turn.", "the placeholder must be gone"
    buttons = [b for blk in payload["blocks"] if blk["type"] == "actions"
               for b in blk["elements"]]
    assert buttons, "the prompt must render the seat's legal plays as buttons"
    assert all(b["action_id"].startswith(("play", "pick")) for b in buttons), (
        "every rendered button must carry a verb the adapter can parse")

    # Click the button the run ACTUALLY delivered — never a synthesized
    # action_id. A fresh great-dalmuti hand is over the button budget, so the
    # first prompt is the rank picker; clicking it must return a narrowed
    # prompt whose buttons are directly playable. That is the two-interaction
    # contract of req~q.usability~1, end to end through the real boundary.
    def click(button: dict, sent: list[dict]):
        body = _interaction(button["action_id"], button["value"], leader, ch,
                            next(ev))
        return handle(slack_request(body, secret="skeleton-secret"), config,
                      {"slack": _adapter(config, sent)}, "POST",
                      "/slack/interactions")

    version_before = game.version
    first = buttons[0]
    if first["action_id"].startswith("pick"):
        picked: list[dict] = []
        assert click(first, picked).status == 200
        prompts2 = [s for s in picked
                    if s["payload"].get("user") == leader and "blocks" in s["payload"]]
        assert prompts2, "clicking a pick button must return a narrowed prompt"
        buttons = [b for blk in prompts2[-1]["payload"]["blocks"]
                   if blk["type"] == "actions" for b in blk["elements"]]
        assert buttons, "the narrowed prompt must offer play buttons"
        assert all(b["action_id"].startswith("play") for b in buttons), (
            "the picker's second step must be directly playable, never "
            "another picker")

    click_sent: list[dict] = []
    resp = click(buttons[0], click_sent)
    assert resp.status == 200

    after = postgres.load_by_channel(ch)
    assert after is not None and after.version > version_before, (
        "the delivered button round-tripped through the boundary and advanced "
        "the game")


def test_production_path_acks_before_delivering(postgres) -> None:
    """http_api.handle has no caller in src/ — production is App.do_POST, which
    calls plan(), FLUSHES the ack, then calls deliver_pending (the tail of
    `App`'s `do_POST`).
    The skeleton above drives `handle`, so a do_POST that stopped calling
    deliver_pending would keep every other test green. Drive the real pair —
    setup included, so nothing here still routes through the test-only wrapper
    Finding 7 is about.

    A bare `create` now carries the game-opened announcement, so it could in
    principle prove deliver_pending sends something on its own; `start` still
    drives the ordering here because it is the command the sibling test above
    proves delivers a real turn-prompt view, keeping the two tests' claims
    distinct."""
    config = _config(postgres.config)
    postgres.config = config
    postgres.upsert_installation("slack", "T_WS", "ref")
    commands.bind_repository(postgres)
    ev = _events()
    ch = "C_PROD"

    def _drive(text: str, user: str) -> None:
        req = slack_request(_slash(text, user, ch, next(ev)), secret="skeleton-secret")
        result = plan(req, config, {"slack": _adapter(config, [])}, "POST",
                     "/slack/commands")
        deliver_pending(result)

    # create -> join x3, each through plan()+deliver_pending — the production
    # pair, not handle() — so the whole test, setup included, exercises the
    # ack-then-deliver seam. Setup's delivered views are irrelevant here;
    # only the final `start` below is asserted on.
    _drive("create great-dalmuti", "U0")
    _drive("join", "U1")
    _drive("join", "U2")
    _drive("join", "U3")

    sent: list[dict] = []
    adapters = {"slack": _adapter(config, sent)}
    req = slack_request(_slash("start", "U0", ch, next(ev)), secret="skeleton-secret")

    result = plan(req, config, adapters, "POST", "/slack/commands")

    # The ack exists and is complete BEFORE anything is delivered — this is the
    # ordering req~q.performance~1 owns, and the reason production splits plan()
    # from deliver_pending() instead of using handle()'s inline delivery.
    assert result.response.status == 200
    assert sent == [], "plan() must perform no outbound delivery"

    deliver_pending(result)
    assert sent, "deliver_pending must send the views plan() produced"


def test_do_post_over_a_real_socket_acks_before_a_slow_delivery(postgres) -> None:
    """Task 17: close the seam the sibling test above still leaves open.

    `test_production_path_acks_before_delivering` drives `plan()` then
    `deliver_pending()` directly — never constructs an `App`, never calls
    `do_POST`, never touches a socket. So a future edit that deleted the
    `deliver_pending` call from `do_POST` would keep every test
    in the suite, including that one, green. This drives a REAL HTTP POST
    through `App.do_POST`, over a real loopback socket, into the app's own
    `_DrainableHTTPServer` built from `_make_handler` — the same server AND
    handler class production serves through — so the request actually goes
    through `self.rfile.read()` (the socket read), the header
    lower-casing in `do_POST` (headers are sent mixed-case, exactly as
    Slack sends them, and only pass verification because the adapter
    lower-cases too), `app._platform_for_path`, and the wire
    serialization in `App._write` / `send_response` / `wfile.write` — none of
    which `http_api.handle` or a bare `plan()`/`deliver_pending()` pair ever
    reaches.

    Ordering, not just eventual delivery: the outbound transport sleeps for
    `_DELIVER_DELAY_SECONDS` before returning, standing in for a slow/hung
    platform API. `do_POST` writes and flushes the ack BEFORE calling
    `deliver_pending`, so the client must get its response
    back almost immediately — long before the slow call even finishes. A
    do_POST that acked AFTER delivering (or that dropped the delivery call
    entirely) would fail one of the two assertions below: either the ack
    would take as long as the injected delay, or no view would ever arrive at
    the transport at all.

    Teardown joins every in-flight HANDLER thread (via `_DrainableHTTPServer`'s
    own `inflight_threads()` registry on `app._DrainableHTTPServer` — the same
    one `app._drain` reads), not just the listener thread `serve_forever` runs
    on. `start` delivers two views (turn prompt, then board) in series, so the
    handler thread can still be mid-flight on the SECOND view's board
    load/save well after this test's `sent`-polling loop already saw the
    first — and the `postgres` fixture closes that very repository's
    connection pool the instant this test function returns
    (the `postgres` fixture's `finally: repo.close()`). Without this join, that
    still-running
    handler races the fixture teardown and intermittently hits a closed pool
    (a bare `AssertionError` from `store.Repository.connection`'s
    `assert self.pool is not None`, swallowed by
    `_load_board`/`_save_board`'s own best-effort handling and logged as
    `delivery.board_store_error` — harmless to THIS test's assertions, but
    noisy and a latent flake). Joining here is exactly what production's
    `_drain` does before ever closing the repository, applied to this test's
    own teardown for the same reason.
    """
    #: Injected outbound-delivery delay. The ack assertion below is an ORDERING
    #: proof -- the ack must return before delivery finishes -- and the wall-clock
    #: number is only a proxy for it. At the original value the ack budget was 0.5s
    #: for a request that deals a full round, commits to Postgres and renders,
    #: which was the tightest bound on the branch and the first thing expected to
    #: flake on loaded CI. Widened so the proxy keeps proving the ordering with
    #: room to spare; the test still fails loudly if delivery ever precedes the ack.
    _DELIVER_DELAY_SECONDS = 4.0

    config = _config(postgres.config)
    postgres.config = config
    postgres.upsert_installation("slack", "T_SOCKET", "ref")
    commands.bind_repository(postgres)
    ev = _events()
    ch = "C_SOCKET"

    sent: list[dict] = []

    def _slow_post(url: str, token: str, payload: dict) -> dict:
        # Stands in for a slow/hung outbound platform API: `deliver_pending`
        # (called from inside do_POST, AFTER the ack) is what reaches this,
        # so its delay can only ever show up on the delivery side, never on
        # the client's ack latency, if the ordering is right.
        time.sleep(_DELIVER_DELAY_SECONDS)
        sent.append({"url": url, "payload": payload})
        return {"ok": True, "ts": "1.1"}

    adapters = {"slack": SlackAdapter(
        SlackCredentials("skeleton-secret", "xoxb-test"), config,
        http_post=_slow_post)}

    # `serving` only yields (host, port) -- everything a caller driving
    # requests over the wire needs. The setup-thread join below needs the live
    # server itself (the same registry `serving`'s own teardown joins), so
    # `on_start` captures it into this list from inside the contextmanager.
    servers: list[_DrainableHTTPServer] = []
    with serving(config, postgres, adapters,
                 join_timeout=(2 * _DELIVER_DELAY_SECONDS) + 5.0,
                 on_start=servers.append) as (host, port):
        def _post(path: str, body: bytes) -> tuple[int, bytes]:
            return _socket_post(host, port, path, body)

        # create -> join x3, over the real socket too, so setup exercises the
        # wire path rather than routing around it.
        status, _ = _post("/slack/commands",
                          _slash("create great-dalmuti", "U0", ch, next(ev)))
        assert status == 200
        for user in ("U1", "U2", "U3"):
            status, _ = _post("/slack/commands", _slash("join", user, ch, next(ev)))
            assert status == 200

        # Setup's own deliveries must be OFF the wire before `start` is
        # measured against them. `commands.route` appends a public board view
        # to every committed turn, lobby verbs included (commands.py, "C10:
        # the public board follows every committed turn"), so each of the four
        # POSTs above left a handler thread that is still sleeping inside
        # `_slow_post` right now and will append to `sent` about a second from
        # now — i.e. squarely inside the window the polling loop below runs in.
        # Joining them first makes `baseline` an exact line: every later
        # arrival is caused by `start` and nothing else. Without this, that
        # loop exits on a JOIN's board and the eventual-delivery assertion is
        # satisfied by the setup rather than by the thing under test.
        for setup_thread in servers[0].inflight_threads():
            setup_thread.join(timeout=(2 * _DELIVER_DELAY_SECONDS) + 5.0)
        baseline = len(sent)

        # `start` is the command the sibling test above already proves
        # delivers a real turn-prompt view — the only one that can prove
        # anything about delivery, ordering included.
        t0 = time.monotonic()
        status, body = _post("/slack/commands", _slash("start", "U0", ch, next(ev)))
        ack_elapsed = time.monotonic() - t0

        assert status == 200
        assert json.loads(body)["text"] == "✅ The game has started."

        # ACK-BEFORE-DELIVER (req~q.performance~1): the client got its ack
        # back in a small fraction of the injected outbound delay. Under the
        # wrong ordering (or with deliver_pending's call removed so it always
        # "returns immediately"), this alone would not fail — so it is paired
        # with the eventual-delivery assertion below, which WOULD fail in the
        # removed-call case.
        assert ack_elapsed < _DELIVER_DELAY_SECONDS / 2, (
            f"the ack took {ack_elapsed:.3f}s against an injected delivery "
            f"delay of {_DELIVER_DELAY_SECONDS:.1f}s. This is an ORDERING "
            f"assertion, not a performance budget: App.do_POST must flush the "
            f"ack to the client BEFORE it delivers outbound views, so an ack "
            f"that took as long as delivery means the flush moved after it. "
            f"If this fails on a loaded runner rather than on a real ordering "
            f"change, raise _DELIVER_DELAY_SECONDS -- the ratio is what "
            f"matters, the seconds are not."
        )

        # EVENTUAL DELIVERY, over the real wire: the view do_POST's
        # deliver_pending call produces actually reaches the adapter's
        # transport. Scoped to the LEADER's PRIVATE turn prompt
        # (`payload["user"]`, the same discriminator the first test in this
        # file uses), which only the `start` above can produce — the leader
        # being the dealt current_seat (D-031), read rather than assumed. The
        # public board that follows every committed turn is channel-addressed
        # and carries no "user" key, so a mutation that kept delivering boards
        # while dropping the turn prompt — or that delivered for lobby verbs
        # only, or bailed out once the record went active — leaves this list
        # empty and fails here.
        dealt = postgres.load_by_channel(ch)
        leader = str(dealt.state["seats"][int(dealt.state["current_seat"])])

        def _start_prompts() -> list[dict]:
            return [s for s in sent[baseline:]
                    if s["payload"].get("user") == leader]

        deadline = time.monotonic() + _DELIVER_DELAY_SECONDS + 5.0
        while not _start_prompts() and time.monotonic() < deadline:
            time.sleep(0.05)
        prompts = _start_prompts()
        assert prompts, (
            "do_POST must still call deliver_pending after acking — removing "
            "that call, or narrowing it to the lobby path, must fail THIS "
            "test over the real socket, not just leave it silently green")
        # Presence alone cannot tell a real render from an empty or generic
        # stand-in delivered for the wrong reason. The pile line every fresh
        # turn prompt opens with is the content check: it is real state the
        # test never hand-built, so a stub render or a delivery that fired for
        # a different game/seat cannot satisfy it by accident.
        text = prompts[-1]["payload"]["text"]
        assert "Pile: open" in text, (
            f"the delivered turn prompt must carry the real rendered pile "
            f"line, not a placeholder or the wrong payload; got {text!r}")


def test_do_post_over_a_real_socket_serves_the_interactive_route(postgres) -> None:
    """A button click reaches the game through `App.do_POST`, over a socket.

    The interactive route is declared alongside the slash route and serves
    every button the product renders, but until this test only the slash route
    ever crossed a socket: every other driver of `/slack/interactions` hands a
    pre-built request to `http_api.handle`, which has no caller in `src/` at
    all. So an interaction payload's trip through `do_POST` — the body read
    against a real Content-Length, the mixed-case Slack header names, and
    signature verification over `payload=<urlencoded JSON>` rather than a flat
    form — was unproven (req~dom.dalmuti4.adapter-slack~1).

    Asserts the click's EFFECT, not merely a 200: the game version advances
    and a fresh prompt carrying real rendered state comes back.
    """
    config = _config(postgres.config)
    postgres.config = config
    postgres.upsert_installation("slack", "T_WS", "ref")
    commands.bind_repository(postgres)
    ev = _events()
    ch = "C_SOCKET_INTERACT"

    sent: list[dict] = []
    adapters = {"slack": _adapter(config, sent)}

    with serving(config, postgres, adapters) as (host, port):
        status, _ = _socket_post(host, port, "/slack/commands",
                                 _slash("create great-dalmuti", "U0", ch, next(ev)))
        assert status == 200
        for user in ("U1", "U2", "U3"):
            status, _ = _socket_post(host, port, "/slack/commands",
                                     _slash("join", user, ch, next(ev)))
            assert status == 200
        status, _ = _socket_post(host, port, "/slack/commands",
                                 _slash("start", "U0", ch, next(ev)))
        assert status == 200

        # The leader is the dealt current_seat (D-031) — read, never assumed.
        dealt = postgres.load_by_channel(ch)
        leader = str(dealt.state["seats"][int(dealt.state["current_seat"])])

        def _prompts() -> list[dict]:
            return [s for s in sent
                    if s["payload"].get("user") == leader
                    and "blocks" in s["payload"]]

        deadline = time.monotonic() + 10.0
        while not _prompts() and time.monotonic() < deadline:
            time.sleep(0.05)
        prompts = _prompts()
        assert prompts, (
            "starting the game must deliver a private turn prompt to the "
            "leading seat over the socket path before a click can be tested")

        # Mirrors test_signed_requests_drive_a_playable_prompt_and_button_click's
        # own traversal (actions blocks only, all of their elements) rather than
        # a generic action_id-presence filter, so both tests agree on what
        # counts as a rendered button.
        buttons = [b for blk in prompts[-1]["payload"]["blocks"]
                   if blk["type"] == "actions" for b in blk["elements"]]
        assert buttons, "the turn prompt must render at least one button"

        def _click(button: dict) -> list[dict]:
            """Post one button over the socket; return the prompts it delivered."""
            before = len(sent)
            status, body = _socket_post(
                host, port, "/slack/interactions",
                _interaction(button["action_id"], button.get("value", ""),
                             leader, ch, next(ev)))
            assert status == 200, (
                f"the interactive route must serve a signed click over the "
                f"wire; got {status} with body {body!r}")
            deadline = time.monotonic() + 10.0
            while len(sent) == before and time.monotonic() < deadline:
                time.sleep(0.05)
            return [s for s in sent[before:]
                    if s["payload"].get("user") == leader
                    and "blocks" in s["payload"]]

        # Step one: the picker. A fresh great-dalmuti hand is over the button
        # budget, so this first click is a read-only query verb — it re-renders
        # a narrowed prompt and deliberately commits nothing.
        assert buttons[0]["action_id"].startswith("pick"), (
            f"a fresh great-dalmuti lead is expected to exceed "
            f"MAX_PROMPT_ACTIONS and render a picker; got "
            f"{buttons[0]['action_id']!r}")
        version_before_pick = postgres.load_by_channel(ch).version
        narrowed = _click(buttons[0])
        assert narrowed, "clicking a picker must return a narrowed prompt"
        assert postgres.load_by_channel(ch).version == version_before_pick, (
            "a pick is a read-only query verb — it must re-render without "
            "committing, so the version must NOT move")

        playable = [b for blk in narrowed[-1]["payload"]["blocks"]
                    if blk["type"] == "actions" for b in blk["elements"]]
        plays = [b for b in playable if b["action_id"].startswith("play")]
        assert plays, (
            f"the narrowed prompt must offer directly playable buttons; got "
            f"{[b['action_id'] for b in playable]!r}")

        # Step two: the play. THIS is the mutating click, and the one whose
        # effect proves the payload reached the game rather than being acked
        # and dropped.
        #
        # Note what the play delivers, and to whom. `pacing.notify_turn` sends
        # the private prompt to the seat NOW DUE TO ACT — not to whoever just
        # played — so after the leader plays in a 4-seat game the prompt goes
        # to the next seat due. Filtering for the leader here would match
        # nothing, deterministically.
        before_play = len(sent)
        version_before_play = postgres.load_by_channel(ch).version
        status, body = _socket_post(
            host, port, "/slack/interactions",
            _interaction(plays[0]["action_id"], plays[0].get("value", ""),
                         leader, ch, next(ev)))
        assert status == 200, (
            f"the interactive route must serve a signed play over the wire; "
            f"got {status} with body {body!r}")

        deadline = time.monotonic() + 10.0
        while len(sent) == before_play and time.monotonic() < deadline:
            time.sleep(0.05)

        record = postgres.load_by_channel(ch)
        assert record.version > version_before_play, (
            "the play click must reach the game and commit — a 200 alone "
            "would also be returned by a route that acked and dropped it")

        # Since D-022's auto-pass cascade, the deal picks between two
        # legitimate outcomes: normally the turn advances to another seat;
        # but when NO other seat can beat the play — common here, because
        # this test plays the lowest-numbered rank in the picker, the
        # STRONGEST card in great-dalmuti — the cascade passes them all,
        # the trick closes, and the leader plays again with an OPEN pile.
        # Asserting `next_user != leader` unconditionally made this test
        # flake on exactly the deals the comment below already calls "the
        # common case"; the product was right both ways.
        next_user = list(record.state["seats"])[int(record.state["current_seat"])]
        pile_open = bool((record.state.get("pile") or {}).get("is_open", False))
        if next_user == leader:
            assert pile_open, (
                "the turn may return to the seat that just played ONLY via "
                "the auto-pass cascade closing the trick — a closed pile "
                "with the turn unmoved means the play did not advance the "
                "table")

        # Do NOT filter on "blocks" here. The Slack payload builder attaches
        # that key only `if intent.actions:`, and `render_turn_prompt`'s
        # actions come straight from `enumerate_legal_plays` — so a seat
        # holding nothing that beats the just-played pile gets a real,
        # correctly-addressed prompt with NO blocks key at all. That is not
        # rare: the play this test makes is the lowest-numbered rank in the
        # picker, which in great-dalmuti is the STRONGEST card, so leaving the
        # next seat with no legal reply is the common case. Requiring blocks
        # here made the test fail on 15 of 22 runs.
        # Selected by the prompt's OWN signature, not by position. A player's
        # private messages after a play are not just prompts: a badge the play
        # earned is delivered to its earner as an action-less DM AFTER the
        # prompt views, and the turn can legitimately return to the actor
        # (above), so the actor's own unlock notice can be the LAST message
        # this filter sees. `prompts_after[-1]` then read the badge text and
        # this test failed at 00:00 UTC, when a first play earns The Night
        # Watch — a correct product, a positional selection.
        #
        # "Your turn" is the signature: `presentation._prompt_header` leads
        # every shape of the prompt with it, and its docstring makes that
        # load-bearing because the live harness classifies a DM the same way.
        # Deliberately NOT the pile line — that is what this test asserts two
        # lines down, and selecting on it would make the assertion vacuous.
        addressed = [s for s in sent[before_play:]
                     if s["payload"].get("user") == next_user]
        prompts_after = [s for s in addressed
                         if "Your turn" in s["payload"].get("text", "")]
        assert prompts_after, (
            f"the play must deliver a private prompt to the seat now due to "
            f"act ({next_user}); got recipients "
            f"{[s['payload'].get('user') for s in sent[before_play:]]!r} and "
            f"texts to that seat "
            f"{[s['payload'].get('text', '')[:60] for s in addressed]!r}")
        # And over the real wire, a badge notice is addressed or it is nothing.
        # `chat.postEphemeral` carries `user`; a channel post does not, so an
        # unlock that lost its recipient would show up here as an unaddressed
        # message naming somebody's private lifetime record in the channel.
        leaked = [s for s in sent[before_play:]
                  if "Achievement unlocked" in s["payload"].get("text", "")
                  and not s["payload"].get("user")]
        assert leaked == [], (
            f"an unlock notice is private to its earner; these reached no "
            f"named recipient: {[s['payload'].get('text') for s in leaked]!r}")

        # Content check: `presentation._pile_line` renders "Pile to beat:
        # `N` — N×rank R, played by @x" while the pile this play closed still
        # stands, and the open-pile
        # lead line once a cascade swept the trick. Asserting the form that
        # matches the COMMITTED pile is what proves this render reflects the
        # card this test actually played, rather than a stale prompt or a
        # placeholder. The rank itself is shuffle-dependent, so it is not
        # pinned.
        text = prompts_after[-1]["payload"].get("text", "")
        expected_line = ("Pile: open" if pile_open
                         else "Current Trick (")
        assert expected_line in text, (
            f"the prompt after a play must carry the real pile line "
            f"({expected_line!r}), not a placeholder, a stale render, or an "
            f"ack echoed back; got {text!r}")
