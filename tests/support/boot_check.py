"""Spawn the REAL entrypoint as a subprocess and probe it over loopback.

This is the boot_check the rt.disposability / rt.build-release-run gates name:
it exercises the composed application (`python -m dalmuti4`), not an in-process
proxy, so the boot, health surface, and SIGTERM drain are proven end to end.
"""

from __future__ import annotations

import json
import os
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.request


def free_port() -> int:
    """An OS-assigned free TCP port for the spawned server to bind."""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def spawn_app(env: dict[str, str]) -> subprocess.Popen:
    """Spawn `python -m dalmuti4` with `env` overlaid on the current environment.

    Its own stdout/stderr are captured so a test can read the structured boot
    logs. `src` is prepended to `PYTHONPATH` for the child so the spawned
    interpreter imports the package."""
    full_env = {**os.environ, **env}
    repo_root = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    full_env["PYTHONPATH"] = os.path.join(repo_root, "src") + os.pathsep + full_env.get("PYTHONPATH", "")
    return subprocess.Popen(
        [sys.executable, "-m", "dalmuti4"],
        env=full_env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)


def spawn_installed_app(env: dict[str, str], workdir: str, python: str) -> subprocess.Popen:
    """Spawn `python -m dalmuti4` from an isolated install.

    Unlike `spawn_app`, `PYTHONPATH` is stripped rather than pointed at the
    repo's `src`, and `python` is the interpreter of a standalone venv built
    from committed artifacts alone — so a pass here proves the installed
    package stands on its own, with no reliance on the repo checkout."""
    full_env = {**os.environ, **env}
    full_env.pop("PYTHONPATH", None)  # prove the install stands alone
    return subprocess.Popen(
        [python, "-m", "dalmuti4"], cwd=workdir, env=full_env,
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)


def wait_for_health(port: int, deadline_seconds: float = 10.0) -> dict:
    """Poll /healthz until it answers 200 or the deadline expires."""
    end = time.monotonic() + deadline_seconds
    last_error: Exception | None = None
    while time.monotonic() < end:
        try:
            with urllib.request.urlopen(
                    f"http://127.0.0.1:{port}/healthz", timeout=1.0) as resp:
                return json.loads(resp.read())
        except (urllib.error.URLError, ConnectionError, OSError,
                json.JSONDecodeError) as exc:
            last_error = exc
            time.sleep(0.1)
    raise AssertionError(f"health never came up within {deadline_seconds}s: {last_error}")
