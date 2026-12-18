#!/usr/bin/env python3
"""pytest_budget: run the full test suite to completion and hold skips to a
machine-checked budget. Phase 6's --collect-only proves tests exist; this
gate (Phase 7 / wave close-out) proves they run - and that "N passed,
1 skipped" cannot quietly park a production path forever (dalmuti2's
psycopg2 gate skipped in every environment that mattered).

Modes:
  live (default)  spawn `<cmd> -q --junit-xml=<tmp>` in --project and judge
                  the produced JUnit XML
  offline         judge an existing XML via --xml without running anything

Findings:
  TEST_FAILURES         failed/errored tests, listed by id
  SKIP_BUDGET_EXCEEDED  more skips than the budget allows; EVERY skipped
                        test id is listed - naming the skips is the point
  NO_TESTS_COLLECTED    the suite ran but contains zero tests

Skip budget precedence: --skip-budget > manifest "skip_budget" > 0.
Exit codes: 0 clean, 1 findings, 2 usage/input error. Stdlib only.
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess  # nosec B404 - running the test suite IS this gate's job
import sys
import tempfile

# nosec B405 - parses JUnit XML the runner itself just wrote, or a local
# file the user names explicitly; never remote input
import xml.etree.ElementTree as ET  # nosec B405
from pathlib import Path


def case_id(case: ET.Element) -> str:
    cls = case.get("classname") or ""
    name = case.get("name") or "?"
    return f"{cls}::{name}" if cls else name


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
    ap.add_argument("--cmd", default=None,
                    help="test runner command (live mode); default: this "
                         "interpreter running -m pytest")
    ap.add_argument("--skip-budget", type=int, default=None,
                    help="override the manifest skip_budget")
    ap.add_argument("--xml", type=Path, default=None,
                    help="judge this existing JUnit XML instead of running")
    ap.add_argument("--out", type=Path, default=None,
                    help="also write the report here")
    args = ap.parse_args(argv)

    budget = 0
    try:
        man = json.loads((args.project / "decomposition" / "manifest.json")
                         .read_text(encoding="utf-8"))
        budget = int(man.get("skip_budget", 0))
    except (OSError, ValueError):
        pass
    if args.skip_budget is not None:
        budget = args.skip_budget

    ran = ""
    created = args.xml is None
    if args.xml is not None:
        xml_path = args.xml
        ran = f"offline: {xml_path}"
    else:
        handle, tmp_name = tempfile.mkstemp(suffix=".xml")
        os.close(handle)
        xml_path = Path(tmp_name)
        # Default to sys.executable rather than a bare `python3`: the gate is
        # launched from whatever interpreter the caller chose (often a venv),
        # and a bare `python3` resolves off PATH to a different one that has
        # neither pytest nor the project's dependencies installed. An explicit
        # --cmd is still honoured verbatim, and building the default as a list
        # keeps an interpreter path containing spaces intact.
        runner = args.cmd.split() if args.cmd else [sys.executable, "-m",
                                                    "pytest"]
        cmd = runner + ["-q", f"--junit-xml={xml_path}"]
        ran = f"live: {' '.join(cmd)}"
        try:
            # nosec B603 - runner command is this interpreter running -m
            # pytest, or a --cmd string split on whitespace; never shell=True
            proc = subprocess.run(cmd, cwd=args.project,  # nosec B603
                                  capture_output=True, text=True,
                                  check=False)
        except OSError as exc:
            xml_path.unlink(missing_ok=True)
            print(f"pytest_budget: cannot run {cmd[0]!r}: {exc}",
                  file=sys.stderr)
            return 2
        if not xml_path.is_file() or not xml_path.stat().st_size:
            tail = "\n".join((proc.stdout + proc.stderr).splitlines()[-15:])
            xml_path.unlink(missing_ok=True)
            print(f"pytest_budget: runner produced no JUnit XML "
                  f"(rc={proc.returncode}):\n{tail}", file=sys.stderr)
            return 2

    try:
        root = ET.parse(xml_path).getroot()  # nosec B314 - local file only
    except (OSError, ET.ParseError) as exc:
        print(f"pytest_budget: cannot parse {xml_path}: {exc}",
              file=sys.stderr)
        return 2
    finally:
        if created:
            xml_path.unlink(missing_ok=True)

    failed: list[str] = []
    skipped: list[str] = []
    total = 0
    for case in root.iter("testcase"):
        total += 1
        if case.find("failure") is not None or case.find("error") is not None:
            failed.append(case_id(case))
        elif case.find("skipped") is not None:
            skipped.append(case_id(case))

    f: list[str] = []
    for tid in failed:
        f.append(f"TEST_FAILURES: {tid}")
    if total == 0:
        f.append("NO_TESTS_COLLECTED: the suite contains zero tests - "
                 "every gate is vacuous")
    if len(skipped) > budget:
        f.append(f"SKIP_BUDGET_EXCEEDED: {len(skipped)} skipped > budget "
                 f"{budget}: {'; '.join(skipped)}")

    lines = ["pytest_budget report",
             f"project: {args.project}",
             f"run: {ran}",
             (f"tests: {total} total, {len(failed)} failed, "
              f"{len(skipped)} skipped (budget {budget})"),
             ""] + f + [
             "", "RESULT: clean" if not f else f"RESULT: {len(f)} finding(s)"]
    report = "\n".join(lines)
    print(report)
    if args.out:
        try:
            args.out.parent.mkdir(parents=True, exist_ok=True)
            args.out.write_text(report + "\n", encoding="utf-8")
        except OSError as exc:
            print(f"pytest_budget: cannot write --out: {exc}",
                  file=sys.stderr)
            return 2
    if json_path is not None:
        try:
            json_path.parent.mkdir(parents=True, exist_ok=True)
            json_path.write_text(json.dumps(f, indent=2))
        except OSError as exc:
            print(f"pytest_budget: cannot write --json: {exc}",
                  file=sys.stderr)
            return 2
    return 0 if not f else 1


if __name__ == "__main__":
    raise SystemExit(main())
