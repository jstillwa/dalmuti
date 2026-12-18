"""A real `App` behind a real socket, shared by every platform's boundary e2e.

Both platform boundary tests need the same thing: the production
`App`/`_DrainableHTTPServer`/`_make_handler` triple listening on an ephemeral
loopback port, and a way to POST bytes at it. Neither of those is
platform-specific — what IS platform-specific is how a body gets authenticated
before it goes on the wire (Slack signs; Mattermost sends a shared token in the
form, or a signature inside a button's `context`), so that stays in each
platform's own file and only the socket mechanics live here.

Extracted from `test_walking_skeleton_e2e.py`, which built it first;
`test_e2e_mattermost_boundary.py` predated the extraction and had grown its own
inline copy of the server construction — a second `_DrainableHTTPServer`, a
second `serve_forever` thread, and a second teardown that got the handler-thread
join subtly different. One harness is what keeps the two platforms provably on
the same wiring rather than merely near it.
"""

from __future__ import annotations

import contextlib
import http.client
import threading
from collections.abc import Callable, Iterator

from dalmuti4.app import App, _DrainableHTTPServer, _make_handler
from dalmuti4.contracts import AppConfig

FORM_HEADERS = {"Content-Type": "application/x-www-form-urlencoded"}
"""The headers a platform posting a plain form body sends.

Slack's own requests carry more (the timestamp and signature headers its
adapter verifies), and those are built by the caller — `slack_request` — rather
than here, so this module never has to know a platform's authentication rule.
"""

JSON_HEADERS = {"Content-Type": "application/json"}
"""The headers Mattermost sends on an interactive-action callback, whose body is
a JSON object rather than a form."""


@contextlib.contextmanager
def serving(config: AppConfig, repository, adapters: dict,
            join_timeout: float = 13.0,
            on_start: Callable[[_DrainableHTTPServer], None] | None = None,
            installations: object | None = None,
            ) -> Iterator[tuple[str, int]]:
    """Run a real `App` behind a real `_DrainableHTTPServer` on an ephemeral port.

    Yields `(host, port)`. The `App` is built the way `build_app` wires one,
    minus the scheduler: `do_POST` never touches it, and starting one here
    would tick against the caller's own game for no reason.

    `installations` is the Slack token seam (`build_app` wires the real one).
    It is passed through to the `App` because the two public install routes are
    served from there; without it they answer 503, which is the honest answer for
    a deployment with no seam and a confusing one for a test.

    `on_start`, if given, is handed the live `_DrainableHTTPServer` right after
    it starts serving. This is an escape hatch, not part of the primary
    contract: the yield is deliberately just `(host, port)`, since a caller
    driving requests over the wire needs nothing else. The one exception is
    `test_do_post_over_a_real_socket_acks_before_a_slow_delivery`'s own
    setup-thread join (see that test), which must join the SAME registry this
    contextmanager's own teardown joins, from INSIDE the `with` block, before
    that test's own delivery-ordering measurement begins.

    Teardown order is load-bearing. Every in-flight HANDLER thread is joined
    before this contextmanager returns, because the `postgres` fixture closes
    the repository's connection pool in its own teardown — a handler still
    running past that point races the close and intermittently fails against a
    closed pool. `join_timeout` must exceed the slowest delivery a caller
    injects; the default covers two views delivered in series with no injected
    delay, and callers that slow their transport pass their own.
    """
    app = App(config=config, repository=repository, scheduler=None,  # type: ignore[arg-type]
              adapters=adapters, installations=installations)  # type: ignore[arg-type]
    server = _DrainableHTTPServer(("127.0.0.1", 0), _make_handler(app))
    server_thread = threading.Thread(target=server.serve_forever, daemon=True)
    server_thread.start()
    if on_start is not None:
        on_start(server)
    try:
        yield server.server_address[0], server.server_address[1]
    finally:
        server.shutdown()
        server.server_close()
        for handler_thread in server.inflight_threads():
            handler_thread.join(timeout=join_timeout)
        server_thread.join(timeout=5)


def socket_post(host: str, port: int, path: str, body: bytes,
                headers: dict[str, str] | None = None) -> tuple[int, bytes]:
    """POST `body` over a real loopback socket; return `(status, body)`.

    `headers` go on the wire VERBATIM, mixed case included — which is the
    point for Slack, whose real requests carry `X-Slack-Signature` and
    `X-Slack-Request-Timestamp` in exactly that casing and only verify because
    `do_POST` lower-cases them on the way in. A test that hands a dict straight
    to `plan`/`handle` never exercises that.
    """
    conn = http.client.HTTPConnection(host, port, timeout=10)
    try:
        conn.request("POST", path, body=body,
                     headers=dict(FORM_HEADERS if headers is None else headers))
        response = conn.getresponse()
        return response.status, response.read()
    finally:
        conn.close()


def socket_get(host: str, port: int, path: str,
               headers: dict[str, str] | None = None,
               ) -> tuple[int, bytes, dict[str, str]]:
    """GET `path` over a real loopback socket; return `(status, body, headers)`.

    The response headers come back too, because the install route's whole
    contract is a `Location` and a `Set-Cookie` — a test that only read the body
    would prove nothing about either.

    No redirect following: `http.client` never follows one, which is what makes
    it the right tool here. A followed 302 would land on Slack's real authorize
    page.
    """
    conn = http.client.HTTPConnection(host, port, timeout=10)
    try:
        conn.request("GET", path, headers=dict(headers or {}))
        response = conn.getresponse()
        return (response.status, response.read(),
                {k.lower(): v for k, v in response.getheaders()})
    finally:
        conn.close()
