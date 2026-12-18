#!/usr/bin/env python3
"""handoff_index: generate HANDOFF.md, the package entry point for whoever
builds this (human or agent). Reads the manifest, decisions.md, rfi.md, and
the *_report.txt files the Phase 7 gates wrote, and emits reading order,
authority precedence, a machine-derived verdict, open items, verify
commands, residue ownership, and the RFI protocol.

The Verdict line is derived from the trace/chain/iface/boot report RESULT
lines - this script runs nothing and asserts nothing (a self-asserted
verdict would be exactly the self-assessment the pipeline forbids). A
missing report reads "NOT verified", never "clean". Degrades gracefully on
missing decisions.md/rfi.md/reports. Stdlib only.
Usage: handoff_index.py --project <root>
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from datetime import date
from pathlib import Path

# Same grammars as chain_check (decisions) and ladder.md (rfi.md).
DEC_HEAD_RE = re.compile(
    r"^## (D-\d+) \| ([0-9-]+) \| (\w+) \| scope:\s*(.*)$", re.MULTILINE)
DEFERS_RE = re.compile(r"^Defers:\s*(.*)$", re.MULTILINE)
TWO_WAY_RE = re.compile(r"^Door:\s*two-way\s*\((revisit:[^)]*)\)", re.MULTILINE)
RFI_HEAD_RE = re.compile(
    r"^## (R-\d+) \| ([0-9-]+) \| (open|answered) \| scope:\s*(.*)$", re.MULTILINE)
REPORTS = ("trace", "chain", "iface", "boot")


def norm(raw):
    return [{"id": x} if isinstance(x, str) else x for x in (raw or [])]


def read(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8")
    except OSError:
        return ""


def report_verdict(d: Path, name: str) -> str:
    text = read(d / f"{name}_report.txt")
    if not text:
        return "NOT verified"
    for ln in reversed(text.splitlines()):
        if ln.startswith("RESULT:"):
            detail = ln.split(":", 1)[1].strip()
            return "clean" if detail == "clean" else f"DIRTY ({detail})"
    return "NOT verified"


def decision_blocks(text: str) -> list[dict]:
    out: list[dict] = []
    heads = [(m.start(), m) for m in DEC_HEAD_RE.finditer(text)]
    bounds = [m.start() for m in re.finditer(r"^## ", text, re.MULTILINE)] + [len(text)]
    for pos, m in heads:
        end = min((b for b in bounds if b > pos), default=len(text))
        out.append({"id": m.group(1), "status": m.group(3).lower(),
                    "body": text[pos:end]})
    return out


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--project", required=True, type=Path)
    args = ap.parse_args(argv)
    d = args.project / "decomposition"
    try:
        man = json.loads((d / "manifest.json").read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        print(f"handoff_index: cannot read manifest: {exc}", file=sys.stderr)
        return 2
    retained = norm(man.get("retained"))
    domain = norm(man.get("domain_nodes"))
    excluded = norm(man.get("excluded"))
    features = man.get("features", [])
    entrypoint = (man.get("entrypoint") or "").strip()
    residue = [e for e in retained + domain
               if e.get("shape") == "residue" or not e.get("trace", True)]
    traced = sum(1 for e in retained + domain if e.get("trace", True))
    prio = {}
    for e in retained + domain:
        prio[e.get("priority", "unset")] = prio.get(e.get("priority", "unset"), 0) + 1

    # Machine-derived verdict, one dimension per report artifact.
    verdicts = {name: report_verdict(d, name) for name in REPORTS}
    if not entrypoint:
        verdicts["boot"] = "n/a (no entrypoint)"
    verdict_line = "; ".join(f"{name} {verdicts[name]}" for name in REPORTS)

    # Open items: everything a builder must read before trusting the green.
    open_items: list[str] = []
    for m in RFI_HEAD_RE.finditer(read(d / "rfi.md")):
        if m.group(3) == "open":
            open_items.append(f"open RFI {m.group(1)} | scope: {m.group(4)}")
    for dec in decision_blocks(read(d / "decisions.md")):
        for val in DEFERS_RE.findall(dec["body"]):
            val = val.strip().rstrip(".")
            if not val.lower().startswith("none"):
                open_items.append(f"{dec['id']} defers: {val}")
        tw = TWO_WAY_RE.search(dec["body"])
        if tw:
            open_items.append(f"two-way door {dec['id']} ({tw.group(1)})")
    for e in retained + domain:
        if e.get("deferred_acceptance"):
            open_items.append(f"deferred acceptance: {e['id']} "
                              f"({e.get('deferred_acceptance')})")

    # The stamp is the author's local calendar date, not UTC: it dates the
    # handoff for whoever is standing at the machine that generated it.
    generated = date.today().isoformat()  # noqa: DTZ011 - local

    text = f"""# HANDOFF - {man.get('project', args.project.name)}

Generated {generated}. This file is the entry point to the
decomposition package. Read in this order; verify before building.

Verdict: {verdict_line}
(Derived from decomposition/*_report.txt RESULT lines; regenerate them with
the verify commands below. "NOT verified" means the report is missing - it
never means clean.)

## Inventory
- features: {len(features)}; traced nodes: {traced}
  (generic {len(retained)}, domain {len(domain)}); excluded: {len(excluded)};
  residue/human-owned: {len(residue)}
- priority mix: {', '.join(f"{k}={v}" for k, v in sorted(prio.items()))}
- stack: {man.get('stack', 'unspecified')}; ontology version: {man.get('ontology_version', 'unpinned')}
- entrypoint: {entrypoint or 'none declared'}

## Open items (read before building)
"""
    for item in open_items:
        text += f"- {item}\n"
    if not open_items:
        text += "- none\n"
    text += """
## Reading order
1. decomposition/00_idea.md - intent, stakeholders, goals
2. decomposition/01_spec.md - EARS requirements (one per node, with Acceptance/Fit)
3. decomposition/glossary.md - binding term definitions; when a word here
   conflicts with usage elsewhere, this file wins
4. decomposition/04_acceptance.md - user-facing acceptance scenarios per feature
   (plus the ## runtime section for rt./ops./sec. nodes)
5. decomposition/05_flows.md - core flows per feature (who talks to whom, with what events)
6. decomposition/03_components.md and 02_logic.md - structure and behavior models
7. decomposition/manifest.json - the ledger: every node, rev, shape, priority
8. decomposition/decisions.md - ratified cross-cutting decisions (binding,
   including their Defers: landings)
9. decomposition/assumptions.md - unvalidated guesses; check before relying
10. decomposition/exclusions.md - intentional absences; do not add these back
11. src/ and tests/ - contract-bearing stubs and their gates

## Authority precedence (when artifacts disagree)
decisions.md (ratified) > manifest.json (revs, scope) > 01_spec.md >
contract docstrings in src/ > 02/03 design docs > code bodies.
A disagreement between layers is a defect: file an RFI (below); never guess.

## Verify before and during build
    python <skill>/scripts/chain_check.py --project . --out decomposition/chain_report.txt
    python <skill>/scripts/trace_check.py --manifest decomposition/manifest.json --src src --tests tests --project . --out decomposition/trace_report.txt
    python <skill>/scripts/iface_check.py --manifest decomposition/manifest.json --src src --components decomposition/03_components.md --out decomposition/iface_report.txt
"""
    if entrypoint:
        text += ("    python <skill>/scripts/boot_check.py --project . "
                 "--out decomposition/boot_report.txt\n")
    text += """    python <skill>/scripts/pytest_budget.py --project .
All must be clean at every wave close-out; the Verdict line above is derived
from exactly these reports. STALE_REV findings are your requeue list after
any ratified decision.

## Residue - human-owned, do not implement unilaterally
"""
    for e in residue:
        text += f"- {e['id']}: {e.get('reason', 'see manifest')} (owner: {e.get('owner', 'user')})\n"
    if not residue:
        text += "- none\n"
    text += """
## RFI protocol (questions back to the owner)
Append to decomposition/rfi.md (header grammar is normative - ladder.md):
    ## R-00N | <date> | open | scope: <node ids>
    Question: <one precise question, with the two interpretations you see>
Mark answered RFIs by flipping open -> answered and adding an Answer: line.
Answered RFIs may trigger a decisions.md entry and rev bumps; rerun the
verify commands after any answer. Never resolve an ambiguity by picking
silently - a wrong guess costs more than the question.
"""
    (args.project / "HANDOFF.md").write_text(text, encoding="utf-8")
    print(f"wrote {args.project / 'HANDOFF.md'}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
