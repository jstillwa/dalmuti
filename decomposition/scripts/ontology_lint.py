#!/usr/bin/env python3
"""ontology_lint: well-formedness check for the concern ontology CSV.

Checks: required columns present, node ids unique and well-formed,
every parent_id refers to an existing node, no empty questions on
non-container rows. Exit 0 clean, 1 findings, 2 input error.

Accepts either a direct <ontology.csv> path (native mode) or a repo-root
directory (entry mode, matching the v0.6 close-out gate's uniform
`python3 <script> <repo_root> [--json PATH]` invocation): a decomposed
project has no per-project ontology CSV of its own, so entry mode reads
decomposition/ontology.csv under that root if present, else the ontology
CSV bundled with this skill.

Native mode prints each finding as `line N: CODE: detail` (or `CODE:
detail` when no single line applies), unchanged since v0.2.0. Entry mode
prints the gate-parseable `CODE ontology.csv:N detail` shape every other
v0.6 checker uses, so closeout_gate.py's canary grading and finding
propagation can parse ontology_lint's output the same way it parses every
other pinned checker's; native-mode output and native-mode --json are
untouched.
"""

from __future__ import annotations

import csv
import json
import re
import sys
from dataclasses import dataclass
from pathlib import Path

REQUIRED = ["node_id", "parent_id", "name", "kind", "question",
            "applicability", "source_catalog", "quality_attributes",
            "implied_artifacts", "verification"]
ID_RE = re.compile(r"^[a-z0-9][a-z0-9_.\-]*$")
CONTAINER_KINDS = {"root", "quality", "functional", "cross_cutting",
                   "domain_structural", "domain_content"}
BUNDLED_ONTOLOGY = Path(__file__).resolve().parent.parent / "references" / \
    "ontology.csv"


@dataclass
class _Finding:
    code: str
    line: int
    message: str

    def native(self) -> str:
        if not self.line:
            return f"{self.code}: {self.message}" if self.message \
                else self.code
        if not self.message:
            return f"line {self.line}: {self.code}"
        return f"line {self.line}: {self.code}: {self.message}"

    def entry_mode(self) -> str:
        return f"{self.code} ontology.csv:{self.line} {self.message}".rstrip()


def _resolve_csv_path(target: Path) -> Path | None:
    if not target.is_dir():
        return target
    candidate = target / "decomposition" / "ontology.csv"
    if candidate.is_file():
        return candidate
    return BUNDLED_ONTOLOGY if BUNDLED_ONTOLOGY.is_file() else None


def lint(rows: list[dict]) -> list[_Finding]:
    findings: list[_Finding] = []
    missing_cols = [c for c in REQUIRED if c not in rows[0]]
    if missing_cols:
        findings.append(_Finding("MISSING_COLUMNS", 0,
                                 ", ".join(missing_cols)))

    ids: list[str] = []
    for n, row in enumerate(rows, start=2):  # header is line 1
        nid = (row.get("node_id") or "").strip()
        if not nid:
            findings.append(_Finding("EMPTY_ID", n, ""))
            continue
        if not ID_RE.match(nid):
            findings.append(_Finding("BAD_ID_FORMAT", n, nid))
        ids.append(nid)

    dupes = sorted({i for i in ids if ids.count(i) > 1})
    for d in dupes:
        findings.append(_Finding("DUPLICATE_ID", 0, d))

    id_set = set(ids)
    for n, row in enumerate(rows, start=2):
        parent = (row.get("parent_id") or "").strip()
        if parent and parent not in id_set:
            findings.append(_Finding(
                "UNKNOWN_PARENT", n,
                f"{parent} (node {row.get('node_id')})"))
        kind = (row.get("kind") or "").strip()
        question = (row.get("question") or "").strip()
        # Leaf rows (have a verification entry) should carry a question.
        if (row.get("verification") or "").strip() and not question:
            findings.append(_Finding("LEAF_WITHOUT_QUESTION", n,
                                     str(row.get("node_id"))))
        if kind and kind not in CONTAINER_KINDS:
            findings.append(_Finding(
                "UNKNOWN_KIND", n, f"{kind} (node {row.get('node_id')})"))
    return findings


def main(argv: list[str]) -> int:
    if len(argv) not in (1, 3):
        print("usage: ontology_lint.py <ontology.csv | repo_root> "
              "[--json PATH]", file=sys.stderr)
        return 2
    json_path = None
    if len(argv) == 3:
        if argv[1] != "--json":
            print("usage: ontology_lint.py <ontology.csv | repo_root> "
                  "[--json PATH]", file=sys.stderr)
            return 2
        json_path = argv[2]
    target = Path(argv[0])
    entry_mode = target.is_dir()
    path = _resolve_csv_path(target)
    if path is None:
        print(f"ontology_lint: no ontology CSV found: neither "
              f"{target / 'decomposition' / 'ontology.csv'} nor a bundled "
              f"{BUNDLED_ONTOLOGY.name} next to this script exist",
              file=sys.stderr)
        return 2
    try:
        rows = list(csv.DictReader(path.open(encoding="utf-8")))
    except OSError as exc:
        print(f"ontology_lint: {exc}", file=sys.stderr)
        return 2
    if not rows:
        print("ontology_lint: empty file", file=sys.stderr)
        return 2

    findings = lint(rows)
    for f in findings:
        print(f.entry_mode() if entry_mode else f.native())
    print("RESULT: clean" if not findings else f"RESULT: {len(findings)} finding(s)")
    if json_path is not None:
        try:
            Path(json_path).parent.mkdir(parents=True, exist_ok=True)
            if entry_mode:
                payload = [{"code": f.code, "path": "ontology.csv",
                           "line": f.line, "message": f.message}
                          for f in findings]
            else:
                payload = [f.native() for f in findings]
            Path(json_path).write_text(json.dumps(payload, indent=2))
        except OSError as exc:
            print(f"ontology_lint: cannot write --json: {exc}",
                  file=sys.stderr)
            return 2
    return 0 if not findings else 1


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
