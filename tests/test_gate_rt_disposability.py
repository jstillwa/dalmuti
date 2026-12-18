"""Gate for rt.disposability.

Verify method: boot_check plus listener assertions.

# oft: test -> req~rt.disposability~1
"""

from __future__ import annotations

import signal
import sys
import time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent / "support"))
from boot_check import free_port, spawn_app, wait_for_health  # noqa: E402

from dalmuti4.app import REQUEST_TOTAL_DEADLINE_SECONDS  # noqa: E402


def test_sigterm_stops_accepting_then_drains_then_exits_zero(app_config) -> None:
    """SIGTERM closes the listener, drains in-flight work, and exits 0.

    req~rt.disposability~1 owns these as three separate clauses, none dischargeable
    by another — so this asserts the listener REFUSES new connections after the
    signal, that a request ALREADY in flight when the signal arrives still
    finishes rather than being dropped (`_drain`, which joins the handler
    threads `_DrainableHTTPServer` registers, against the drain window), and
    only then that the process exits 0 — not merely that the process eventually
    exits 0.

    The clause (b) wait deliberately does NOT live in `server_close()`:
    `ThreadingMixIn`'s join there is untimed, so relying on it would discharge
    clause (b) with an unbounded wait ahead of the window. See
    `test_drain_overrun_exits_zero_within_the_window` for the other half of that
    property.
    """
    import socket

    port = free_port()
    proc = spawn_app({"DATABASE_URL": app_config.database_url, "PORT": str(port),
                      "ENABLED_PLATFORMS": "slack",
                      "SLACK_SIGNING_SECRET": "s", "SLACK_BOT_TOKEN": "t"})
    inflight: socket.socket | None = None
    try:
        health = wait_for_health(port)
        assert health["status"] == "live"

        # Put a real request in flight BEFORE the signal: open a connection to
        # a declared route and send its headers plus PART of its declared
        # body, holding the rest back. app.py's do_POST always reads the full
        # Content-Length before it even looks at the route, so the server's
        # handler thread is now parked inside rfile.read() waiting for the
        # remaining bytes — a genuine in-flight worker, not a test-only hook.
        body = b"payload=" + b"x" * 24
        split = len(body) - 6
        inflight = socket.create_connection(("127.0.0.1", port), timeout=5)
        inflight.sendall(
            b"POST /slack/commands HTTP/1.1\r\n"
            b"Host: 127.0.0.1\r\n"
            b"Content-Length: " + str(len(body)).encode() + b"\r\n"
            b"Connection: close\r\n\r\n" + body[:split])
        time.sleep(0.5)  # let the server accept the connection and spawn the
                          # handler thread, which is now blocked mid-read

        proc.send_signal(signal.SIGTERM)

        # Clause 1 — stops accepting. Poll briefly: the signal is asynchronous,
        # so a connection may still succeed for a few milliseconds after send.
        deadline = time.time() + 10
        refused = False
        while time.time() < deadline:
            try:
                with socket.create_connection(("127.0.0.1", port), timeout=0.5):
                    pass
            except OSError:
                refused = True
                break
            time.sleep(0.05)
        assert refused, (
            "after SIGTERM the listener must stop accepting new connections")

        # Clause 2 — drains in-flight work. `inflight`'s handler thread is
        # still parked mid-read at this point (proven by Clause 1 succeeding
        # while we have deliberately not yet completed the body): release the
        # rest of the body now and prove the response comes back whole,
        # rather than the connection being reset/dropped by shutdown.
        inflight.sendall(body[split:])
        response = b""
        while True:
            chunk = inflight.recv(4096)
            if not chunk:
                break
            response += chunk
        assert response.endswith(b"unauthorized"), (
            "a request already in flight when SIGTERM arrives must still be "
            f"answered in full during the drain window, got {response!r}")

        # Clause 3 — exits zero.
        assert proc.wait(timeout=15) == 0, "clean SIGTERM shutdown must exit 0"
    finally:
        if inflight is not None:
            inflight.close()
        if proc.poll() is None:
            proc.kill()


def test_startup_reaches_health_within_the_window(app_config) -> None:
    """The process answers health within the startup deadline."""
    port = free_port()
    proc = spawn_app({"DATABASE_URL": app_config.database_url, "PORT": str(port),
                      "ENABLED_PLATFORMS": "slack",
                      "SLACK_SIGNING_SECRET": "s", "SLACK_BOT_TOKEN": "t"})
    try:
        health = wait_for_health(port, deadline_seconds=10.0)
        assert "ready" in health
    finally:
        proc.send_signal(signal.SIGTERM)
        try:
            proc.wait(timeout=15)
        except Exception:
            proc.kill()


def test_drain_overrun_exits_zero_within_the_window(app_config) -> None:
    """A request that never finishes cannot hang shutdown past the window.

    req~rt.disposability~1's "drain overrun" obstacle: "If
    in-flight requests do not finish within the drain window, then the system
    shall log the abandoned request count and exit anyway, rather than hang
    until the platform SIGKILLs it."

    This drives the REAL shutdown path for that, unlike its sibling
    `test_drain_overrun_force_exits_and_logs`, which calls `_drain` directly
    with a synthetic thread and so cannot see anything the production path does
    BEFORE `_drain` — which is where the hang used to live, in
    `server_close()`'s untimed join. Here the wedged worker is a genuine HTTP
    handler thread, reached through the real socket: it declares a
    Content-Length and never sends the body, and `do_POST` reads the declared
    length before it even looks at the route, so the handler parks in
    `rfile.read()` and never returns on its own.
    """
    import json
    import socket

    from dalmuti4.app import DRAIN_TIMEOUT_SECONDS

    port = free_port()
    proc = spawn_app({"DATABASE_URL": app_config.database_url, "PORT": str(port),
                      "ENABLED_PLATFORMS": "slack",
                      "SLACK_SIGNING_SECRET": "s", "SLACK_BOT_TOKEN": "t"})
    wedged: socket.socket | None = None
    try:
        health = wait_for_health(port)
        assert health["status"] == "live"

        wedged = socket.create_connection(("127.0.0.1", port), timeout=5)
        wedged.sendall(
            b"POST /slack/commands HTTP/1.1\r\n"
            b"Host: 127.0.0.1\r\n"
            b"Content-Length: 32\r\n"
            b"Connection: close\r\n\r\n")
        time.sleep(0.5)  # let the server accept and park the handler mid-read

        started = time.monotonic()
        proc.send_signal(signal.SIGTERM)
        # Generous relative to the window, so a FAILURE here means "did not
        # exit on its own", never "was a little slow".
        status = proc.wait(timeout=DRAIN_TIMEOUT_SECONDS + 30.0)
        elapsed = time.monotonic() - started
        logs = proc.stdout.read() if proc.stdout is not None else ""
    finally:
        if wedged is not None:
            wedged.close()
        if proc.poll() is None:
            proc.kill()

    assert status == 0, (
        "drain overrun must still exit 0, not die by signal or error; "
        f"got {status}")
    assert elapsed < DRAIN_TIMEOUT_SECONDS + 10.0, (
        "a wedged request must not hold shutdown open past the drain window; "
        f"exit took {elapsed:.1f}s against a {DRAIN_TIMEOUT_SECONDS}s window")
    # And the window was really honoured rather than the worker being dropped
    # on the spot — clause (b) still grants in-flight work its time.
    assert elapsed >= DRAIN_TIMEOUT_SECONDS / 2, (
        "an in-flight request must get the drain window before being "
        f"abandoned; exit took only {elapsed:.1f}s")

    abandoned = [json.loads(line) for line in logs.splitlines()
                 if '"shutdown.abandoned_worker"' in line]
    assert abandoned, (
        f"drain overrun must log the abandoned request count; logs were {logs!r}")
    assert abandoned[0]["count"] >= 1, (
        f"the abandoned log line must carry a count, got {abandoned[0]!r}")


def test_drain_overrun_force_exits_and_logs() -> None:
    """The drain helper reports False (force-exit) when a non-daemon worker
    outlives the window, rather than hanging until SIGKILL.

    Unit-level companion to `test_drain_overrun_exits_zero_within_the_window`:
    it pins `_drain`'s own contract in isolation, including the
    `threading.enumerate()` arm that catches a NON-daemon straggler (HTTP
    handlers arrive via the server registry instead). It cannot stand in for the
    subprocess test, which is what proves the production path reaches `_drain`
    at all within the window."""
    import threading
    from dalmuti4 import app as app_module

    stop = threading.Event()
    worker = threading.Thread(target=stop.wait, name="slow-worker", daemon=False)
    worker.start()

    class _FakeScheduler:
        def stop(self, timeout: float) -> bool:
            return True

    class _FakeRepo:
        def close(self) -> None:
            pass

    fake_app = app_module.App(config=None, repository=_FakeRepo(),  # type: ignore[arg-type]
                              scheduler=_FakeScheduler(), adapters={})
    try:
        drained = app_module._drain(fake_app, timeout_seconds=0.2)
        assert drained is False, "an overrunning non-daemon worker forces exit"
    finally:
        stop.set()
        worker.join()


class _RecordingScheduler:
    """A scheduler whose in-flight tick consumes every second it is granted.

    Stands in for the real worst case `_drain` has to survive: a tick delivering
    views against a hung endpoint, which `adapters/slack.py`'s 5s-per-call
    ceiling lets run the full 10-second window on its own. Records each budget it
    was handed so a test can assert the ORDER the window was spent in."""

    def __init__(self) -> None:
        self.budgets: list[float] = []

    def stop(self, timeout_seconds: float) -> bool:
        self.budgets.append(timeout_seconds)
        time.sleep(timeout_seconds)
        return True


class _StubServer:
    """Just the in-flight registry surface `_drain` reads off `app.server`."""

    def __init__(self, threads: tuple) -> None:
        self._threads = threads

    def inflight_threads(self) -> tuple:
        return self._threads


def _fake_app(scheduler: object, server: object = None):
    """An App carrying only what `_drain` touches."""
    from dalmuti4 import app as app_module

    class _FakeRepo:
        def close(self) -> None:
            pass

    return app_module.App(config=None, repository=_FakeRepo(),  # type: ignore[arg-type]
                          scheduler=scheduler, adapters={},  # type: ignore[arg-type]
                          server=server)  # type: ignore[arg-type]


def test_drain_funds_inflight_requests_before_the_scheduler() -> None:
    """A slow scheduler tick must not spend the window clause (b) owes requests.

    `Scheduler.stop` joins for the whole timeout it is handed, so granting it the
    budget first lets one slow tick reduce every in-flight request's window to
    zero — abandoning requests that would have finished comfortably. The spec's
    window belongs to in-flight REQUESTS (req~rt.disposability~1's clauses (a)
    and (b)), so `_drain`
    signals the scheduler with a zero wait, joins the handlers, and only then
    gives the scheduler the remainder. Signalling first still matters: until the
    stop event is set the tick loop may begin more work.
    """
    import threading
    from dalmuti4 import app as app_module

    # `_drain` also joins any non-daemon thread it finds via
    # threading.enumerate(). One left running by an unrelated test would be
    # abandoned here and short-circuit the drain before the scheduler is funded,
    # masking the last assertion below. State that as a precondition so the
    # failure would be diagnosable rather than a mystery flake.
    strays = [t.name for t in threading.enumerate()
              if t is not threading.current_thread() and not t.daemon]
    if strays:
        # Order-dependent by nature: this test counts the non-daemon threads
        # `_drain` has to join, so a thread some EARLIER test in the session
        # leaked is indistinguishable from one this test created. That is a
        # fault in the leaking test, not here, and failing would point the
        # reader at the wrong file -- so it skips, naming the strays.
        pytest.skip(
            f"a non-daemon thread from an earlier test is still alive, so "
            f"this test cannot attribute the threads _drain joins: {strays}")

    scheduler = _RecordingScheduler()
    worker = threading.Thread(target=time.sleep, args=(0.2,),
                              name="request-worker", daemon=True)
    worker.start()

    app_module._drain(_fake_app(scheduler, _StubServer((worker,))),
                      timeout_seconds=1.0)

    # The discriminating assertion. Under the wrong ordering `budgets` is
    # [1.0] — the scheduler took the lot and the handler was joined with
    # nothing left. Recorded before any join, so no unrelated thread can
    # perturb it.
    assert scheduler.budgets[0] == 0.0, (
        "the scheduler must be SIGNALLED before the handler joins and funded "
        f"only after them; it was handed {scheduler.budgets[0]}s up front")
    assert not worker.is_alive(), (
        "the in-flight request should have been joined to completion inside "
        "the window")
    assert len(scheduler.budgets) == 2 and scheduler.budgets[1] > 0.0, (
        "the scheduler must still get the REMAINDER of the window to finish an "
        f"in-flight tick in, got budgets {scheduler.budgets}")


_DRAIN_SIGNING_SECRET = "drain-ordering-secret"
"""Signing secret for the drain-ordering test's App. The request has to VERIFY
to reach a command, and a command is what produces the outbound view the handler
parks in — an unsigned POST is answered `unauthorized` and finishes at once,
leaving nothing in flight for `_drain` to fund."""

_DRAIN_TEAM = "T_DRAIN"


def _build_app_for_drain(app_config, repository, scheduler, http_post):
    """A real `App`, wired the way `test_walking_skeleton_e2e` wires one.

    Same shape as that file's real-socket test: the production `AppConfig` with
    Slack enabled, the REAL repository, and a real `SlackAdapter` whose only
    fake is the outbound transport. The scheduler is the caller's, because
    `_drain` reaches the scheduler through `App.scheduler.stop` and the test's
    whole subject is the ORDER those calls arrive in — a real
    `pacing.Scheduler` here would also tick against this test's own game.
    """
    from dataclasses import replace

    from dalmuti4 import commands
    from dalmuti4.adapters.slack import SlackAdapter, SlackCredentials
    from dalmuti4.app import App

    config = replace(app_config, enabled_platforms=("slack",),
                     slack_signing_secret=_DRAIN_SIGNING_SECRET,
                     slack_bot_token="xoxb-test", deterministic_seed=None)
    repository.config = config
    repository.upsert_installation("slack", _DRAIN_TEAM, "ref")
    # `http_api.plan` resolves the installation through the module-bound
    # repository, not through `App.repository`, so binding is not optional.
    commands.bind_repository(repository)
    adapters = {"slack": SlackAdapter(
        SlackCredentials(_DRAIN_SIGNING_SECRET, "xoxb-test"), config,
        http_post=http_post)}
    return App(config=config, repository=repository, scheduler=scheduler,
               adapters=adapters)


def test_drain_funds_a_real_inflight_socket_request_before_the_scheduler(
        postgres) -> None:
    """`_drain` funds a real in-flight HTTP request before the scheduler.

    The in-process ordering test drives a hand-written double: no socket, no
    `_DrainableHTTPServer`. The socket and subprocess tests use the real server
    but prove only that the drain WINDOW is honoured -- neither can see who got
    the budget first. This one uses the real server AND observes the order, by
    recording from inside a genuinely in-flight handler and again from the
    scheduler's stop, then comparing them.

    Ordering matters because a request already accepted is a promise to a
    client; the scheduler's next tick is not. The in-flight work parked here is
    the OUTBOUND view delivery `do_POST` performs after flushing the ack, which
    is the half of a request that survives the ack -- drop it and the player
    never sees the board their command produced.

    Only the FUNDED `scheduler.stop` is recorded, not the zero-wait one
    `_drain` opens with. That is the distinction under test: `_drain` SIGNALS
    the scheduler up front (so the tick loop starts no new work) and JOINS it
    for real only with what survives the handler joins. Swapping the two calls
    reverses the recorded list.
    """
    import http.client
    import threading

    from dalmuti4 import app as app_module
    from dalmuti4.app import _DrainableHTTPServer, _make_handler
    from http_support import slack_request, slash_body

    # Same precondition as the in-process ordering test: `_drain` joins every
    # non-daemon thread it can see, so one leaked by an earlier test would eat
    # this test's window and be reported abandoned -- which short-circuits
    # `_drain` before the scheduler is ever funded.
    strays = [t.name for t in threading.enumerate()
              if t is not threading.current_thread() and not t.daemon]
    if strays:
        pytest.skip(
            f"a non-daemon thread from an earlier test is still alive, so "
            f"this test cannot attribute the threads _drain joins: {strays}")

    observed: list[str] = []
    handler_entered = threading.Event()
    release_handler = threading.Event()

    def _parking_post(url: str, token: str, payload: dict) -> dict:
        # The park: a handler thread stopped inside the real outbound delivery,
        # registered in `_DrainableHTTPServer`'s in-flight registry, which is
        # exactly what `_drain` reads. Guarded so only the FIRST view parks: a
        # command that delivered two would otherwise record two finishes.
        if not handler_entered.is_set():
            handler_entered.set()
            release_handler.wait(timeout=10)
            observed.append("handler-finished")
        return {"ok": True, "ts": "1.1"}

    class _OrderRecordingScheduler:
        """Records the moment the scheduler is FUNDED, not merely signalled."""

        def stop(self, timeout_seconds: float) -> bool:
            if timeout_seconds > 0.0:
                observed.append("scheduler-stopped")
            return True

    app = _build_app_for_drain(postgres.config, postgres,
                               _OrderRecordingScheduler(), _parking_post)

    server = _DrainableHTTPServer(("127.0.0.1", 0), _make_handler(app))
    app.server = server
    host, port = server.server_address[0], server.server_address[1]
    # Started before the try, so the finally's `shutdown()` always has a running
    # `serve_forever` to interrupt -- it waits on an event only that loop sets.
    server_thread = threading.Thread(target=server.serve_forever, daemon=True)
    server_thread.start()

    def _post_a_signed_command(text: str, user: str) -> int:
        signed = slack_request(
            slash_body(text=text, user_id=user, channel_id="C_DRAIN",
                       team_id=_DRAIN_TEAM, trigger_id=f"trig-{user}"),
            secret=_DRAIN_SIGNING_SECRET)
        conn = http.client.HTTPConnection(host, port, timeout=15)
        try:
            conn.request("POST", "/slack/commands", body=signed.body,
                         headers=signed.headers)
            response = conn.getresponse()
            response.read()
            return response.status
        finally:
            conn.close()

    def _fire_request() -> None:
        # `join` is the measured request because it DELIVERS: `route` appends a
        # public board to a committed lobby turn, and that outbound view is the
        # work still in flight after the ack has been flushed. `create` commits
        # the lobby but delivers nothing, so it would park nowhere.
        _post_a_signed_command("join", "U_JOINER")

    def _release_once_the_drain_has_begun() -> None:
        # Release the parked handler only AFTER `_drain` has started, so the
        # order in `observed` reflects what `_drain` FUNDED first rather than
        # what happened to finish first. Under the swapped ordering the
        # scheduler is funded within microseconds of `_drain` being entered,
        # far inside this delay.
        time.sleep(0.2)
        release_handler.set()

    # Every thread this test starts is daemon, so none of them can appear to
    # `_drain` as a straggler to join -- the only thread it must wait on is the
    # handler, which reaches it through the server's registry. `_drain` itself
    # runs on THIS thread, as it does in production: run from a helper thread it
    # would find the non-daemon MainThread via `threading.enumerate()` and try to
    # join the test out of existence.
    client = threading.Thread(target=_fire_request, daemon=True)
    releaser = threading.Thread(target=_release_once_the_drain_has_begun,
                                daemon=True)
    try:
        # Setup, over the same socket, so the lobby the measured `join` needs
        # exists. Its handler is joined before anything is measured, leaving the
        # parked one as the only thread in the server's in-flight registry when
        # `_drain` reads it.
        assert _post_a_signed_command("create great-dalmuti", "U_HOST") == 200, (
            "setup: the lobby the measured request joins was never created")
        for setup_thread in server.inflight_threads():
            setup_thread.join(timeout=15)

        client.start()
        assert handler_entered.wait(timeout=15), (
            "the request never reached the outbound delivery, so nothing was "
            "in flight for the drain to fund")
        releaser.start()
        drained = app_module._drain(app, timeout_seconds=10.0)
    finally:
        release_handler.set()  # never leave a handler parked on the way out
        server.shutdown()
        server.server_close()
        for thread in (client, releaser, server_thread):
            if thread.is_alive():
                thread.join(timeout=15)

    assert drained, (
        "the drain reported an abandoned worker, so it never reached the "
        f"scheduler at all; observed {observed}")
    assert observed == ["handler-finished", "scheduler-stopped"], (
        f"_drain funded the scheduler before the in-flight request: "
        f"{observed}. A request already accepted is a promise to a client; "
        f"the scheduler's next tick is not.")


def test_a_handler_thread_that_never_starts_cannot_break_exit_zero(
        monkeypatch) -> None:
    """A failed `thread.start()` must not leave a corpse in the registry.

    `process_request` registers before starting, which is what makes the
    registration race-free against `_drain`. The cost is a failure mode: when the
    OS refuses a thread, `start()` raises, `socketserver` SWALLOWS it
    (`_handle_request_noblock` calls `handle_error` and keeps serving), and an
    unstarted thread would be left registered. `Thread.join` then raises
    "cannot join thread before it is started" out of `serve`'s finally clause, so
    `shutdown.complete` is never logged and the process exits NON-ZERO — a
    clause (c) violation produced by the fix for clause (b).

    Asserts both halves: the registry is left clean, and `_drain` survives.
    """
    import threading
    from dalmuti4 import app as app_module

    class _RefusingServer(app_module._DrainableHTTPServer):
        """Refuses to start threads, the way a thread-exhausted OS does."""

        def __init__(self) -> None:  # no socket: nothing here binds a port
            self._inflight = set()
            self._inflight_lock = threading.Lock()
            self._admission = threading.BoundedSemaphore(
                app_module.MAX_CONCURRENT_HANDLERS)

    server = _RefusingServer()

    def _refuse(self: threading.Thread) -> None:
        raise RuntimeError("can't start new thread")

    # monkeypatch (not a manual try/finally) so Thread.start is restored even if
    # an assertion below fails — leaving it patched would break every later test.
    monkeypatch.setattr(threading.Thread, "start", _refuse)
    with pytest.raises(RuntimeError, match="can't start new thread"):
        server.process_request(object(), ("127.0.0.1", 0))
    monkeypatch.undo()

    assert server.inflight_threads() == (), (
        "a thread that never started must not stay registered as in-flight, "
        f"got {server.inflight_threads()!r}")

    # And the consequence that matters: the drain RETURNS rather than raising out
    # of serve()'s finally clause and taking the exit status with it. Asserting
    # "does not raise" rather than a return value, so no unrelated non-daemon
    # thread in the test process can turn this into a false failure.
    try:
        app_module._drain(_fake_app(_RecordingScheduler(), server),
                          timeout_seconds=0.1)
    except RuntimeError as exc:
        pytest.fail(
            "an unstarted thread left registered made _drain raise out of "
            f"serve()'s finally clause, which exits non-zero: {exc}")


def _local_server(monkeypatch, *, read_timeout: float, cap: int,
                  total_deadline: float = REQUEST_TOTAL_DEADLINE_SECONDS):
    """The REAL server boundary in-process, with short admission constants.

    `_make_handler` and `_DrainableHTTPServer` read the module constants at
    construction time, so patching them first yields the production wiring
    (timeout on the connection, watchdog on the request, semaphore on
    admission) at test-scale values. The stand-in app is never reached: the
    pins exercise paths that end before `plan()` runs."""
    import threading as _threading
    from types import SimpleNamespace

    from dalmuti4 import app as app_module

    monkeypatch.setattr(app_module, "REQUEST_READ_TIMEOUT_SECONDS", read_timeout)
    monkeypatch.setattr(app_module, "REQUEST_TOTAL_DEADLINE_SECONDS",
                        total_deadline)
    monkeypatch.setattr(app_module, "MAX_CONCURRENT_HANDLERS", cap)
    server = app_module._DrainableHTTPServer(
        ("127.0.0.1", 0), app_module._make_handler(SimpleNamespace()))
    thread = _threading.Thread(target=server.serve_forever,
                               kwargs={"poll_interval": 0.02}, daemon=True)
    thread.start()
    return server, thread


def test_a_parked_body_is_reaped_by_the_read_deadline(monkeypatch) -> None:
    """A connection that declares Content-Length and never sends the body
    gets one handler thread for the read deadline, then the handler exits.

    The body read runs before auth, so this is the unauthenticated
    thread-pinning shape: without the deadline the handler parks in
    `rfile.read()` forever and one such connection per attacker pins one
    thread for the process lifetime."""
    import socket
    import time as _time

    server, server_thread = _local_server(monkeypatch,
                                          read_timeout=0.5, cap=8)
    parked: socket.socket | None = None
    try:
        port = server.server_address[1]
        deadline = _time.monotonic() + 5
        while _time.monotonic() < deadline:
            try:
                parked = socket.create_connection(("127.0.0.1", port),
                                                  timeout=5)
                break
            except OSError:
                _time.sleep(0.02)
        assert parked is not None, "local server never accepted"
        parked.sendall(
            b"POST /slack/commands HTTP/1.1\r\n"
            b"Host: 127.0.0.1\r\n"
            b"Content-Length: 32\r\n"
            b"Connection: close\r\n\r\n")
        _wait_until(lambda: len(server.inflight_threads()) == 1,
                    "the parked body must hold exactly one handler thread")
        response = parked.recv(4096)
        assert b"500" in response.split(b"\r\n", 1)[0], (
            "the reaped handler must answer through do_POST's fault path, "
            f"got {response!r}")
        _wait_until(lambda: len(server.inflight_threads()) == 0,
                    "the handler thread must exit after the read deadline")
    finally:
        if parked is not None:
            parked.close()
        server.shutdown()
        server.server_close()
        server_thread.join(timeout=5)


def test_connections_beyond_the_admission_cap_are_shed(monkeypatch) -> None:
    """Connections beyond MAX_CONCURRENT_HANDLERS are refused immediately,
    without spending a handler thread.

    One thread per connection means an unbounded accept loop spends a thread
    per attacker connection; the semaphore bounds admission before any work
    an unauthenticated client can reach, and releases it when the handler
    ends — so capacity returns as parked handlers are reaped."""
    import socket

    server, server_thread = _local_server(monkeypatch,
                                          read_timeout=0.5, cap=1)
    conns: list[socket.socket] = []
    try:
        port = server.server_address[1]
        conn = socket.create_connection(("127.0.0.1", port), timeout=5)
        conns.append(conn)
        conn.sendall(
            b"POST /slack/commands HTTP/1.1\r\n"
            b"Host: 127.0.0.1\r\n"
            b"Content-Length: 32\r\n"
            b"Connection: close\r\n\r\n")
        _wait_until(lambda: len(server.inflight_threads()) == 1,
                    "the parked body must occupy the one admitted handler")

        over = socket.create_connection(("127.0.0.1", port), timeout=5)
        conns.append(over)
        response = over.recv(4096)
        assert b"503" in response.split(b"\r\n", 1)[0], (
            "an over-cap connection is refused with a 503, "
            f"got {response!r}")
        assert len(server.inflight_threads()) == 1, (
            "shedding must not spawn a handler thread")

        # Capacity returns as the parked handler is reaped by its deadline.
        _wait_until(lambda: len(server.inflight_threads()) == 0,
                    "the admitted handler must exit after its read deadline")
        again = socket.create_connection(("127.0.0.1", port), timeout=5)
        conns.append(again)
        again.sendall(
            b"POST /slack/commands HTTP/1.1\r\n"
            b"Host: 127.0.0.1\r\n"
            b"Content-Length: 4\r\n"
            b"Connection: close\r\n\r\n")
        _wait_until(lambda: len(server.inflight_threads()) == 1,
                    "a released admission slot serves the next connection")
    finally:
        for sock in conns:
            sock.close()
        server.shutdown()
        server.server_close()
        server_thread.join(timeout=5)


def test_a_trickled_body_is_reaped_by_the_total_deadline(monkeypatch) -> None:
    """A body dribbled one byte at a time — every byte inside the per-read
    timeout, so no single read ever stalls — still loses its handler when the
    request's total deadline expires.

    The per-read timeout cannot bound this shape: a socket timeout applies
    per recv, so a byte every interval keeps each read alive while the
    handler thread and its admission slot are held as long as the peer
    cares to keep dribbling. The watchdog closes the connection at the
    absolute deadline, the blocked read raises, and the slot releases."""
    import socket

    # Per-read 0.8s with a byte every 0.1s: no read ever times out. Total
    # budget 1.0s: the trickle outlives it by design.
    server, server_thread = _local_server(monkeypatch,
                                          read_timeout=0.8, cap=8,
                                          total_deadline=1.0)
    trickle: socket.socket | None = None
    try:
        port = server.server_address[1]
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            try:
                trickle = socket.create_connection(("127.0.0.1", port),
                                                  timeout=5)
                break
            except OSError:
                time.sleep(0.02)
        assert trickle is not None, "local server never accepted"
        trickle.sendall(
            b"POST /slack/commands HTTP/1.1\r\n"
            b"Host: 127.0.0.1\r\n"
            b"Content-Length: 32\r\n"
            b"Connection: close\r\n\r\n")
        _wait_until(lambda: len(server.inflight_threads()) == 1,
                    "the trickled body must hold exactly one handler thread")
        first_byte_at = time.monotonic()
        for _ in range(40):
            try:
                trickle.sendall(b"x")
            except OSError:
                break  # the watchdog already closed the far end
            time.sleep(0.1)
        # The connection is dropped and the handler thread exits through its
        # fault path — the slot returns without waiting for the 32nd byte.
        _wait_until(lambda: len(server.inflight_threads()) == 0,
                    "the total deadline must reap the trickling handler")
        # Bounded BY the deadline, not merely eventually: without the
        # watchdog the continuously-fed read never stalls, so the per-read
        # timeout cannot fire and the slot would still be held here.
        reaped_after = time.monotonic() - first_byte_at
        assert reaped_after < 2.5, (
            "the handler must be reaped near the 1.0s total deadline, not "
            f"by a later per-read stall ({reaped_after:.2f}s)")
        trickle.settimeout(2)
        try:
            response = trickle.recv(4096)
        except OSError:
            response = b""  # the reaped connection resets rather than EOFs
        assert response == b"" or b"500" in response.split(b"\r\n", 1)[0], (
            "the reaped connection is closed (or answered through the "
            f"handler's fault path), got {response!r}")
    finally:
        if trickle is not None:
            trickle.close()
        server.shutdown()
        server.server_close()
        server_thread.join(timeout=5)


def _wait_until(predicate, message: str) -> None:
    import time as _time

    deadline = _time.monotonic() + 5
    while _time.monotonic() < deadline:
        if predicate():
            return
        _time.sleep(0.02)
    raise AssertionError(f"{message} (timed out after 5s)")
