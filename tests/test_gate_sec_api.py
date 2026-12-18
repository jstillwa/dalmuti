"""Gate for sec.api.

Verify method: route inventory and rate limiting.
Drives http_api.handle directly: an undeclared path is refused before any game
state, every non-health route runs authentication first, the one health route
is exempt, an oversized body is refused before parsing, and a workspace over its
per-minute burst is shed with a retry-after response.

# oft: test -> req~sec.api~1
"""

from __future__ import annotations

import email
import io
import json
import sys
from pathlib import Path

import pytest

from dalmuti4 import commands
from dalmuti4.contracts import InboundRequest
from dalmuti4.http_api import (
    HEALTH_PATH,
    MAX_BODY_BYTES,
    RATE_LIMIT_PER_WORKSPACE_PER_MINUTE,
    declared_routes,
    handle,
    rate_limited,
)

sys.path.insert(0, str(Path(__file__).resolve().parent / "support"))
from http_support import build_config, slack_adapter, slack_request, slash_body  # noqa: E402


def test_only_declared_routes_respond(monkeypatch: pytest.MonkeyPatch) -> None:
    """A path absent from the declared route inventory returns 404.

    Deny-by-default: the refusal happens in handle before any adapter is looked
    up or any game state is read — a route that is not explicitly declared is
    never served. Discriminating: commands.route is monkeypatched to record any
    call, so a future refactor that dispatches before the 404 check fails this
    test rather than silently rotting the gate.
    """
    config = build_config()
    adapters = {"slack": slack_adapter()}
    route_calls: list[object] = []
    monkeypatch.setattr(commands, "route", lambda command: route_calls.append(command))
    # A validly-signed request would sail through auth on a real route; here the
    # path is undeclared, so it is refused 404 regardless.
    request = slack_request(slash_body())
    response = handle(request, config, adapters, "POST", "/definitely/not/declared")
    assert response.status == 404
    assert route_calls == [], "commands.route must never be called for an undeclared route"

    # And the unauthenticated inventory is EXACTLY these three paths, by name.
    # An explicit set rather than a count or a "health only" assertion: the two
    # Slack install routes authenticate nobody by design (a workspace that has
    # not installed yet has no credential to present), so the property that has
    # to hold is not "one exemption" but "no fourth path". Adding one is a
    # review decision, which is what editing this literal makes it.
    routes = declared_routes()
    assert any(r.path == HEALTH_PATH and r.authenticated is False for r in routes)
    unauthenticated = [r for r in routes if not r.authenticated]
    assert {r.path for r in unauthenticated} == {
        HEALTH_PATH, "/slack/install", "/slack/oauth_redirect"}
    assert [r.path for r in unauthenticated if not r.public] == [HEALTH_PATH], (
        "health is the only unauthenticated route that is not also PUBLIC: "
        "`public` names the routes a caller with no credentials at all can "
        "reach, and those are admitted by their own IP-keyed rate limit")
    for route in unauthenticated:
        if route.path != HEALTH_PATH:
            assert route.public is True, (
                f"{route.path} authenticates nobody, so it must declare itself "
                f"public rather than slip in as an unflagged exemption")


def test_every_non_public_route_requires_authentication(
        monkeypatch: pytest.MonkeyPatch) -> None:
    """Every route that is not declared `public` rejects a request that fails
    verification with 401, before any game state is read (deny-by-default auth
    middleware).

    The filter is on `authenticated`, the field that means exactly this, and the
    set of routes that do NOT authenticate is pinned by the test above — health,
    plus the two Slack install routes, which hold no credential to present by
    design and are admitted by their own IP-keyed rate limit instead.

    Discriminating: commands.route is monkeypatched to record any call, so a
    future refactor that dispatches before the auth check fails this test rather
    than silently rotting the gate.
    """
    config = build_config()
    adapters = {"slack": slack_adapter()}
    route_calls: list[object] = []
    monkeypatch.setattr(commands, "route", lambda command: route_calls.append(command))
    # A request whose signature does not verify.
    forged = slack_request(slash_body(), signature="v0=not-a-valid-signature")
    checked = 0
    for route in declared_routes():
        if not route.authenticated:
            continue
        response = handle(forged, config, adapters, route.method, route.path)
        assert response.status == 401, f"{route.path} served an unauthenticated request"
        checked += 1
    assert checked == 4, (
        f"only 4 routes authenticate and all 4 were expected: the two Slack "
        f"webhooks and the two Mattermost ones; got {checked}")
    assert route_calls == [], "commands.route must never be called after failed verification"


def test_health_route_is_exempt_from_authentication() -> None:
    """The health route answers 200 with no signature at all — the single
    documented exemption.
    """
    config = build_config()
    unsigned = InboundRequest(platform="", headers={}, body=b"", received_at="0")
    response = handle(unsigned, config, {"slack": slack_adapter()}, "GET", HEALTH_PATH)
    assert response.status == 200
    payload = json.loads(response.body)
    assert payload["status"] == "live"


def test_oversized_body_is_refused_before_parsing() -> None:
    """A body over the cap is refused 413 before any parsing or verification."""
    config = build_config()
    adapters = {"slack": slack_adapter()}
    oversized = slack_request(b"x" * (MAX_BODY_BYTES + 1))
    response = handle(oversized, config, adapters, "POST", "/slack/commands")
    assert response.status == 413


class _RecordingRfile:
    """A fake socket-file: records every `n` requested of read(n) and returns
    up to that many bytes of its backing buffer, like a real socket would."""

    def __init__(self, data: bytes) -> None:
        self._data = data
        self.requested: list[int] = []

    def read(self, n: int) -> bytes:
        self.requested.append(n)
        return self._data[:n]


def test_do_post_bounds_socket_read_before_returning_413() -> None:
    """A huge, attacker-controlled Content-Length must never make do_POST ask
    the socket for more than MAX_BODY_BYTES + 1 bytes.

    This drives dalmuti4.app's real `do_POST` (not just http_api.handle)
    because the DoS this guards against is in the socket read itself: reading
    `length` bytes verbatim, unauthenticated and uncapped, is what let an
    attacker force an arbitrarily large allocation before any auth check ran.
    Bounding the read to the cap+1 preserves the existing 413 on overflow.
    """
    from dalmuti4.app import App, _make_handler

    app = App(config=build_config(), repository=None, scheduler=None, adapters={})
    handler_cls = _make_handler(app)
    handler = handler_cls.__new__(handler_cls)

    huge_content_length = MAX_BODY_BYTES * 1000
    # Real socket data is capped at cap+1 regardless of the claimed length —
    # matches what a bounded do_POST should actually request.
    rfile = _RecordingRfile(b"x" * (MAX_BODY_BYTES + 1))
    handler.rfile = rfile
    handler.headers = email.message_from_string(
        f"Content-Length: {huge_content_length}\r\n\r\n"
    )
    handler.path = "/slack/commands"
    handler.wfile = io.BytesIO()
    sent_status: list[int] = []
    handler.send_response = lambda status, *a, **k: sent_status.append(status)
    handler.send_header = lambda *a, **k: None
    handler.end_headers = lambda: None

    handler.do_POST()

    assert rfile.requested, "do_POST never read the body"
    assert all(n <= MAX_BODY_BYTES + 1 for n in rfile.requested), (
        f"do_POST requested up to {max(rfile.requested)} bytes, "
        f"more than the cap+1 of {MAX_BODY_BYTES + 1}"
    )
    assert sent_status == [413]


def test_do_post_answers_400_on_an_unparseable_content_length() -> None:
    """A malformed Content-Length is admission input, not a handler fault:
    the real `do_POST` answers a controlled 400 before routing, auth or the
    broad 500 catch — an unauthenticated client must not be able to mint 5xx
    and ingress error noise with a one-header request (external review v63,
    codex finding 1)."""
    from dalmuti4.app import App, _make_handler

    app = App(config=build_config(), repository=None, scheduler=None, adapters={})
    handler_cls = _make_handler(app)
    handler = handler_cls.__new__(handler_cls)

    rfile = _RecordingRfile(b"")
    handler.rfile = rfile
    handler.headers = email.message_from_string(
        "Content-Length: eleven\r\n\r\n"
    )
    handler.path = "/slack/commands"
    handler.wfile = io.BytesIO()
    sent_status: list[int] = []
    handler.send_response = lambda status, *a, **k: sent_status.append(status)
    handler.send_header = lambda *a, **k: None
    handler.end_headers = lambda *c: None

    handler.do_POST()

    assert sent_status == [400], (
        f"an unparseable length is a 400 admission outcome, got {sent_status}")
    assert rfile.requested == [], "nothing is read off the socket for garbage"


def test_burst_beyond_threshold_is_shed() -> None:
    """Inbound requests above the per-workspace rate get a retry-after
    response rather than degrading every game.
    """
    workspace = "T_burst_isolated"
    now = "1000000"  # a fixed epoch so every call falls in the same window
    # The window admits exactly the configured ceiling.
    for _ in range(RATE_LIMIT_PER_WORKSPACE_PER_MINUTE):
        assert rate_limited(workspace, now) is False
    # The next request in the same window is shed.
    assert rate_limited(workspace, now) is True

    # End to end: an authenticated request from that exhausted workspace is shed
    # with 429 + Retry-After, before the repository is ever touched.
    request = slack_request(slash_body(team_id=workspace), received_at=now)
    response = handle(request, build_config(), {"slack": slack_adapter()},
                      "POST", "/slack/commands")
    assert response.status == 429
    assert response.headers.get("Retry-After")


def test_the_rate_limiter_does_not_retain_every_key_it_has_ever_seen() -> None:
    """Old windows are pruned, so the limiter's memory is bounded.

    `_RATE_STATE` is keyed by workspace id and lived for the life of the
    process, so a long-running deployment accumulated one entry per distinct
    key forever. Counting is per fixed window, so an entry from an earlier
    window can never affect a later decision and has nothing to protect.
    """
    from dalmuti4 import http_api

    http_api._RATE_STATE.clear()
    for n in range(50):
        http_api.rate_limited(f"W{n}", "0")          # window 0
    assert len(http_api._RATE_STATE) == 50

    http_api.rate_limited("W-later", str(http_api._RATE_WINDOW_SECONDS * 5))
    assert len(http_api._RATE_STATE) == 1, (
        f"entries from a closed window must be pruned, kept "
        f"{sorted(http_api._RATE_STATE)!r}")
    assert "W-later" in http_api._RATE_STATE

    # Pruning must not break counting WITHIN the live window.
    for _ in range(http_api.RATE_LIMIT_PER_WORKSPACE_PER_MINUTE):
        http_api.rate_limited("W-later", str(http_api._RATE_WINDOW_SECONDS * 5))
    assert http_api.rate_limited(
        "W-later", str(http_api._RATE_WINDOW_SECONDS * 5)) is True


def test_the_rate_limiter_counts_exactly_under_concurrent_threads() -> None:
    """The limit must bind under the threaded server exactly as it does
    serially.

    `app.serve` runs `ThreadingHTTPServer`, so `rate_limited` races with
    itself: the unlocked check-then-act lost concurrent increments — an
    undercount is a limiter BYPASS, the opposite of shedding — and the
    cleanup sweep iterating `_RATE_STATE` while another thread inserted a
    fresh workspace raised RuntimeError mid-request. Hammers one workspace
    from many threads while churning other keys across window boundaries;
    every request must be counted exactly once and nothing may raise.
    """
    import threading

    from dalmuti4 import http_api

    http_api._RATE_STATE.clear()
    limit = http_api.RATE_LIMIT_PER_WORKSPACE_PER_MINUTE
    per_thread, threads = limit // 4, 8   # 2x the limit in total
    now = str(http_api._RATE_WINDOW_SECONDS * 9)
    # Stale entries from a CLOSED window: every hammer call that sees one
    # runs the cleanup sweep, so the sweep's iteration races the fresh-key
    # inserts below. (All hammer calls share one `now` — an OLDER `now` would
    # not do: the sweep prunes by `stored != window`, so a caller from a past
    # window would delete the shared key and reset the very count under test.)
    for i in range(64):
        http_api._RATE_STATE[f"W-stale-{i}"] = (8, 1)
    shed = []
    errors = []

    def hammer(worker: int) -> None:
        try:
            for i in range(per_thread):
                # A fresh per-worker key per call, so dict inserts race any
                # concurrently running cleanup sweep.
                http_api.rate_limited(f"W-churn-{worker}-{i}", now)
                if http_api.rate_limited("W-shared", now):
                    shed.append(1)
        except Exception as exc:  # noqa: BLE001 - the assertion IS "never raises"
            errors.append(exc)

    pool = [threading.Thread(target=hammer, args=(w,)) for w in range(threads)]
    for t in pool:
        t.start()
    for t in pool:
        t.join()

    assert not errors, f"rate_limited raised under concurrency: {errors!r}"
    _, stored_count = http_api._RATE_STATE["W-shared"]
    assert stored_count == per_thread * threads, (
        f"every concurrent request must be counted exactly once; "
        f"{per_thread * threads} sent, {stored_count} counted — an undercount "
        f"is a limiter bypass")
    assert len(shed) == per_thread * threads - limit, (
        "everything beyond the limit must be shed")
    http_api._RATE_STATE.clear()
