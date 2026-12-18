#!/usr/bin/env python3
"""iface_check: verify the Phase 5 interface layer is actually filled -
the code-facing gate trace_check cannot provide (it sees tags, not types).

Reads manifest.json, associates src files to nodes via req~ tags (file
granularity, same resolution as trace_check), AST-parses each tagged file:

  IFACE_UNTYPED       public function missing parameter/return annotations
  IFACE_VARARG_ONLY   public function signature is only *args/**kwargs
  IFACE_ENTITY_EMPTY  crud-entity node (or retained data.model) whose tagged
                      files define no class with an annotated field
  IFACE_CONTRACT_TYPE_MISSING  (--components) declared ct.* contract has no
                      name-normalized class anywhere in src

Deploy-era checks (schema >= 3; grammars in ladder.md):

  IFACE_DELEGATION_UNDISCHARGED  a line in a tagged file delegates a
                      postcondition ("enforced by" / "delegated to" /
                      "discharged by") without naming a req~ or ct.* artifact
                      on the same line - a delegation nothing discharges
  IFACE_CT_EDGE_UNWIRED  (--components) a declared a -> b : ct.x edge whose
                      contract class name never appears in the tagged files
                      of one of the two components - wiring on paper only

Bodies raising NotImplementedError are correct per Phase 5 and never fire.
Exit codes: 0 clean, 1 findings, 2 usage/input error. Stdlib only.
"""

from __future__ import annotations

import argparse
import ast
import json
import re
import sys
from pathlib import Path

TAG_RE = re.compile(r"req~([A-Za-z0-9_.\-]+)~(\d+)?")
COMP_RE = re.compile(r"^-\s+(\S+)\s*\(nodes:\s*([^)]*)\)", re.MULTILINE)
EDGE_RE = re.compile(r"^(\S+)\s*->\s*(\S+?)(?:\s*:\s*(\S+))?\s*$", re.MULTILINE)
DELEG_RE = re.compile(r"enforced by|delegated to|discharged by", re.IGNORECASE)
DISCHARGE_TOKEN_RE = re.compile(r"req~[A-Za-z0-9_.\-]+~|ct\.[a-z0-9\-]+")


def norm(raw: list) -> list[dict]:
    return [{"id": x} if isinstance(x, str) else x for x in (raw or [])]


def ct_class_name(ct: str) -> str:
    """ct.hand-view -> HandView (split stem on - and _, capitalize parts)."""
    stem = ct.split(".", 1)[1]
    return "".join(p.capitalize() for p in re.split(r"[-_]", stem) if p)


def public_funcs(tree: ast.AST):
    for node in ast.walk(tree):
        if (isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
                and (not node.name.startswith("_")
                     or node.name == "__init__")):
            yield node


def _entry_mode(argv: list[str]) -> tuple[list[str], Path | None]:
    """Expand `<repo_root> [--json PATH]` into this script's native flags.

    The v0.6 close-out gate invokes every pinned checker uniformly as
    `python3 <script> <repo_root> [--json PATH]`; this script's native CLI
    predates that convention and requires --manifest/--src separately, so a
    lone positional argument here is reinterpreted as the conventional
    decomposition/manifest.json and src/ beneath that root, plus
    --components decomposition/03_components.md when that file exists.
    Native flag invocations (anything starting with `--`) pass through
    unchanged.
    """
    if not argv or argv[0].startswith("-"):
        return argv, None
    tail = argv[1:]
    if tail and not (len(tail) == 2 and tail[0] == "--json"):
        return argv, None
    json_path = Path(tail[1]) if tail else None
    root = Path(argv[0])
    native = ["--manifest", str(root / "decomposition" / "manifest.json"),
             "--src", str(root / "src")]
    components = root / "decomposition" / "03_components.md"
    if components.is_file():
        native += ["--components", str(components)]
    return native, json_path


def main(argv: list[str] | None = None) -> int:
    argv, json_path = _entry_mode(sys.argv[1:] if argv is None else argv)
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--manifest", required=True, type=Path)
    ap.add_argument("--src", required=True, type=Path)
    ap.add_argument("--components", type=Path, default=None)
    ap.add_argument("--out", type=Path, default=None,
                    help="also write the report here")
    args = ap.parse_args(argv)
    try:
        man = json.loads(args.manifest.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        print(f"iface_check: cannot read manifest: {exc}", file=sys.stderr)
        return 2
    try:
        schema = int(man.get("schema", 1))
    except (TypeError, ValueError):
        schema = 1
    v3 = schema >= 3
    nodes = {e["id"]: e
             for e in norm(man.get("retained")) + norm(man.get("domain_nodes"))
             if e.get("trace", True)}
    entity_ids = {nid for nid, e in nodes.items()
                  if e.get("shape") == "crud-entity" or nid == "data.model"}

    f: list[str] = []
    all_classes: set[str] = set()
    entity_fields = {nid: 0 for nid in entity_ids}
    text_of: dict[Path, str] = {}
    files_of_node: dict[str, list[Path]] = {}
    for py in sorted(args.src.rglob("*.py")):
        text = py.read_text(encoding="utf-8", errors="replace")
        text_of[py] = text
        tagged = {m.group(1) for m in TAG_RE.finditer(text)} & set(nodes)
        for nid in tagged:
            files_of_node.setdefault(nid, []).append(py)
        try:
            tree = ast.parse(text)
        except SyntaxError as exc:
            print(f"iface_check: cannot parse {py}: {exc}", file=sys.stderr)
            return 2
        for node in ast.walk(tree):
            if isinstance(node, ast.ClassDef):
                all_classes.add(node.name)
                n_ann = sum(1 for st in node.body
                            if isinstance(st, ast.AnnAssign))
                for nid in tagged & entity_ids:
                    entity_fields[nid] += n_ann
        if not tagged:
            continue
        if v3:
            for lineno, line in enumerate(text.splitlines(), 1):
                if DELEG_RE.search(line) and \
                        not DISCHARGE_TOKEN_RE.search(line):
                    f.append(f"IFACE_DELEGATION_UNDISCHARGED: {py}:{lineno} "
                             f"delegates with no req~/ct.* artifact named on "
                             f"the line: {line.strip()!r}")
        for fn in public_funcs(tree):
            a = fn.args
            named = [x for x in a.posonlyargs + a.args + a.kwonlyargs
                     if x.arg not in ("self", "cls")]
            if not named and (a.vararg or a.kwarg):
                f.append(f"IFACE_VARARG_ONLY: {py}:{fn.lineno} {fn.name}")
                continue
            missing = [x.arg for x in named if x.annotation is None]
            if a.vararg is not None and a.vararg.annotation is None:
                missing.append("*" + a.vararg.arg)
            if a.kwarg is not None and a.kwarg.annotation is None:
                missing.append("**" + a.kwarg.arg)
            if fn.returns is None and fn.name != "__init__":
                missing.append("return")
            if missing:
                f.append(f"IFACE_UNTYPED: {py}:{fn.lineno} {fn.name} "
                         f"missing annotations: {', '.join(missing)}")
    for nid in sorted(entity_ids):
        if entity_fields[nid] == 0:
            f.append(f"IFACE_ENTITY_EMPTY: {nid} tagged files define no class "
                     f"with an annotated field")
    if args.components is not None:
        comp_text = (args.components.read_text(encoding="utf-8")
                     if args.components.exists() else "")
        for ct in sorted(set(re.findall(r"ct\.[a-z0-9\-]+", comp_text))):
            want = ct_class_name(ct)
            if want not in all_classes:
                f.append(f"IFACE_CONTRACT_TYPE_MISSING: {ct} expects a class "
                         f"named {want} somewhere in src")
        # ct-edge wiring (schema >= 3): the contract's class name must appear
        # in tagged files on BOTH sides of each declared edge.
        if v3:
            comps = {m.group(1): [n.strip() for n in m.group(2).split(",")
                                  if n.strip()]
                     for m in COMP_RE.finditer(comp_text)}
            for a, b, ct in EDGE_RE.findall(comp_text):
                if not ct or not ct.startswith("ct."):
                    continue  # EDGE_CONTRACT_MISSING is chain_check's call
                want = ct_class_name(ct)
                for side in (a, b):
                    files = [p for nid in comps.get(side, [])
                             for p in files_of_node.get(nid, [])]
                    if not any(want in text_of[p] for p in files):
                        f.append(f"IFACE_CT_EDGE_UNWIRED: {ct} on edge "
                                 f"{a} -> {b}: class {want} absent from the "
                                 f"tagged files of component {side}")

    lines = ["iface_check report"] + f + [
        "RESULT: clean" if not f else f"RESULT: {len(f)} finding(s)"]
    report = "\n".join(lines)
    print(report)
    if args.out:
        try:
            args.out.parent.mkdir(parents=True, exist_ok=True)
            args.out.write_text(report + "\n", encoding="utf-8")
        except OSError as exc:
            print(f"iface_check: cannot write --out: {exc}", file=sys.stderr)
            return 2
    if json_path is not None:
        try:
            json_path.parent.mkdir(parents=True, exist_ok=True)
            json_path.write_text(json.dumps(f, indent=2))
        except OSError as exc:
            print(f"iface_check: cannot write --json: {exc}", file=sys.stderr)
            return 2
    return 0 if not f else 1


if __name__ == "__main__":
    raise SystemExit(main())
