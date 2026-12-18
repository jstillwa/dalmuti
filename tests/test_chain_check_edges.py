"""`chain_check`'s passes must have something to read, and must still fire.

UNKNOWN_COMPONENT, CYCLE and the deferred-edge checks all run over the
dependency edges parsed out of `decomposition/03_components.md`. A pass that
reads nothing is silent rather than loud: a Kahn pass over zero edges reports
an acyclic graph, and a name check over zero edges reports every name
resolved. An empty parse is indistinguishable from a passing check, so the
count is asserted against the file's own arrow lines and every finding is
demanded from a project broken in exactly one way.

`decomposition/scripts/chain_check.py` is vendored byte-identical from the
idea-decomposer plugin, whose own suite carries a case per finding code. What
is pinned here is what THIS repo's decomposition depends on: the component
graph, and the deferred-edge semantics that let `pacing -> commands` be
declared as the mutual pair it is rather than as a cycle.

No `# oft:` tag: like `test_priority_consistency.py`, this is a hygiene gate
over the decomposition's own artifacts, not the gate test of a manifest node.
"""

from __future__ import annotations

import importlib.util
import json
from pathlib import Path

import pytest
from conftest import DECOMP, PROJECT_ROOT

_SCRIPT = DECOMP / "scripts" / "chain_check.py"
_spec = importlib.util.spec_from_file_location("chain_check", _SCRIPT)
chain_check = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(chain_check)

_EMPTY_MANIFEST: dict = {"retained": [], "excluded": [], "features": [],
                         "domain_nodes": []}


def _write(tmp_path: Path, manifest: dict, files: dict[str, str]) -> Path:
    """A scratch project carrying a manifest and whatever artifacts a case needs.

    Artifacts a case leaves out are absent rather than empty, which is what the
    checker sees in a half-built decomposition.
    """
    decomp = tmp_path / "decomposition"
    decomp.mkdir()
    (decomp / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    for name, text in files.items():
        (decomp / name).write_text(text, encoding="utf-8")
    return tmp_path


def _run(project: Path, capsys: pytest.CaptureFixture[str]) -> tuple[int, str]:
    code = chain_check.main(["--project", str(project)])
    return code, capsys.readouterr().out


def _contracts(*edges: str) -> list[str]:
    """A declaration for every contract the given edges name.

    The contract layer is not what these cases are about, and a `ct.*` an edge
    names without declaring reports against every one of them.
    """
    named = dict.fromkeys(e.split(":", 1)[1].strip() for e in edges if ":" in e)
    return [f"- {ct}: field: str" for ct in named]


def _components(*edges: str, deferred: tuple[str, ...] = (),
                nodes: str = "", comps: tuple[str, ...] = ("alpha", "beta")) -> str:
    declared = [f"- {comps[0]} (nodes: {nodes})"]
    declared += [f"- {c} (nodes: )" for c in comps[1:]]
    body = ["## Components", "", *declared, "",
            "## Dependencies (acyclic)", "", *edges, ""]
    if deferred:
        body += ["## Deferred edges", "", *deferred, ""]
    contracts = _contracts(*edges, *deferred)
    if contracts:
        body += ["## Contracts", "", *contracts, ""]
    return "\n".join(body)


def _edge_project(tmp_path: Path, *edges: str, deferred: tuple[str, ...] = (),
                  comps: tuple[str, ...] = ("alpha", "beta")) -> Path:
    """A project whose only artifact is a component file: no traced nodes, so
    every finding in the report came from the component layer."""
    return _write(tmp_path, _EMPTY_MANIFEST,
                  {"03_components.md": _components(*edges, deferred=deferred,
                                                   comps=comps)})


# --- the edge parser -------------------------------------------------------

def test_labeled_edge_parses() -> None:
    match = chain_check.EDGE_RE.search("app -> http : ct.app-config\n")
    assert match is not None
    assert (match.group("src"), match.group("dst")) == ("app", "http")
    assert match.group("contract") == "ct.app-config"


def test_unlabeled_edge_parses() -> None:
    match = chain_check.EDGE_RE.search("app -> http\n")
    assert match is not None
    assert (match.group("src"), match.group("dst")) == ("app", "http")
    assert match.group("contract") is None


def test_every_arrow_line_in_the_real_file_parses() -> None:
    """The parser and the checked artifact must agree on the edge form.

    Counted against the file's own arrow lines rather than a literal, so an
    edge added to either list keeps being checked. Only the two edge-bearing
    sections are read: elsewhere the file cites edges in prose, and an
    inline mention is not a declaration. Inside those sections every arrow
    line must parse, whatever it contains — a malformed one fails here.
    """
    text = (DECOMP / "03_components.md").read_text(encoding="utf-8")
    edge_lines = [line
                  for title, body in chain_check.sections(text)
                  if title.startswith(("Dependencies", "Deferred edges"))
                  for line in body.splitlines() if "->" in line]
    eager, deferred = chain_check.component_edges(text)
    assert edge_lines
    assert len(eager) + len(deferred) == len(edge_lines)


def test_deferred_edges_are_read_from_their_own_section() -> None:
    """Each section's edges come back with their contract label attached, so
    the contract passes see a deferred edge exactly as they see an eager one."""
    eager, deferred = chain_check.component_edges(
        _components("alpha -> beta : ct.x", deferred=("beta -> alpha : ct.y",)))
    assert (eager, deferred) == ([("alpha", "beta", "ct.x")],
                                 [("beta", "alpha", "ct.y")])


# --- the component graph passes -------------------------------------------

def test_unknown_component_is_reported(tmp_path: Path,
                                       capsys: pytest.CaptureFixture[str]) -> None:
    code, report = _run(_edge_project(tmp_path, "alpha -> ghost : ct.x"), capsys)
    assert code == 1
    assert "UNKNOWN_COMPONENT: ghost in edge alpha -> ghost" in report


def test_cycle_is_reported(tmp_path: Path,
                           capsys: pytest.CaptureFixture[str]) -> None:
    project = _edge_project(tmp_path, "alpha -> beta : ct.x",
                            "beta -> alpha : ct.y")
    code, report = _run(project, capsys)
    assert code == 1
    assert "CYCLE:" in report


def test_acyclic_graph_is_clean(tmp_path: Path,
                                capsys: pytest.CaptureFixture[str]) -> None:
    code, report = _run(_edge_project(tmp_path, "alpha -> beta : ct.x"), capsys)
    assert (code, "RESULT: clean" in report) == (0, True)


def test_repeated_edge_is_not_a_cycle(tmp_path: Path,
                                      capsys: pytest.CaptureFixture[str]) -> None:
    """A duplicated line is a doc defect, not a loop: the in-degree it inflates
    must not be reported as the graph failing to order."""
    project = _edge_project(tmp_path, "alpha -> beta : ct.x",
                            "alpha -> beta : ct.x")
    code, report = _run(project, capsys)
    assert (code, "RESULT: clean" in report) == (0, True)


def test_deferred_back_edge_does_not_count_as_a_cycle(
        tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    """A lazy leg of a mutual pair is a real edge that cannot deadlock imports.

    It is still name-checked; it is only kept out of the acyclicity pass.
    """
    project = _edge_project(tmp_path, "alpha -> beta : ct.x",
                            deferred=("beta -> alpha : ct.y",))
    code, report = _run(project, capsys)
    assert (code, "RESULT: clean" in report) == (0, True)


def test_deferred_edge_without_its_forward_edge_is_reported(
        tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    """The deferred list may only hold back-edges.

    Otherwise it becomes a place to park any dependency that would close a
    loop, and the acyclicity claim stops meaning anything.
    """
    project = _edge_project(tmp_path, "alpha -> beta : ct.x",
                            deferred=("alpha -> beta : ct.z",))
    code, report = _run(project, capsys)
    assert code == 1
    assert "DEFERRED_NOT_BACK_EDGE: alpha -> beta" in report


def test_deferred_edge_closing_a_longer_cycle_is_reported(
        tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    """A back-edge is only harmless if it is the ONLY way back.

    Here `gamma -> alpha` has its direct forward edge (`alpha -> gamma`), so it
    reads as a legitimate lazy leg — but the eager graph also runs
    `alpha -> beta -> gamma`, so the deferred edge closes a real 3-cycle. The
    direct-reverse test alone accepts this; reachability is what catches it.
    """
    project = _edge_project(
        tmp_path, "alpha -> beta : ct.x", "beta -> gamma : ct.y",
        "alpha -> gamma : ct.z", deferred=("gamma -> alpha : ct.w",),
        comps=("alpha", "beta", "gamma"))
    code, report = _run(project, capsys)
    assert code == 1
    assert "DEFERRED_CLOSES_CYCLE: gamma -> alpha" in report


def test_cycle_routed_through_a_second_deferred_edge_is_reported(
        tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    """The way back may run through another deferred edge.

    `beta -> gamma` and `gamma -> alpha` each mirror a declared forward edge, so
    both look like legitimate lazy legs, and neither closes a loop through the
    eager graph alone. Together with eager `alpha -> beta` they are the cycle
    beta → gamma → alpha → beta. Walking only the eager edges misses it, which
    is why the reachability search carries the other deferred edges with it.
    """
    project = _edge_project(
        tmp_path, "alpha -> beta : ct.x", "gamma -> beta : ct.y",
        "alpha -> gamma : ct.z",
        deferred=("beta -> gamma : ct.p", "gamma -> alpha : ct.q"),
        comps=("alpha", "beta", "gamma"))
    code, report = _run(project, capsys)
    assert code == 1
    # The whole message, not just its code: an operator sent hunting for an
    # eager path that does not exist is worse off than one told nothing, and
    # this is the case where the path is NOT in the eager graph.
    assert ("DEFERRED_CLOSES_CYCLE: beta -> gamma closes a cycle, because "
            "gamma also reaches beta through the eager graph or another "
            "deferred edge") in report


def test_deferred_edge_whose_only_way_back_is_direct_is_clean(
        tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    """The same shape without the second path back: `beta` reaches `alpha` only
    by the forward edge the deferred one mirrors, so there is no cycle to close.
    """
    project = _edge_project(
        tmp_path, "alpha -> beta : ct.x", "beta -> gamma : ct.y",
        deferred=("beta -> alpha : ct.w",), comps=("alpha", "beta", "gamma"))
    code, report = _run(project, capsys)
    assert (code, "RESULT: clean" in report) == (0, True)


def test_deferred_edge_naming_an_unknown_component_is_reported(
        tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    project = _edge_project(tmp_path, "alpha -> beta : ct.x",
                            deferred=("ghost -> alpha : ct.y",))
    code, report = _run(project, capsys)
    assert code == 1
    assert "UNKNOWN_COMPONENT: ghost in edge ghost -> alpha" in report


# --- every other finding the script documents ------------------------------
#
# One case per code, each breaking a consistent project in exactly one way.
# `_CONSISTENT` below is that project, and its own test asserts it is clean —
# without it these cases would pass against a checker that reported everything.

_CONSISTENT_MANIFEST: dict = {
    "retained": [{"id": "dom.thing", "rev": 1, "shape": "state-machine",
                  "fit": True}],
    "domain_nodes": [{"id": "dom.word", "rev": 1}],
    "excluded": [{"id": "dom.dropped"}],
    "features": [{"id": "feat.one", "nodes": ["dom.thing"],
                  "goal": "goal~one~1"}],
}

#: A requirement heading for the fixture spec, assembled rather than written
#: out. `trace_check` scans `tests/**/*.py` for the literal tag form with no
#: exclusions, so a fixture spelling one in its source would be harvested as a
#: real citation of a node no manifest declares, and reported as an ORPHAN.
_TAG = "req"


def _heading(node: str, rev: int = 1) -> str:
    return f"### {_TAG}~{node}~{rev}"


#: `dom.thing` is a state-machine node, so its logic section carries the
#: turn-model line and the five-column table the checker reads, and the one
#: event that table declares is sent by the flow below - an event in no flow is
#: a finding of its own.
_LOGIC = ("## dom.thing\n\n"
          "turn-model: pointer advances to the next open seat.\n\n"
          "| state | event | guard | next | action |\n"
          "| --- | --- | --- | --- | --- |\n"
          "| open | land | none | closed | pointer advances |\n")

#: Both participants belong to component `alpha`, so the message projects onto
#: no component boundary and needs no dependency edge to carry it.
_FLOWS = ("## flow: feat.one.happy\n"
          "covers: a play lands\n\n"
          "```mermaid\n"
          "sequenceDiagram\n"
          "participant w as dom.word\n"
          "participant t as dom.thing\n"
          "w->>t: land\n"
          "```\n")

_CONSISTENT_FILES = {
    "01_spec.md": (f"{_heading('dom.thing')}\n\nAcceptance: it works.\n"
                   f"Fit: it fits.\n"
                   f"\n{_heading('dom.word')}\n\nAcceptance: it is defined.\n"),
    "02_logic.md": _LOGIC,
    "03_components.md": _components("alpha -> beta : ct.x",
                                    nodes="dom.thing, dom.word"),
    "04_acceptance.md": ("## feat.one\n\nScenario: a play lands\n\n"
                         "Given a table, when a play lands...\n"),
    "05_flows.md": _FLOWS,
    "00_idea.md": "Goals: goal~one~1 — play a card game in a chat channel.\n",
    "exclusions.md": "- dom.dropped: out of scope for this build.\n",
    "glossary.md": "- dom.word: a word this domain uses.\n",
}


def _broken(drop: tuple[str, ...] = (), replace: dict[str, str] | None = None,
            **edits: object) -> tuple[dict, dict]:
    """The consistent project with one manifest key, or one artifact, changed."""
    manifest = dict(_CONSISTENT_MANIFEST)
    manifest.update(edits)
    files = {k: v for k, v in _CONSISTENT_FILES.items() if k not in drop}
    files.update(replace or {})
    return manifest, files


_CASES: tuple[tuple[str, dict, dict], ...] = (
    ("SPEC_MISSING", *_broken(drop=("01_spec.md",))),
    ("SPEC_REV_MISMATCH", *_broken(
        retained=[{"id": "dom.thing", "rev": 2, "shape": "state-machine"}])),
    ("ACCEPT_LINE_MISSING", *_broken(replace={
        "01_spec.md": (f"{_heading('dom.thing')}\n\nFit: it fits.\n"
                       f"\n{_heading('dom.word')}\n\nAcceptance: it is defined.\n")})),
    ("FIT_MISSING", *_broken(
        domain_nodes=[{"id": "dom.word", "rev": 1, "fit": True}])),
    ("SPEC_ORPHAN", *_broken(domain_nodes=[])),
    ("UNASSIGNED_NODE", *_broken(
        retained=[{"id": "dom.unowned", "rev": 1}],
        features=[{"id": "feat.one", "nodes": ["dom.unowned"]}])),
    ("UNKNOWN_NODE", *_broken(domain_nodes=[{"id": "dom.other", "rev": 1}])),
    ("LOGIC_MISSING", *_broken(drop=("02_logic.md",))),
    ("FEATURE_UNMAPPED", *_broken(features=[{"id": "feat.one", "nodes": []}])),
    ("ACCEPTANCE_MISSING", *_broken(drop=("04_acceptance.md",))),
    ("GOAL_MISSING", *_broken(drop=("00_idea.md",))),
    ("EXCLUSION_MISSING", *_broken(drop=("exclusions.md",))),
    ("GLOSSARY_MISSING", *_broken(drop=("glossary.md",))),
)


def test_the_consistent_project_is_clean(tmp_path: Path,
                                         capsys: pytest.CaptureFixture[str]) -> None:
    """The baseline every case below breaks. A checker that reported findings
    here would make all of them pass for the wrong reason."""
    project = _write(tmp_path, _CONSISTENT_MANIFEST, dict(_CONSISTENT_FILES))
    code, report = _run(project, capsys)
    assert (code, report.splitlines()[-1]) == (0, "RESULT: clean")


@pytest.mark.parametrize(("code", "manifest", "files"), _CASES,
                         ids=[case[0] for case in _CASES])
def test_finding_fires(code: str, manifest: dict, files: dict, tmp_path: Path,
                       capsys: pytest.CaptureFixture[str]) -> None:
    exit_code, report = _run(_write(tmp_path, manifest, files), capsys)
    assert exit_code == 1
    assert code in report


def test_missing_manifest_is_a_usage_error(tmp_path: Path) -> None:
    assert chain_check.main(["--project", str(tmp_path)]) == 2


def test_repo_component_graph_is_clean(capsys: pytest.CaptureFixture[str]) -> None:
    """The checked decomposition passes the now-live passes.

    This is the assertion the dead parser was silently making. It is worth
    stating for real: it is what makes an edge added to `03_components.md`
    without its component, or in a direction that closes a loop, a test
    failure rather than a clean report.
    """
    code, report = _run(PROJECT_ROOT, capsys)
    assert (code, report.splitlines()[-1]) == (0, "RESULT: clean")
