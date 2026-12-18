#!/usr/bin/env python3
"""trace_check: verify the requirement->impl->test chain has no gaps, orphans,
or stale revisions.

Reads manifest.json, scans source/test trees for tags req~<node_id>~<rev>, and
reports:

  GAP_IMPL   retained/domain node with no tag anywhere in --src
  GAP_TEST   retained/domain node with no tag anywhere in --tests
  ORPHAN     tag whose node id is not in the manifest
  STALE_REV  tag whose rev is lower than the manifest rev for that node
             (a ratified decision moved the contract; this artifact has not
             been updated - it belongs on the requeue list)
  REV_AHEAD  tag whose rev is higher than the manifest rev (suspicious: the
             manifest was not updated, or the tag was bumped unilaterally)

Deploy-era checks (v0.5):

  SKIPPABLE_GATE   (--project + schema >= 3 + pyproject.toml) a test file
             calls importorskip("X") where X is neither stdlib nor a
             declared dependency - in a fully provisioned environment the
             gate silently skips forever. Exact-name matching only
             (psycopg2 vs psycopg must fire); module->distribution aliases:
             PIL->pillow, yaml->pyyaml, cv2->opencv-python.
  UNTRACED_TEST_TREE  (--project + schema >= 3) a test/ or tests/ directory
             (depth <= 2) outside the --tests roots whose test files carry
             zero req~ tags - coverage invisible to every gate.
  DEFERRED_ACCEPTANCE  (opt-in marker, ANY schema) a node carries
             "deferred_acceptance" in the manifest. Always a finding, never
             clean - blocking by design, so the deferral cannot silently
             persist. Resolving it means deleting the key.

Exit codes: 0 clean, 1 findings, 2 usage/input error. Stdlib only.

Manifest entries may carry "rev" (int, default 1) and "trace": false.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path

TAG_RE = re.compile(r"req~([A-Za-z0-9_.\-]+)~(\d+)?")
CODE_SUFFIXES = {".py", ".pyi", ".md", ".rs", ".go", ".ts", ".tsx", ".js",
                 ".java", ".c", ".cpp", ".h"}
IMPORTORSKIP_RE = re.compile(r"importorskip\(\s*[\"']([A-Za-z0-9_.]+)[\"']")
MODULE_ALIASES = {"PIL": "pillow", "yaml": "pyyaml", "cv2": "opencv-python"}
SKIP_DIRS = {".git", ".hg", ".venv", "venv", ".tox", ".mypy_cache",
             "node_modules", "__pycache__", ".pytest_cache", ".eggs"}
try:
    STDLIB_MODULES = set(sys.stdlib_module_names)  # 3.10+
except AttributeError:  # 3.9 fallback: common top-level stdlib names
    STDLIB_MODULES = {
        "abc", "argparse", "array", "ast", "asyncio", "base64", "bisect",
        "builtins", "calendar", "collections", "concurrent", "configparser",
        "contextlib", "copy", "csv", "ctypes", "dataclasses", "datetime",
        "decimal", "difflib", "email", "enum", "errno", "fnmatch",
        "fractions", "functools", "gc", "getpass", "gettext", "glob", "gzip",
        "hashlib", "heapq", "hmac", "html", "http", "importlib", "inspect",
        "io", "ipaddress", "itertools", "json", "logging", "math",
        "mimetypes", "multiprocessing", "operator", "os", "pathlib",
        "pickle", "platform", "pprint", "queue", "random", "re", "sched",
        "secrets", "select", "selectors", "shlex", "shutil", "signal",
        "site", "socket", "socketserver", "sqlite3", "ssl", "stat",
        "statistics", "string", "struct", "subprocess", "sys", "sysconfig",
        "tempfile", "textwrap", "threading", "time", "timeit", "tkinter",
        "token", "tokenize", "traceback", "types", "typing", "unicodedata",
        "unittest", "urllib", "uuid", "venv", "warnings", "weakref",
        "xml", "zipfile", "zlib", "zoneinfo",
    }


def canon(name: str) -> str:
    """Canonical distribution name: lowercase, runs of -_. collapse to -."""
    return re.sub(r"[-_.]+", "-", name).lower()


def declared_deps(pyproject: Path) -> set[str]:
    """Base names of [project] dependencies (+ optional groups), canonical.
    tomllib where available (3.11+); regex fallback for plain
    `dependencies = [...]` arrays - a fallback miss yields MORE findings,
    never fewer, so exotic pyprojects fail noisy rather than silent."""
    try:
        text = pyproject.read_text(encoding="utf-8")
    except OSError:
        return set()
    reqs: list[str] = []
    try:
        import tomllib
        try:
            project = tomllib.loads(text).get("project", {})
            reqs = list(project.get("dependencies") or [])
            for group in (project.get("optional-dependencies") or {}).values():
                reqs += list(group)
        except tomllib.TOMLDecodeError:
            reqs = []
    except ModuleNotFoundError:
        # closing ] must end a line, so "psycopg[binary]>=3.1" stays intact
        m = re.search(r"^dependencies\s*=\s*\[(.*?)\]\s*$", text,
                      re.MULTILINE | re.DOTALL)
        if m:
            reqs = re.findall(r"[\"']([^\"']+)[\"']", m.group(1))
    out = set()
    for req in reqs:
        m = re.match(r"\s*([A-Za-z0-9_.\-]+)", req)
        if m:
            out.add(canon(m.group(1)))
    return out


def norm_entries(raw: list) -> list[dict]:
    out = []
    for item in raw or []:
        if isinstance(item, str):
            out.append({"id": item})
        elif isinstance(item, dict) and "id" in item:
            out.append(item)
        else:
            raise ValueError(f"manifest entry not a string or object with id: {item!r}")
    return out


def scan_tags(roots: list[Path]) -> dict[str, list[tuple[str, int]]]:
    """Return node_id -> list of (path:line, rev) occurrences under roots."""
    found: dict[str, list[tuple[str, int]]] = {}
    for root in roots:
        if not root.exists():
            continue
        files = [root] if root.is_file() else [
            p for p in root.rglob("*") if p.is_file() and p.suffix in CODE_SUFFIXES
        ]
        for path in files:
            try:
                text = path.read_text(encoding="utf-8", errors="replace")
            except OSError:
                continue
            for lineno, line in enumerate(text.splitlines(), 1):
                for m in TAG_RE.finditer(line):
                    rev = int(m.group(2)) if m.group(2) else 1
                    found.setdefault(m.group(1), []).append((f"{path}:{lineno}", rev))
    return found


def _entry_mode(argv: list[str]) -> tuple[list[str], Path | None]:
    """Expand `<repo_root> [--json PATH]` into this script's native flags.

    The v0.6 close-out gate invokes every pinned checker uniformly as
    `python3 <script> <repo_root> [--json PATH]`; this script's native CLI
    predates that convention and requires --manifest/--src separately, so a
    lone positional argument here is reinterpreted as the conventional
    decomposition/manifest.json, src/, and tests/ (if present) beneath that
    root, plus --project <root> for the schema >= 3 checks. Native flag
    invocations (anything starting with `--`) pass through unchanged.
    """
    if not argv or argv[0].startswith("-"):
        return argv, None
    tail = argv[1:]
    if tail and not (len(tail) == 2 and tail[0] == "--json"):
        return argv, None
    json_path = Path(tail[1]) if tail else None
    root = Path(argv[0])
    native = ["--manifest", str(root / "decomposition" / "manifest.json"),
             "--src", str(root / "src"), "--project", str(root)]
    if (root / "tests").is_dir():
        native += ["--tests", str(root / "tests")]
    return native, json_path


def main(argv: list[str] | None = None) -> int:
    argv, json_path = _entry_mode(sys.argv[1:] if argv is None else argv)
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--manifest", required=True, type=Path)
    ap.add_argument("--src", nargs="+", required=True, type=Path)
    ap.add_argument("--tests", nargs="*", default=[], type=Path)
    ap.add_argument("--out", type=Path, default=None, help="also write the report here")
    ap.add_argument("--project", type=Path, default=None,
                    help="project root; enables SKIPPABLE_GATE and "
                         "UNTRACED_TEST_TREE at schema >= 3")
    args = ap.parse_args(argv)

    try:
        data = json.loads(args.manifest.read_text(encoding="utf-8"))
        retained = norm_entries(data.get("retained", []))
        domain = norm_entries(data.get("domain_nodes", []))
        excluded = norm_entries(data.get("excluded", []))
    except (OSError, ValueError, json.JSONDecodeError) as exc:
        print(f"trace_check: cannot read manifest: {exc}", file=sys.stderr)
        return 2
    try:
        schema = int(data.get("schema", 1))
    except (TypeError, ValueError):
        schema = 1

    must_trace = [e for e in retained + domain if e.get("trace", True)]
    must_ids = [e["id"] for e in must_trace]
    rev_of = {e["id"]: int(e.get("rev", 1)) for e in must_trace}
    known_ids = set(must_ids) | {e["id"] for e in excluded} | {
        e["id"] for e in retained + domain if not e.get("trace", True)
    }
    dupes = sorted({i for i in must_ids if must_ids.count(i) > 1})

    src_tags = scan_tags(args.src)
    test_tags = scan_tags(args.tests) if args.tests else {}

    gap_impl = sorted(i for i in must_ids if i not in src_tags)
    gap_test = sorted(i for i in must_ids if i not in test_tags) if args.tests else []
    orphans = sorted((set(src_tags) | set(test_tags)) - known_ids)

    stale: list[str] = []
    ahead: list[str] = []
    for nid, want in sorted(rev_of.items()):
        for loc, rev in src_tags.get(nid, []) + test_tags.get(nid, []):
            if rev < want:
                stale.append(f"{nid} rev {rev} < manifest {want} at {loc}")
            elif rev > want:
                ahead.append(f"{nid} rev {rev} > manifest {want} at {loc}")

    # DEFERRED_ACCEPTANCE: opt-in marker, any schema, always a finding.
    # Keyed on key PRESENCE - an empty/null reason must not read as resolved.
    deferred = [f"{e['id']} "
                f"({e.get('deferred_acceptance') or 'no reason given'}) - "
                f"acceptance knowingly unverified; delete the key to resolve"
                for e in retained + domain if "deferred_acceptance" in e]

    # SKIPPABLE_GATE: importorskip on a module that is neither stdlib nor a
    # declared dependency - the gate skips forever once provisioned.
    skippable: list[str] = []
    pyproject = args.project / "pyproject.toml" if args.project else None
    if args.project and schema >= 3 and pyproject and pyproject.is_file():
        deps = declared_deps(pyproject)
        for root in args.tests:
            if not root.exists():
                continue
            files = [root] if root.is_file() else sorted(root.rglob("*.py"))
            for path in files:
                try:
                    text = path.read_text(encoding="utf-8", errors="replace")
                except OSError:
                    continue
                for lineno, line in enumerate(text.splitlines(), 1):
                    for m in IMPORTORSKIP_RE.finditer(line):
                        top = m.group(1).split(".")[0]
                        if top in STDLIB_MODULES:
                            continue
                        if canon(MODULE_ALIASES.get(top, top)) in deps:
                            continue
                        skippable.append(
                            f"{path}:{lineno} importorskip({m.group(1)!r}) "
                            f"is neither stdlib nor a declared dependency")

    # UNTRACED_TEST_TREE: conventional test dirs outside --tests with zero
    # req~ tags - coverage no gate ever sees.
    untraced: list[str] = []
    if args.project and schema >= 3:
        test_roots = {p.resolve() for p in args.tests}
        for cand in sorted(args.project.glob("*/")) + \
                sorted(args.project.glob("*/*/")):
            if not cand.is_dir() or cand.name not in ("test", "tests"):
                continue
            parts = cand.relative_to(args.project).parts
            if any(p in SKIP_DIRS or p.startswith(".") for p in parts):
                continue
            resolved = cand.resolve()
            if any(resolved == r or r in resolved.parents or
                   resolved in r.parents for r in test_roots):
                continue
            pyfiles = sorted(resolved.rglob("*.py"))
            testish = [p for p in pyfiles
                       if p.name.startswith("test") or
                       p.stem.endswith("_test")]
            if not testish:
                continue
            tagged = any(TAG_RE.search(p.read_text(encoding="utf-8",
                                                   errors="replace"))
                         for p in pyfiles)
            if not tagged:
                untraced.append(
                    f"{cand} holds {len(testish)} test file(s) with zero "
                    f"req~ tags, outside --tests - no gate ever sees them")

    lines = [
        "trace_check report",
        f"manifest: {args.manifest}",
        f"nodes requiring trace: {len(must_ids)}  (retained={len(retained)}, domain={len(domain)}, excluded={len(excluded)})",
        f"distinct tagged ids: src={len(src_tags)}, tests={len(test_tags)}",
        "",
    ]
    f: list[str] = []
    for label, items in (
        ("DUPLICATE_NODE", dupes),
        ("GAP_IMPL", gap_impl),
        ("GAP_TEST", gap_test),
        ("ORPHAN", [f"{i}  at {'; '.join(loc for loc, _ in (src_tags.get(i, []) + test_tags.get(i, []))[:3])}" for i in orphans]),
        ("STALE_REV", stale),
        ("REV_AHEAD", ahead),
        ("SKIPPABLE_GATE", skippable),
        ("UNTRACED_TEST_TREE", untraced),
        ("DEFERRED_ACCEPTANCE", deferred),
    ):
        for item in items:
            line = f"{label}: {item}"
            lines.append(line)
            f.append(line)
    findings = (len(dupes) + len(gap_impl) + len(gap_test) + len(orphans) +
                len(stale) + len(ahead) + len(skippable) + len(untraced) +
                len(deferred))
    lines.append("")
    lines.append("RESULT: clean" if findings == 0 else f"RESULT: {findings} finding(s)")

    report = "\n".join(lines)
    print(report)
    if args.out:
        try:
            args.out.parent.mkdir(parents=True, exist_ok=True)
            args.out.write_text(report + "\n", encoding="utf-8")
        except OSError as exc:
            print(f"trace_check: cannot write --out: {exc}", file=sys.stderr)
            return 2
    if json_path is not None:
        try:
            json_path.parent.mkdir(parents=True, exist_ok=True)
            json_path.write_text(json.dumps(f, indent=2))
        except OSError as exc:
            print(f"trace_check: cannot write --json: {exc}", file=sys.stderr)
            return 2
    return 0 if findings == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
