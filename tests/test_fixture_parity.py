"""Fixture-producer parity sweep.

tests/support/contracts/fixture-parity.md: every keyword argument (and, for
the `args={...}` field, every dict key inside it) a hand-built fixture passes
when constructing or mutating a `GameCommand` — the one command entry point
(`dalmuti4.contracts.GameCommand`'s own docstring: "one authenticated,
schema-valid player intention") — must be one the driver
(`tests/support/game_driver.py`) or the fake adapter
(`tests/support/fake_adapter.py`) is itself seen producing. A name found in
neither is a fixture asserting behavior no adapter this suite drives can
actually produce (defect evidence: DEF-02).

The producible set is derived ONLY from GameCommand-construction sites (and
the driver's own `cmd()` entry point) inside the two adapter-path files —
never from a blind union of every keyword at every call in those files, which
would let unrelated kwargs (a dataclass decorator's `frozen=`, `max()`'s
`key=`) leak in and make the check pass vacuously.

Three fixture-side shapes are checked, because DEF-02's own class (an added
field no adapter path produces) can arrive through any of them:

  1. A `GameCommand(...)` keyword whose name is not one of the eight fields
     `cmd()` is seen setting.
  2. A dict key inside a literal `args={...}` at such a call that is not one
     of the keys the driver is seen putting into `args` (either as an extra
     keyword forwarded to `cmd()`, or inside a dict a driver helper — like
     `choose_action` — is seen returning and spreading into `cmd(**...)`).
  3. A keyword on `dataclasses.replace(<command>, ...)`, where `<command>` is
     a name this sweep can trace, within the SAME function, back to a
     `GameCommand(...)`, `cmd(...)` / `game_driver.cmd(...)`, or
     `<adapter>.to_command(...)` call — mutating an otherwise-producible
     command into a shape no adapter path produces is the same defect wearing
     a different syntax.

A `GameCommand(...)` built with any POSITIONAL argument at a fixture site is
flagged outright, regardless of its keywords: positional construction has no
field names left to diff against the producible set, so it defeats the parity
check by construction.

Deliberately OUT OF SCOPE (a best-effort static sweep, not full dataflow
analysis):

  - An `args=` value that is not a dict LITERAL at the call site (e.g. a
    parameter or local variable threaded through a file's own `_cmd`-style
    helper) is not inspected — there is no sound way to know its keys without
    tracing every caller of that helper, and this suite's own local command
    helpers vary too much in name and shape to generalize over.
  - A `GameCommand(...)` or `dataclasses.replace(...)` call where the first or
    second argument is a `**kwargs` splat (rather than explicitly named fields)
    records no site because there is no static way to know the dict's keys.
  - A command threaded through more than one level of indirection before
    reaching `dataclasses.replace(...)` is not tracked; only a direct,
    same-function assignment is.
"""

from __future__ import annotations

import ast
import pathlib

TESTS_DIR = pathlib.Path(__file__).resolve().parent
SUPPORT_DIR = TESTS_DIR / "support"
ADAPTER_PATHS = (SUPPORT_DIR / "fake_adapter.py", SUPPORT_DIR / "game_driver.py")


def _derive_cmd_reserved_params() -> set[str]:
    """Extract game_driver.cmd()'s keyword-only and positional parameter names
    (excluding **args). These are the RESERVED fields an explicit keyword
    cannot override when constructing GameCommand via cmd(...)."""
    game_driver_path = SUPPORT_DIR / "game_driver.py"
    tree = ast.parse(game_driver_path.read_text(encoding="utf-8"))
    for node in ast.walk(tree):
        if not (isinstance(node, ast.FunctionDef) and node.name == "cmd"):
            continue
        params: set[str] = set()
        for arg in node.args.args:
            params.add(arg.arg)
        for arg in node.args.kwonlyargs:
            params.add(arg.arg)
        if node.args.vararg:
            params.discard(node.args.vararg.arg)
        return params
    raise RuntimeError("Could not find game_driver.cmd function")


# game_driver.cmd()'s own reserved parameters. An explicit keyword matching
# one of these at a `cmd(...)` call site binds to the RESERVED field and never
# becomes an args-dict key, so it must not be counted as one. Derived from the
# function signature to catch parameter renames automatically.
_CMD_RESERVED_PARAMS = _derive_cmd_reserved_params()

_POSITIONAL_SENTINEL = "<positional GameCommand construction>"


def _is_game_command_call(node: ast.Call) -> bool:
    func = node.func
    if isinstance(func, ast.Name):
        return func.id == "GameCommand"
    if isinstance(func, ast.Attribute):
        return func.attr == "GameCommand"
    return False


def _is_cmd_call(node: ast.Call) -> bool:
    """A call to the driver's own `cmd()` (bare name — every call inside
    game_driver.py itself uses it that way)."""
    return isinstance(node.func, ast.Name) and node.func.id == "cmd"


def _is_command_helper_call(node: ast.Call) -> bool:
    """A call recognized as ALREADY producible by construction: raw
    `GameCommand(...)`, the driver's `cmd()` / `gd.cmd()` / `game_driver.cmd()`
    helper, or a real adapter's `.to_command(...)`."""
    if _is_game_command_call(node):
        return True
    func = node.func
    if isinstance(func, ast.Name):
        return func.id == "cmd"
    if isinstance(func, ast.Attribute):
        return func.attr in {"cmd", "to_command"}
    return False


def _is_replace_call(node: ast.Call) -> bool:
    func = node.func
    if isinstance(func, ast.Name):
        return func.id == "replace"
    if isinstance(func, ast.Attribute):
        return func.attr == "replace"
    return False


def _str_dict_keys(node: ast.AST) -> set[str]:
    if not isinstance(node, ast.Dict):
        return set()
    return {k.value for k in node.keys
            if isinstance(k, ast.Constant) and isinstance(k.value, str)}


def _return_dict_keys(func: ast.FunctionDef) -> set[str]:
    """String-literal dict keys reachable from any `return` in `func`, one
    level into a tuple/list (covers `return "play", {...}`-style returns)."""
    keys: set[str] = set()
    for node in ast.walk(func):
        if isinstance(node, ast.Return) and node.value is not None:
            value = node.value
            if isinstance(value, (ast.Tuple, ast.List)):
                for elt in value.elts:
                    keys |= _str_dict_keys(elt)
            else:
                keys |= _str_dict_keys(value)
    return keys


def _assign_target_names(node: ast.Assign) -> list[str]:
    """Every plain-Name assignment target of `node` — handles both `x = ...`
    and tuple-unpack `x, y = ...`, the two shapes this sweep's traces need."""
    if len(node.targets) != 1:
        return []
    target = node.targets[0]
    if isinstance(target, ast.Name):
        return [target.id]
    if isinstance(target, ast.Tuple):
        return [t.id for t in target.elts if isinstance(t, ast.Name)]
    return []


def _spread_dict_keys(var_name: str, func: ast.FunctionDef,
                      local_funcs: dict[str, ast.FunctionDef]) -> set[str]:
    """Best-effort trace of a `**var_name` spread at a `cmd(...)` call inside
    `func`: find `var_name`'s assignment in the same function and, if it is a
    dict literal or a call to another function DEFINED IN THE SAME FILE,
    collect that function's returned dict-literal keys."""
    for node in ast.walk(func):
        if not isinstance(node, ast.Assign):
            continue
        if var_name not in _assign_target_names(node):
            continue
        direct = _str_dict_keys(node.value)
        if direct:
            return direct
        if not (isinstance(node.value, ast.Call)
                and isinstance(node.value.func, ast.Name)):
            continue
        callee = local_funcs.get(node.value.func.id)
        if callee is not None:
            return _return_dict_keys(callee)
    return set()


def _record_game_command_kwargs(node: ast.Call, top_level: set[str],
                                args_keys: set[str]) -> None:
    for kw in node.keywords:
        if kw.arg is None:
            continue
        top_level.add(kw.arg)
        if kw.arg == "args":
            args_keys.update(_str_dict_keys(kw.value))


def _record_cmd_call_kwargs(node: ast.Call, func: ast.FunctionDef,
                            local_funcs: dict[str, ast.FunctionDef],
                            args_keys: set[str]) -> None:
    for kw in node.keywords:
        if kw.arg is not None:
            if kw.arg not in _CMD_RESERVED_PARAMS:
                args_keys.add(kw.arg)
            continue
        if isinstance(kw.value, ast.Name):
            args_keys.update(_spread_dict_keys(kw.value.id, func, local_funcs))


def producible_kwargs() -> tuple[set[str], set[str]]:
    """`(top_level_fields, args_dict_keys)` — the two producible sets,
    derived only from GameCommand-construction sites and the driver's own
    `cmd()` entry point inside the adapter-path files."""
    top_level: set[str] = set()
    args_keys: set[str] = set()
    for path in ADAPTER_PATHS:
        tree = ast.parse(path.read_text(encoding="utf-8"))
        local_funcs = {n.name: n for n in ast.walk(tree)
                      if isinstance(n, ast.FunctionDef)}
        for func in local_funcs.values():
            for node in ast.walk(func):
                if not isinstance(node, ast.Call):
                    continue
                if _is_game_command_call(node):
                    _record_game_command_kwargs(node, top_level, args_keys)
                elif _is_cmd_call(node):
                    _record_cmd_call_kwargs(node, func, local_funcs, args_keys)
    return top_level, args_keys


def _command_producing_names(func: ast.FunctionDef) -> set[str]:
    """Variable names assigned, within `func`, from a call already recognized
    as producible — used to recognize `dataclasses.replace(<name>, ...)` as
    mutating a command."""
    names: set[str] = set()
    for node in ast.walk(func):
        if not (isinstance(node, ast.Assign) and isinstance(node.value, ast.Call)
                and _is_command_helper_call(node.value)):
            continue
        names.update(_assign_target_names(node))
    return names


def _call_site_kwargs(node: ast.Call) -> set[str]:
    """Raw candidate names at a GameCommand/replace call: top-level keyword
    names, plus `args.<key>`-tagged names for a literal `args={...}` dict."""
    names: set[str] = set()
    for kw in node.keywords:
        if kw.arg is None:
            continue
        if kw.arg == "args" and isinstance(kw.value, ast.Dict):
            names |= {f"args.{k}" for k in _str_dict_keys(kw.value)}
        else:
            names.add(kw.arg)
    return names


def _record_site(sites: dict[str, set[str]], site: str, names: set[str]) -> None:
    if names:
        sites.setdefault(site, set()).update(names)


def _scan_game_command_sites(tree: ast.AST, filename: str,
                             sites: dict[str, set[str]]) -> None:
    """Direct `GameCommand(...)` construction: checked module-wide,
    regardless of nesting — the positional/keyword shape alone decides
    producibility, with no cross-function tracking needed."""
    for node in ast.walk(tree):
        if not (isinstance(node, ast.Call) and _is_game_command_call(node)):
            continue
        site = f"{filename}:{node.lineno}"
        if node.args:
            _record_site(sites, site, {_POSITIONAL_SENTINEL})
            continue
        _record_site(sites, site, _call_site_kwargs(node))


def _scan_replace_sites(tree: ast.AST, filename: str,
                        sites: dict[str, set[str]]) -> None:
    """`dataclasses.replace(<command>, ...)`: needs a bounded, same-function
    scope to know whether the first argument actually names a command."""
    for func in (n for n in ast.walk(tree) if isinstance(n, ast.FunctionDef)):
        command_names = _command_producing_names(func)
        if not command_names:
            continue
        for node in ast.walk(func):
            if not (isinstance(node, ast.Call) and _is_replace_call(node)):
                continue
            if not (node.args and isinstance(node.args[0], ast.Name)
                    and node.args[0].id in command_names):
                continue
            _record_site(sites, f"{filename}:{node.lineno}",
                        _call_site_kwargs(node))


def fixture_call_kwargs() -> dict[str, set[str]]:
    """Every fixture-side `GameCommand(...)` construction or
    `dataclasses.replace(<command>, ...)` mutation, keyed by "file:line",
    mapped to its raw candidate names (see `_call_site_kwargs`) — or, for a
    positional construction, the `_POSITIONAL_SENTINEL`."""
    sites: dict[str, set[str]] = {}
    paths = sorted(TESTS_DIR.glob("test_*.py"))
    conftest = TESTS_DIR / "conftest.py"
    if conftest.is_file():
        paths.append(conftest)
    for path in paths:
        tree = ast.parse(path.read_text(encoding="utf-8"))
        _scan_game_command_sites(tree, path.name, sites)
        _scan_replace_sites(tree, path.name, sites)
    return sites


def test_every_fixture_kwarg_is_adapter_producible() -> None:
    """A hand-built `GameCommand` — constructed or `replace()`-mutated — may
    only carry fields and args-keys a real adapter path is seen producing, or
    the fixture is testing behavior the product can never actually reach."""
    top_level, args_keys = producible_kwargs()
    offenders: dict[str, set[str]] = {}
    for site, names in fixture_call_kwargs().items():
        excess: set[str] = set()
        for name in names:
            if name == _POSITIONAL_SENTINEL:
                excess.add(name)
            elif name.startswith("args."):
                if name[len("args."):] not in args_keys:
                    excess.add(name)
            elif name not in top_level:
                excess.add(name)
        if excess:
            offenders[site] = excess
    assert not offenders, f"non-producible fixture kwargs: {offenders}"
