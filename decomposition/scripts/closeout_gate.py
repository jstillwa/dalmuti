#!/usr/bin/env python3
"""closeout_gate: proves checker provenance before a close-out claim stands.

WHAT IT CHECKS
    decomposition/manifest.json carries a top-level "checkers" block
    ({"schema": 1, "entries": [...]}), one entry per checker the build
    claims to enforce: {"name", "path", "sha256", "source_version",
    "canary"}. A close-out is valid only when, for every entry: the pinned
    file exists inside the repo; its sha256 matches; running it against a
    throwaway copy of its canary fires every code that canary's
    expected_codes.json requires; a VALID live run of it against the repo
    itself is recorded at decomposition/runs/<name>.json; and every finding
    that live run raises surfaces here rather than being swallowed.

INPUTS
    <repo_root>/decomposition/manifest.json        - the "checkers" block
    <repo_root>/<entry path>                        - each pinned checker
    <repo_root>/<entry canary>/expected_codes.json  - {"must_fire": [...]}

FINDING CODES
    GATE_CHECKER_MISSING  pinned path does not exist in this tree
    GATE_HASH_MISMATCH    the file at path does not hash to the pinned
                           value - an unpinned checker is never executed,
                           by design: running unverified code would defeat
                           the pin, so its canary and live checks are
                           skipped rather than attempted
    GATE_CANARY_SILENT    the checker exited 0 against its own canary (a
                           canary corpus is known-bad by construction, so a
                           silent run means the checker stopped detecting
                           it), or the canary directory is absent, or its
                           expected_codes.json is unreadable
    GATE_CODES_DRIFT      the canary run did not fire every code
                           expected_codes.json requires (expected subset of
                           fired - extra, informational codes are fine), or
                           it timed out or failed to spawn before it could
    GATE_RUN_MISSING      no VALID run artifact stands for a pinned checker
                           - the live run was invalid (see VALID LIVE RUNS),
                           or the artifact on disk fails validation: absent
                           when it should have been written, unreadable,
                           short a required key, or carrying a
                           script_sha256 that is not the pinned one. An
                           artifact whose provenance cannot be read off the
                           artifact itself is worth exactly as much as no
                           artifact at all

    Exit status: 0 clean, 1 any finding, 2 usage/config error.

VALID LIVE RUNS
    A live run counts only when it exits 0, or exits 1 having printed at
    least one parseable finding line. Everything else - exit 1 with nothing
    parseable, exit 2, a timeout, a refused or failed spawn - is INVALID:
    the checker failed against the live tree without saying what it found,
    and a gate that shrugged at that would launder a broken checker into a
    green close-out. An invalid run fires GATE_RUN_MISSING and still writes
    its artifact, so the record says what actually happened.

    Propagation is keyed on the child's exit status, never on what it
    printed. A run that exits 0 propagates NOTHING, whatever its stdout
    says: the canary check has already proved this checker's exit wiring
    fires nonzero on a known-bad tree, so a line printed while exiting 0 is
    a deliberate advisory rather than a defect, and reddening the gate over
    it would punish checkers for talking. A nonzero valid run propagates
    its parseable, non-informational finding lines verbatim. Either way the
    artifact's codes_fired records every code the run printed.

RUN ARTIFACT SHAPE (decomposition/runs/<name>.json)
    Five keys: "checker", "argv", "exit", "codes_fired", "script_sha256".
    "argv" is recorded machine-portably rather than verbatim: the
    interpreter is the literal token "python3", the repo root is ".", and
    any path beneath the root is root-relative. Flags and paths outside the
    root are kept verbatim. Two checkouts running the same gate therefore
    write the same argv, and a reviewer reading an artifact sees what ran
    rather than where someone's home directory lives.

FINDING LINE SHAPE (what a pinned checker must print)
    Two unindented stdout shapes parse. "CODE path:line message" carries a
    locator. "CODE: message" - the older family's shape (chain_check,
    trace_check, iface_check), an uppercase code with the colon attached -
    carries none, and lands as path "-", line 0. Both count as findings for
    validity and for propagation. An indented line, a line written to
    stderr, or an uppercase line that is neither shape (no "path:line"
    locator and no colon on the code) is invisible to both fired-code
    parsing and finding propagation, so a checker reporting that way reads
    here as a checker that found nothing.

    A checker that dies with its traceback on STDOUT reads as having
    printed a legacy-shaped finding, because a traceback's last line
    ("RuntimeError: something broke") is exactly "CODE: message". The gate
    goes red either way - the run exits 1 - but the finding surfaces under
    the exception name rather than a checker code. Send tracebacks to
    stderr, where Python puts them by default, to keep them out.

CANARY GRADING
    A canary run is graded over the codes of its parsed FINDING lines -
    both shapes, informational codes excluded - not over everything it
    printed. Grading on the raw printed superset would let
    {"must_fire": ["RESULT"]} pass against any nonzero run without proving
    the checker detected anything at all, and RESULT is the one line every
    checker in the older family always prints. Write must_fire entries as
    bare codes with NO trailing colon, whichever shape the checker emits.
    The artifact's codes_fired stays the raw superset.

INFORMATIONAL CODES
    INFORMATIONAL_CODES names checker codes that summarise rather than
    fault: receipt_lint's RCPT_REPORT and RCPT_EXEMPT, and RESULT, the
    "RESULT: clean" / "RESULT: N finding(s)" trailer every checker in the
    older family prints as its last line. They stay in a run
    artifact's codes_fired - the artifact is the honest superset of every
    code the run printed - but they never propagate into this gate's own
    findings, stdout, --json output or exit status, and they never make an
    otherwise-empty exit-1 run count as valid. This set MUST stay in sync
    with the checker family; once a checker registry exists, a cross-check
    against it replaces the literal set here.

SELF-CERTIFICATION AND BOUNDED SPAWNS
    This script is itself a "checkers" entry (conventionally named
    "closeout_gate"). The entry whose pinned file hashes to this running
    script's own content IS this process: its live run is the run now in
    progress. So the gate never spawns a child gate to certify itself - it
    verifies the pin, canary-checks itself against a throwaway copy of its
    canary, and writes its own run artifact last, from this process, once
    the exit status is known. Identity is by content hash, not by path: a
    byte-identical copy at another path is still this checker.

    Every child this script spawns - canary or live, self or not - carries
    CLOSEOUT_GATE_DEPTH one higher than its parent's, and a process at
    CLOSEOUT_GATE_DEPTH >= 1 refuses to spawn at all. A refused live spawn
    is an invalid run (GATE_RUN_MISSING). A refused canary spawn leaves the
    canary unverifiable, which is a config error: a self-similar corpus
    that cannot be checked must never read as a pass. CLOSEOUT_GATE_TIMEOUT
    (seconds, default 120) caps every child, and expiry kills the child's
    whole process group.

CONFIG ERRORS (exit 2, one line on stderr, never a traceback)
    A tree this gate cannot evaluate at all: a manifest that is absent or
    unparseable; a "checkers" block that is absent, malformed, or carries
    no entries (a repo the ladder requires a block from is not
    gate-evaluable without one, and silent green would be a one-line
    bypass); an entry short a required key; an entry whose path or canary
    resolves outside repo_root; a canary whose expected_codes.json carries
    an empty or missing must_fire list (a corpus demanding nothing pins
    nothing); a canary spawn refused at the depth cap; or a malformed
    CLOSEOUT_GATE_DEPTH / CLOSEOUT_GATE_TIMEOUT.
"""
from __future__ import annotations

import hashlib
import json
import os
import shutil
import signal
import subprocess
import sys
import tempfile
from dataclasses import dataclass
from pathlib import Path

MANIFEST_REL = "decomposition/manifest.json"
RUNS_DIR_REL = "decomposition/runs"
REQUIRED_ENTRY_KEYS = ("name", "path", "sha256", "source_version", "canary")
ARTIFACT_KEYS = ("checker", "argv", "exit", "codes_fired", "script_sha256")
DEPTH_ENV = "CLOSEOUT_GATE_DEPTH"
TIMEOUT_ENV = "CLOSEOUT_GATE_TIMEOUT"
DEFAULT_TIMEOUT_S = 120.0
MAX_SPAWN_DEPTH = 1
INFORMATIONAL_CODES = frozenset({"RCPT_REPORT", "RCPT_EXEMPT", "RESULT"})
THIS_SCRIPT = Path(__file__).resolve()
THIS_SCRIPT_SHA256 = hashlib.sha256(THIS_SCRIPT.read_bytes()).hexdigest()


class ConfigError(Exception):
    """A tree this gate cannot READ, as opposed to one it faults.

    Separated from Finding for the same reason family_check.py separates
    them: a finding says the tree violates an invariant (exit 1, listed,
    counted), a config error says no invariant could be evaluated at all
    (exit 2, one line on stderr).
    """


@dataclass
class Finding:
    code: str
    path: str
    line: int
    message: str

    def render(self) -> str:
        return f"{self.code} {self.path}:{self.line} {self.message}"

    def as_dict(self) -> dict:
        return {"code": self.code, "path": self.path, "line": self.line,
                "message": self.message}


@dataclass
class Entry:
    name: str
    path: str
    sha256: str
    canary: str
    script: Path
    canary_dir: Path

    @property
    def is_self(self) -> bool:
        return self.sha256 == THIS_SCRIPT_SHA256


@dataclass
class RunOutcome:
    argv: list[str]
    exit: int | None
    stdout: str
    failure: str | None = None

    def describe(self) -> str:
        return self.failure or f"exit {self.exit}"


def _shape(value: object) -> str:
    return type(value).__name__


def read_depth() -> int:
    raw = os.environ.get(DEPTH_ENV, "0")
    try:
        return max(0, int(raw))
    except ValueError:
        raise ConfigError(f"{DEPTH_ENV} is not an integer: {raw!r}") from None


def read_timeout() -> float:
    raw = os.environ.get(TIMEOUT_ENV)
    if raw is None:
        return DEFAULT_TIMEOUT_S
    try:
        seconds = float(raw)
    except ValueError:
        seconds = 0.0
    if seconds <= 0:
        raise ConfigError(f"{TIMEOUT_ENV} must be a positive number of "
                          f"seconds: {raw!r}")
    return seconds


def resolve_inside(repo_root: Path, rel: str, label: str, name: str) -> Path:
    """Resolve a manifest-supplied path, refusing anything outside the repo.

    An entry may not point the gate at code or corpora the repo does not
    contain: the pin proves provenance only over what the pinned tree
    actually ships, and the gate executes what an entry names.
    """
    if not isinstance(rel, str) or not rel:
        raise ConfigError(f'{MANIFEST_REL} entry {name!r} has a {_shape(rel)} '
                          f'"{label}", not a path')
    resolved = (repo_root / rel).resolve()
    if resolved != repo_root and repo_root not in resolved.parents:
        raise ConfigError(f'{MANIFEST_REL} entry {name!r} "{label}" {rel!r} '
                          f"resolves outside {repo_root}")
    return resolved


def load_entries(repo_root: Path) -> list[Entry]:
    manifest = repo_root / MANIFEST_REL
    if not manifest.is_file():
        raise ConfigError(f"{MANIFEST_REL} not found under {repo_root}")
    try:
        document = json.loads(manifest.read_text())
    except json.JSONDecodeError as exc:
        raise ConfigError(f"{MANIFEST_REL} is not valid JSON: {exc}") from exc
    if not isinstance(document, dict):
        raise ConfigError(f"{MANIFEST_REL} holds a {_shape(document)}, "
                          f"not a JSON object")
    if "checkers" not in document:
        raise ConfigError(f'{MANIFEST_REL} carries no "checkers" block - a '
                          f"repo that pins no checkers is not gate-evaluable")
    block = document["checkers"]
    if not isinstance(block, dict):
        raise ConfigError(f'{MANIFEST_REL} "checkers" holds a {_shape(block)}, '
                          f"not an object")
    entries = block.get("entries")
    if not isinstance(entries, list):
        raise ConfigError(f'{MANIFEST_REL} "checkers.entries" holds a '
                          f"{_shape(entries)}, not a list")
    if not entries:
        raise ConfigError(f'{MANIFEST_REL} "checkers.entries" is empty - a '
                          f"repo that pins no checkers is not gate-evaluable")
    loaded = []
    for entry in entries:
        if not isinstance(entry, dict):
            raise ConfigError(f'{MANIFEST_REL} "checkers.entries" holds a '
                              f"{_shape(entry)}, not an object")
        missing = [k for k in REQUIRED_ENTRY_KEYS if k not in entry]
        if missing:
            raise ConfigError(f"{MANIFEST_REL} checkers entry "
                              f"{entry.get('name', '?')!r} missing key(s) "
                              f"{missing}")
        name = entry["name"]
        loaded.append(Entry(
            name=name,
            path=entry["path"],
            sha256=entry["sha256"],
            canary=entry["canary"],
            script=resolve_inside(repo_root, entry["path"], "path", name),
            canary_dir=resolve_inside(repo_root, entry["canary"], "canary",
                                      name),
        ))
    return loaded


def sha256_of(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def fired_codes(stdout: str) -> set[str]:
    """Every code the run printed, informational ones included.

    This is deliberately the honest superset, and it feeds the run
    artifact only - never a pass/fail decision. A trailing colon is
    stripped so a code reads the same in codes_fired whichever shape the
    checker printed it in, and a requeue entry citing the artifact cites
    one spelling.
    """
    return {line.split()[0].rstrip(":") for line in stdout.splitlines()
            if line and line[0].isupper()}


def parse_finding_line(line: str) -> Finding | None:
    """Parse one finding line in either accepted shape, or return None.

    None means "not a finding line this gate can act on": an indented or
    empty line, a line that is neither shape (receipt_lint's "RCPT_REPORT
    branches=3 unresolved=0" carries no locator and no colon on the code),
    or a line carrying an informational code. Those are exactly the lines a
    checker can print without claiming a defect, so they never propagate.
    """
    if not line or not line[0].isupper():
        return None
    head, _, rest = line.partition(" ")
    if head.endswith(":"):
        code = head[:-1]
        if not code or code in INFORMATIONAL_CODES:
            return None
        return Finding(code, "-", 0, rest)
    if head in INFORMATIONAL_CODES:
        return None
    loc, _, message = rest.partition(" ")
    path, colon, lineno = loc.rpartition(":")
    if not (colon and path and lineno.isdigit()):
        return None
    return Finding(head, path, int(lineno), message)


def finding_lines(stdout: str) -> list[Finding]:
    parsed = (parse_finding_line(line) for line in stdout.splitlines())
    return [finding for finding in parsed if finding is not None]


def _kill_group(proc: subprocess.Popen) -> None:
    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError):
        proc.kill()


def spawn(script: Path, target: Path, depth: int, timeout: float) -> RunOutcome:
    """Run `script target` as a child, one depth level deeper, under a cap.

    The child gets its own session so a hung checker that itself spawned
    helpers dies as a group rather than leaving orphans behind the timeout.
    """
    argv = [sys.executable, str(script), str(target)]
    env = dict(os.environ)
    env[DEPTH_ENV] = str(depth + 1)
    try:
        proc = subprocess.Popen(argv, stdout=subprocess.PIPE,
                                stderr=subprocess.PIPE, text=True, env=env,
                                start_new_session=True)
    except OSError as exc:
        return RunOutcome(argv, None, "", f"spawn failed: {exc}")
    try:
        stdout, _stderr = proc.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        _kill_group(proc)
        stdout, _stderr = proc.communicate()
        return RunOutcome(argv, None, stdout or "",
                          f"timeout after {timeout:g}s")
    return RunOutcome(argv, proc.returncode, stdout, None)


def _portable_token(root: Path, token: str) -> str:
    if token.startswith("-"):
        return token
    try:
        resolved = Path(token).resolve()
    except OSError:
        return token
    if resolved == root:
        return "."
    try:
        return str(resolved.relative_to(root))
    except ValueError:
        return token


def portable_argv(repo_root: Path, argv: list[str]) -> list[str]:
    """argv as a record that reads the same on any machine.

    An artifact written under one checkout is read under another, so an
    absolute interpreter path and absolute checker paths make two identical
    runs compare as different. The interpreter becomes the literal token
    `python3`, the repo root itself becomes `.`, and any path beneath the
    root becomes root-relative. Flags and paths outside the root stay
    verbatim - rewriting those would misreport what actually ran.
    """
    if not argv:
        return []
    root = repo_root.resolve()
    return ["python3"] + [_portable_token(root, t) for t in argv[1:]]


def write_artifact(repo_root: Path, entry: Entry, argv: list[str],
                   exit_code: int | None, codes: set[str]) -> list[Finding]:
    artifact = {
        "checker": entry.name,
        "argv": portable_argv(repo_root, argv),
        "exit": exit_code,
        "codes_fired": sorted(codes),
        "script_sha256": entry.sha256,
    }
    runs_dir = repo_root / RUNS_DIR_REL
    try:
        runs_dir.mkdir(parents=True, exist_ok=True)
        (runs_dir / f"{entry.name}.json").write_text(
            json.dumps(artifact, indent=2))
    except OSError as exc:
        return [Finding("GATE_RUN_MISSING", entry.path, 0,
                        f"run artifact not written: {exc}")]
    return []


def check_artifact_provenance(repo_root: Path, entry: Entry) -> list[Finding]:
    """Validate any artifact already on disk before this run overwrites it.

    Existence proves nothing: a hand-forged artifact is a text file. An
    artifact stands only while it carries the documented keys and names the
    pinned sha256 as the script it ran. Absence is not faulted here - this
    run supplies the artifact - so a fresh tree stays green.
    """
    artifact = repo_root / RUNS_DIR_REL / f"{entry.name}.json"
    if not artifact.is_file():
        return []
    invalid = None
    try:
        record = json.loads(artifact.read_text())
    except (OSError, json.JSONDecodeError) as exc:
        invalid = f"unreadable: {exc}"
    else:
        if not isinstance(record, dict):
            invalid = f"holds a {_shape(record)}, not a JSON object"
        elif [k for k in ARTIFACT_KEYS if k not in record]:
            invalid = (f"missing key(s) "
                       f"{[k for k in ARTIFACT_KEYS if k not in record]}")
        elif record["script_sha256"] != entry.sha256:
            invalid = "script_sha256 is not the pinned hash"
    if invalid is None:
        return []
    return [Finding("GATE_RUN_MISSING", entry.path, 0,
                    f"run artifact {invalid}")]


def check_canary(entry: Entry, depth: int, timeout: float) -> list[Finding]:
    if not entry.canary_dir.is_dir():
        return [Finding("GATE_CANARY_SILENT", entry.path, 0,
                        f"canary dir {entry.canary} not found")]
    try:
        spec = json.loads(
            (entry.canary_dir / "expected_codes.json").read_text())
    except (OSError, json.JSONDecodeError) as exc:
        return [Finding("GATE_CANARY_SILENT", entry.path, 0,
                        f"canary expected_codes.json unreadable: {exc}")]
    must_fire = spec.get("must_fire") if isinstance(spec, dict) else None
    if not isinstance(must_fire, list) or not must_fire:
        raise ConfigError(f"canary {entry.canary} for {entry.name!r} declares "
                          f'no "must_fire" codes - a corpus demanding nothing '
                          f"pins nothing")
    if depth >= MAX_SPAWN_DEPTH:
        raise ConfigError(f"canary {entry.canary} for {entry.name!r} cannot be "
                          f"verified: child spawns are refused at "
                          f"{DEPTH_ENV}={depth} (cap {MAX_SPAWN_DEPTH})")
    expected = set(must_fire)
    with tempfile.TemporaryDirectory(prefix="closeout-canary-") as tmp:
        canary_copy = Path(tmp) / "canary"
        shutil.copytree(entry.canary_dir, canary_copy)
        outcome = spawn(entry.script, canary_copy, depth, timeout)
    if outcome.failure is not None:
        return [Finding("GATE_CODES_DRIFT", entry.path, 0,
                        f"canary run {outcome.failure}, leaving "
                        f"{sorted(expected)} unproven")]
    fired = {finding.code for finding in finding_lines(outcome.stdout)}
    if outcome.exit == 0:
        return [Finding("GATE_CANARY_SILENT", entry.path, 0,
                        "canary did not fire")]
    if not expected <= fired:
        return [Finding("GATE_CODES_DRIFT", entry.path, 0,
                        f"missing {sorted(expected - fired)}")]
    return []


def check_live_tree(repo_root: Path, entry: Entry, depth: int,
                    timeout: float) -> list[Finding]:
    if depth >= MAX_SPAWN_DEPTH:
        outcome = RunOutcome(
            [sys.executable, str(entry.script), str(repo_root)], None, "",
            f"spawn refused at {DEPTH_ENV}={depth} (cap {MAX_SPAWN_DEPTH})")
    else:
        outcome = spawn(entry.script, repo_root, depth, timeout)
    findings = write_artifact(repo_root, entry, outcome.argv, outcome.exit,
                              fired_codes(outcome.stdout))
    propagated = finding_lines(outcome.stdout)
    valid = outcome.failure is None and (
        outcome.exit == 0 or (outcome.exit == 1 and propagated))
    if not valid:
        findings.append(Finding(
            "GATE_RUN_MISSING", entry.path, 0,
            f"live run invalid ({outcome.describe()}, no parseable findings)"))
        return findings
    if outcome.exit != 0:
        findings.extend(propagated)
    return findings


def gate(repo_root: Path) -> tuple[list[Finding], list[Entry]]:
    """Evaluate every pinned entry; return findings and the self entries.

    The self entries are returned rather than run: this process IS their
    live run, so their artifacts are written by the caller once the exit
    status they must record is known.
    """
    depth = read_depth()
    timeout = read_timeout()
    findings: list[Finding] = []
    eligible: list[Entry] = []
    for entry in load_entries(repo_root):
        if not entry.script.is_file():
            findings.append(Finding("GATE_CHECKER_MISSING", entry.path, 0,
                                    "pinned checker absent"))
            continue
        digest = sha256_of(entry.script)
        if digest != entry.sha256:
            findings.append(Finding("GATE_HASH_MISMATCH", entry.path, 0,
                                    f"{digest[:12]} != pinned"))
            continue
        eligible.append(entry)

    for entry in eligible:
        findings.extend(check_artifact_provenance(repo_root, entry))
    for entry in eligible:
        findings.extend(check_canary(entry, depth, timeout))
    for entry in eligible:
        if entry.is_self:
            continue
        findings.extend(check_live_tree(repo_root, entry, depth, timeout))
    return findings, [entry for entry in eligible if entry.is_self]


def self_argv() -> list[str]:
    return [sys.executable, str(THIS_SCRIPT), *sys.argv[1:]]


def write_json(path: str, findings: list[Finding]) -> None:
    Path(path).write_text(json.dumps([f.as_dict() for f in findings],
                                     indent=2))


def main(argv: list[str]) -> int:
    args = argv[1:]
    usage = "usage: closeout_gate.py <repo_root> [--json PATH]"
    if len(args) not in (1, 3) or (len(args) == 3 and args[1] != "--json"):
        print(usage, file=sys.stderr)
        return 2
    json_path = args[2] if len(args) == 3 else None
    root = Path(args[0]).resolve()
    if not root.is_dir():
        print(f"not a directory: {root}", file=sys.stderr)
        return 2
    try:
        findings, self_entries = gate(root)
    except ConfigError as exc:
        print(f"closeout_gate: {exc}", file=sys.stderr)
        return 2

    status = 1 if findings else 0
    codes = {finding.code for finding in findings}
    for entry in self_entries:
        findings.extend(write_artifact(root, entry, self_argv(), status, codes))

    for finding in findings:
        print(finding.render())
    if json_path is not None:
        write_json(json_path, findings)
    print(f"closeout_gate: {len(findings)} finding(s)")
    return 1 if findings else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
