#!/usr/bin/env python3
"""requeue_check: verify the amendment requeue ledger at
decomposition/requeue.json - the machine artifact wave close-out and the
Phase 8 handoff block on (see references/orchestration.md, "Amendment
requeue ledger"). This script verifies the ledger the pipeline maintains;
it does not derive the requeue set itself.

INPUTS
    <repo_root>/decomposition/requeue.json   the ledger. Shape:
        {"entries": [{"id": str, "trigger": str, "date": "YYYY-MM-DD",
                      "status": "open" | "resolved",
                      "resolution": {"cite": "<path[::name]>",
                                     "by": str, "date": "YYYY-MM-DD"},
                      "implemented_by": str}, ...]}
        `date` is the trigger's own date (when the decision was ratified,
        or the wave dispatched) - the ledger's recency check compares
        against it directly rather than re-deriving it from decisions.md.
        Absence of this file is itself the primary finding.
    <repo_root>/decomposition/decisions.md   ratified decisions (pipe-header
        "## D-0NN | DATE | ratified | scope: ..." lines), read only to
        check ledger coverage and recency; absence means "no known
        amendments", not a config error.
    <repo_root>/docs/findings/*decomp-validation*.md   L2 self-audit runs,
        named with a leading YYYY-MM-DD.
    git log (best effort)                    newest commit touching src/,
        folded into the same recency checks as decisions.md dates. A repo
        git cannot answer for (not a work tree, git unavailable, command
        error) is never silently treated as "no src-touching wave exists" -
        see RQ_ENTRY_STALE below.

FINDING CODES - the five-code normative contract (see
references/orchestration.md "Amendment requeue ledger" and
fixtures/canaries/REGISTRY.md)
    RQ_LEDGER_MISSING       decomposition/requeue.json does not exist.
    RQ_ENTRY_OPEN           a ledger entry has status "open" - close-out
                            blocks while any entry sits here. Also covers
                            two draft-era predicates folded into this code
                            because they describe the same "still open"
                            state under a different name: a ratified
                            decision with no ledger entry naming it as a
                            trigger by exact token (the obligation exists
                            but the ledger never picked it up - the
                            draft's RQ_ENTRY_MISSING), and a ratified
                            decision with no machine-parsable date
                            (coverage for it cannot be verified either
                            way, the same "unknown, so treat as open"
                            stance the draft's DECISION_DATE_UNKNOWN took,
                            but reported as a requeue-ledger finding
                            rather than a sixth code - see the DECISION_*
                            note below).
    RQ_RESOLUTION_UNCITED   a "resolved" entry is not properly closed:
                            either resolution.cite is absent (prose never
                            closes an entry), or the resolver is the same
                            actor as the entry's implementor - a
                            self-certified resolution is not a citation
                            (verification separation; folds what the
                            draft called RQ_CITATION_INVALID's
                            resolver-identity half).
    RQ_ENTRY_STALE          the union of two staleness predicates on a
                            "resolved" entry's citation, and a ledger-wide
                            recency predicate:
                              (a) the cited path does not exist under
                                  repo_root;
                              (b) the citation's own date predates the
                                  entry's trigger date - stale evidence,
                                  closing nothing;
                              (c) a ratified decision or a src-touching
                                  commit is dated later than every entry
                                  already in the ledger - an amendment has
                                  outrun the ledger's tracking.
                            (a)+(b) fold the draft's RQ_CITATION_INVALID;
                            (c) folds the draft's whole-ledger
                            RQ_LEDGER_STALE into the same code rather than
                            a seventh one.
    RQ_L2_RERUN_MISSING     no docs/findings/*decomp-validation*.md is
                            dated on or after the newest ratified decision
                            or src-touching commit.

    RQ_TOKEN_DRIFT (command-surface flag tokens absent from the
    decomposition corpus) is dropped, not folded: it is a spec-corpus-drift
    check, not a requeue-ledger one; it does not describe an open,
    uncited, stale, or unaudited ledger entry, so forcing it under one of
    the five codes would mislabel it rather than fold it.

    DECISION_* is out of scope for this script by design:
    references/orchestration.md assigns DECISION_SCOPE_UNKNOWN and
    DECISION_REV_UNAPPLIED to the vendored chain_check ("must fire from
    the locally vendored chain_check for the scope lines this ledger
    reads to be trustworthy - a vendored checker lacking them cannot arm
    the ledger"), not to requeue_check. The draft's local
    DECISION_SCOPE_UNKNOWN / DECISION_DATE_UNKNOWN therefore is not kept
    here; DECISION_DATE_UNKNOWN's underlying concern folds into
    RQ_ENTRY_OPEN above, and DECISION_SCOPE_UNKNOWN's concern (scope-keyed
    entry derivation) does not apply to this script's coverage check,
    which tests trigger-id presence rather than deriving entries from
    scope lines.

    Exit status: 0 clean, 1 any finding, 2 config error (bad invocation,
    unreadable repo_root, or a requeue.json that is not the shape above).
"""
from __future__ import annotations

import json
import re
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path

LEDGER_REL = "decomposition/requeue.json"
DATE_RE = re.compile(r"\b(20\d\d-\d\d-\d\d)\b")
DECISION_HEADER_RE = re.compile(r"^## (D-\d+)\b.*$", re.MULTILINE)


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


class ConfigError(Exception):
    """The ledger cannot be READ, as opposed to one it faults.

    Separated from Finding for the same reason family_check.py separates
    them: a finding says the ledger violates an invariant (exit 1, listed,
    counted, in --json); a config error says no invariant could be
    evaluated at all (exit 2, one line on stderr).
    """


def read(root: Path, rel: str) -> str | None:
    p = root / rel
    return p.read_text(encoding="utf-8") if p.exists() else None


def ratified_decisions(root: Path) -> list[dict]:
    text = read(root, "decomposition/decisions.md")
    if text is None:
        return []
    decisions = []
    for block in re.split(r"(?=^## )", text, flags=re.MULTILINE):
        m = DECISION_HEADER_RE.match(block)
        if m is None:
            continue
        header = block.splitlines()[0]
        if not any(word in header for word in ("ratified", "accepted")):
            continue
        date_m = DATE_RE.search(header)
        decisions.append({"id": m.group(1),
                          "date": date_m.group(1) if date_m else None})
    return decisions


def newest_src_commit_date(root: Path) -> tuple[str | None, bool]:
    """Newest commit date touching src/, and whether git could be trusted.

    Returns (date, unresolved). unresolved=True means git itself could
    not answer the question at all (root is not a work tree, the git
    binary is missing, the command errored or timed out) - this is
    deliberately distinct from a real, working git repository confirming
    zero commits ever touched src/, which returns (None, False) and is a
    genuine "no evidence of drift" rather than "we could not check".
    Callers must not treat the two the same way (never silence).

    The probe excludes merge commits: a merge commit carries no work of
    its own, so its constituent non-merge commits carry their own dates
    for this purpose. CI checks out a synthetic merge ref for pull
    request runs, which synthesizes a merge commit dated at run time and
    would otherwise fire staleness on every PR run regardless of when its
    constituent commits actually landed. The accepted tradeoff: a merge
    that lands only older constituent commits is dated by those
    constituents, not by the merge itself.
    """
    try:
        probe = subprocess.run(
            ["git", "-C", str(root), "rev-parse", "--is-inside-work-tree"],
            capture_output=True, text=True, timeout=30, check=False)
    except (OSError, subprocess.TimeoutExpired):
        return None, True
    if probe.returncode != 0 or probe.stdout.strip() != "true":
        return None, True
    try:
        proc = subprocess.run(
            ["git", "-C", str(root), "log", "-1", "--no-merges",
             "--format=%cs", "--", "src"],
            capture_output=True, text=True, timeout=30, check=False)
    except (OSError, subprocess.TimeoutExpired):
        return None, True
    if proc.returncode != 0:
        return None, True
    out = proc.stdout.strip()
    if not out:
        return None, False
    return (out, False) if DATE_RE.fullmatch(out) else (None, True)


def load_ledger(root: Path) -> dict | None:
    raw = read(root, LEDGER_REL)
    if raw is None:
        return None
    try:
        ledger = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise ConfigError(
            f"{LEDGER_REL} is not valid JSON: {exc}") from exc
    if not isinstance(ledger, dict) or not isinstance(
            ledger.get("entries"), list):
        raise ConfigError(
            f'{LEDGER_REL} must be an object with an "entries" list')
    for entry in ledger["entries"]:
        if not isinstance(entry, dict):
            raise ConfigError(
                f'{LEDGER_REL} "entries" holds a non-object entry')
    return ledger


def check_entries(
        ledger: dict, root: Path
) -> tuple[list[Finding], set[str], list[str]]:
    findings: list[Finding] = []
    triggers: set[str] = set()
    entry_dates: list[str] = []
    for entry in ledger["entries"]:
        eid = entry.get("id", "?")
        trigger = str(entry.get("trigger", "?"))
        triggers.add(trigger)
        entry_date = entry.get("date")
        if entry_date:
            entry_dates.append(entry_date)
        status = entry.get("status")
        if status == "open":
            findings.append(Finding("RQ_ENTRY_OPEN", LEDGER_REL, 0,
                                    f"{eid} trigger={trigger}"))
            continue
        if status != "resolved":
            continue
        resolution = entry.get("resolution") or {}
        cite = resolution.get("cite")
        if not cite:
            findings.append(Finding("RQ_RESOLUTION_UNCITED", LEDGER_REL, 0,
                                    str(eid)))
            continue
        cited_path = str(cite).split("::")[0]
        if not (root / cited_path).is_file():
            findings.append(Finding("RQ_ENTRY_STALE", LEDGER_REL, 0,
                                    f"{eid} cite missing: {cite}"))
        res_date = resolution.get("date")
        if res_date and entry_date and res_date < entry_date:
            findings.append(Finding(
                "RQ_ENTRY_STALE", LEDGER_REL, 0,
                f"{eid} resolution predates trigger: resolution dated "
                f"{res_date}, trigger dated {entry_date}"))
        if resolution.get("by") and \
                resolution.get("by") == entry.get("implemented_by"):
            findings.append(Finding(
                "RQ_RESOLUTION_UNCITED", LEDGER_REL, 0,
                f"{eid} resolver {resolution['by']} is the wave's "
                f"implementor; a self-certified resolution is not a "
                f"citation (verification separation)"))
    return findings, triggers, entry_dates


TRIGGER_SEP_RE = re.compile(r"[\s:,;/()]+")


def trigger_tokens(trigger: str) -> set[str]:
    """Split a trigger string on separators that join distinct triggers.

    Deliberately does NOT split on `-` or `.`: those are part of a single
    id's own shape (`D-001`, a dotted sub-decision `D-1.2`), so a token
    survives whole or not at all. A regex-boundary substring search would
    let `D-1.2` discharge `D-1` (the `.` reads as a word boundary); exact
    equality on these tokens never does.
    """
    return {tok for tok in TRIGGER_SEP_RE.split(trigger) if tok}


def check_decision_coverage(decisions: list[dict],
                            triggers: set[str]) -> list[Finding]:
    findings: list[Finding] = []
    all_tokens = {tok for t in triggers for tok in trigger_tokens(t)}
    for d in decisions:
        if d["date"] is None:
            findings.append(Finding(
                "RQ_ENTRY_OPEN", LEDGER_REL, 0,
                f"{d['id']} ratified with no machine-parsable date; "
                f"requeue coverage for it cannot be verified"))
        if d["id"] not in all_tokens:
            findings.append(Finding(
                "RQ_ENTRY_OPEN", LEDGER_REL, 0,
                f"{d['id']} has no ledger entry naming it as a trigger"))
    return findings


def check_ledger_recency(decisions: list[dict], entry_dates: list[str],
                         src_date: str | None, src_unresolved: bool,
                         ledger_has_entries: bool) -> list[Finding]:
    findings: list[Finding] = []
    newest_ledger = max(entry_dates) if entry_dates else None
    candidates = [(f"decision {d['id']}", d["date"])
                  for d in decisions if d["date"]]
    if src_date:
        candidates.append(("src-touching commit", src_date))
    for label, date in candidates:
        if newest_ledger is None or date > newest_ledger:
            findings.append(Finding(
                "RQ_ENTRY_STALE", LEDGER_REL, 0,
                f"{label} ({date}) outran the ledger (newest ledger entry "
                f"dated {newest_ledger or 'none'})"))
    if src_unresolved and ledger_has_entries:
        findings.append(Finding(
            "RQ_ENTRY_STALE", LEDGER_REL, 0,
            "newest src-touching commit could not be determined (not a "
            "git work tree, git is unavailable, or the command failed); "
            "ledger recency against source changes cannot be verified"))
    return findings


def check_l2_recency(root: Path, decisions: list[dict],
                     src_date: str | None) -> list[Finding]:
    amendment_dates = [d["date"] for d in decisions if d["date"]]
    if src_date:
        amendment_dates.append(src_date)
    if not amendment_dates:
        return []
    newest = max(amendment_dates)
    dv_dates = []
    findings_dir = root / "docs" / "findings"
    if findings_dir.is_dir():
        for p in findings_dir.glob("*decomp-validation*.md"):
            m = DATE_RE.search(p.name)
            if m:
                dv_dates.append(m.group(1))
    newest_dv = max(dv_dates) if dv_dates else None
    if newest_dv is None or newest_dv < newest:
        return [Finding(
            "RQ_L2_RERUN_MISSING", "docs/findings", 0,
            f"newest amendment evidence {newest} has no decomp-validation "
            f"findings doc on or after it (newest run: "
            f"{newest_dv or 'none'})")]
    return []


def write_json(path: str, findings: list[Finding]) -> None:
    Path(path).write_text(
        json.dumps([f.as_dict() for f in findings], indent=2))


def main(argv: list[str]) -> int:
    args = argv[1:]
    if len(args) not in (1, 3):
        print("usage: requeue_check.py <repo_root> [--json PATH]",
              file=sys.stderr)
        return 2
    json_path = None
    if len(args) == 3:
        if args[1] != "--json":
            print("usage: requeue_check.py <repo_root> [--json PATH]",
                  file=sys.stderr)
            return 2
        json_path = args[2]
    root = Path(args[0]).resolve()
    if not root.is_dir():
        print(f"not a directory: {root}", file=sys.stderr)
        return 2

    try:
        ledger = load_ledger(root)
    except ConfigError as exc:
        print(f"requeue_check: {exc}", file=sys.stderr)
        return 2

    findings: list[Finding] = []
    if ledger is None:
        findings.append(Finding("RQ_LEDGER_MISSING", LEDGER_REL, 0,
                                f"{LEDGER_REL} is absent"))
    else:
        entry_findings, triggers, entry_dates = check_entries(ledger, root)
        decisions = ratified_decisions(root)
        src_date, src_unresolved = newest_src_commit_date(root)
        findings.extend(entry_findings)
        findings.extend(check_decision_coverage(decisions, triggers))
        findings.extend(check_ledger_recency(
            decisions, entry_dates, src_date, src_unresolved,
            bool(ledger["entries"])))
        findings.extend(check_l2_recency(root, decisions, src_date))

    for finding in findings:
        print(finding.render())
    if json_path is not None:
        write_json(json_path, findings)
    print(f"requeue_check: {len(findings)} finding(s)")
    return 1 if findings else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
