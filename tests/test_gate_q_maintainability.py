"""Gate for q.maintainability.

Verify method: import-contract over the three seams — (1) the engine
imports no storage or platform code, (2) adapters touch the engine only
through the intent interface, and (3) construction happens only in the
composition root (`app.build_app`). Every check below inspects `ast` nodes
— imports and call sites — not raw text, so a banned name that only
appears in a comment, docstring, or string literal can't fail a check, and
an aliased import (`from X import Y as Z`) or a module-qualified call
(`pkg.Y(...)`) can't sneak past it. The engine-import check (seam 1) walks
`src/dalmuti4/engine/`; the adapter-import check (seam 2) walks
`src/dalmuti4/adapters/`; the construction check (seam 3) walks the whole
`src/dalmuti4` tree except `app.py` itself.

# oft: test -> req~q.maintainability~1
"""

from __future__ import annotations

import ast
import pathlib

_SRC = pathlib.Path(__file__).resolve().parent.parent / "src" / "dalmuti4"

_DRIVER_ROOTS = ("psycopg", "psycopg_pool")
_CONSTRUCTORS = ("Repository", "Scheduler", "SlackAdapter", "MattermostAdapter")


def _imports_absolute_root(mod_path: pathlib.Path, banned_roots: tuple[str, ...]) -> bool:
    """True if `mod_path` has a top-level (non-relative) `import x` or
    `from x import ...` whose dotted path starts with one of `banned_roots`
    — a banned name that only ever appears in a string, comment, or
    docstring is correctly ignored, since those never parse as import
    nodes."""
    tree = ast.parse(mod_path.read_text(encoding="utf-8"), filename=str(mod_path))
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name.split(".")[0] in banned_roots:
                    return True
        elif isinstance(node, ast.ImportFrom) and node.module and node.level == 0:
            if node.module.split(".")[0] in banned_roots:
                return True
    return False


def _imports_package(mod_path: pathlib.Path, leaf: str) -> bool:
    """True if `mod_path` imports `dalmuti4.<leaf>`, in any of its forms:
    absolute (`import dalmuti4.<leaf>`, `from dalmuti4.<leaf> import X`,
    `from dalmuti4 import <leaf>`) or relative (`from .<leaf> import X`,
    `from ..<leaf> import X`, `from . import <leaf>`, `from .. import
    <leaf>`). Matches on the *imported* name, not a local alias, so `from
    dalmuti4 import store as s` (or the relative equivalent) is still
    caught even though the call sites below would read `s.Repository(...)`
    rather than `store.Repository(...)`."""
    root_dotted = f"dalmuti4.{leaf}"
    tree = ast.parse(mod_path.read_text(encoding="utf-8"), filename=str(mod_path))
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name == root_dotted or alias.name.startswith(root_dotted + "."):
                    return True
        elif isinstance(node, ast.ImportFrom):
            if node.level == 0:
                # Absolute: "from dalmuti4.<leaf>[.sub] import X", or
                # "from dalmuti4 import <leaf>".
                if node.module == root_dotted or (
                        node.module and node.module.startswith(root_dotted + ".")):
                    return True
                if node.module == "dalmuti4" and any(a.name == leaf for a in node.names):
                    return True
            else:
                # Relative: "from .<leaf>[.sub] import X" (module="<leaf>"),
                # or "from . import <leaf>" (module=None, name in node.names).
                if node.module == leaf or (node.module and node.module.startswith(leaf + ".")):
                    return True
                if node.module is None and any(a.name == leaf for a in node.names):
                    return True
    return False


def _constructor_hits(mod_path: pathlib.Path) -> set[str]:
    """The subset of `_CONSTRUCTORS` actually called at an `ast.Call` site
    in `mod_path`. `Repository(...)` matches directly; `pkg.Repository(...)`
    matches via the attribute's `.attr` regardless of what `pkg` is aliased
    to; `from dalmuti4.store import Repository as R` followed by `R(...)`
    is resolved back to "Repository" through the module's `... import ...
    as ...` bindings before matching, so a name-level import alias can't
    hide a construction site. A bare mention of a constructor's name in a
    docstring, comment, or string literal contributes nothing, since those
    never parse as `ast.Call` nodes."""
    tree = ast.parse(mod_path.read_text(encoding="utf-8"), filename=str(mod_path))

    # Local name -> real name, for "from X import Ctor as alias" bindings.
    aliases: dict[str, str] = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            for imp in node.names:
                if imp.name in _CONSTRUCTORS:
                    aliases[imp.asname or imp.name] = imp.name

    hits: set[str] = set()
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        if isinstance(func, ast.Name):
            real = aliases.get(func.id, func.id)
            if real in _CONSTRUCTORS:
                hits.add(real)
        elif isinstance(func, ast.Attribute) and func.attr in _CONSTRUCTORS:
            hits.add(func.attr)
    return hits


def test_engine_imports_no_storage() -> None:
    """No module under dalmuti4.engine imports the store package or a raw
    database driver — the engine is a pure facade over game state, and
    reaching storage from inside it would collapse the engine/store seam
    (seam 1)."""
    offenders: list[str] = []
    for mod in sorted((_SRC / "engine").rglob("*.py")):
        if _imports_absolute_root(mod, _DRIVER_ROOTS):
            offenders.append(f"{mod.relative_to(_SRC)}: imports a raw storage driver")
        if _imports_package(mod, "store"):
            offenders.append(f"{mod.relative_to(_SRC)}: imports dalmuti4.store")
    assert offenders == [], (
        "engine module(s) crossed the engine/store seam: " + "; ".join(offenders)
    )


def test_adapters_touch_the_engine_only_through_the_intent_interface() -> None:
    """No module under dalmuti4.adapters imports dalmuti4.engine — adapters
    translate platform events into GameCommand values and render ViewIntent
    values back out; reaching engine internals directly from an adapter
    would collapse the adapter/engine seam (seam 2)."""
    offenders: list[str] = []
    for mod in sorted((_SRC / "adapters").rglob("*.py")):
        if _imports_package(mod, "engine"):
            offenders.append(f"{mod.relative_to(_SRC)}: imports dalmuti4.engine")
    assert offenders == [], (
        "adapter module(s) crossed the adapter/engine seam: " + "; ".join(offenders)
    )


def test_construction_happens_only_in_the_composition_root() -> None:
    """Only app.py (the composition root) may call Repository(...),
    Scheduler(...), SlackAdapter(...) or MattermostAdapter(...); every other
    module — including the adapters and engine subpackages — must reach
    those objects only as already-constructed dependencies handed to it
    (seam 3)."""
    offenders: list[str] = []
    for mod in sorted(_SRC.rglob("*.py")):
        if mod == _SRC / "app.py":
            continue
        for ctor in sorted(_constructor_hits(mod)):
            offenders.append(f"{mod.relative_to(_SRC)}: constructs {ctor}(...)")
    assert offenders == [], (
        "construction happened outside the composition root (app.py): "
        + "; ".join(offenders)
    )


def test_the_composition_root_actually_constructs_every_dependency() -> None:
    """Seam 3's existing test proves only the NEGATIVE — that no module other
    than app.py constructs these. An app.py with every constructor call
    deleted passes it, and passes seams 1 and 2 too, because app.py is the one
    file this gate was designed never to look at (its own construction check
    skips it outright; the engine-import check walks only engine/; the
    adapter-import check walks only adapters/).

    This is the positive half, and it imports the tagged module so the trace
    link from req~q.maintainability~1 to app.py's own tag block is reachable
    rather than decorative."""
    import dalmuti4.app  # the tagged module; the rest of this gate reads text

    assert dalmuti4.app is not None
    assert _constructor_hits(_SRC / "app.py") == set(_CONSTRUCTORS), (
        "app.py must construct every dependency the seam-3 test forbids "
        "elsewhere; missing: "
        + ", ".join(sorted(set(_CONSTRUCTORS) - _constructor_hits(_SRC / "app.py"))))
