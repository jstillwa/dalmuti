"""The spec and the manifest must agree about every requirement's priority.

`decomposition/01_spec.md` states each requirement's priority inline
(`[priority: must|should|could]`); `decomposition/manifest.json` states the
same thing again for the matching node. Two copies of one fact, edited by
hand, in two files — so nothing but a check stops them drifting apart.

Drift here is not cosmetic. `decomp_validation`'s inventory reads the SPEC's
priority to decide which requirements a `must`/`should` audit must account for,
while the manifest's priority is what a human reads when asking "is this
node load-bearing?". A node promoted in one file and not the other is a
requirement that looks obligatory to a reader and stays optional to the audit,
or the reverse — exactly the "config that looks fine and is wrong" class this
project keeps finding by hand.

The regex below is re-derived rather than imported from external tooling:
this suite stays self-contained and checks the spec syntax directly against
the real file.

No `# oft:` tag, for the same reason `test_citation_integrity.py` carries none:
this is a repo-hygiene gate over the decomposition's own artifacts, not the
gate test of a manifest node. Tagging it would claim it discharges a
requirement's acceptance, which it does not.
"""

from __future__ import annotations

import json
import re

from conftest import DECOMP

#: The spec's requirement header, restated from the form `01_spec.md` uses:
#: `### req~<node-id>~<n>  [priority: must|should|could]`. Case-insensitive for
#: the same reason the inventory's own copy is.
REQ_HEADER = re.compile(
    r"^#+\s*(req~[a-z0-9._-]+~\d+)\s*\[priority:\s*(must|should|could)\]",
    re.IGNORECASE)

#: Manifest sections whose entries carry a `priority`. Every one is swept, so a
#: node moved between sections keeps being checked rather than quietly leaving
#: the gate's view.
PRIORITY_SECTIONS = ("retained", "domain_nodes", "excluded", "features")


def _spec_priorities() -> dict[str, str]:
    """Every requirement id in the spec, mapped to its declared priority.

    The id form is spelled `req~<node-id>~<n>` throughout this module, never
    elided with dots: `trace_check`'s own tag pattern accepts a dot inside a
    node id, so an ellipsis written between the tildes reads to it as a real
    tag naming a node by that name, and is reported as an ORPHAN.
    """
    text = (DECOMP / "01_spec.md").read_text(encoding="utf-8")
    found: dict[str, str] = {}
    for line in text.splitlines():
        match = REQ_HEADER.match(line)
        if match:
            found[match.group(1)] = match.group(2).lower()
    return found


def _manifest_priorities() -> dict[str, list[tuple[str, str]]]:
    """Every priced manifest node, mapped to its `(section, priority)` pairs.

    A list rather than a single value: a node named in two sections must agree
    with the spec in BOTH, and collapsing them here would hide a disagreement
    between the sections themselves.
    """
    manifest = json.loads(
        (DECOMP / "manifest.json").read_text(encoding="utf-8"))
    found: dict[str, list[tuple[str, str]]] = {}
    for section in PRIORITY_SECTIONS:
        for node in manifest.get(section) or ():
            if isinstance(node, dict) and "id" in node and "priority" in node:
                found.setdefault(str(node["id"]), []).append(
                    (section, str(node["priority"]).lower()))
    return found


def _node_id(req_id: str) -> str:
    """The manifest node id a `req~<node-id>~<n>` names."""
    return req_id[len("req~"):].rsplit("~", 1)[0]


def test_every_spec_requirement_matches_its_manifest_node_priority() -> None:
    """Each requirement's spec priority equals its manifest node's priority.

    This is the guard that makes a priority FLIP safe. Promoting a node means
    editing two files; forgetting the second leaves the audit and the
    documentation disagreeing about what the build owes, with nothing to say
    so.
    """
    spec = _spec_priorities()
    manifest = _manifest_priorities()
    assert spec, "01_spec.md declared no requirements; this gate verified nothing"

    offenders: list[str] = []
    for req_id, priority in sorted(spec.items()):
        node = _node_id(req_id)
        entries = manifest.get(node)
        if entries is None:
            offenders.append(
                f"{req_id}: spec says {priority!r}, manifest has no node "
                f"{node!r} carrying a priority")
            continue
        for section, node_priority in entries:
            if node_priority != priority:
                offenders.append(
                    f"{req_id}: spec says {priority!r}, "
                    f"manifest {section}[{node}] says {node_priority!r}")

    assert offenders == [], (
        "the spec and the manifest disagree about a requirement's priority. "
        "Both are hand-edited statements of the same fact, so a promotion or "
        "demotion applied to one file and not the other leaves the audit "
        "reading one priority while every human reads the other.\n\nFound:\n  "
        + "\n  ".join(offenders)
    )


def test_every_priced_manifest_node_has_a_spec_requirement() -> None:
    """No priced manifest node is missing from the spec.

    The reverse direction of the check above, and not redundant with it: the
    forward check sweeps the spec's keys, so a manifest node with no `req~`
    header at all is invisible to it. Such a node carries a priority nothing
    states in prose — the audit would weigh it, and no requirement text would
    say what it owes.
    """
    spec = _spec_priorities()
    spec_nodes = {_node_id(req_id) for req_id in spec}
    manifest = _manifest_priorities()
    assert manifest, "manifest.json declared no priced nodes; this gate verified nothing"

    orphans = sorted(node for node in manifest if node not in spec_nodes)
    assert orphans == [], (
        "these manifest nodes carry a priority but no `req~<id>~1` header in "
        "01_spec.md states it, so the priority governs a requirement that is "
        "never written down.\n\nFound:\n  " + "\n  ".join(orphans)
    )


def test_the_header_pattern_matches_the_real_spec_syntax() -> None:
    """The re-derived regex actually reads this repo's spec.

    A pattern that silently stopped matching would turn both gates above into
    unconditional passes: they would report zero offenders because they found
    nothing to compare, not because everything agreed. Pinning the count
    against the manifest's own node count is what makes "found nothing" fail
    instead of pass.
    """
    spec = _spec_priorities()
    manifest = _manifest_priorities()
    assert len(spec) == len(manifest), (
        f"the spec parsed to {len(spec)} requirements against "
        f"{len(manifest)} priced manifest nodes — one of the two files grew a "
        f"node the other never got, or the header pattern stopped matching a "
        f"form the spec now uses")
    assert set(spec.values()) <= {"must", "should", "could"}
