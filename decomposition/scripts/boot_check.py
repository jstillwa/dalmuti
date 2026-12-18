#!/usr/bin/env python3
"""boot_check: the execution gate - spawn the declared entrypoint as a real
process and verify it boots, answers, and shuts down cleanly. Every other
checker verifies artifacts; this one is deliberately non-hermetic, because
"all artifacts consistent" is compatible with an app that cannot start.

Reads decomposition/manifest.json for:

  entrypoint            command line to spawn (required at schema >= 3)
  health                optional loopback URL probed after boot
  boot_timeout_seconds  aliveness window and shutdown deadline (default 5.0)

Findings:

  BOOT_NO_ENTRYPOINT    schema >= 3 manifest with no entrypoint declared
  BOOT_START_FAILED     the command could not be spawned at all
  BOOT_EXITED_EARLY     process died inside the aliveness window (output tail
                        included - this is the "No module named X" evidence)
  BOOT_HEALTH_FAILED    declared health URL never answered 2xx/3xx
  BOOT_SIGTERM_TIMEOUT  process ignored SIGTERM past the deadline
  BOOT_SIGTERM_UNCLEAN  process exited SIGTERM with rc not in {0, -SIGTERM}

Not-applicable contract: no entrypoint and schema < 3 exits 0 (pre-v0.5
projects unchanged); an entrypoint, once declared, is checked at any schema.
Exit 2: unreadable manifest, unparseable entrypoint, or a health URL whose
host is not loopback (127.0.0.1 / localhost / ::1) - this gate never probes
beyond the local machine.

Exit codes: 0 clean, 1 findings, 2 usage/input error. Stdlib only.
"""

from __future__ import annotations

import argparse
import json
import os
import shlex
import signal
import subprocess  # nosec B404 - spawning the entrypoint IS this gate's job
import sys
import tempfile
import time
import urllib.parse
import urllib.request
from pathlib import Path

LOOPBACK_HOSTS = {"127.0.0.1", "localhost", "::1"}
TAIL_CHARS = 2000
TAIL_LINES = 10


def output_tail(spool) -> str:
    """Bounded tail of the spooled process output, read after exit. The
    child writes to a temp file, never a pipe, so a chatty boot can never
    fill a 64KB pipe buffer and block itself (or falsify this gate)."""
    try:
        spool.seek(0, os.SEEK_END)
        size = spool.tell()
        spool.seek(max(0, size - TAIL_CHARS))
        text = spool.read().decode("utf-8", errors="replace")
    except (OSError, ValueError):
        return ""
    lines = [ln for ln in text.splitlines() if ln.strip()][-TAIL_LINES:]
    return " | ".join(lines)


def terminate_hard(proc: subprocess.Popen) -> None:
    """Last-resort cleanup: kill the whole process group, then the child."""
    try:
        if hasattr(os, "killpg"):
            os.killpg(proc.pid, signal.SIGKILL)
        else:
            proc.kill()
    except OSError:
        pass
    try:
        proc.wait(timeout=2.0)
    except subprocess.TimeoutExpired:
        pass


def probe(url: str, timeout: float) -> bool:
    try:
        # nosec B310 - scheme and host are validated loopback-only upstream
        with urllib.request.urlopen(url, timeout=timeout) as resp:  # nosec B310
            return 200 <= resp.status < 400
    except (OSError, ValueError):
        return False


def _entry_mode(argv: list[str]) -> tuple[list[str], Path | None]:
    """Expand `<repo_root> [--json PATH]` into this script's native flags.

    The v0.6 close-out gate invokes every pinned checker uniformly as
    `python3 <script> <repo_root> [--json PATH]`; this script's native CLI
    predates that convention and only understands --project directly, so a
    lone positional argument here is reinterpreted as --project <root>
    rather than requiring the gate to know each checker's flag shape.
    Native flag invocations (anything starting with `--`) pass through
    unchanged.
    """
    if not argv or argv[0].startswith("-"):
        return argv, None
    tail = argv[1:]
    if tail and not (len(tail) == 2 and tail[0] == "--json"):
        return argv, None
    json_path = Path(tail[1]) if tail else None
    return ["--project", argv[0]], json_path


def main(argv: list[str] | None = None) -> int:
    argv, json_path = _entry_mode(sys.argv[1:] if argv is None else argv)
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--project", required=True, type=Path)
    ap.add_argument("--out", type=Path, default=None,
                    help="also write the report here")
    ap.add_argument("--timeout", type=float, default=None,
                    help="override the manifest boot_timeout_seconds")
    args = ap.parse_args(argv)

    manifest = args.project / "decomposition" / "manifest.json"
    try:
        man = json.loads(manifest.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        print(f"boot_check: cannot read manifest: {exc}", file=sys.stderr)
        return 2
    try:
        schema = int(man.get("schema", 1))
    except (TypeError, ValueError):
        schema = 1
    entrypoint = (man.get("entrypoint") or "").strip()
    health = (man.get("health") or "").strip()
    if args.timeout is not None:
        timeout = args.timeout
    else:
        try:
            timeout = float(man.get("boot_timeout_seconds", 5.0))
        except (TypeError, ValueError):
            print("boot_check: boot_timeout_seconds is not a number",
                  file=sys.stderr)
            return 2

    f: list[str] = []
    head = ["boot_check report",
            f"project: {args.project}",
            f"entrypoint: {entrypoint or '(none declared)'}",
            f"health: {health or '(none)'}  timeout: {timeout}s"]

    def finish() -> int:
        lines = head + [""] + f + [
            "", "RESULT: clean" if not f else f"RESULT: {len(f)} finding(s)"]
        report = "\n".join(lines)
        print(report)
        if args.out:
            try:
                args.out.parent.mkdir(parents=True, exist_ok=True)
                args.out.write_text(report + "\n", encoding="utf-8")
            except OSError as exc:
                print(f"boot_check: cannot write --out: {exc}",
                      file=sys.stderr)
                return 2
        if json_path is not None:
            try:
                json_path.parent.mkdir(parents=True, exist_ok=True)
                json_path.write_text(json.dumps(f, indent=2))
            except OSError as exc:
                print(f"boot_check: cannot write --json: {exc}",
                      file=sys.stderr)
                return 2
        return 0 if not f else 1

    if not entrypoint:
        if schema >= 3:
            f.append("BOOT_NO_ENTRYPOINT: schema >= 3 manifest declares no "
                     "entrypoint - the release artifact has no verified way "
                     "to start")
        else:
            head.append("not applicable: no entrypoint declared (schema < 3)")
        return finish()

    if health:
        parsed = urllib.parse.urlparse(health)
        host = (parsed.hostname or "").strip("[]")
        if parsed.scheme not in ("http", "https") or host not in LOOPBACK_HOSTS:
            print(f"boot_check: health URL {health!r} is not loopback "
                  f"(allowed hosts: {', '.join(sorted(LOOPBACK_HOSTS))})",
                  file=sys.stderr)
            return 2

    try:
        cmd = shlex.split(entrypoint)
    except ValueError as exc:
        print(f"boot_check: cannot parse entrypoint: {exc}", file=sys.stderr)
        return 2
    if not cmd:
        print("boot_check: entrypoint parsed to an empty command",
              file=sys.stderr)
        return 2

    spool = tempfile.TemporaryFile()  # noqa: SIM115 - long-lived
    popen_kwargs: dict = {"cwd": args.project, "stdout": spool,
                          "stderr": subprocess.STDOUT}
    if hasattr(os, "setsid"):
        popen_kwargs["start_new_session"] = True
    try:
        # nosec B603 - argv comes from the project's own manifest via
        # shlex.split; never shell=True, never remote input
        proc = subprocess.Popen(cmd, **popen_kwargs)  # nosec B603
    except (OSError, ValueError) as exc:
        spool.close()
        f.append(f"BOOT_START_FAILED: {cmd[0]!r}: {exc}")
        return finish()

    try:
        # Aliveness window: the process must survive the whole boot timeout.
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            rc = proc.poll()
            if rc is not None:
                f.append(f"BOOT_EXITED_EARLY: rc={rc} within {timeout}s; "
                         f"output tail: {output_tail(spool) or '(no output)'}")
                return finish()
            time.sleep(0.05)

        # Health probe with a retry loop (mitigates slow bind after boot).
        if health:
            ok = False
            probe_deadline = time.monotonic() + timeout
            while time.monotonic() < probe_deadline:
                if proc.poll() is not None:
                    f.append(f"BOOT_EXITED_EARLY: rc={proc.returncode} during "
                             f"health probing; output tail: "
                             f"{output_tail(spool) or '(no output)'}")
                    return finish()
                if probe(health, timeout=max(0.5, timeout / 2)):
                    ok = True
                    break
                time.sleep(0.2)
            if not ok:
                f.append(f"BOOT_HEALTH_FAILED: {health} never answered "
                         f"2xx/3xx within {timeout}s")
                terminate_hard(proc)
                return finish()

        # Graceful shutdown: SIGTERM where it exists, terminate() elsewhere.
        if hasattr(signal, "SIGTERM") and os.name == "posix":
            proc.send_signal(signal.SIGTERM)
        else:
            proc.terminate()
        try:
            rc = proc.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            f.append(f"BOOT_SIGTERM_TIMEOUT: still running {timeout}s after "
                     f"SIGTERM - graceful shutdown is not implemented")
            terminate_hard(proc)
            return finish()
        clean_rcs = {0}
        if os.name == "posix":
            clean_rcs.add(-int(signal.SIGTERM))
        if rc not in clean_rcs:
            f.append(f"BOOT_SIGTERM_UNCLEAN: rc={rc} on SIGTERM (expected 0 "
                     f"or default-terminated); output tail: "
                     f"{output_tail(spool) or '(no output)'}")
        return finish()
    finally:
        spool.close()


if __name__ == "__main__":
    raise SystemExit(main())
