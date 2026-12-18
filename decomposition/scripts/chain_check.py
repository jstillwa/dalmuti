#!/usr/bin/env python3
"""chain_check: verify cross-artifact consistency of the decomposition middle
layers (the part trace_check cannot see).

Given --project <root> containing decomposition/ and the ladder.md artifact
formats, checks:

  SPEC_MISSING        trace-true node with no req~id~ entry in 01_spec.md
  SPEC_REV_MISMATCH   spec entry rev differs from manifest rev
  SPEC_ORPHAN         req~id~ in spec with no manifest node
  ACCEPT_LINE_MISSING spec block without an Acceptance: line
  FIT_MISSING         node with "fit": true whose spec block lacks a Fit: line
  UNASSIGNED_NODE     trace-true node not assigned to any component
  UNKNOWN_NODE        component references a node not in the manifest
  UNKNOWN_COMPONENT   dependency edge names an undeclared component
  CYCLE               eager component dependency graph is cyclic
  DEFERRED_NOT_BACK_EDGE  deferred edge with no forward edge in the eager graph
  DEFERRED_CLOSES_CYCLE   deferred edge whose target also reaches its source
                          the long way round (through the eager graph or
                          another deferred edge), so the pair closes a cycle
  LOGIC_MISSING       state-machine/workflow-saga node absent from 02_logic.md
  FEATURE_UNMAPPED    manifest feature with no nodes
  ACCEPTANCE_MISSING  feature id absent from 04_acceptance.md
  GOAL_MISSING        feature goal id absent from 00_idea.md
  EXCLUSION_MISSING   excluded node with no line in exclusions.md
  GLOSSARY_MISSING    domain nodes exist but glossary.md absent or empty
  UNWALKED_NODE       retained/domain node without walked:true (schema >= 2)
  SCHEMA_MISSING      --interview on a manifest without a valid "schema": 2
  FLOW_MISSING        headline feature with no flow block in 05_flows.md
  FLOW_SYNTAX         flow block outside the v1 sequenceDiagram subset
  FLOW_PARTICIPANT_UNKNOWN  participant node id not in the manifest
  FLOW_EVENT_UNLABELED      message arrow with no event name
  FLOW_COVERS_MISSING flow without a covers: line
  FLOW_COVERS_UNKNOWN covers names a scenario absent from 04_acceptance.md
  SCENARIO_UNCOVERED  acceptance scenario appearing in no flow's covers
  SM_TABLE_MISSING    state-machine node with no conforming 5-column table
  SM_TABLE_MALFORMED  wrong columns or blank next/action cell (write 'none')
  SM_NO_TURN_MODEL    state-machine section lacks the turn-model: line
  SM_NO_ADVANCE       declared pointer never referenced by any action cell
  FLOW_EVENT_UNKNOWN  flow sends an event a state-machine table lacks
  SM_EVENT_UNFLOWED   table event in no flow and not flow-exempt
  EDGE_CONTRACT_MISSING  dependency edge without a ct.* contract
  CONTRACT_UNDECLARED    edge names a contract with no declaration
  CONTRACT_UNUSED        declared contract on no edge
  CONTRACT_EMPTY         contract declaration with zero fields
  FLOW_EDGE_UNDECLARED   projected flow edge not a declared dependency

Deploy-era checks (schema >= 3 unless noted; grammars in ladder.md):

  DEPLOY_DEFERRED     ratified decision defers work with no valid landing
                      (manifest node / excluded:<id> / rfi:R-00N), or uses
                      deferral language with no Defers: line
  DECISION_SCOPE_UNKNOWN   decision scope id not in the manifest
  DECISION_REV_UNAPPLIED   declared Consequence rev bump not applied in the
                      manifest (the STALE_REV requeue is not armed)
  ACCEPT_UNLINKED     must-priority spec block without [test: path::name]
  ACCEPT_TEST_MISSING linked test path absent or def <name> not found
  OBSTACLE_QUOTA      obstacles region below the grill quota (must>=2,
                      should>=1)
  SM_REMOVAL_UNSPECIFIED   turn-model removes actors but no invariants: line
                      names the pointer's behavior over removed actors
  RUNTIME_SCENARIO_MISSING retained trace-true rt./ops./sec. node with no
                      Scenario under the reserved ## runtime heading
  COMPOSITION_ROOT_MISSING  manifest declares entrypoint but no node has
                      shape composition-root (fires at ANY schema - the
                      entrypoint key is an opt-in marker)
  COMPOSITION_ROOT_MULTIPLE more than one composition-root node (any schema)

Exit codes: 0 clean, 1 findings, 2 usage/input error. Stdlib only.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path

REQ_RE = re.compile(r"req~([A-Za-z0-9_.\-]+)~(\d+)")
COMP_RE = re.compile(r"^-\s+(\S+)\s*\(nodes:\s*([^)]*)\)", re.MULTILINE)
#: One dependency edge, with its contract label optional so both `a -> b` and
#: the labelled `a -> b : ct.<name>` parse. Component and contract names are
#: matched as identifier tokens rather than as `\S+`: a run of non-space also
#: matches the backticks and punctuation of prose, so `\S+` reads a sentence
#: that happens to quote an edge as a declaration of one.
EDGE_RE = re.compile(r"^(?P<src>[\w.\-]+)\s*->\s*(?P<dst>[\w.\-]+)"
                     r"(?:\s*:\s*(?P<contract>[\w.\-]+))?\s*$", re.MULTILINE)
CT_DECL_RE = re.compile(r"^-\s+(ct\.[a-z0-9\-]+):[ \t]*(.*)$", re.MULTILINE)
SECTION_RE = re.compile(r"^##\s+(?P<title>.+?)\s*$", re.MULTILINE)
DEFERRED_SECTION_RE = re.compile(r"\bdeferred\b", re.IGNORECASE)
LOGIC_SHAPES = {"state-machine", "workflow-saga"}
FLOW_HEAD_RE = re.compile(r"^## flow:\s*(\S+)\s*$", re.MULTILINE)
PART_RE = re.compile(r"^\s*participant\s+(\w+)\s+as\s+([A-Za-z0-9_.\-]+)\s*$")
MSG_RE = re.compile(r"^\s*(\w+)\s*(-{1,2}>>?)\s*(\w+)\s*(?::\s*(.*))?$")
STRUCT_RE = re.compile(r"^\s*(alt\b.*|else\b.*|opt\b.*|end)\s*$")
#: A mermaid note. The annotated aliases are captured so a note over a name no
#: participant declares is caught like an undeclared message alias; the text
#: runs to end of line, so it may itself contain `:` and `<br/>` and carry the
#: long-form reasoning a diagram cannot draw.
NOTE_RE = re.compile(
    r"^\s*note\s+(?:over\s+(?P<over>[\w\s,]+?)"
    r"|(?:left|right)\s+of\s+(?P<of>\w+))\s*:\s*(?P<text>.*)$",
    re.IGNORECASE)
TURN_RE = re.compile(r"^turn-model:\s*(.+)$", re.MULTILINE)
EXEMPT_RE = re.compile(r"^flow-exempt:\s*(\S+)\s*\((.+)\)\s*$", re.MULTILINE)
SM_COLS = ["state", "event", "guard", "next", "action"]
INVARIANTS_RE = re.compile(r"^invariants?:\s*(.+)$", re.MULTILINE)
# Word-start anchored so "timeout"/"bypass"/"about" never trip it; "out"
# needs both boundaries (outcome/output are not removal vocabulary).
REMOVAL_RE = re.compile(
    r"\b(?:pass|fold|remov|leav|drop|eliminat|forfeit|abandon)|\bout\b",
    re.IGNORECASE)
DEC_HEAD_RE = re.compile(
    r"^## (D-\d+) \| ([0-9-]+) \| (\w+) \| scope:\s*(.*)$", re.MULTILINE)
REV_BUMP_RE = re.compile(r"req~([A-Za-z0-9_.\-]+)~(\d+)\s*->\s*~(\d+)")
DEFERS_RE = re.compile(r"^Defers:\s*(.*)$", re.MULTILINE)
DEFER_PHRASES = ("deploy time", "at deploy", "deployment time",
                 "when deploying", "at release time")
TEST_LINK_RE = re.compile(
    r"\[test:\s*([^\]:]+?)::((?:[A-Za-z_]\w*)(?:::[A-Za-z_]\w*)*)\s*\]")
RUNTIME_HEADING = "runtime"  # reserved 04_acceptance heading, flow-exempt
RUNTIME_PREFIXES = ("rt.", "ops.", "sec.")


def norm(raw: list) -> list[dict]:
    out = []
    for item in raw or []:
        out.append({"id": item} if isinstance(item, str) else item)
    return out


def read(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8")
    except OSError:
        return ""


def spec_blocks(text: str) -> dict[str, dict]:
    """Split 01_spec.md into blocks keyed by node id: {rev, body}."""
    blocks: dict[str, dict] = {}
    # Use heading occurrences only: a req tag on a line starting with '#'
    heads = []
    for m in re.finditer(r"^#{1,6}[^\n]*?req~([A-Za-z0-9_.\-]+)~(\d+)[^\n]*$", text, re.MULTILINE):
        heads.append((m.start(), m.group(1), int(m.group(2))))
    heads.sort()
    for i, (pos, nid, rev) in enumerate(heads):
        end = heads[i + 1][0] if i + 1 < len(heads) else len(text)
        blocks[nid] = {"rev": rev, "body": text[pos:end]}
    return blocks


def sections(text: str) -> list[tuple[str, str]]:
    """(title, body) per `##` heading; text above the first heading has title ""."""
    marks = [(m.start(), m.end(), m.group("title"))
             for m in SECTION_RE.finditer(text)]
    if not marks:
        return [("", text)]
    out = [("", text[:marks[0][0]])]
    for i, (_, end, title) in enumerate(marks):
        stop = marks[i + 1][0] if i + 1 < len(marks) else len(text)
        out.append((title, text[end:stop]))
    return out


def component_edges(text: str) -> tuple[list[tuple], list[tuple]]:
    """Every dependency edge in 03_components.md as (eager, deferred) triples.

    An edge under a `##` heading naming "deferred" is the lazy leg of a mutual
    pair: a real dependency imported inside a function body, which cannot
    deadlock an import and so cannot make the eager graph cyclic. Both lists
    are name-checked and contract-checked; only the eager one is ordered.
    """
    eager: list[tuple] = []
    deferred: list[tuple] = []
    for title, body in sections(text):
        found = EDGE_RE.findall(body)
        if DEFERRED_SECTION_RE.search(title):
            deferred += found
        else:
            eager += found
    return eager, deferred


def reaches(start: str, goal: str, edges: list[tuple[str, str]]) -> bool:
    """Whether `goal` is reachable from `start` by following `edges`."""
    adj: dict[str, list[str]] = {}
    for a, b in edges:
        adj.setdefault(a, []).append(b)
    seen, stack = {start}, [start]
    while stack:
        for nxt in adj.get(stack.pop(), ()):
            if nxt == goal:
                return True
            if nxt not in seen:
                seen.add(nxt)
                stack.append(nxt)
    return False


def is_acyclic(comps: dict[str, list[str]],
               edges: list[tuple[str, str]]) -> bool:
    """Kahn's algorithm over the declared components."""
    indeg = {c: 0 for c in comps}
    adj: dict[str, list[str]] = {c: [] for c in comps}
    for a, b in edges:
        if a in comps and b in comps:
            adj[a].append(b)
            indeg[b] += 1
    queue = [c for c, k in indeg.items() if k == 0]
    seen = 0
    while queue:
        c = queue.pop()
        seen += 1
        for nb in adj[c]:
            indeg[nb] -= 1
            if indeg[nb] == 0:
                queue.append(nb)
    return seen == len(comps)


def graph_findings(comps: dict[str, list[str]], eager: list[tuple[str, str]],
                   deferred: list[tuple[str, str]]) -> list[str]:
    """Every edge names declared components, and no edge closes a loop.

    A deferred edge is held to two conditions, not one. It must mirror a
    declared forward edge, and that edge must be the ONLY way back: a target
    that also reaches the source the long way round means the deferred edge
    closes a multi-node cycle, which the direct-reverse test alone accepts.

    The walk back carries the OTHER deferred edges with it, because a way back
    that runs through a second lazy leg is still a way back - two deferred
    edges, each with a plausible direct reverse, can be a cycle between them.
    """
    f: list[str] = []
    for a, b in eager + deferred:
        f += [f"UNKNOWN_COMPONENT: {x} in edge {a} -> {b}"
              for x in (a, b) if x not in comps]
    for a, b in deferred:
        if (b, a) not in eager:
            f.append(f"DEFERRED_NOT_BACK_EDGE: {a} -> {b} "
                     f"without a declared {b} -> {a}")
        elif reaches(b, a, [e for e in eager if e != (b, a)]
                     + [d for d in deferred if d != (a, b)]):
            f.append(f"DEFERRED_CLOSES_CYCLE: {a} -> {b} closes a cycle, "
                     f"because {b} also reaches {a} through the eager graph "
                     f"or another deferred edge")
    if comps and not is_acyclic(comps, eager):
        f.append("CYCLE: component dependency graph is not acyclic")
    return f


def parse_flows(text: str) -> tuple[list[dict], list[str]]:
    """Parse 05_flows.md (v1 subset). Returns (flows, findings)."""
    flows: list[dict] = []
    f: list[str] = []
    heads = [(m.start(), m.group(1)) for m in FLOW_HEAD_RE.finditer(text)]
    for i, (pos, fid) in enumerate(heads):
        end = heads[i + 1][0] if i + 1 < len(heads) else len(text)
        body = text[pos:end]
        cov = re.search(r"^covers:\s*(.*)$", body, re.MULTILINE)
        covers = ([c.strip() for c in cov.group(1).split(";") if c.strip()]
                  if cov else None)
        parts: dict[str, str] = {}
        msgs: list[tuple[str, str, str]] = []
        notes: list[list[str]] = []
        fence = re.search(r"```mermaid\s*\n(.*?)```", body, re.DOTALL)
        if not fence:
            f.append(f"FLOW_SYNTAX: {fid} has no mermaid block")
        else:
            lines = fence.group(1).splitlines()
            if not lines or lines[0].strip() != "sequenceDiagram":
                f.append(f"FLOW_SYNTAX: {fid} must start with sequenceDiagram")
            for ln in lines[1:]:
                if not ln.strip():
                    continue
                pm = PART_RE.match(ln)
                if pm:
                    parts[pm.group(1)] = pm.group(2)
                    continue
                nm = NOTE_RE.match(ln)
                if nm:
                    named = nm.group("over") or nm.group("of")
                    notes.append([a.strip() for a in named.split(",")
                                  if a.strip()])
                    continue
                mm = MSG_RE.match(ln)
                if mm:
                    msgs.append((mm.group(1), mm.group(3),
                                 (mm.group(4) or "").strip()))
                    continue
                if STRUCT_RE.match(ln):
                    continue
                f.append(f"FLOW_SYNTAX: {fid} unrecognized line {ln.strip()!r}")
        flows.append({"id": fid, "feature": fid.rsplit(".", 1)[0],
                      "covers": covers, "participants": parts,
                      "messages": msgs, "notes": notes})
    return flows, f


def parse_scenarios(text: str) -> dict[str, list[str]]:
    """Map feature id -> scenario titles from 04_acceptance.md."""
    out: dict[str, list[str]] = {}
    cur = None
    for ln in text.splitlines():
        h = re.match(r"^##\s+(\S+)\s*$", ln)
        if h:
            cur = h.group(1)
            out.setdefault(cur, [])
            continue
        s = re.match(r"^Scenario:\s*(.+?)\s*$", ln)
        if s and cur:
            out[cur].append(s.group(1))
    return out


def parse_decisions(text: str) -> list[dict]:
    """Split decisions.md into blocks by the ladder.md header grammar."""
    out: list[dict] = []
    heads = [(m.start(), m) for m in DEC_HEAD_RE.finditer(text)]
    bounds = [m.start() for m in re.finditer(r"^## ", text, re.MULTILINE)] + [len(text)]
    for pos, m in heads:
        end = min((b for b in bounds if b > pos), default=len(text))
        out.append({"id": m.group(1), "date": m.group(2),
                    "status": m.group(3).lower(),
                    "scope": [s for s in re.split(r"[,\s]+", m.group(4))
                              if s],
                    "body": text[pos:end]})
    return out


def obstacle_count(body: str) -> int:
    """Count items in the Obstacles region: the `Obstacles:` line plus its
    indented continuations, `;`-separated (ladder.md grammar)."""
    region: list[str] = []
    in_region = False
    for ln in body.splitlines():
        if ln.startswith("Obstacles:"):
            in_region = True
            region.append(ln[len("Obstacles:"):])
            continue
        if in_region:
            if ln.startswith((" ", "\t")) and ln.strip():
                region.append(ln)
            else:
                break
    joined = " ".join(region)
    return len([x for x in joined.split(";") if x.strip()])


def node_sections(text: str, ids) -> dict[str, str]:
    """Map node id -> its section (heading line through the next heading)."""
    secs: dict[str, str] = {}
    heads = [(m.start(), m.group(0))
             for m in re.finditer(r"^#{1,6} .*$", text, re.MULTILINE)]
    for i, (pos, head) in enumerate(heads):
        end = heads[i + 1][0] if i + 1 < len(heads) else len(text)
        for nid in ids:
            if nid in head:
                secs[nid] = text[pos:end]
    return secs


def parse_sm_section(nid: str, sec: str,
                     strict: bool = False) -> tuple[dict, list[str]]:
    """Validate one state-machine section against the ladder.md grammar.
    strict (schema >= 3) adds the actor-removal invariant check."""
    f: list[str] = []
    model = {"pointer": None, "exempt": {}, "events": set(), "rows": []}
    tm = TURN_RE.search(sec)
    if not tm:
        f.append(f"SM_NO_TURN_MODEL: {nid}")
    elif not tm.group(1).strip().lower().startswith("none"):
        model["pointer"] = tm.group(1).strip().split()[0].rstrip(":")
    if strict and tm and model["pointer"] and REMOVAL_RE.search(tm.group(1)):
        inv = INVARIANTS_RE.search(sec)
        if not inv or model["pointer"] not in inv.group(1):
            f.append(f"SM_REMOVAL_UNSPECIFIED: {nid} turn-model removes "
                     f"actors but no invariants: line states how pointer "
                     f"{model['pointer']!r} behaves over removed actors")
    for em in EXEMPT_RE.finditer(sec):
        model["exempt"][em.group(1)] = em.group(2)
    rows = [ln for ln in sec.splitlines() if ln.strip().startswith("|")]
    header_i = None
    for i, ln in enumerate(rows):
        cells = [c.strip().lower() for c in ln.strip().strip("|").split("|")]
        if cells == SM_COLS:
            header_i = i
            break
    if header_i is None:
        f.append(f"SM_TABLE_MISSING: {nid}")
        return model, f
    for ln in rows[header_i + 1:]:
        cells = [c.strip() for c in ln.strip().strip("|").split("|")]
        if cells and all(c and set(c) <= {"-", ":"} for c in cells):
            continue  # markdown separator row
        if len(cells) != 5:
            f.append(f"SM_TABLE_MALFORMED: {nid} row {ln.strip()!r} "
                     f"has {len(cells)} cells, expected 5")
            continue
        _state, event, _guard, nxt, action = cells
        if not nxt or not action:
            f.append(f"SM_TABLE_MALFORMED: {nid} event {event!r} has a blank "
                     f"next/action cell (write the literal 'none')")
        model["events"].add(event)
        model["rows"].append(tuple(cells))
    if model["pointer"] and not any(model["pointer"] in r[4]
                                    for r in model["rows"]):
        f.append(f"SM_NO_ADVANCE: {nid} no action cell references "
                 f"pointer {model['pointer']!r}")
    return model, f


def finish(args, head: list[str], f: list[str],
          json_path: Path | None = None) -> int:
    lines = head + [""] + f + [
        "", "RESULT: clean" if not f else f"RESULT: {len(f)} finding(s)"]
    report = "\n".join(lines)
    print(report)
    if args.out:
        try:
            args.out.parent.mkdir(parents=True, exist_ok=True)
            args.out.write_text(report + "\n", encoding="utf-8")
        except OSError as exc:
            print(f"chain_check: cannot write --out: {exc}", file=sys.stderr)
            return 2
    if json_path is not None:
        try:
            json_path.parent.mkdir(parents=True, exist_ok=True)
            json_path.write_text(json.dumps(f, indent=2))
        except OSError as exc:
            print(f"chain_check: cannot write --json: {exc}",
                  file=sys.stderr)
            return 2
    return 0 if not f else 1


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
    ap.add_argument("--out", type=Path, default=None)
    ap.add_argument("--interview", action="store_true",
                    help="manifest-only gate: schema 2 + walked flags "
                         "(Phase 1/2 gates; skips all artifact checks)")
    args = ap.parse_args(argv)
    d = args.project / "decomposition"
    try:
        man = json.loads((d / "manifest.json").read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        print(f"chain_check: cannot read manifest: {exc}", file=sys.stderr)
        return 2

    retained = norm(man.get("retained", []))
    domain = norm(man.get("domain_nodes", []))
    excluded = norm(man.get("excluded", []))
    features = man.get("features", [])
    must = [e for e in retained + domain if e.get("trace", True)]
    must_ids = {e["id"]: e for e in must}
    all_ids = set(must_ids) | {e["id"] for e in excluded} | {
        e["id"] for e in retained + domain}

    # Interview layer (manifest schema 2): every retained/domain node must
    # carry walked: true - proof the checkpoint walk visited it. Legacy
    # manifests (no schema key) are exempt.
    try:
        schema = int(man.get("schema", 1))
    except (TypeError, ValueError):
        schema = 1
    f: list[str] = []
    if schema >= 2:
        for e in retained + domain:
            if e.get("walked") is not True:
                f.append(f"UNWALKED_NODE: {e['id']}")

    if args.interview:
        if schema < 2:
            f.append('SCHEMA_MISSING: manifest "schema" is missing or '
                     'malformed (the interview gate requires "schema": 2)')
        return finish(args, ["chain_check report (interview mode)",
                             f"project: {args.project}",
                             (f"nodes: {len(retained)} retained, "
                              f"{len(domain)} domain")], f, json_path)

    spec = spec_blocks(read(d / "01_spec.md"))
    logic = read(d / "02_logic.md")
    comp_text = read(d / "03_components.md")
    accept = read(d / "04_acceptance.md")
    flows_text = read(d / "05_flows.md")
    idea = read(d / "00_idea.md")
    excl_text = read(d / "exclusions.md")
    glossary = read(d / "glossary.md")
    decisions_text = read(d / "decisions.md")
    v3 = schema >= 3

    # Spec layer
    for nid, e in must_ids.items():
        want = int(e.get("rev", 1))
        blk = spec.get(nid)
        if not blk:
            f.append(f"SPEC_MISSING: {nid}")
            continue
        if blk["rev"] != want:
            f.append(f"SPEC_REV_MISMATCH: {nid} spec {blk['rev']} vs manifest {want}")
        if "Acceptance:" not in blk["body"]:
            f.append(f"ACCEPT_LINE_MISSING: {nid}")
        if e.get("fit") and "Fit:" not in blk["body"]:
            f.append(f"FIT_MISSING: {nid}")
    for nid in spec:
        if nid not in all_ids:
            f.append(f"SPEC_ORPHAN: {nid}")

    # Deploy-era spec layer (schema >= 3): acceptance test links and the
    # obstacle quota, per the ladder.md v0.5 grammars.
    if v3:
        for nid, e in must_ids.items():
            blk = spec.get(nid)
            if not blk:
                continue  # SPEC_MISSING already fired
            prio = e.get("priority")
            if prio == "must":
                m = TEST_LINK_RE.search(blk["body"])
                if not m:
                    f.append(f"ACCEPT_UNLINKED: {nid} must-priority block "
                             f"has no [test: <path>::<name>] link")
                else:
                    tpath = m.group(1).strip()
                    segs = m.group(2).split("::")
                    tname = segs[-1]
                    target = args.project / tpath
                    try:
                        inside = target.resolve().is_relative_to(
                            args.project.resolve())
                    except OSError:
                        inside = False
                    if not inside or not target.is_file():
                        f.append(f"ACCEPT_TEST_MISSING: {nid} links {tpath} "
                                 f"which does not exist inside the project")
                    else:
                        ttext = read(target)
                        missing_cls = [s for s in segs[:-1]
                                       if f"class {s}" not in ttext]
                        if f"def {tname}(" not in ttext or missing_cls:
                            f.append(f"ACCEPT_TEST_MISSING: {nid} links "
                                     f"{tpath}::{m.group(2)} but no exact "
                                     f"def {tname}( (and class) there")
            quota = {"must": 2, "should": 1}.get(prio, 0)
            if quota:
                n = obstacle_count(blk["body"])
                if n < quota:
                    f.append(f"OBSTACLE_QUOTA: {nid} has {n} obstacle(s), "
                             f"{prio} priority needs >= {quota}")

    # Decision layer (schema >= 3, ratified decisions only; skipped when
    # decisions.md is absent or empty).
    if v3 and decisions_text.strip():
        for dec in parse_decisions(decisions_text):
            if dec["status"] != "ratified":
                continue
            did = dec["id"]
            for sid in dec["scope"]:
                if sid not in all_ids:
                    f.append(f"DECISION_SCOPE_UNKNOWN: {did} scope id {sid}")
            for nid, _old, new in REV_BUMP_RE.findall(dec["body"]):
                if nid in must_ids:
                    have = int(must_ids[nid].get("rev", 1))
                    if have != int(new):
                        f.append(f"DECISION_REV_UNAPPLIED: {did} declares "
                                 f"req~{nid}~ -> ~{new} but manifest rev is "
                                 f"{have} (STALE_REV requeue is not armed)")
            defer_lines = DEFERS_RE.findall(dec["body"])
            if defer_lines:
                for val in defer_lines:
                    val = val.strip().rstrip(".")
                    if val.lower().startswith("none"):
                        continue  # Defers: none (<reason>) suppressor
                    landing = (val.rsplit("->", 1)[1].strip()
                               if "->" in val else "")
                    if landing.startswith("rfi:"):
                        ok = bool(re.fullmatch(r"rfi:R-\d+", landing))
                    elif landing.startswith("excluded:"):
                        ok = landing.split(":", 1)[1] in {
                            e["id"] for e in excluded}
                    else:
                        ok = landing in all_ids if landing else False
                    if not ok:
                        f.append(f"DEPLOY_DEFERRED: {did} defers to "
                                 f"{landing or val!r} - landing must be a "
                                 f"manifest node, excluded:<id>, or rfi:R-00N")
            else:
                low = dec["body"].lower()
                for phrase in DEFER_PHRASES:
                    if phrase in low:
                        f.append(f"DEPLOY_DEFERRED: {did} says {phrase!r} "
                                 f"with no Defers: line naming a landing")
                        break

    # Component layer
    comps = {m.group(1): [n.strip() for n in m.group(2).split(",") if n.strip()]
             for m in COMP_RE.finditer(comp_text)}
    assigned = {n for nodes in comps.values() for n in nodes}
    for nid in must_ids:
        if nid not in assigned:
            f.append(f"UNASSIGNED_NODE: {nid}")
    for cname, nodes in comps.items():
        for n in nodes:
            if n not in all_ids:
                f.append(f"UNKNOWN_NODE: {n} in component {cname}")
    eager_triples, deferred_triples = component_edges(comp_text)
    edge_triples = eager_triples + deferred_triples
    eager = [(a, b) for a, b, _ in eager_triples]
    deferred = [(a, b) for a, b, _ in deferred_triples]
    f += graph_findings(comps, eager, deferred)

    # Logic layer. workflow-saga keeps the presence check; state-machine
    # nodes get the table grammar once 02_logic.md exists (Phase 5+).
    sm_models: dict[str, dict] = {}
    sm_nodes = [nid for nid, e in must_ids.items()
                if e.get("shape") == "state-machine"]
    for nid, e in must_ids.items():
        if e.get("shape") == "workflow-saga" and nid not in logic:
            f.append(f"LOGIC_MISSING: {nid} (workflow-saga)")
    if logic.strip():
        secs = node_sections(logic, sm_nodes)
        for nid in sm_nodes:
            if nid not in secs:
                f.append(f"SM_TABLE_MISSING: {nid} has no section in 02_logic.md")
                continue
            model, sm_findings = parse_sm_section(nid, secs[nid], strict=v3)
            sm_models[nid] = model
            f += sm_findings
    else:
        for nid in sm_nodes:
            f.append(f"LOGIC_MISSING: {nid} (state-machine)")

    # Feature layer
    for feat in features:
        fid = feat.get("id", "?")
        if not feat.get("nodes"):
            f.append(f"FEATURE_UNMAPPED: {fid}")
        if fid not in accept:
            f.append(f"ACCEPTANCE_MISSING: {fid}")
        goal = feat.get("goal")
        if goal and goal not in idea:
            f.append(f"GOAL_MISSING: {goal} (feature {fid})")

    # Flow layer (Phase 3+): flows are authored with the spec
    flows, flow_findings = parse_flows(flows_text)
    f += flow_findings
    scen = parse_scenarios(accept)
    flow_feats = {fl["feature"] for fl in flows}
    for feat in features:
        if feat.get("id", "?") not in flow_feats:
            f.append(f"FLOW_MISSING: {feat.get('id', '?')}")
    covered: dict[str, set] = {}
    for fl in flows:
        if fl["covers"] is None:
            f.append(f"FLOW_COVERS_MISSING: {fl['id']}")
        else:
            covered.setdefault(fl["feature"], set()).update(fl["covers"])
            for title in fl["covers"]:
                if title not in scen.get(fl["feature"], []):
                    f.append(f"FLOW_COVERS_UNKNOWN: {fl['id']} covers {title!r}")
        for nid in fl["participants"].values():
            if nid not in all_ids:
                f.append(f"FLOW_PARTICIPANT_UNKNOWN: {nid} in {fl['id']}")
        for src, dst, ev in fl["messages"]:
            for alias in (src, dst):
                if alias not in fl["participants"]:
                    f.append(f"FLOW_SYNTAX: {fl['id']} message references "
                             f"undeclared alias {alias!r}")
            if not ev:
                f.append(f"FLOW_EVENT_UNLABELED: {fl['id']} {src}->{dst}")
        for aliases in fl["notes"]:
            for alias in aliases:
                if alias not in fl["participants"]:
                    f.append(f"FLOW_SYNTAX: {fl['id']} note references "
                             f"undeclared alias {alias!r}")
    for feat_id, titles in scen.items():
        if feat_id == RUNTIME_HEADING:
            continue  # reserved heading; runtime scenarios are flow-exempt
        for t in titles:
            if t not in covered.get(feat_id, set()):
                f.append(f"SCENARIO_UNCOVERED: {feat_id} scenario {t!r}")

    # Runtime acceptance layer (schema >= 3): every retained trace-true
    # rt./ops./sec. node needs an owner-readable scenario under ## runtime.
    if v3:
        runtime_scen = scen.get(RUNTIME_HEADING, [])
        for nid in must_ids:
            if nid.startswith(RUNTIME_PREFIXES) and \
                    not any(t == nid or t.startswith(nid + " ")
                            for t in runtime_scen):
                f.append(f"RUNTIME_SCENARIO_MISSING: {nid} has no "
                         f"'Scenario: {nid} - <slug>' under ## runtime")

    # Cross-checks: flows <-> state-machine tables (Phase 5+, needs 02_logic)
    if sm_models:
        flow_events: set[str] = set()
        for fl in flows:
            for _src, dst, ev in fl["messages"]:
                if ev:
                    flow_events.add(ev)
                dst_nid = fl["participants"].get(dst)
                if ev and dst_nid in sm_models and \
                        ev not in sm_models[dst_nid]["events"]:
                    f.append(f"FLOW_EVENT_UNKNOWN: {fl['id']} sends {ev!r} "
                             f"to {dst_nid} but its table lacks it")
        for nid, model in sm_models.items():
            for ev in sorted(model["events"]):
                if ev not in flow_events and ev not in model["exempt"]:
                    f.append(f"SM_EVENT_UNFLOWED: {nid} event {ev!r} appears "
                             f"in no flow and carries no flow-exempt reason")

    # Contract layer + flow->component projection (Phase 5+, needs components)
    if comp_text.strip():
        cts = {m.group(1): m.group(2).strip()
               for m in CT_DECL_RE.finditer(comp_text)}
        used: set[str] = set()
        for a, b, ct in edge_triples:
            if not ct or not ct.startswith("ct."):
                f.append(f"EDGE_CONTRACT_MISSING: {a} -> {b}")
            else:
                used.add(ct)
                if ct not in cts:
                    f.append(f"CONTRACT_UNDECLARED: {ct} on edge {a} -> {b}")
        for ct, fields in sorted(cts.items()):
            if ct not in used:
                f.append(f"CONTRACT_UNUSED: {ct}")
            if not fields:
                f.append(f"CONTRACT_EMPTY: {ct}")
        node2comp = {n: cname for cname, nodes in comps.items() for n in nodes}
        declared = {(a, b) for a, b, _ in edge_triples}
        for fl in flows:
            for src, dst, _ev in fl["messages"]:
                ca = node2comp.get(fl["participants"].get(src, ""))
                cb = node2comp.get(fl["participants"].get(dst, ""))
                if ca and cb and ca != cb and (ca, cb) not in declared \
                        and (cb, ca) not in declared:
                    f.append(f"FLOW_EDGE_UNDECLARED: {fl['id']} projects "
                             f"{ca} -> {cb} (via {src}->{dst}) with no "
                             f"declared dependency edge")

    # Exclusions and glossary
    for e in excluded:
        if e["id"] not in excl_text:
            f.append(f"EXCLUSION_MISSING: {e['id']}")
    if domain and not glossary.strip():
        f.append("GLOSSARY_MISSING: domain nodes exist but glossary.md is absent or empty")

    # Composition root (any schema - the entrypoint key is an opt-in marker):
    # a declared entrypoint needs exactly one composition-root node to own it.
    if (man.get("entrypoint") or "").strip():
        roots = sorted(e["id"] for e in retained + domain
                       if e.get("shape") == "composition-root")
        if not roots:
            f.append("COMPOSITION_ROOT_MISSING: manifest declares an "
                     "entrypoint but no node has shape composition-root")
        elif len(roots) > 1:
            f.append(f"COMPOSITION_ROOT_MULTIPLE: {', '.join(roots)} - "
                     f"exactly one node owns process start/stop")

    return finish(args, ["chain_check report", f"project: {args.project}",
                         (f"nodes: {len(must_ids)} traced, "
                          f"{len(excluded)} excluded, "
                          f"{len(comps)} components, "
                          f"{len(features)} features"),
                         # Edge counts are reported because the component
                         # passes are silent when they read nothing: a zero
                         # here is a dead parser, not a graph that resolved
                         # and ordered.
                         (f"edges: {len(eager)} eager, "
                          f"{len(deferred)} deferred")], f, json_path)


if __name__ == "__main__":
    raise SystemExit(main())
