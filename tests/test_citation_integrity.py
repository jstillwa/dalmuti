"""Citations in this repo must name something that cannot silently rot.

Two gates, both the mechanical form of a defect this branch found by hand and
would otherwise have had to keep finding by hand:

  - `test_no_file_line_citations_in_src_or_tests` — a `<file>.py:<line>` or
    `<file>.md:<line>` citation rots the moment anything above it moves, and
    nothing anywhere reports it. A sweep converting all 34 `.py` line citations
    to symbol names found **18 of 34 (53%) already stale**, against a prediction
    of five. A later sweep of the 22 `.md` line citations found 6 more.
  - `test_every_cited_test_node_id_resolves` — every `tests/<file>.py::<name>`
    node id cited anywhere in the repo's prose must be collectable. A stale node
    id was introduced into an evidence table on this branch and caught by
    machine, not by reading: `pytest --collect-only` over every cited id found
    it in one call, and the author's own conclusion was "reading is not
    sufficient, and I would not have caught it by eye."

`decomposition/` is deliberately NOT swept for line citations by the first gate:
its `02_logic.md` tables and `01_spec.md` clauses are the *targets* of
citations, not sources of them, and a spec is entitled to quote a line range of
something else. It IS swept for node ids by the second, because `[test: …]`
links there are the same promise as anywhere else.

No literal line citation appears in this file: the negative test data is
composed at import time, so these gates sweep their own source like any other
and cannot be quietly exempting themselves.
"""

from __future__ import annotations

import re

import pytest

from conftest import PROJECT_ROOT, collectable_node_ids

# A file reference carrying a line number. Bounded to the two extensions that
# actually carry citations here; a bare colon-number is far too common to sweep.
FILE_LINE = re.compile(r"[\w./-]+\.(?:py|md):\d+(?:-\d+)?")

# pytest's own node-id syntax, restricted to names beginning `test_` — those
# are the ones that must resolve to a collectable node. A citation of a HELPER
# or FIXTURE in a test file (`::_record`, `::four_seat_state`) is legitimate
# prose and collects nothing, so demanding it resolve would be a false
# positive. See this module's "what it cannot catch" note in the task F report.
NODE_ID = re.compile(r"(tests/[\w./-]+\.py::test_[\w_]*(?:\[[^\]\s]+\])?)")

#: Swept for line citations (`src/` and `tests/`).
CITATION_SOURCE_DIRS = ("src", "tests")

#: Swept for node ids. Wider: prose anywhere that names a test is making a
#: claim about that test, and the claim should be checkable.
NODE_ID_SOURCE_DIRS = ("src", "tests", "docs", "decomposition")


def _files(dirs: tuple[str, ...], suffixes: tuple[str, ...]) -> list:
    out = []
    for d in dirs:
        root = PROJECT_ROOT / d
        if not root.is_dir():
            continue
        for suffix in suffixes:
            out.extend(p for p in root.rglob(f"*{suffix}")
                       if "__pycache__" not in p.parts)
    return sorted(out)


def test_no_file_line_citations_in_src_or_tests() -> None:
    """No line-numbered file citation anywhere in `src/` or `tests/`.

    A line number is a reference that decays silently. Nothing recompiles it,
    no test covers it, and it reads as authoritative long after the line it
    named has moved — the failure mode is a reader trusting a pointer to the
    wrong clause, which is worse than no pointer at all. A symbol name, a
    requirement id, a scenario title or a `(state, event, guard)` row is
    greppable: it either still exists or the grep comes back empty.

    This is a pin at zero, not a budget. Both forms were swept to zero before
    this gate landed, so any hit is something newly introduced.
    """
    offenders: list[str] = []
    for path in _files(CITATION_SOURCE_DIRS, (".py", ".md")):
        rel = path.relative_to(PROJECT_ROOT)
        for n, line in enumerate(
                path.read_text(encoding="utf-8").splitlines(), 1):
            for m in FILE_LINE.finditer(line):
                offenders.append(f"{rel}:{n}: {m.group(0)}")

    assert offenders == [], (
        "line-numbered citations rot silently — the line moves, the citation "
        "does not, and nothing reports it. A sweep of this repo found 18 of 34 "
        "such citations in .py references (53%) and 6 of 22 in .md references "
        "already pointing at the wrong thing.\n\nReplace each with a stable "
        "anchor that grep can confirm: a symbol name "
        "(`presentation.render_board`), a requirement id "
        "(`req~dom.dalmuti4.lobby~1`), a named obstacle (its \"absent host\" "
        "obstacle), a scenario title, or a logic-table row named by its "
        "`(state, event, guard)`.\n\nFound:\n  "
        + "\n  ".join(offenders)
    )


def test_every_cited_test_node_id_resolves() -> None:
    """Every `tests/<file>.py::test_<name>` cited in prose must be collectable.

    Covers `src/`, `tests/` (docstrings and comments), `docs/` and
    `decomposition/` — so `[test: …]` links, findings documents, handoffs,
    plan records and test docstrings that name a sibling test are all held to
    the same standard.

    Matched on the FULL node id via `conftest.collectable_node_ids`, which is
    the same mechanism `test_gate_q_functional_suitability` uses for
    `04_acceptance.md`'s links and the same single cached collection run. A
    bare-name match would let a citation naming the wrong file pass whenever
    some same-named test exists elsewhere, and this repo has that collision for
    real.
    """
    collectable = collectable_node_ids()
    assert collectable, (
        "the nested --collect-only run returned no node ids at all; this gate "
        "cannot verify anything and must not report green"
    )

    offenders: list[str] = []
    for path in _files(NODE_ID_SOURCE_DIRS, (".py", ".md")):
        rel = path.relative_to(PROJECT_ROOT)
        for n, line in enumerate(
                path.read_text(encoding="utf-8").splitlines(), 1):
            for m in NODE_ID.finditer(line):
                node_id = m.group(1)
                if node_id not in collectable:
                    offenders.append(f"{rel}:{n}: {node_id}")

    assert offenders == [], (
        "these citations name a test pytest cannot collect — the test was "
        "renamed, moved, deleted, or its parametrization changed, and the "
        "prose still claims it exists. Reading does not catch this; a "
        "--collect-only sweep does.\n\nFound:\n  "
        + "\n  ".join(offenders)
    )


# Composed rather than written literally, so the gates above sweep this file
# like any other instead of tripping over their own examples.
_STALE_PY = "presentation.py:" + "52"
_STALE_MD = "01_spec.md:" + "617-623"
_STALE_MD_RANGE = "04_acceptance.md:" + "103"


@pytest.mark.parametrize(
    "citation, is_stable",
    [
        ("presentation.render_board", True),
        ("req~dom.dalmuti4.lobby~1", True),
        ("02_logic.md's `claim_host` transitions", True),
        ("the \"absent host\" obstacle", True),
        (_STALE_PY, False),
        (_STALE_MD, False),
        (_STALE_MD_RANGE, False),
    ],
)
def test_the_file_line_pattern_discriminates(citation: str,
                                             is_stable: bool) -> None:
    """The sweep's regex catches the rotting form and leaves stable anchors
    alone.

    Without this, a pattern that silently stopped matching would turn the
    sweep above into an unconditional pass — it would report zero offenders
    because it found nothing, not because there is nothing to find.
    """
    assert (FILE_LINE.search(citation) is None) is is_stable


# Split before the `::` so the sweep above does not read this deliberately
# unresolvable id as a real citation — the same reason the line-citation
# examples are composed.
_UNRESOLVABLE = "tests/test_citation_integrity.py:" + ":test_no_such_test_name"


@pytest.mark.parametrize(
    "cited, resolves",
    [
        # A real, resolvable citation of a test in this very file...
        ("tests/test_citation_integrity.py::test_every_cited_test_node_id_resolves",
         True),
        # ...and one that names nothing, the shape of the two stale ids this
        # gate found in the plan archive.
        (_UNRESOLVABLE, False),
    ],
)
def test_the_node_id_sweep_discriminates(cited: str, resolves: bool) -> None:
    """The node-id check actually rejects an unresolvable id.

    A resolution check that accepted everything would pass the sweep above
    silently, which is the same failure class the sweep exists to catch.
    """
    assert (cited in collectable_node_ids()) is resolves


def test_the_stall_saga_spec_names_every_classifiable_auto_action() -> None:
    """`02_logic.md`'s stall-handling classify step may not exclude an action
    the shipped classifier can return.

    The defect class this pins: D-016(c) ratified "taxation is NOT among the
    classifications" and D-023 shipped the opposite without amending it, so
    the highest-authority corpus contradicted `pacing.AutoAction` for a full
    review round. A classification the spec denies is one a gate author or a
    later taxonomy change will mis-derive contracts from.

    `NONE` is excluded (it names the absence of a classification). The spec
    legitimately writes prose, so each member is satisfied by its enum name
    OR the recorded prose alias below — and a NEW AutoAction member has no
    alias here, so it fails until both this mapping and the saga's spec say
    what the scheduler does with it.

    Swept per FILE across both narrative surfaces: `02_logic.md` (the saga)
    AND `05_flows.md` (the pacing flow's alt chain). The v4 review found the
    flows drifting while this gate watched only the saga — a path-only sweep
    is exactly how the same contradiction gets re-filed one document over.
    """
    from pathlib import Path

    from dalmuti4.pacing import AutoAction

    aliases: dict[str, tuple[str, ...]] = {
        "AUTO_PASS": ("auto_pass", "auto-pass"),
        "DECLINE_REVOLUTION": ("decline_revolution",),
        "ESCALATE_TO_HOST": ("_escalate_to_host", "escalate to the host",
                             "escalate_to_host"),
        "EXPIRE_LOBBY": ("expire_lobby",),
        "TAXATION_DEFAULT": ("taxation_default",),
    }
    decomposition = Path(__file__).resolve().parent.parent / "decomposition"
    for name in ("02_logic.md", "05_flows.md"):
        text = (decomposition / name).read_text(encoding="utf-8").lower()
        missing = [
            action.name for action in AutoAction
            if action is not AutoAction.NONE
            and not any(term.lower() in text
                        for term in (action.name,)
                        + aliases.get(action.name, ()))
        ]
        assert not missing, (
            f"decomposition/{name} never names {missing} — every narrative "
            f"surface must describe every classification the scheduler can "
            f"act on")


def test_the_decline_announcement_surfaces_state_the_leaderless_outcome() -> None:
    """A corpus surface claiming the auto-decline announcement "names the new
    leader" must also state the outcome where it deliberately does NOT.

    On a `taxation-choice` game the system's decline opens the choice window
    and seats no leader; the announcement names nobody, because naming any
    seat risks naming the Jester holder. The unqualified spec sentence
    "names the new leader" is precisely the instruction an implementer
    follows to reintroduce the leader guard that silenced exactly that
    announcement — the recurrence this pins. The member-name sweep above
    cannot catch it: it checks that classifications are NAMED, not what the
    prose claims about their announcements.
    """
    from pathlib import Path

    decomposition = Path(__file__).resolve().parent.parent / "decomposition"
    for name in ("decisions.md", "02_logic.md", "05_flows.md"):
        text = (decomposition / name).read_text(encoding="utf-8").lower()
        if "names the new leader" not in text:
            continue
        assert "nobody" in text or "no leader" in text, (
            f"decomposition/{name} claims the decline announcement names the "
            f"new leader without stating the taxation-choice outcome that "
            f"names nobody — the exact sentence that reintroduces the "
            f"leader guard")
