#!/usr/bin/env python3
"""concurrency_lint: write-discipline lints derived from one composition-root
fact.

WHAT IT CHECKS (invariant family)
    The composition root mounts http.server.ThreadingHTTPServer while a
    scheduler thread shares the same persisted rows, so the process is
    multi-actor BY CONSTRUCTION. From that single build fact six
    write-discipline predicates follow for every site that exists (site
    enumeration is an AST + SQL-text sweep over src/, so a new scheduler
    write site, claim primitive, or module-level mutable enters scope by
    existing - no predicate names a defect):

    (a) every deadlines-table UPDATE/upsert reachable from a Scheduler
        method, whose values derive from a scan-time Deadline, carries a
        'WHERE ... game_version' predicate and its rowcount is observed;
        the widened DELETE form: a deadlines DELETE from a scheduler path
        must be version-predicated unless the site is a terminal-state
        clear AFTER the same method's own successful commit, or the method
        dispatches through a guarded clear primitive.
    (b) a claim UPDATE's WHERE includes the mutated slot column itself, not
        just row identity + version (INSERT ... ON CONFLICT DO NOTHING
        RETURNING is inherently a valid claim and is exempt).
    (c) after a successful claim, the delivery leg re-establishes authority:
        no external delivery may consume state captured before the claim
        without an intervening re-read (a call whose name contains 'load').
    (d) any function-level mutation of a module-level dict sits inside a
        `with <module-level threading.Lock>` block.

INPUTS
    <package_root>/app.py       - composition-root trigger fact
    <package_root>/pacing.py    - Scheduler methods, repo call sites
    <package_root>/store.py     - repository SQL text per method
    <package_root>/**/*.py      - shared-dict lock sweep

    <package_root> is `src/dalmuti4` unless
    `<repo_root>/decomposition/manifest.json` sets
    `checker_config.package_root` to another repo-relative directory. A
    missing manifest, a missing key, or a non-string value falls back to
    the default.

FAILURE PREDICATES (error codes)
    CONC_UNPREDICATED_WRITE       scheduler-reachable deadlines UPDATE / DO
                                  UPDATE without WHERE ... game_version
    CONC_WRITE_UNOBSERVED         that write's rowcount is observed by
                                  neither the store method nor the caller
    CONC_DELETE_KEYLESS           scheduler-reachable deadlines DELETE keyed
                                  only on game_id, at a call site that is
                                  neither post-own-commit nor guarded
    CONC_CLAIM_NOT_EXCLUSIVE      a rowcount-observed claim UPDATE whose
                                  WHERE names no column the SET mutates
    CONC_STALE_USE_AFTER_CLAIM    a delivery leg after a successful claim
                                  uses pre-claim state with no re-read
    CONC_UNLOCKED_SHARED_MUTATION unlocked mutation of a module-level dict
                                  in a ThreadingHTTPServer process

    Every violation is one `CODE path:line message` record whose path is
    repo-relative, the same contract the sibling checkers emit and the same
    one `--json` parses back. Exit status: 0 clean, 1 any violation, 2 usage
    or config error (a root with no such package). When the trigger
    fact is absent (no ThreadingHTTPServer anywhere under src/), the lint
    does not apply and exits 0. `--selftest` runs the embedded fixture pair
    (bad tree fires every code, good tree fires none) - the false-positive
    regression fixtures required before any suppression rule is trusted.
"""
from __future__ import annotations

import ast
import json
import re
import sys
import tempfile
from pathlib import Path

MUTATORS = {"pop", "setdefault", "update", "clear", "popitem"}
SINK_NAMES = ("reminder_sink", "view_sink", "_deliver")
SQL_WORDS = re.compile(r"\b(INSERT|UPDATE|DELETE|SELECT)\b")

DEFAULT_PACKAGE_REL = "src/dalmuti4"


def package_rel(root: Path) -> str:
    """The repo-relative package directory this lint sweeps.

    `checker_config.package_root` in `decomposition/manifest.json` overrides
    DEFAULT_PACKAGE_REL; anything unreadable, absent, or non-string leaves
    the default in force.
    """
    try:
        man = json.loads((root / "decomposition" / "manifest.json")
                         .read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return DEFAULT_PACKAGE_REL
    config = man.get("checker_config")
    configured = config.get("package_root") if isinstance(config, dict) else None
    if isinstance(configured, str) and configured.strip():
        return configured.strip()
    return DEFAULT_PACKAGE_REL


class ConfigError(Exception):
    """A tree this lint cannot read, as opposed to one it faults.

    Kept off the violation list because every violation is a
    `CODE path:line message` record a caller parses positionally; a config
    sentence smuggled in there parses as a finding with an unreadable line
    number. Config errors exit 2 instead.
    """


def parse(path: Path) -> ast.Module:
    return ast.parse(path.read_text())


# ---------------------------------------------------------------- store side

def store_methods(store_tree: ast.Module) -> dict[str, dict]:
    """name -> {sql: [str], deadline_param: bool, rowcount: bool, node}."""
    out: dict[str, dict] = {}
    fns: dict[str, ast.FunctionDef] = {}
    for node in ast.walk(store_tree):
        if isinstance(node, ast.FunctionDef):
            fns[node.name] = node
    for name, fn in fns.items():
        sql = [n.value for n in ast.walk(fn)
               if isinstance(n, ast.Constant) and isinstance(n.value, str)
               and SQL_WORDS.search(n.value)]
        helpers = {n.func.attr for n in ast.walk(fn)
                   if isinstance(n, ast.Call)
                   and isinstance(n.func, ast.Attribute)
                   and isinstance(n.func.value, ast.Name)
                   and n.func.value.id == "self"}
        for h in helpers & fns.keys():
            sql += [n.value for n in ast.walk(fns[h])
                    if isinstance(n, ast.Constant)
                    and isinstance(n.value, str) and SQL_WORDS.search(n.value)]
        src = ast.unparse(fn)
        boolean_claim = any(
            isinstance(n, ast.Return) and n.value is not None
            and isinstance(n.value, (ast.Compare, ast.BoolOp))
            and "rowcount" in ast.unparse(n.value)
            for n in ast.walk(fn))
        params = [a for a in fn.args.args if a.arg != "self"]
        deadline_param = next(
            ((i, a.arg) for i, a in enumerate(params)
             if a.annotation is not None
             and "Deadline" in ast.unparse(a.annotation)), None)
        out[name] = {
            "sql": sql,
            "deadline_param": deadline_param,  # (index, name) or None
            "rowcount": "rowcount" in src,
            "boolean_claim": boolean_claim,
            "line": fn.lineno,
        }
    return out


def sql_predicate_part(stmt: str) -> str:
    """The text SQL uses to select rows: everything after the last WHERE."""
    idx = stmt.upper().rfind("WHERE")
    return stmt[idx:] if idx >= 0 else ""


def update_columns(stmt: str) -> tuple[set[str], set[str]]:
    """(SET columns, WHERE columns) of an UPDATE, at paren depth 0 only."""
    m = re.search(r"UPDATE\s+\w+\s+SET\s+(.*?)(\s+WHERE\s+(.*))?$",
                  stmt, re.DOTALL | re.IGNORECASE)
    if m is None:
        return set(), set()

    def top_level_cols(text: str) -> set[str]:
        cols, depth, prev = set(), 0, ""
        for token in re.finditer(r"\(|\)|\w+|=", text):
            t = token.group(0)
            if t == "(":
                depth += 1
            elif t == ")":
                depth -= 1
            elif t == "=" and depth == 0 and prev:
                cols.add(prev)
            elif depth == 0:
                prev = t
        return cols

    return top_level_cols(m.group(1)), top_level_cols(m.group(3) or "")


# ------------------------------------------------------------- pacing side

def scan_tainted_names(fn: ast.FunctionDef) -> set[str]:
    """Local names whose value derives from the scan-time deadline.

    Seed: any name assigned from an expression mentioning `work.deadline`;
    fixpoint over names assigned from expressions mentioning a tainted name.
    This scopes predicate (a) exactly as the executed DEF-16 back-test's FP2
    exemption requires: fresh-commit writes (arguments built from a new
    GameRecord, not the scanned Deadline) stay out of scope.
    """
    tainted: set[str] = set()
    for _ in range(3):
        for node in ast.walk(fn):
            if not isinstance(node, ast.Assign) or len(node.targets) != 1 \
                    or not isinstance(node.targets[0], ast.Name):
                continue
            src = ast.unparse(node.value)
            if "work.deadline" in src or any(
                    re.search(rf"\b{re.escape(t)}\b", src) for t in tainted):
                tainted.add(node.targets[0].id)
    return tainted


def mentions_scan_deadline(args_src: str, tainted: set[str]) -> bool:
    return "work.deadline" in args_src or any(
        re.search(rf"\b{re.escape(t)}\b", args_src) for t in tainted)

class SchedulerFacts(ast.NodeVisitor):
    """Per-method repo calls, commits, sinks, re-reads, observation status."""

    def __init__(self) -> None:
        self.methods: dict[str, dict] = {}
        self._current: dict | None = None

    def visit_ClassDef(self, node: ast.ClassDef) -> None:
        if node.name != "Scheduler":
            return
        for item in node.body:
            if not isinstance(item, ast.FunctionDef):
                continue
            self._current = {
                "repo_calls": [],   # (method, line, observed, args_src)
                "commit_lines": [],
                "sink_lines": [],
                "load_lines": [],
                "guarded_clear": False,
                "tainted": scan_tainted_names(item),
                "line": item.lineno,
            }
            self.methods[item.name] = self._current
            self._observed_calls: set[int] = set()
            for stmt in ast.walk(item):
                if isinstance(stmt, (ast.If, ast.While)):
                    for c in ast.walk(stmt.test):
                        self._observed_calls.add(id(c))
                if isinstance(stmt, (ast.Assign, ast.Return, ast.Compare)):
                    for c in ast.walk(stmt):
                        self._observed_calls.add(id(c))
            for sub in ast.walk(item):
                self._visit_stmt(sub)
            self._current = None

    def _visit_stmt(self, node: ast.AST) -> None:
        cur = self._current
        assert cur is not None
        if isinstance(node, ast.Call):
            fn = node.func
            if isinstance(fn, ast.Attribute) and isinstance(fn.value, ast.Name):
                if fn.value.id == "repo":
                    cur["repo_calls"].append(
                        (fn.attr, node.lineno, id(node) in self._observed_calls,
                         [ast.unparse(a) for a in node.args],
                         {k.arg: ast.unparse(k.value) for k in node.keywords
                          if k.arg is not None}))
                    if fn.attr == "commit_turn":
                        cur["commit_lines"].append(node.lineno)
                if fn.attr == "route":
                    cur["commit_lines"].append(node.lineno)
                if fn.attr in SINK_NAMES or fn.attr.endswith("sink"):
                    cur["sink_lines"].append(node.lineno)
                if "load" in fn.attr:
                    cur["load_lines"].append(node.lineno)
            if isinstance(fn, ast.Name):
                if fn.id in SINK_NAMES or fn.id.endswith("sink"):
                    cur["sink_lines"].append(node.lineno)
                if "load" in fn.id:
                    cur["load_lines"].append(node.lineno)
                if fn.id == "getattr" and len(node.args) >= 2 \
                        and isinstance(node.args[1], ast.Constant) \
                        and node.args[1].value == "clear_deadline_if_version":
                    cur["guarded_clear"] = True


# ------------------------------------------------------------------ checks

def lint(root: Path) -> list[str]:
    package = package_rel(root)
    pacing_rel = f"{package}/pacing.py"
    store_rel = f"{package}/store.py"
    src = root / package
    if not src.is_dir():
        raise ConfigError(f"{package} not found under {root}")
    modules = sorted(src.rglob("*.py"))
    if not any("ThreadingHTTPServer" in p.read_text() for p in modules):
        print("trigger fact absent (no ThreadingHTTPServer); lint not "
              "applicable")
        return []
    violations: list[str] = []
    store_path, pacing_path = src / "store.py", src / "pacing.py"
    store = store_methods(parse(store_path)) if store_path.exists() else {}
    facts = SchedulerFacts()
    if pacing_path.exists():
        facts.visit(parse(pacing_path))

    # (a) scheduler-reachable deadline writes: predicated + observed;
    #     widened DELETE form with post-own-commit / guarded-dispatch exemption
    for mname, m in facts.methods.items():
        for repo_method, line, observed, pos_args, kwargs in m["repo_calls"]:
            info = store.get(repo_method)
            if info is None:
                continue
            fed = ""
            if info["deadline_param"] is not None:
                idx, pname = info["deadline_param"]
                fed = kwargs.get(pname) or \
                    (pos_args[idx] if idx < len(pos_args) else "")
            scan_derived = mentions_scan_deadline(fed, m["tainted"])
            for stmt in info["sql"]:
                if "deadlines" not in stmt:
                    continue
                if re.search(r"\b(UPDATE|DO UPDATE)\b", stmt) \
                        and scan_derived:
                    pred = sql_predicate_part(stmt)
                    if "game_version" not in pred:
                        violations.append(
                            f"CONC_UNPREDICATED_WRITE {pacing_rel}:{line} "
                            f"Scheduler.{mname} -> store.{repo_method} "
                            f"({store_rel}:{info['line']}): deadlines write has "
                            f"no 'WHERE ... game_version' predicate")
                    if not info["rowcount"] and not observed:
                        violations.append(
                            f"CONC_WRITE_UNOBSERVED {pacing_rel}:{line} "
                            f"Scheduler.{mname} -> store.{repo_method}: "
                            f"rowcount observed by neither store method nor "
                            f"caller")
                if re.search(r"\bDELETE\b", stmt):
                    pred = sql_predicate_part(stmt)
                    if "game_version" in pred:
                        continue
                    if m["guarded_clear"]:
                        continue
                    # Textual order stands in for execution order here: the
                    # exemption asks whether the commit runs BEFORE the
                    # clear, and a straight-line scheduler method makes the
                    # two agree. A commit reordered behind a branch or loop
                    # back-edge would read as post-commit when it is not.
                    if any(cl < line for cl in m["commit_lines"]):
                        continue  # terminal clear of the writer's own row
                    violations.append(
                        f"CONC_DELETE_KEYLESS {pacing_rel}:{line} "
                        f"Scheduler.{mname} -> store.{repo_method} "
                        f"({store_rel}:{info['line']}): deadlines DELETE keyed "
                        f"only on game_id, before any commit of this "
                        f"method's own")

    # (b) claim UPDATE must include a mutated slot column in its WHERE
    for name, info in store.items():
        if not info["boolean_claim"]:
            continue
        for stmt in info["sql"]:
            if "DO NOTHING" in stmt.upper():
                continue  # conflict-target claim: valid by construction
            if not re.search(r"^\s*UPDATE\b", stmt, re.IGNORECASE):
                continue
            set_cols, where_cols = update_columns(stmt)
            if set_cols and not (set_cols & where_cols):
                violations.append(
                    f"CONC_CLAIM_NOT_EXCLUSIVE {store_rel}:{info['line']} "
                    f"{name}: claim UPDATE mutates {sorted(set_cols)} but "
                    f"its WHERE names none of them (not an exclusive slot "
                    f"claim)")

    # (c) post-claim delivery must re-read between claim and sink
    claim_methods = {n for n, i in store.items()
                     if i["boolean_claim"]
                     or any("DO NOTHING" in s.upper() and "RETURNING"
                            in s.upper() for s in i["sql"])}
    for mname, m in facts.methods.items():
        claims = [(rm, ln) for rm, ln, obs, _p, _k in m["repo_calls"]
                  if rm in claim_methods and obs]
        for repo_method, claim_line in claims:
            for sink_line in m["sink_lines"]:
                if sink_line <= claim_line:
                    continue
                if not any(claim_line < ld < sink_line
                           for ld in m["load_lines"]):
                    violations.append(
                        f"CONC_STALE_USE_AFTER_CLAIM {pacing_rel}:{sink_line} "
                        f"Scheduler.{mname}: delivery after the "
                        f"{repo_method} claim (line {claim_line}) uses "
                        f"pre-claim state with no re-read between claim "
                        f"and use")
                break  # judge each claim against its first following sink

    # (d) shared module-level dicts mutated only under a module-level Lock
    for path in modules:
        violations.extend(scan_shared_dicts(path, root))
    return list(dict.fromkeys(violations))


def scan_shared_dicts(path: Path, root: Path) -> list[str]:
    tree = parse(path)
    dicts, locks = set(), set()
    for node in tree.body:
        targets, value = [], None
        if isinstance(node, ast.Assign):
            targets, value = node.targets, node.value
        elif isinstance(node, ast.AnnAssign) and node.value is not None:
            targets, value = [node.target], node.value
        for target in targets:
            if not isinstance(target, ast.Name):
                continue
            if isinstance(value, (ast.Dict, ast.DictComp)):
                dicts.add(target.id)
            if isinstance(value, ast.Call):
                fn = value.func
                name = fn.attr if isinstance(fn, ast.Attribute) else \
                    fn.id if isinstance(fn, ast.Name) else ""
                if name == "Lock":
                    locks.add(target.id)
                if name == "dict":
                    dicts.add(target.id)
    if not dicts:
        return []
    rel = path.relative_to(root)
    violations: list[str] = []

    def is_mutation(node: ast.AST) -> bool:
        if isinstance(node, ast.Assign):
            return any(isinstance(t, ast.Subscript)
                       and isinstance(t.value, ast.Name)
                       and t.value.id in dicts for t in node.targets)
        if isinstance(node, ast.Delete):
            return any(isinstance(t, ast.Subscript)
                       and isinstance(t.value, ast.Name)
                       and t.value.id in dicts for t in node.targets)
        if isinstance(node, ast.Expr) and isinstance(node.value, ast.Call):
            fn = node.value.func
            return (isinstance(fn, ast.Attribute)
                    and isinstance(fn.value, ast.Name)
                    and fn.value.id in dicts and fn.attr in MUTATORS)
        return False

    def walk(node: ast.AST, in_lock: bool, fn: str) -> None:
        if isinstance(node, ast.With):
            holds = any(isinstance(item.context_expr, ast.Name)
                        and item.context_expr.id in locks
                        for item in node.items)
            for child in node.body:
                walk(child, in_lock or holds, fn)
            return
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            for child in node.body:
                walk(child, False, node.name)
            return
        if fn and is_mutation(node) and not in_lock:
            violations.append(
                f"CONC_UNLOCKED_SHARED_MUTATION {rel}:{node.lineno} in "
                f"{fn}(): unlocked mutation of a module-level dict "
                f"({sorted(dicts)}) on a ThreadingHTTPServer request path")
        for child in ast.iter_child_nodes(node):
            walk(child, in_lock, fn)

    for node in tree.body:
        walk(node, False, "")
    return violations


# ---------------------------------------------------------------- selftest

BAD_STORE = '''
class Repo:
    def upsert_deadline(self, deadline: "Deadline") -> None:
        self._conn.execute(
            "INSERT INTO deadlines (game_id, game_version) VALUES (%s, %s) "
            "ON CONFLICT (game_id) DO UPDATE SET game_version = "
            "EXCLUDED.game_version")

    def clear_deadline(self, game_id: str) -> None:
        self._conn.execute("DELETE FROM deadlines WHERE game_id = %s")

    def take_slot(self, deadline: "Deadline") -> bool:
        cur = self._conn.execute(
            "UPDATE deadlines SET reminders_sent = %s "
            "WHERE game_id = %s AND game_version = %s")
        return cur.rowcount > 0
'''

BAD_PACING = '''
class Scheduler:
    def _send_reminder(self, work, repo):
        repo.upsert_deadline(work.deadline)
        if not repo.take_slot(work.deadline):
            return
        self.reminder_sink(work.record, work.deadline.awaiting_seat)

    def _escalate(self, work, repo):
        repo.clear_deadline(work.record.game_id)
        repo.commit_turn(work.record, work.record.version, None, ())
'''

BAD_HTTP = '''
_STATE = {}

def handle(key):
    _STATE[key] = 1
'''

GOOD_STORE = '''
class Repo:
    def bump_reminder(self, deadline: "Deadline") -> bool:
        cur = self._conn.execute(
            "UPDATE deadlines SET reminders_sent = %s "
            "WHERE game_id = %s AND game_version = %s AND reminders_sent = %s")
        return cur.rowcount > 0

    def clear_deadline_if_version(self, game_id, game_version) -> None:
        self._conn.execute(
            "DELETE FROM deadlines WHERE game_id = %s AND game_version = %s")
'''

GOOD_PACING = '''
class Scheduler:
    def _send_reminder(self, work, repo):
        if not repo.bump_reminder(work.deadline):
            return
        live = repo.load_game(work.deadline.game_id)
        if live is None:
            return
        self.reminder_sink(live, work.deadline.awaiting_seat)

    def _clear(self, work, repo):
        guarded = getattr(repo, "clear_deadline_if_version", None)
        if guarded is not None:
            guarded(work.record.game_id, work.deadline.game_version)
'''

GOOD_HTTP = '''
import threading

_STATE = {}
_LOCK = threading.Lock()

def handle(key):
    with _LOCK:
        _STATE[key] = 1
'''

APP = "from http.server import ThreadingHTTPServer\n"


def selftest() -> int:
    expected = {"CONC_UNPREDICATED_WRITE", "CONC_WRITE_UNOBSERVED",
                "CONC_DELETE_KEYLESS", "CONC_CLAIM_NOT_EXCLUSIVE",
                "CONC_STALE_USE_AFTER_CLAIM", "CONC_UNLOCKED_SHARED_MUTATION"}
    rc = 0
    for label, tree, want in (
            ("bad", {"store.py": BAD_STORE, "pacing.py": BAD_PACING,
                     "http_api.py": BAD_HTTP, "app.py": APP}, expected),
            ("good", {"store.py": GOOD_STORE, "pacing.py": GOOD_PACING,
                      "http_api.py": GOOD_HTTP, "app.py": APP}, set())):
        with tempfile.TemporaryDirectory() as tmp:
            pkg = Path(tmp) / "src" / "dalmuti4"
            pkg.mkdir(parents=True)
            for name, body in tree.items():
                (pkg / name).write_text(body)
            got = {v.split()[0] for v in lint(Path(tmp))}
        verdict = "PASS" if got == want else "FAIL"
        print(f"selftest[{label} fixture]: {verdict} fired={sorted(got)}")
        if got != want:
            print(f"    expected exactly {sorted(want)}")
            rc = 1
    return rc


def write_json(path: str, violations: list[str]) -> None:
    """Findings as {"code", "path", "line", "message"} dicts.

    Each violation string is "CODE path:line message"; path itself may
    contain no colon (source paths in this repo never do).
    """
    records = []
    for v in violations:
        code, rest = v.split(" ", 1)
        loc, message = rest.split(" ", 1)
        src_path, _, line = loc.rpartition(":")
        records.append({"code": code, "path": src_path, "line": int(line),
                        "message": message})
    Path(path).write_text(json.dumps(records, indent=2))


def main() -> int:
    args = sys.argv[1:]
    if len(args) == 1 and args[0] == "--selftest":
        return selftest()
    if len(args) not in (1, 3):
        print("usage: concurrency_lint.py <repo_root> [--json PATH] | "
              "--selftest", file=sys.stderr)
        return 2
    json_path = None
    if len(args) == 3:
        if args[1] != "--json":
            print("usage: concurrency_lint.py <repo_root> [--json PATH] | "
                  "--selftest", file=sys.stderr)
            return 2
        json_path = args[2]
    root = Path(args[0]).resolve()
    if not root.is_dir():
        print(f"not a directory: {root}", file=sys.stderr)
        return 2
    try:
        violations = lint(root)
    except ConfigError as exc:
        print(f"concurrency_lint: {exc}", file=sys.stderr)
        return 2
    for v in violations:
        print(v)
    if json_path is not None:
        write_json(json_path, violations)
    print(f"concurrency_lint: {len(violations)} violation(s)")
    return 1 if violations else 0


if __name__ == "__main__":
    sys.exit(main())
