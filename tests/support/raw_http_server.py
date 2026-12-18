"""Raw-socket HTTP servers for transport pins.

The adapter transports are exercised against a REAL socket server here, not a
fake response object: the v42 wave pinned the total-deadline read loop against
a fake whose attribute chain modeled the code's probe rather than production's
shape, and the shape mismatch is itself a defect class (a pin proving loop
termination against a fake proves nothing about a real exchange). A raw socket
server can do what no fake can: stall mid-headers or dribble a body slower than
any deadline while every recv still answers inside the per-op timeout.
"""

from __future__ import annotations

import socket
import threading
from collections.abc import Iterator
from contextlib import contextmanager

_OK_BODY = b'{"ok": true, "ts": "1700000000.000100", "id": "post-1"}'


def _answer(conn: socket.socket, body: bytes, status: bytes) -> None:
    conn.sendall(b"HTTP/1.1 " + status
                 + b"\r\nContent-Type: application/json\r\nContent-Length: "
                 + str(len(body)).encode() + b"\r\n\r\n" + body)


def _dribble(conn: socket.socket, chunk: bytes, stop: threading.Event) -> None:
    for _ in range(50):
        conn.sendall(chunk)
        stop.wait(0.2)


def _serve_once(server: socket.socket, mode: str, stop: threading.Event,
                sink: "list[bytes] | None" = None) -> None:
    try:
        conn, _ = server.accept()
        # record_request parks on a recv that may never produce bytes (the
        # cancelled worker must not write) — keep that park short.
        conn.settimeout(1.0 if mode == "record_request" else 10)
        if mode == "silent_tcp":
            # Never read, never write: a TLS client hangs waiting for the
            # ServerHello this server will never send.
            stop.wait(10)
            conn.close()
            return
        # Read the request head; the small JSON body rides the kernel
        # buffer and needs no draining for these sizes.
        head = b""
        while b"\r\n\r\n" not in head:
            chunk = conn.recv(4096)
            if not chunk:
                break
            head += chunk
        if mode == "record_request":
            if sink is not None and head:
                sink.append(head)
            conn.close()
            return
        if mode == "ok_json":
            _answer(conn, _OK_BODY, b"200 OK")
        elif mode == "error":
            _answer(conn, b'{"ok": false, "error": "invalid_auth"}',
                    b"400 Bad Request")
        elif mode == "stall_headers":
            conn.sendall(b"HTTP/1.1 200 OK\r\n")
            _dribble(conn, b"X-Slow: dribble\r\n", stop)
        else:  # trickle_body
            conn.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: 100000"
                         b"\r\n\r\n")
            _dribble(conn, b"x", stop)
        conn.close()
    except OSError:
        # The client hung up on us (the deadline abort is the point).
        pass
    finally:
        server.close()


@contextmanager
def raw_http_server(mode: str, sink: list[bytes] | None = None
                    ) -> Iterator[str]:
    """Serve exactly one request in `mode` and yield its http:// URL.

    Modes: "ok_json" answers a 200 JSON body; "stall_headers" answers the
    status line and then dribbles one header line per 200ms without ever
    sending the blank-line terminator — every recv answers inside any sane
    per-op timeout, so a per-recv bound never fires and only a TOTAL exchange
    bound stops it; "trickle_body" answers status and headers promptly with a
    large Content-Length and then dribbles one body byte per 200ms, the same
    shape one phase later. "error" answers 400 with a JSON error body.
    "silent_tcp" accepts the connection and then never reads or writes — the
    TLS-stall shape: an https client's handshake blocks waiting for a
    ServerHello that never comes. "record_request" accepts the connection and
    appends whatever request bytes arrive to `sink` (empty sink = no request
    was ever written — the proof a cancelled worker never mutated the wire).
    """
    server = socket.socket()
    server.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    server.bind(("127.0.0.1", 0))
    server.listen(1)
    port = server.getsockname()[1]
    stop = threading.Event()

    thread = threading.Thread(target=_serve_once, args=(server, mode, stop, sink), daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{port}/api/test"
    finally:
        stop.set()
        thread.join(timeout=10)
