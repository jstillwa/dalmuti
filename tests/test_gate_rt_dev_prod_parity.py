"""Gate for rt.dev-prod-parity.

Verify method: production driver lane.

Two tests, split across lanes per the DB-gate idiom used throughout this
suite (see tests/conftest.py's `postgres` fixture):

* `test_repository_contract_runs_on_real_postgres` (DB lane) proves the
  repository contract runs against a genuine, running PostgreSQL server —
  not merely an object shaped like one. The pool is a real
  `psycopg_pool.ConnectionPool`, `is_ready()` succeeds via its `SELECT 1`
  through it, `SELECT version()` returns a string identifying the server as
  PostgreSQL (a claim a well-shaped mock could not honestly make), and a
  write then read through the real `upsert_installation` /
  `resolve_installation` methods round-trips an `INSERT ... ON CONFLICT DO
  UPDATE ... RETURNING` against the UNIQUE constraint migration 0003
  defines.
* `test_suite_fails_rather_than_passing_on_a_substitute` (pure lane) proves,
  by AST rather than text search, that `store.py` imports the real
  `psycopg` driver as a direct module-top statement, and that no in-memory
  substitute Repository exists anywhere under `src/dalmuti4` (D-002).

# oft: test -> req~rt.dev-prod-parity~1
"""

from __future__ import annotations

import ast
import pathlib
import re

_SRC = pathlib.Path(__file__).resolve().parent.parent / "src" / "dalmuti4"

# Repository's write/read core. A class defining every one of these names is
# shaped to serve as a drop-in Repository substitute regardless of what it
# is named.
_REPOSITORY_METHOD_FINGERPRINT = frozenset(
    {"connect", "close", "load_by_channel", "commit_turn"}
)


def test_repository_contract_runs_on_real_postgres(postgres) -> None:
    """The repository contract executes against a real, running PostgreSQL
    server — not merely an object shaped like one."""
    import psycopg_pool

    assert isinstance(postgres.pool, psycopg_pool.ConnectionPool)
    assert postgres.is_ready() is True

    with postgres.connection() as conn:
        version = conn.execute("SELECT version()").fetchone()
    assert version is not None and "PostgreSQL" in version[0], (
        "the connected server must identify itself as PostgreSQL, not a "
        f"stand-in — got {version!r}"
    )

    # Write then read through the real production methods: an INSERT ...
    # ON CONFLICT DO UPDATE ... RETURNING against the UNIQUE
    # (platform, workspace_id) constraint migration 0003 defines. A
    # well-shaped mock of `.pool` could return canned values for `is_ready`
    # and `SELECT version()`; it could not also honor this constraint and
    # RETURNING clause without literally being a SQL engine.
    installation_id = postgres.upsert_installation("slack", "W-parity", "ref-1")
    assert installation_id == "slack:W-parity"
    assert postgres.resolve_installation("slack", "W-parity") == installation_id
    # Re-upsert is idempotent: same id back, no duplicate row, proving the
    # ON CONFLICT path (not a fresh INSERT) is what actually ran.
    assert postgres.upsert_installation("slack", "W-parity", "ref-2") == installation_id


def _module_top_import_roots(mod_path: pathlib.Path) -> set[str]:
    """Root names imported by a direct, module-top `import x` statement in
    `mod_path` — only nodes that are direct children of the module body, so
    an import nested inside a function/class/try/if does not count, and a
    mention inside a comment, docstring, or string literal never parses as
    an ast.Import node in the first place."""
    tree = ast.parse(mod_path.read_text(encoding="utf-8"), filename=str(mod_path))
    roots: set[str] = set()
    for node in tree.body:
        if isinstance(node, ast.Import):
            roots.update(alias.name.split(".")[0] for alias in node.names)
    return roots


def _repository_like_classes(src_root: pathlib.Path) -> list[tuple[str, str]]:
    """Every class defined anywhere under `src_root` that is either named
    like a Repository (`repository` appears anywhere in the name,
    case-insensitively — catches `InMemoryRepository`, `FakeRepository`,
    `RepositoryStub`, ...) or shaped like one (defines every method in
    `_REPOSITORY_METHOD_FINGERPRINT` — catches a differently-named class
    built to duck-type as a drop-in substitute). Returns
    (path-relative-to-src_root, class name) pairs, sorted for a
    deterministic failure message."""
    hits: list[tuple[str, str]] = []
    for mod in sorted(src_root.rglob("*.py")):
        tree = ast.parse(mod.read_text(encoding="utf-8"), filename=str(mod))
        for node in ast.walk(tree):
            if not isinstance(node, ast.ClassDef):
                continue
            method_names = {
                n.name for n in node.body
                if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))
            }
            named_like_repository = re.search(r"repository", node.name, re.I) is not None
            shaped_like_repository = _REPOSITORY_METHOD_FINGERPRINT <= method_names
            if named_like_repository or shaped_like_repository:
                hits.append((str(mod.relative_to(src_root)), node.name))
    return sorted(hits)


def test_suite_fails_rather_than_passing_on_a_substitute() -> None:
    """No in-memory substitute Repository exists in production code (D-002):
    `store.py` imports the real `psycopg` driver as a direct module-top
    statement, and `store.Repository` is the only Repository-shaped class
    under `src/dalmuti4`.

    Blind spots, documented rather than implied away: (1) this walks only
    `src/dalmuti4` — a substitute wired in from outside that tree (a sibling
    package, a third-party dependency) would not be seen; `tests/` is
    deliberately excluded since it legitimately holds fakes (FakeRepo,
    ConflictingRepo, _SpyRepository, ...) that must not trip this check. (2)
    the shape fingerprint requires ALL FOUR of `connect`/`close`/
    `load_by_channel`/`commit_turn` on one class; a substitute implementing
    only some of them, and not named anything like "repository", would slip
    past both signals. That threshold is deliberate — a single shared method
    name (e.g. some unrelated class also defining `close`) must not flag an
    unrelated helper as a Repository substitute.
    """
    store_path = _SRC / "store.py"
    assert "psycopg" in _module_top_import_roots(store_path), (
        "store.py must import the real psycopg driver as a direct "
        "module-top statement, not behind a conditional or import guard"
    )

    hits = _repository_like_classes(_SRC)
    assert hits == [("store.py", "Repository")], (
        "no in-memory substitute Repository may exist under src/dalmuti4 "
        f"(D-002) — found: {hits}"
    )


def test_the_gate_drives_the_module_its_requirement_tags() -> None:
    """`req~rt.dev-prod-parity~1`'s tag must sit on the module this gate
    actually drives. It used to sit on app.py's own tag block while the gate
    exercised `Repository` methods and static AST over store.py — a trace
    link satisfied by a tag pointing at code the gate structurally cannot
    reach."""
    import pathlib

    src = pathlib.Path(__file__).resolve().parents[1] / "src" / "dalmuti4"
    tag = "req~rt.dev-prod-parity~1"
    assert tag in (src / "store.py").read_text(encoding="utf-8"), (
        "store.py is the module this gate drives and asserts about, so it "
        "must carry the parity tag")
    assert tag not in (src / "app.py").read_text(encoding="utf-8"), (
        "app.py still claims the parity tag but this gate never calls "
        "app.build_app")
