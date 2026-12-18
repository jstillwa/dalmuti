#!/usr/bin/env python3
"""receipt_lint: every terminal refusal in route() re-establishes receipt
state before answering.

WHAT IT CHECKS (invariant family)
    A command carrying a platform event id can lose a race to its own
    duplicate: the concurrent sibling may accept the same event while this
    branch is mid-flight. No terminal refusal branch in commands.py's
    route() may answer without writing or re-reading the acceptance
    receipt for that event, or a duplicate-delivery loser can be handed a
    false denial. The branch set is AST-derived because the predicate is
    about STRUCTURE (does a refusal reach its answer through a call that
    performs the write/re-read), not string content: a new refusal branch
    enters scope by returning a call from inside route(), no predicate
    names a handler by hand.

WHAT COUNTS AS A REFUSAL
    Three shapes, all derived from the returned expression:
      - a `Refused*(...)` constructor (the toy fixture idiom);
      - a call to a receipt chokepoint (`_refuse` and any wrapper around
        it, discovered from the AST rather than named here);
      - a `Dispatch(...)` whose denial slot (third positional argument or
        `denial=` keyword) is anything other than the literal `None`.
    The denial slot is the router's own refusal signal, so a bare
    `Dispatch(command, None, "denied", (), ())` added later is a refusal to
    this lint whatever it is called.

WHAT COUNTS AS RECEIPT COVERAGE
    A refusal is covered when a receipt primitive - a write
    (`write_receipt`, `record_event_receipt`) or a re-read
    (`_event_already_accepted`, `find_event_receipt`), or a CHOKEPOINT that
    performs one - is certain to be evaluated on the path to the answer.
    Certainty is structural, never textual presence: an operand short-
    circuited away by `and`/`or`, a comprehension body, or a lambda is not
    evaluated, and neither is a call sitting in a nested conditional body.

    A chokepoint is a module function whose OWN body reaches a receipt
    primitive along its unconditional opening statement chain (a leading
    guard's test counts, its body does not), closed to a fixpoint so a
    renamed or newly added wrapper is discovered rather than hand-listed.
    `if False and _event_already_accepted(...)` is dead by construction and
    withdraws the credit.

    A branch's REGION is its own guard chain, never the whole function:
      - the guard headers of every block enclosing the return;
      - the statements preceding the return inside those blocks, but only
        for blocks a guard introduced - a function body's statements are
        shared by every branch of the function, and crediting them is
        exactly the whole-route credit this rule removes, so a top-level
        return's region is its guard chain and its own answer alone;
      - the returned expression itself;
      - one round of definition lookup for names a guard TESTS: a branch
        conditioned on `prior is not None` where `prior` came from
        `repo.find_event_receipt(...)` is conditioned on the re-read, which
        is what the discipline asks for.

EXEMPTION CLASSES (counted as `exempted=N`, never folded into accepts)
    read-only-query-verb        an ENCLOSING guard positively tests
                                membership in the read-only verb set
                                (`verb in _QUERY_VERBS`) AND the branch sits
                                on that guard's BODY arm, so reaching it
                                proves the verb is read-only. A `not in`
                                test, an `else` arm, and the bare mention of
                                the set's name all select or admit verbs
                                that must carry a receipt, and confer
                                nothing. Read-only verbs sit outside the
                                event-receipt boundary in both directions
                                because a query mutates nothing a
                                redelivery could replay
    read-only-shape-predicate  an ENCLOSING guard positively calls a
                                read-only-shape predicate
                                (`_read_only_shape(command)`) AND the branch
                                sits on that guard's BODY arm, so reaching
                                it proves the command as shaped is
                                read-only -- the same outside-the-boundary
                                rule for verbs whose bare shape queries and
                                whose argumented shape mutates
    transient-datastore-failure the answer is an exception handler that
                                counts a datastore failure; retrying is the
                                point there, so consuming the event id
                                would strand a retryable command

INPUTS
    <router_path> - the routed command dispatcher; route() is the sole
        surface this lint walks. <router_path> is
        `src/dalmuti4/commands.py` unless
        `<repo_root>/decomposition/manifest.json` sets
        `checker_config.router_path` to another repo-relative file. A
        missing manifest, a missing key, or a non-string value falls back
        to the default.

FINDING CODES
    RCPT_UNRESOLVED_BRANCH  a return inside route() constructs a result the
                            lint cannot classify as accept or refuse (for
                            example a dynamic handler-table dispatch)
    RCPT_BRANCH_NO_RECEIPT  a refuse-kind branch answers without writing or
                            re-reading the acceptance receipt, whether
                            inline or through a chokepoint that does

    `RCPT_EXEMPT` lines are informational, not findings: one per refusal
    admitted under an exemption class above, so an exemption is always
    visible at the site that takes it. Exit status: 0 clean, 1 any finding,
    2 usage/config error. Identityless refusal sites (401/429/413 in
    http_api.py, before any command or event id exists) are out of scope by
    construction - the lint only walks route().
"""
from __future__ import annotations

import ast
import json
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import NamedTuple

WRITE_CALLS = frozenset({"write_receipt", "record_event_receipt"})
REREAD_CALLS = frozenset({"_event_already_accepted", "find_event_receipt"})

READ_ONLY_VERB_SETS = frozenset({"_QUERY_VERBS"})
#: A repo-declared predicate proving THIS command, as shaped, mutates
#: nothing -- broader than verb-set membership because one verb can have a
#: query shape and a mutating shape (`config` bare vs `config <k> <v>`).
#: Body-arm entry under a positive call proves the predicate returned
#: truthy, exactly as `<verb> in _QUERY_VERBS` does for the verb alone.
READ_ONLY_SHAPE_CALLS = frozenset({"_read_only_shape"})
TRANSIENT_FAILURE_COUNTERS = frozenset({"datastore_failures"})

QUERY_EXEMPTION = "read-only-query-verb"
SHAPE_EXEMPTION = "read-only-shape-predicate"
TRANSIENT_EXEMPTION = "transient-datastore-failure"

DEFAULT_COMMANDS_REL = "src/dalmuti4/commands.py"


def commands_rel(root: Path) -> str:
    """The repo-relative router module this lint walks.

    `checker_config.router_path` in `decomposition/manifest.json` overrides
    DEFAULT_COMMANDS_REL; anything unreadable, absent, or non-string leaves
    the default in force.
    """
    try:
        man = json.loads((root / "decomposition" / "manifest.json")
                         .read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return DEFAULT_COMMANDS_REL
    config = man.get("checker_config")
    configured = (config.get("router_path")
                  if isinstance(config, dict) else None)
    if isinstance(configured, str) and configured.strip():
        return configured.strip()
    return DEFAULT_COMMANDS_REL


class Branch(NamedTuple):
    handler: str
    lineno: int
    kind: str  # "accept" | "refuse" | "unresolved"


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
class Region:
    """What a branch is certain to have evaluated by the time it answers."""

    calls: set[str] = field(default_factory=set)
    guard_names: set[str] = field(default_factory=set)
    strings: set[str] = field(default_factory=set)
    reads_only_verb_set: bool = False
    reads_read_only_shape: bool = False
    in_exception_handler: bool = False


def _call_name(node: ast.AST) -> str:
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        return node.attr
    return ""


def _collect(node: ast.AST | None, region: Region) -> None:
    """Gather calls/names/strings from the parts CERTAIN to be evaluated.

    `a and b` evaluates only `a`, `x if t else y` only `t`, a lambda body
    never, a comprehension only its outermost iterable - so a receipt call
    parked behind any of them buys no credit.
    """
    if node is None:
        return
    if isinstance(node, ast.BoolOp):
        _collect(node.values[0], region)
        return
    if isinstance(node, ast.IfExp):
        _collect(node.test, region)
        return
    if isinstance(node, ast.Lambda):
        return
    if isinstance(node, (ast.ListComp, ast.SetComp, ast.GeneratorExp,
                         ast.DictComp)):
        if node.generators:
            _collect(node.generators[0].iter, region)
        return
    if isinstance(node, ast.Call):
        name = _call_name(node.func)
        if name:
            region.calls.add(name)
    if isinstance(node, ast.Name):
        region.guard_names.add(node.id)
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        region.strings.add(node.value)
    for child in ast.iter_child_nodes(node):
        _collect(child, region)


def _evaluated_calls(node: ast.AST | None) -> set[str]:
    scratch = Region()
    _collect(node, scratch)
    return scratch.calls


def _tests_read_only_verb_set(guard: ast.expr) -> bool:
    """Whether entering this guard's BODY proves the verb is read-only.

    Only a positive `<verb> in <read-only verb set>` proves it. `not in`
    selects exactly the verbs that MUST carry a receipt, and the bare
    mention of the set's name proves nothing at all, so neither confers the
    exemption. Descent stops at anything weaker than conjunction: every
    operand of an `and` holds on the body arm, an `or` operand or a negated
    one does not.
    """
    if isinstance(guard, ast.BoolOp) and isinstance(guard.op, ast.And):
        return any(_tests_read_only_verb_set(v) for v in guard.values)
    if isinstance(guard, ast.Compare) and guard.ops \
            and isinstance(guard.ops[0], ast.In):
        comparator = guard.comparators[0]
        return (isinstance(comparator, ast.Name)
                and comparator.id in READ_ONLY_VERB_SETS)
    return False


def _tests_read_only_shape(guard: ast.expr) -> bool:
    """Whether entering this guard's BODY proves the command is read-only.

    A positive call to a read-only-shape predicate (`if
    _read_only_shape(command):`) proves it on the body arm: the predicate
    returned truthy there. Negation and `or` arms do not, and descent stops
    at anything weaker than conjunction, for the same reasons the verb-set
    test states.
    """
    if isinstance(guard, ast.BoolOp) and isinstance(guard.op, ast.And):
        return any(_tests_read_only_shape(v) for v in guard.values)
    return (isinstance(guard, ast.Call)
            and isinstance(guard.func, ast.Name)
            and guard.func.id in READ_ONLY_SHAPE_CALLS)


FUNCTION_NODES = (ast.FunctionDef, ast.AsyncFunctionDef)
LOOP_NODES = (ast.For, ast.AsyncFor)
WITH_NODES = (ast.With, ast.AsyncWith)


def _headers(stmt: ast.stmt) -> list[ast.expr]:
    """The parts of a compound statement evaluated before its body runs."""
    if isinstance(stmt, (ast.If, ast.While)):
        return [stmt.test]
    if isinstance(stmt, LOOP_NODES):
        return [stmt.iter]
    if isinstance(stmt, WITH_NODES):
        return [item.context_expr for item in stmt.items]
    return []


class _Block(NamedTuple):
    headers: list[ast.expr]
    body: list[ast.stmt]
    is_function_body: bool
    is_exception_handler: bool
    from_body_arm: bool


def _sub_blocks(stmt: ast.stmt) -> list[_Block]:
    """Every block `stmt` owns, tagged with what reaching it proves.

    An `orelse` arm runs precisely when the header did NOT hold, so it
    carries the same headers for call credit - the test was evaluated
    either way - but never `from_body_arm`, because what the guard proves
    about the body is false there.
    """
    out: list[_Block] = []
    headers = _headers(stmt)
    if isinstance(stmt, (ast.If, ast.While, *LOOP_NODES)):
        out.append(_Block(headers, stmt.body, False, False, True))
        out.append(_Block(headers, stmt.orelse, False, False, False))
    elif isinstance(stmt, WITH_NODES):
        out.append(_Block(headers, stmt.body, False, False, True))
    elif isinstance(stmt, ast.Try):
        out.append(_Block([], stmt.body, False, False, True))
        for handler in stmt.handlers:
            types = [handler.type] if handler.type is not None else []
            out.append(_Block(types, handler.body, False, True, True))
        out.append(_Block([], stmt.orelse, False, False, True))
        out.append(_Block([], stmt.finalbody, False, False, True))
    elif isinstance(stmt, (*FUNCTION_NODES, ast.ClassDef)):
        out.append(_Block([], stmt.body, True, False, True))
    return out


def _is_compound(stmt: ast.stmt) -> bool:
    return isinstance(stmt, (ast.If, ast.While, ast.Try, *LOOP_NODES,
                             *WITH_NODES, *FUNCTION_NODES, ast.ClassDef))


class _Frame(NamedTuple):
    headers: list[ast.expr]
    block: list[ast.stmt]
    index: int
    is_function_body: bool
    is_exception_handler: bool
    from_body_arm: bool


def _frames_to(fn: ast.AST, target: ast.Return) -> list[_Frame]:
    """The block chain from `fn`'s body down to the block holding `target`."""
    frames: list[_Frame] = []

    def descend(block: _Block) -> bool:
        for index, stmt in enumerate(block.body):
            if not _holds(stmt, target):
                continue
            frames.append(_Frame(block.headers, block.body, index,
                                 block.is_function_body,
                                 block.is_exception_handler,
                                 block.from_body_arm))
            if stmt is target:
                return True
            for sub in _sub_blocks(stmt):
                if descend(sub):
                    return True
            return True
        return False

    descend(_Block([], fn.body, True, False, True))
    return frames


def _holds(stmt: ast.stmt, target: ast.Return) -> bool:
    return any(node is target for node in ast.walk(stmt))


def _unconditional_call_names(fn: ast.AST) -> set[str]:
    """Calls certain to run when `fn` is entered.

    The opening statement chain only: a leading guard contributes its TEST
    (evaluated before either arm) but not its body, and the chain stops at
    the first branch point, so nothing below a conditional is credited.

    Stopping there is deliberate and has a known false-positive shape: a
    wrapper that writes its receipt AFTER a loop or a conditional is not a
    chokepoint by this rule, so its callers surface as
    RCPT_UNRESOLVED_BRANCH rather than as silently credited refusals. The
    fix is to hoist the receipt call to the wrapper's opening chain, which
    is also what makes it unconditional in fact rather than by inspection.
    """
    names: set[str] = set()

    def walk(block: list[ast.stmt]) -> None:
        for stmt in block:
            if isinstance(stmt, ast.Try):
                walk(stmt.body)
                walk(stmt.finalbody)
                return
            if _is_compound(stmt):
                for header in _headers(stmt):
                    names.update(_evaluated_calls(header))
                return
            names.update(_evaluated_calls(stmt))
            if isinstance(stmt, (ast.Return, ast.Raise)):
                return

    walk(getattr(fn, "body", []))
    return names


def _receipt_chokepoints(tree: ast.Module) -> set[str]:
    """Every module function that REACHES a receipt primitive unconditionally.

    Seeded with the two primitive pairs (a write call, a re-read call);
    closed to a fixpoint over "this function's unconditional opening chain
    calls something already in the set", so a wrapper the module adds later
    (or renames) is discovered without being named here, while a wrapper
    whose receipt call is dead or conditional never joins. `_refuse` is a
    member because its body OPENS with a guard testing
    `_event_already_accepted`, which is a member because ITS body opens with
    a try whose first statement calls `find_event_receipt`.
    """
    functions = {n.name: n for n in ast.walk(tree)
                 if isinstance(n, FUNCTION_NODES)}
    reachable = {name: _unconditional_call_names(fn)
                 for name, fn in functions.items()}
    chokepoints = set(WRITE_CALLS) | set(REREAD_CALLS)
    changed = True
    while changed:
        changed = False
        for name, calls in reachable.items():
            if name not in chokepoints and calls & chokepoints:
                chokepoints.add(name)
                changed = True
    return chokepoints


def _dispatch_denial(call: ast.Call) -> ast.expr | None:
    for keyword in call.keywords:
        if keyword.arg == "denial":
            return keyword.value
    return call.args[2] if len(call.args) >= 3 else None


def _is_literal_none(node: ast.expr | None) -> bool:
    return isinstance(node, ast.Constant) and node.value is None


def classify_return(node: ast.Return,
                    chokepoints: frozenset[str] = frozenset(),
                    module_functions: dict[str, ast.FunctionDef] | None = None) -> str:
    """"accept", "refuse", or "unresolved".

    `Accepted(...)` / `Refused*(...)` are the toy fixture's idiom. A
    `Dispatch(...)` is refusal-shaped exactly when its denial slot holds
    something other than the literal `None` - the router's own signal, so a
    refusal introduced later is classified by what it ANSWERS rather than
    by what it is named. A call to any name in `chokepoints` (the real
    router's `_refuse` and its discovered wrappers) is a refusal whose
    callee performs the receipt discipline itself.
    """
    value = node.value
    return _classify_expr(value, chokepoints, module_functions or {})


def _classify_expr(value: ast.expr | None,
                   chokepoints: frozenset[str],
                   module_functions: dict[str, ast.FunctionDef]) -> str:
    if value is None:
        return "unresolved"
    if isinstance(value, ast.Name):
        return "accept"  # Bound dispatch from checked upstream helper
    if not isinstance(value, ast.Call):
        return "unresolved"
    name = _call_name(value.func)
    if name == "Dispatch":
        denial = _dispatch_denial(value)
        if denial is None or _is_literal_none(denial):
            return "accept"
        return "refuse"
    if name == "Accepted":
        return "accept"
    if name.startswith("Refused"):
        return "refuse"
    if name in chokepoints:
        return "refuse"
    if name in module_functions:
        fn = module_functions[name]
        kinds = set()
        for sub_node in ast.walk(fn):
            if isinstance(sub_node, ast.Return) and sub_node.value is not None:
                if not (isinstance(sub_node.value, ast.Constant) and sub_node.value.value is None):
                    kinds.add(_classify_expr(sub_node.value, chokepoints, {}))
        if kinds and "unresolved" not in kinds:
            return "accept" if "accept" in kinds else "refuse"
    return "unresolved"


def _find_route(tree: ast.Module) -> ast.FunctionDef:
    return next(n for n in ast.walk(tree)
                if isinstance(n, FUNCTION_NODES) and n.name == "route")


def nearest_handler(route: ast.FunctionDef, target: ast.Return) -> str:
    """Name of the innermost function enclosing `target`, else route's own."""
    found: list[str] = []

    def walk(node: ast.AST, names: list[str]) -> bool:
        if node is target:
            found[:] = names
            return True
        if isinstance(node, FUNCTION_NODES) and node is not route:
            names = names + [node.name]
        for child in ast.iter_child_nodes(node):
            if walk(child, names):
                return True
        return False

    walk(route, [route.name])
    return found[-1] if found else route.name


def _branch_region(route: ast.FunctionDef, target: ast.Return) -> Region:
    """What `target`'s own guard chain guarantees has run before it answers.

    Receipt discipline is a property of a branch's OWN path: crediting the
    whole route() body would hand a sibling branch's write - or the shared
    entry work every branch passes through - to a branch that performs
    neither.

    A guard the branch FELL THROUGH still ran, so its calls count toward
    coverage; only an ENCLOSING guard says what the branch IS, which is why
    the read-only-verb exemption reads the enclosing chain alone - falling
    through `verb in _QUERY_VERBS` means the verb is not one.
    """
    region = Region()
    frames = _frames_to(route, target)
    enclosing: list[ast.expr] = []
    fallen_through: list[ast.expr] = []
    dominating: list[ast.stmt] = []

    for frame in frames:
        enclosing.extend(frame.headers)
        if frame.is_exception_handler:
            region.in_exception_handler = True
        if frame.from_body_arm and any(_tests_read_only_verb_set(h)
                                       for h in frame.headers):
            region.reads_only_verb_set = True
        if frame.from_body_arm and any(_tests_read_only_shape(h)
                                       for h in frame.headers):
            region.reads_read_only_shape = True
        preceding = frame.block[:frame.index]
        dominating.extend(preceding)
        if frame.is_function_body:
            continue
        for stmt in preceding:
            if _is_compound(stmt):
                fallen_through.extend(_headers(stmt))
            else:
                _collect(stmt, region)

    tests = Region()
    for guard in enclosing:
        _collect(guard, tests)
    for guard in fallen_through:
        _collect(guard, tests)
    region.calls |= tests.calls
    region.strings |= tests.strings
    region.guard_names |= tests.guard_names
    _collect(target, region)

    # One round of definition lookup: a branch guarded on a name whose
    # dominating definition came from a receipt call is guarded on that
    # receipt call, which is the discipline stated in terms of the answer.
    tested = set(tests.guard_names)
    for stmt in dominating:
        targets: list[ast.expr] = []
        if isinstance(stmt, ast.Assign):
            targets = list(stmt.targets)
        elif isinstance(stmt, (ast.AnnAssign, ast.AugAssign)):
            targets = [stmt.target]
        if any(isinstance(t, ast.Name) and t.id in tested for t in targets):
            region.calls.update(_evaluated_calls(getattr(stmt, "value", None)))
    return region


def writes_or_rereads_receipt(region: Region,
                              chokepoints: frozenset[str] = frozenset()) -> bool:
    names = frozenset({*WRITE_CALLS, *REREAD_CALLS, *chokepoints})
    return bool(region.calls & names)


def exemption_class(region: Region) -> str | None:
    """The named class admitting this refusal without a receipt, or None."""
    if region.reads_only_verb_set:
        return QUERY_EXEMPTION
    if region.reads_read_only_shape:
        return SHAPE_EXEMPTION
    if region.in_exception_handler and \
            region.strings & TRANSIENT_FAILURE_COUNTERS:
        return TRANSIENT_EXEMPTION
    return None


def enumerate_branches(commands_py: Path) -> list[Branch]:
    tree = ast.parse(commands_py.read_text())
    route = _find_route(tree)
    chokepoints = frozenset(_receipt_chokepoints(tree))
    funcs = {n.name: n for n in ast.walk(tree) if isinstance(n, FUNCTION_NODES)}
    branches = []
    for node in ast.walk(route):
        if isinstance(node, ast.Return):
            kind = classify_return(node, chokepoints, funcs)
            branches.append(
                Branch(nearest_handler(route, node), node.lineno, kind))
    return branches


def _regions_by_line(commands_py: Path) -> dict[int, Region]:
    tree = ast.parse(commands_py.read_text())
    route = _find_route(tree)
    return {node.lineno: _branch_region(route, node)
            for node in ast.walk(route) if isinstance(node, ast.Return)}


@dataclass
class Report:
    findings: list[Finding]
    no_receipt: int
    unresolved: int
    exempt: list[tuple[int, str, str]]


def run_checks(repo_root: str) -> Report:
    router_rel = commands_rel(Path(repo_root))
    commands = Path(repo_root) / router_rel
    tree = ast.parse(commands.read_text())
    chokepoints = frozenset(_receipt_chokepoints(tree))
    regions = _regions_by_line(commands)
    findings: list[Finding] = []
    exempt: list[tuple[int, str, str]] = []
    no_receipt = unresolved = 0
    for handler, lineno, kind in enumerate_branches(commands):
        if kind == "unresolved":
            unresolved += 1
            findings.append(Finding(
                "RCPT_UNRESOLVED_BRANCH", router_rel, lineno, handler))
        elif kind == "refuse" and not writes_or_rereads_receipt(
                regions[lineno], chokepoints):
            admitted = exemption_class(regions[lineno])
            if admitted is not None:
                exempt.append((lineno, admitted, handler))
                continue
            no_receipt += 1
            findings.append(Finding(
                "RCPT_BRANCH_NO_RECEIPT", router_rel, lineno, handler))
    findings.sort(key=lambda f: (f.line, f.code))
    exempt.sort()
    return Report(findings, no_receipt, unresolved, exempt)


def write_json(path: str, findings: list[Finding]) -> None:
    Path(path).write_text(json.dumps([f.as_dict() for f in findings],
                                     indent=2))


def main(argv: list[str]) -> int:
    args = argv[1:]
    if len(args) not in (1, 3):
        print("usage: receipt_lint.py <repo_root> [--json PATH]",
              file=sys.stderr)
        return 2
    json_path = None
    if len(args) == 3:
        if args[1] != "--json":
            print("usage: receipt_lint.py <repo_root> [--json PATH]",
                  file=sys.stderr)
            return 2
        json_path = args[2]
    root = Path(args[0]).resolve()
    if not root.is_dir():
        print(f"not a directory: {root}", file=sys.stderr)
        return 2
    router_rel = commands_rel(root)
    commands = root / router_rel
    if not commands.is_file():
        print(f"not found: {commands}", file=sys.stderr)
        return 2
    try:
        report = run_checks(str(root))
    except StopIteration:
        print(f"no route() function found in {commands}", file=sys.stderr)
        return 2
    except SyntaxError as exc:
        print(f"cannot parse {commands}: {exc}", file=sys.stderr)
        return 2
    for finding in report.findings:
        print(finding.render())
    for lineno, admitted, handler in report.exempt:
        print(f"RCPT_EXEMPT {router_rel}:{lineno} {handler} "
              f"admitted as {admitted}")
    print(f"RCPT_REPORT branches={report.no_receipt + report.unresolved} "
          f"unresolved={report.unresolved} exempted={len(report.exempt)}")
    if json_path is not None:
        write_json(json_path, report.findings)
    return 1 if report.no_receipt or report.unresolved else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
