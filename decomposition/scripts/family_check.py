#!/usr/bin/env python3
"""family_check: enumeration families as manifest-declared, source-derived
cell sets, with mandatory cell-coverage.

WHAT IT CHECKS (invariant family)
    decomposition/manifest.json carries a top-level "families" block
    ({"schema": 1, "entries": [...]}) - one entry per enumerable quantifier
    ("per X", "each Y", "every Z") in a must-priority node's acceptance.
    Every entry names a SOURCE ARTIFACT (never a literal cell list) from
    which its current cell set is re-derived at check time: an enum class's
    members, a flag constant's elements, an AST call-site sweep, a dict
    parameter's fill lattice, or a decision record's committed shapes. A
    cell is covered when the family's gate module carries a matching case,
    or its code predicate holds. A new enum member, flag, call site, or
    committed shape enters the cell set by existing in the source, so it
    fails the build until covered.

INPUTS
    <repo_root>/decomposition/manifest.json  - the "families" block
    <repo_root>/tests/test_gate_*.py         - gate modules holding the cells
    whatever source artifacts each entry's "source" pointer names

FINDING CODES
    FAMILY_SOURCE_MISSING  the manifest is absent, or an entry's source
                           pointer resolves to nothing in this tree - raised
                           PER ARTIFACT, so a multi-artifact entry whose
                           second artifact was renamed away still reports it
    FAMILY_LITERAL_CELLS   an entry inlines a hand-listed cell set instead
                           of naming a source (rejected by construction)
    FAMILY_CELL_UNCOVERED  a source-derived cell has no matching case in
                           its gate, or fails the family's code predicate
    FAMILY_EMITTER_MISSING a decision_states entry's named emitter does not
                           exist in its emitter artifact, or its probe
                           crashed before producing a verdict

    Exit status: 0 clean, 1 any finding, 2 usage/config error. A config
    error is a manifest this checker cannot READ - absent, unparseable, or
    carrying a "families" block of the wrong shape - or an entry naming an
    unknown check; it exits 2 with a one-line message rather than a
    traceback, and never masquerades as a clean run or a finding.

REFERENCE_FAMILIES documents the six family entries this repo's manifest is
expected to declare (family_id, invariant, source, check, defect_ids); it is
not read at runtime - load_families reads only decomposition/manifest.json.
"""
from __future__ import annotations

import ast
import json
import os
import re
import subprocess
import sys
import textwrap
from dataclasses import dataclass
from pathlib import Path

REFERENCE_FAMILIES: list[dict] = [
    {
        "family_id": "FAM-01-auto-action-counter",
        "invariant": "every AutoAction member applying a player-move reaches "
                     "telemetry.increment('auto_actions_taken')",
        "source": {"kind": "enum_members",
                   "artifact": "src/dalmuti4/pacing.py",
                   "symbol": "AutoAction"},
        "exempt": {"ESCALATE_TO_HOST": "not a move on a player's behalf",
                   "EXPIRE_LOBBY": "not a move on a player's behalf",
                   "NONE": "sentinel, no action applied"},
        "check": "enum_counter_reach",
        "defect_ids": ["DEF-36"],
    },
    {
        "family_id": "FAM-02-create-flag-order",
        "invariant": "every create-flag x round-count-order cell parses "
                     "round_limit (gate must carry each cell)",
        "source": {"kind": "flag_tuple", "symbol": "_CREATE_FLAGS",
                   "artifacts": ["src/dalmuti4/adapters/mattermost.py",
                                 "src/dalmuti4/adapters/slack.py"]},
        "gates": {"src/dalmuti4/adapters/mattermost.py":
                  "tests/test_gate_dom_adapter_mattermost.py",
                  "src/dalmuti4/adapters/slack.py":
                  "tests/test_gate_dom_adapter_slack.py"},
        "check": "flag_order_cells",
        "defect_ids": ["DEF-11"],
    },
    {
        "family_id": "FAM-03-connect-redaction",
        "invariant": "every psycopg.connect call site sits inside a "
                     "DSN-redaction boundary",
        "source": {"kind": "callsite_sweep", "artifact": "src",
                   "symbol": "psycopg.connect"},
        "check": "connect_redaction",
        "defect_ids": ["DEF-37"],
    },
    {
        "family_id": "FAM-04-consumed-subset-authenticated",
        "invariant": "identity fields an adapter consumes into a GameCommand "
                     "are a subset of the fields its auth scheme covers",
        "source": {"kind": "module_set",
                   "artifacts": ["src/dalmuti4/adapters/mattermost.py",
                                 "src/dalmuti4/adapters/slack.py"],
                   "symbols": {"src/dalmuti4/adapters/mattermost.py":
                               "_action_to_command",
                               "src/dalmuti4/adapters/slack.py":
                               "_interaction_to_command"}},
        "check": "consumed_subset",
        "defect_ids": ["DEF-08"],
    },
    {
        "family_id": "FAM-05-taxation-fill",
        "invariant": "settle_taxation terminates with a settled round for "
                     "every fill cell of its chosen dict {empty,partial,full}",
        "source": {"kind": "dict_param_fill",
                   "artifact": "src/dalmuti4/engine/game.py",
                   "symbol": "settle_taxation", "param": "chosen"},
        "check": "settle_fill_probe",
        "defect_ids": ["DEF-20"],
    },
    {
        "family_id": "FAM-06-auto-decline-shapes",
        "invariant": "every committed auto-decline shape yields >= 1 "
                     "Surface.ANNOUNCEMENT view",
        "source": {"kind": "decision_states",
                   "artifact": "decomposition/decisions.md",
                   "decision": "D-023",
                   "emitter": "notify_revolution_declined_by_default",
                   "emitter_artifact": "src/dalmuti4/pacing.py"},
        "check": "decline_shape_probe",
        "defect_ids": ["DEF-35"],
    },
]

INCREMENT = 'increment("auto_actions_taken")'
ORDER_VALUES = ("rounds-first", "rounds-last")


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


def read(root: Path, rel: str) -> str | None:
    p = root / rel
    return p.read_text() if p.exists() else None


def body_of(text: str, fn: str) -> tuple[str, int] | None:
    lines = text.splitlines()
    for i, line in enumerate(lines):
        if re.search(rf"def {re.escape(fn)}\(", line):
            indent = len(line) - len(line.lstrip())
            body = []
            for nxt in lines[i + 1:]:
                if nxt.strip() and (len(nxt) - len(nxt.lstrip())) <= indent:
                    break
                body.append(nxt)
            return "\n".join(body), i + 1
    return None


def enum_members(text: str, symbol: str) -> dict[str, str] | None:
    tree = ast.parse(text)
    for node in ast.walk(tree):
        if isinstance(node, ast.ClassDef) and node.name == symbol:
            members = {}
            for stmt in node.body:
                if isinstance(stmt, ast.Assign) and len(stmt.targets) == 1 \
                        and isinstance(stmt.targets[0], ast.Name) \
                        and isinstance(stmt.value, ast.Constant) \
                        and isinstance(stmt.value.value, str):
                    members[stmt.targets[0].id] = stmt.value.value
            return members
    return None


def check_enum_counter_reach(root: Path, fam: dict) -> list[Finding] | None:
    src_rel = fam["source"]["artifact"]
    pacing = read(root, src_rel)
    if pacing is None:
        return None
    members = enum_members(pacing, fam["source"]["symbol"])
    if members is None:
        return None
    commands = read(root, "src/dalmuti4/commands.py") or ""
    in_family = {n: v for n, v in members.items() if n not in fam["exempt"]}
    findings: list[Finding] = []
    routed = [n for n, v in in_family.items()
              if body_of(pacing, f"_apply_{v}") is None]
    for name in in_family:
        if f"AutoAction.{name}" not in pacing:
            findings.append(Finding(
                "FAMILY_CELL_UNCOVERED", src_rel, 0,
                f"{fam['family_id']} member {name}: no Scheduler dispatch "
                f"branch or handler references it"))
    if routed and ("route(" in pacing or "auto_action_command" in pacing) \
            and INCREMENT not in commands:
        findings.append(Finding(
            "FAMILY_CELL_UNCOVERED", "src/dalmuti4/commands.py", 0,
            f"{fam['family_id']} routed cells {sorted(routed)}: "
            f"commands.route applies moves on a player's behalf but never "
            f"reaches telemetry.{INCREMENT}"))
    for name, value in in_family.items():
        found = body_of(pacing, f"_apply_{value}")
        if found is None:
            continue
        body, line = found
        if "commit_turn" in body and INCREMENT not in body:
            findings.append(Finding(
                "FAMILY_CELL_UNCOVERED", src_rel, line,
                f"{fam['family_id']} cell {name}: _apply_{value} commits a "
                f"player-move and never increments auto_actions_taken"))
    return findings


def create_strings(gate_text: str) -> list[str]:
    return [node.value for node in ast.walk(ast.parse(gate_text))
            if isinstance(node, ast.Constant) and isinstance(node.value, str)
            and "create " in node.value and "\n" not in node.value]


def flag_enumeration(adapter_text: str, symbol: str) -> list[str]:
    """The create-flag tokens, derived from the adapter source itself.

    Preferred source: the named module constant (a tuple of flag strings).
    Fallback for trees predating the constant: string constants of flag
    shape used in `in`/`not in` comparisons on the token stream.
    """
    tree = ast.parse(adapter_text)
    for node in ast.walk(tree):
        if isinstance(node, ast.Assign) and any(
                isinstance(t, ast.Name) and t.id == symbol
                for t in node.targets) \
                and isinstance(node.value, (ast.Tuple, ast.List, ast.Set)):
            return [e.value for e in node.value.elts
                    if isinstance(e, ast.Constant)
                    and isinstance(e.value, str)]
    flags: list[str] = []
    for node in ast.walk(tree):
        if not (isinstance(node, ast.Compare) and len(node.ops) == 1
                and isinstance(node.ops[0], (ast.In, ast.NotIn))):
            continue
        comparator = node.comparators[0]
        if isinstance(comparator, (ast.Tuple, ast.List, ast.Set)):
            candidates, stream = list(comparator.elts), node.left
        else:
            candidates, stream = [node.left], comparator
        if "tokens" not in ast.unparse(stream):
            continue
        for c in candidates:
            if isinstance(c, ast.Constant) and isinstance(c.value, str) \
                    and re.fullmatch(r"[a-z]+(-[a-z]+)+", c.value) \
                    and c.value not in flags:
                flags.append(c.value)
    return flags


def check_flag_order_cells(root: Path, fam: dict) -> list[Finding] | None:
    any_source = False
    findings: list[Finding] = []
    gates = fam.get("gates", {})
    symbol = fam["source"]["symbol"]
    for adapter_rel in fam["source"]["artifacts"]:
        text = read(root, adapter_rel)
        if text is None:
            findings.append(Finding(
                "FAMILY_SOURCE_MISSING", adapter_rel, 0,
                f"{fam['family_id']} source artifact not found in this tree"))
            continue
        flags = flag_enumeration(text, symbol)
        if not flags:
            findings.append(Finding(
                "FAMILY_SOURCE_MISSING", adapter_rel, 0,
                f"{fam['family_id']} source {symbol} enumerates no flag in "
                f"this artifact"))
            continue
        any_source = True
        gate_rel = gates.get(adapter_rel)
        gate_text = read(root, gate_rel) if gate_rel else None
        if gate_text is None:
            # No gate to mine create-strings from at all: every flag x order
            # cell this source can derive is uncovered by construction (the
            # no-flag/rounds-only cell needs a gate to detect, so it is left
            # out of this branch's enumeration).
            detail = (f"gate module {gate_rel} not found" if gate_rel
                      else "no gate module configured for this source")
            for f in flags:
                for order in ORDER_VALUES:
                    findings.append(Finding(
                        "FAMILY_CELL_UNCOVERED", adapter_rel, 0,
                        f"{fam['family_id']} cell {f}/{order}: {detail}"))
            continue
        covered: set[tuple[str, str]] = set()
        for s in create_strings(gate_text):
            tokens = s.split()
            digit_idx = [i for i, t in enumerate(tokens) if t.isdigit()]
            flag_idx = {f: i for f in flags for i, t in enumerate(tokens)
                        if t == f}
            if digit_idx and not flag_idx:
                covered.add(("no-flag", "rounds-only"))
            for f, fi in flag_idx.items():
                if any(di < fi for di in digit_idx):
                    covered.add((f, "rounds-first"))
                if any(di > fi for di in digit_idx):
                    covered.add((f, "rounds-last"))
        cells = [("no-flag", "rounds-only")] + \
                [(f, order) for f in flags for order in ORDER_VALUES]
        for cell in cells:
            if cell not in covered:
                findings.append(Finding(
                    "FAMILY_CELL_UNCOVERED", gate_rel, 0,
                    f"{fam['family_id']} {adapter_rel}: cell "
                    f"{cell[0]}/{cell[1]} has no create case in {gate_rel}"))
    return findings if (any_source or findings) else None


def check_connect_redaction(root: Path, fam: dict) -> list[Finding] | None:
    artifact = fam["source"]["artifact"]
    src_root = root / artifact
    if not src_root.exists():
        return [Finding(
            "FAMILY_SOURCE_MISSING", artifact, 0,
            f"{fam['family_id']} source tree not found in this tree")]
    findings: list[Finding] = []
    seen = False
    for p in sorted(src_root.rglob("*.py")):
        text = p.read_text()
        if "connect(" not in text:
            continue
        tree = ast.parse(text)
        funcs = [n for n in ast.walk(tree)
                 if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))]
        for node in ast.walk(tree):
            if not (isinstance(node, ast.Call)
                    and isinstance(node.func, ast.Attribute)
                    and node.func.attr == "connect"
                    and isinstance(node.func.value, ast.Name)
                    and node.func.value.id == "psycopg"):
                continue
            seen = True
            enclosing = None
            for f in funcs:
                if f.lineno <= node.lineno <= (f.end_lineno or f.lineno) \
                        and (enclosing is None or f.lineno > enclosing.lineno):
                    enclosing = f
            fname = enclosing.name if enclosing else "<module>"
            fsrc = ast.unparse(enclosing) if enclosing else text
            if "redact_dsn" not in fsrc and "_connect_redacted" not in fname:
                findings.append(Finding(
                    "FAMILY_CELL_UNCOVERED", str(p.relative_to(root)),
                    node.lineno,
                    f"{fam['family_id']} in {fname}(): psycopg.connect "
                    f"outside any DSN-redaction boundary"))
    if not seen:
        findings.append(Finding(
            "FAMILY_SOURCE_MISSING", artifact, 0,
            f"{fam['family_id']} source {fam['source']['symbol']} has no "
            f"call site under {artifact} in this tree"))
    return findings


def check_consumed_subset(root: Path, fam: dict) -> list[Finding] | None:
    findings: list[Finding] = []
    seen = False
    # Each adapter names its own interactive-callback handler; the family's
    # source carries the per-artifact map, so an adapter whose handler is
    # spelled differently is covered rather than reported as missing.
    symbols = fam["source"].get("symbols") or {}
    for rel in fam["source"]["artifacts"]:
        symbol = symbols.get(rel, "_action_to_command")
        src = read(root, rel)
        if src is None:
            findings.append(Finding(
                "FAMILY_SOURCE_MISSING", rel, 0,
                f"{fam['family_id']} source artifact not found in this tree"))
            continue
        m = re.search(rf"def {re.escape(symbol)}\(.*?(?=\n    def |\n\ndef |\Z)",
                      src, re.DOTALL)
        if m is None:
            findings.append(Finding(
                "FAMILY_SOURCE_MISSING", rel, 0,
                f"{fam['family_id']} source {symbol} not found in "
                f"this artifact"))
            continue
        seen = True
        if re.search(r"actor_id\s*=\s*(str\()?\s*user_id",
                     m.group(0)) is None:
            continue
        # `base` must be an argument of an hmac.new(...) call. The argument
        # list is matched paren-balanced to one level so a key built by a
        # nested call (`hmac.new(secret.encode("utf-8"), base, ...)`) still
        # reads as the whole-body HMAC it is, and \b anchors keep `database`
        # and friends from standing in for the base.
        whole_body = ("signing_base_string" in src
                      and re.search(r"hmac\.new\((?:[^()]|\([^()]*\))*\bbase\b",
                                    src) is not None)
        base = re.search(r"def action_signing_base\(([^)]*)\)", src, re.DOTALL)
        actor_bound = base is not None and re.search(
            r"recipient|actor|\buser", base.group(1)) is not None
        if not (whole_body or actor_bound):
            findings.append(Finding(
                "FAMILY_CELL_UNCOVERED", rel, 0,
                f"{fam['family_id']} {symbol} binds actor_id from "
                f"envelope user_id, but the auth scheme covers no "
                f"actor/recipient identity (consumed set not a subset of "
                f"the authenticated set)"))
    return findings if (seen or findings) else None


FILL_DRIVER = textwrap.dedent("""
    import json, sys, traceback
    from random import Random
    from dalmuti4.engine import game as eg

    started = {"variant": "great-dalmuti", "seats": ["u0", "u1", "u2", "u3"],
               "lobby_state": "started", "host_seat": 0, "round_limit": None}
    one = eg.deal_new_game(started, Random(7))
    completed = dict(one, finish_order=[2, 0, 3, 1], current_seat=None)
    dealt = eg.deal_next_round(completed, Random(11))
    hierarchy = [r["seat_index"] for r in sorted(
        dealt["roles"], key=lambda r: r["rank_in_hierarchy"])]
    top = hierarchy[0]
    hand = {int(k): int(v) for k, v in dict(dealt["hands"][top]
            if top in dealt["hands"] else dealt["hands"][str(top)]).items()}
    full = {}
    need = 2
    for r in sorted(hand):
        take = min(hand[r], need)
        if take:
            full[r] = take
            need -= take
        if not need:
            break
    partial_rank = next(iter(full))
    cells = {"empty": {}, "partial": {top: {partial_rank: 1}},
             "full": {top: dict(full)}}
    results = {}
    for name, chosen in cells.items():
        try:
            settled = eg.settle_taxation(dict(dealt), chosen=chosen)
            results[name] = ("settled" if settled.get("taxation_result")
                             else "no-result")
        except Exception as exc:
            tb = traceback.extract_tb(sys.exc_info()[2])[-1]
            results[name] = (f"RAISED {type(exc).__name__}: {exc} at "
                             f"{tb.filename.rsplit('/', 1)[-1]}:{tb.lineno}")
    print(json.dumps(results))
""")

SHAPE_DRIVER = textwrap.dedent("""
    import json
    from dalmuti4 import pacing
    from dalmuti4.contracts import GameRecord, Surface, Variant

    def rec(state):
        return GameRecord("G1", 7, Variant.GREAT_DALMUTI, "active", state)

    shapes = {
        "leader-seated": {"seats": ["p0", "p1", "p2", "p3"],
                          "current_seat": 2},
        "leaderless-window-open": {"seats": ["p0", "p1", "p2", "p3"],
                                   "current_seat": None,
                                   "taxation_window": {"0": 2, "1": 1}},
    }
    out = {}
    for name, state in shapes.items():
        views = pacing.notify_revolution_declined_by_default(rec(state))
        out[name] = sum(1 for v in views if v.surface is Surface.ANNOUNCEMENT)
    print(json.dumps(out))
""")


def run_probe(root: Path, driver: str) -> dict | str:
    env = {"PYTHONPATH": str(root / "src"), "PYTHONDONTWRITEBYTECODE": "1",
           "PATH": os.environ.get("PATH", "/usr/bin:/bin")}
    proc = subprocess.run([sys.executable, "-B", "-c", driver],
                          capture_output=True, text=True, env=env, check=False)
    if proc.returncode != 0:
        return proc.stderr.strip().splitlines()[-1] if proc.stderr else "crash"
    return json.loads(proc.stdout.strip().splitlines()[-1])


def check_settle_fill_probe(root: Path, fam: dict) -> list[Finding] | None:
    src_rel = fam["source"]["artifact"]
    engine = read(root, src_rel)
    if engine is None:
        return None
    sig = re.search(rf"def {fam['source']['symbol']}\((.*?)\)", engine, re.DOTALL)
    if sig is None or fam["source"]["param"] not in sig.group(1):
        return None
    result = run_probe(root, FILL_DRIVER)
    if isinstance(result, str):
        return [Finding("FAMILY_EMITTER_MISSING", src_rel, 0,
                        f"{fam['family_id']}: probe crashed: {result}")]
    return [Finding("FAMILY_CELL_UNCOVERED", src_rel, 0,
                    f"{fam['family_id']} fill cell '{name}': stall-default "
                    f"settle did not settle the window ({outcome})")
            for name, outcome in result.items() if outcome != "settled"]


def check_decline_shape_probe(root: Path, fam: dict) -> list[Finding] | None:
    decisions = read(root, fam["source"]["artifact"]) or ""
    emitter_rel = fam["source"]["emitter_artifact"]
    pacing = read(root, emitter_rel) or ""
    if fam["source"]["decision"] not in decisions:
        return None
    if not pacing:
        return None
    if f"def {fam['source']['emitter']}(" not in pacing:
        return [Finding(
            "FAMILY_EMITTER_MISSING", emitter_rel, 0,
            f"{fam['family_id']}: emitter {fam['source']['emitter']} not "
            f"found in {emitter_rel}")]
    result = run_probe(root, SHAPE_DRIVER)
    if isinstance(result, str):
        return [Finding("FAMILY_EMITTER_MISSING", emitter_rel, 0,
                        f"{fam['family_id']}: probe crashed: {result}")]
    return [Finding(
        "FAMILY_CELL_UNCOVERED", emitter_rel, 0,
        f"{fam['family_id']} committed shape '{name}': "
        f"{fam['source']['emitter']} returned 0 Surface.ANNOUNCEMENT views "
        f"(the system acted silently)")
        for name, count in result.items() if count == 0]


CHECKS = {
    "enum_counter_reach": check_enum_counter_reach,
    "flag_order_cells": check_flag_order_cells,
    "connect_redaction": check_connect_redaction,
    "consumed_subset": check_consumed_subset,
    "settle_fill_probe": check_settle_fill_probe,
    "decline_shape_probe": check_decline_shape_probe,
}

MANIFEST_REL = "decomposition/manifest.json"


class ConfigError(Exception):
    """A manifest this checker cannot READ, as opposed to one it faults.

    Separated from Finding because the two answer different questions: a
    finding says the tree violates an invariant (exit 1, listed, counted, in
    --json), a config error says no invariant could be evaluated at all
    (exit 2, one line on stderr). Collapsing them would let a manifest typo
    read as either a clean tree or a real defect.
    """


def _shape(value: object) -> str:
    return type(value).__name__


def load_manifest_families(repo_root: str) -> tuple[list[dict], list[Finding]]:
    """(usable entries, findings for the entries rejected by construction)."""
    manifest = Path(repo_root) / MANIFEST_REL
    if not manifest.is_file():
        print(f"FAMILY_SOURCE_MISSING {MANIFEST_REL}:0 no manifest")
        raise SystemExit(2)
    try:
        document = json.loads(manifest.read_text())
    except json.JSONDecodeError as exc:
        raise ConfigError(f"{MANIFEST_REL} is not valid JSON: {exc}") from exc
    if not isinstance(document, dict):
        raise ConfigError(f"{MANIFEST_REL} holds a {_shape(document)}, "
                          f"not a JSON object")
    block = document.get("families", {})
    if not isinstance(block, dict):
        raise ConfigError(f'{MANIFEST_REL} "families" holds a {_shape(block)}, '
                          f"not an object")
    entries = block.get("entries", [])
    if not isinstance(entries, list):
        raise ConfigError(f'{MANIFEST_REL} "families.entries" holds a '
                          f"{_shape(entries)}, not a list")
    usable: list[dict] = []
    findings: list[Finding] = []
    for entry in entries:
        if not isinstance(entry, dict):
            raise ConfigError(f'{MANIFEST_REL} "families.entries" holds a '
                              f"{_shape(entry)}, not an object")
        if "cells" in entry:  # literal cell sets are rejected by construction
            findings.append(Finding(
                "FAMILY_LITERAL_CELLS", MANIFEST_REL, 0,
                f"{entry.get('family_id', '?')} declares literal cells"))
            continue
        usable.append(entry)
    return usable, findings


def load_families(repo_root: str) -> list[dict]:
    """The manifest's usable family entries, literal-cell entries removed.

    `load_manifest_families` is the same read with those rejected entries
    returned as findings instead of dropped, which is what the CLI reports.
    """
    return load_manifest_families(repo_root)[0]


def run_checks(root: Path, families: list[dict]) -> list[Finding]:
    all_findings: list[Finding] = []
    for fam in families:
        family_id = fam.get("family_id", "?")
        if "source" not in fam:
            all_findings.append(Finding(
                "FAMILY_SOURCE_MISSING", MANIFEST_REL, 0,
                f"{family_id} has no source pointer"))
            continue
        check = CHECKS.get(fam.get("check"))
        if check is None:
            raise ConfigError(f"{family_id} names unknown check kind "
                              f"{fam.get('check')!r}")
        result = check(root, fam)
        if result is None:
            source = fam["source"]
            path = source.get("artifact") or \
                (source.get("artifacts") or ["?"])[0]
            all_findings.append(Finding(
                "FAMILY_SOURCE_MISSING", path, 0,
                f"{family_id} source enumeration not found in this tree"))
            continue
        all_findings.extend(result)
    return all_findings


def write_json(path: str, findings: list[Finding]) -> None:
    Path(path).write_text(json.dumps([f.as_dict() for f in findings],
                                     indent=2))


def main(argv: list[str]) -> int:
    args = argv[1:]
    if len(args) not in (1, 3):
        print("usage: family_check.py <repo_root> [--json PATH]",
              file=sys.stderr)
        return 2
    json_path = None
    if len(args) == 3:
        if args[1] != "--json":
            print("usage: family_check.py <repo_root> [--json PATH]",
                  file=sys.stderr)
            return 2
        json_path = args[2]
    root = Path(args[0]).resolve()
    if not root.is_dir():
        print(f"not a directory: {root}", file=sys.stderr)
        return 2
    try:
        families, findings = load_manifest_families(str(root))
        findings.extend(run_checks(root, families))
    except SystemExit as exc:
        return int(exc.code) if exc.code is not None else 2
    except ConfigError as exc:
        print(f"family_check: {exc}", file=sys.stderr)
        return 2
    for f in findings:
        print(f.render())
    if json_path is not None:
        write_json(json_path, findings)
    print(f"family_check: {len(findings)} finding(s)")
    return 1 if findings else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
