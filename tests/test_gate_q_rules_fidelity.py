"""Gate for q.rules-fidelity.

Verify method: clause coverage, parameterized per digest clause.
Every test here asserts against the real digest and citation scan; no stub or
skeleton remains in this file. The one `pytest.skip` is a per-clause exemption
recorded in `EXEMPT_BY_DECISION`, not an unfinished body — and
`test_exempted_clause_is_genuinely_uncited` asserts each exemption is still
earned, so an exemption cannot quietly hide a clause that gained a citation.

Two tests below reach `dalmuti4.engine.game`: one drives it directly through
`deal_new_game`, the other is a control that imports it. That module carries
this file's `# oft: impl -> req~q.rules-fidelity~1` tag, and before they existed
this file imported only `re`, `pathlib`, `pytest` and `conftest`: the
requirement was certified by an audit of documents that never ran a line of the
engine. `tests/test_conformance_deck.py`, the other file bound to this
requirement, imports `engine.deck`/`hand`/`validation`/`variants` and also
never `engine.game`, so the gap survived the widest seed set available.

# oft: test -> req~q.rules-fidelity~1
"""

from __future__ import annotations

import re
from pathlib import Path
from random import Random

import pytest

from conftest import PROJECT_ROOT, all_clause_ids

CITATION = re.compile(r"\b((?:GD|PR)-\d+[a-z]?)\b")


THIS_FILE = Path(__file__).resolve()


def cited_clause_ids() -> set[str]:
    """Clause ids cited by CONFORMANCE TESTS.

    Only `tests/` counts, and this file itself is excluded. Scanning src/ or
    the decomposition markdown let a clause mentioned in a comment, or only
    in a design document, satisfy the gate with nothing exercising the rule
    — this file's own EXEMPT_BY_DECISION bookkeeping below is exactly that
    same category of non-test mention (clause ids named for the record, not
    exercised by an assertion), so it is excluded for the identical reason.
    """
    cited: set[str] = set()
    for path in (PROJECT_ROOT / "tests").rglob("*.py"):
        if path.resolve() == THIS_FILE:
            continue
        cited |= set(CITATION.findall(path.read_text(encoding="utf-8")))
    return cited


# Clauses recorded as out of scope by a ratified decomposition decision,
# grouped by the decision that rules them out and the reason it gives. This
# is the ONLY legitimate way off the parametrized test below: a clause here
# must be a rule this baseline genuinely does not implement (or does not
# implement under this id — see the D-004/D-005 entries), never a rule that
# IS implemented but merely uncited. Finding 5c was exactly a gate satisfied
# by non-tests; an exemption list that quietly grows to cover implemented
# rules would reintroduce the same defect one level down. Task 9's own
# investigation found 8 clauses initially proposed for this set that did not
# belong here (GD-035/GD-035a, GD-036, PR-029, PR-038/PR-038a, PR-047/PR-047a).
# That conclusion held for the DERIVED halves: GD-035a, PR-038a, PR-047a,
# GD-036 and PR-029 each became a real conformance test or a real citation on
# an existing test. It did NOT hold for the bare gap ids GD-035 and PR-038,
# which belong here after all — see fix round 2 below.
#
# Fix round 1 (independent review): two more of the same shape, both caught
# by a reviewer this file's own author had missed. PR-009 was exempted on
# the stated grounds that PR-009a "IS cited by a real test" — false; its only
# citation was an ids-as-data registry-membership loop
# (test_gate_dom_rules_digest.py), never an assertion of PR-009a's content.
# GD-014 satisfied the gate via test_gate_dom_round_lifecycle.py's
# test_first_round_skips_taxation, whose docstring named GD-014 but whose
# assertions have nothing to do with GD-014's actual subject (draw ties).
# PR-009a was fixed for real: it now has a genuine content-asserting citation
# (test_conformance_roles.py). GD-014 has no implementation to cite (there is
# no seating draw for a tie to occur in) and is exempted here instead, while
# the docstring that wrongly named it now correctly cites GD-015 — the clause
# the test actually proves a documented deviation from.
#
# Fix round 2 (final review): round 1 concluded "PR-009/PR-009a now have a
# genuine content-asserting citation ... so neither is exempted". Half of
# that was wrong, and wrong in this file's own idiom. PR-009a is genuinely
# cited — test_pr008_titles_run_president_through_citizens_to_scum asserts
# the multiplicity and test_pr040 asserts the Citizens' zero tax_cards.
# PR-009 was not: its sole citation was a subordinate clause of an English
# sentence in the PR-009a docstring, whose subject was the derived id. That
# is the same prose-mention channel this file accuses its predecessor of
# accepting. PR-009's content is "neither source tables role composition by
# player count" — a statement ABOUT the sources, for which no assertion
# exists or could exist. GD-035 and PR-038 rode through the identical
# channel. All three are SOURCE SILENT gaps superseded by an a-suffixed
# derived clause: structurally identical to the five siblings already held
# to this rule, and exempted with them below. The three docstrings no longer
# name the bare gap ids, so test_exempted_clause_is_genuinely_uncited holds
# for them exactly as it does for GD-025.
#
# Which mechanism a deviation takes -- an exemption here, or a deviation
# citation at the implementation -- is decided by `decomposition/decisions.md`'s
# "recording a deviation" section, not by taste. GD-015 is deliberately absent
# below for exactly that reason: round one's first-deal behaviour IS exercised
# by a gate. This engine runs no seating draw (D-013), so round one has an
# empty hierarchy and `begin_round` goes straight to PLAYING, skipping
# taxation -- the documented deviation from GD-015, pinned by
# `test_first_round_skips_taxation`. The clause is covered by a deviation
# citation rather than skipped, and listing it here would claim otherwise.
EXEMPT_BY_DECISION: dict[str, tuple[str, tuple[str, ...]]] = {
    "D-011": (
        "physical-table/decorative clauses with no digital referent — table "
        "etiquette, a mid-deal 'still being dealt' state, an 'exposed card' "
        "misdeal, and flavor text with no mechanical effect",
        ("GD-002", "GD-009", "GD-010", "GD-050", "GD-054"),
    ),
    "D-012": (
        "clauses the digests themselves label OPTIONAL or VARIANT that this "
        "baseline does not adopt",
        ("GD-005", "GD-016", "GD-022", "GD-049", "PR-004", "PR-013", "PR-022",
         "PR-028", "PR-031", "PR-035"),
    ),
    "D-013": (
        "first-session seating draw, its tie-breaks (GD-014's Jesters-count-"
        "worst / redraw-on-tie rule has no draw left to apply to), and "
        "mid-deal joining as a Merchant — not implemented; this engine seats "
        "by lobby join order instead. (GD-015 is NOT here: it is genuinely "
        "cited by test_gate_dom_round_lifecycle.py's first-round test, which "
        "proves this engine's documented deviation from it.)",
        ("GD-006", "GD-013", "GD-014", "GD-051"),
    ),
    "D-004": (
        "Great Dalmuti SOURCE SILENT gaps superseded by derived clauses "
        "(GD-025a, GD-035a) that ARE cited by real tests — the gap ids "
        "themselves are deliberately never the citation target",
        ("GD-025", "GD-035"),
    ),
    "D-005": (
        "President SOURCE SILENT gaps (plus PR-047's silence on a terminal "
        "state) superseded by derived clauses (PR-009a, PR-014a, PR-017a, "
        "PR-020a, PR-038a, PR-047a) that ARE cited by real tests — the gap "
        "ids themselves are deliberately never the citation target",
        ("PR-009", "PR-014", "PR-017", "PR-020", "PR-038", "PR-047"),
    ),
    "D-008": (
        "revolution is a Great-Dalmuti-only mechanic; President's "
        "four-of-a-kind rank inversion is a distinct, unadopted mechanic — "
        "no runtime rank-inversion exists anywhere in the engine",
        ("PR-019",),
    ),
    "D-014": (
        "scoring is adopted at all as a deliberate deviation from GD-047's "
        "'no scoring'; PR-042 is the bibliographic note (several legitimate "
        "schemes, none canonical) that licenses adopting GD-048 for both "
        "variants, not a mechanical rule of its own",
        ("GD-047", "PR-042"),
    ),
}

EXEMPT_CLAUSE_IDS: frozenset[str] = frozenset(
    clause_id
    for _ruling, clause_ids in EXEMPT_BY_DECISION.values()
    for clause_id in clause_ids
)


@pytest.mark.parametrize("clause_id", all_clause_ids())
def test_every_digest_clause_cited_by_a_test(clause_id: object) -> None:
    """Every clause id defined by a vendored digest is cited by at least one
    conformance test; an uncited clause is an unimplemented rule — unless it
    is recorded in EXEMPT_BY_DECISION, in which case a ratified decision, not
    a test, accounts for it."""
    if str(clause_id) in EXEMPT_CLAUSE_IDS:
        pytest.skip(f"{clause_id} is exempted; see EXEMPT_BY_DECISION")
    assert str(clause_id) in cited_clause_ids(), (
        f"{clause_id} is defined in a digest but cited nowhere. Either cite it "
        f"from the code or test that implements it, or record why it is out of "
        f"scope in decomposition/decisions.md."
    )


@pytest.mark.parametrize("clause_id", sorted(EXEMPT_CLAUSE_IDS))
def test_exempted_clause_is_genuinely_uncited(clause_id: str) -> None:
    """An exemption is honest only while the clause it names really is absent
    from every conformance test. If someone later writes a real test for one
    of these clauses, this assertion starts failing — that is the signal to
    delete the clause from EXEMPT_BY_DECISION, not to leave a stale entry
    sitting next to a real test."""
    assert clause_id not in cited_clause_ids(), (
        f"{clause_id} is now cited by a real test; remove it from "
        f"EXEMPT_BY_DECISION instead of leaving a stale exemption."
    )


def test_derived_clauses_trace_to_a_decision() -> None:
    """Every derived clause (suffixed a) names the decision that ruled on it."""
    decisions = (PROJECT_ROOT / "decomposition" / "decisions.md").read_text(
        encoding="utf-8")
    derived = [c for c in all_clause_ids() if c[-1].isalpha()]
    assert derived, "the digests must contain derived clauses"
    for clause_id in derived:
        assert clause_id in decisions, f"{clause_id} has no decisions.md entry"


def _seeded_rng() -> Random:
    """A `Random` seeded for a reproducible deal.

    `deal_new_game` takes an INJECTED rng, never an ambient one
    (req~dom.dalmuti4.deal~1) -- this is that injected source, pinned so the
    join-order assertion below is deterministic rather than merely usually
    true.
    """
    return Random(1)


def _lobby_state(seats: tuple[str, ...]) -> dict[str, object]:
    """A started lobby state built through the real engine facade.

    `deal_new_game` expects a state whose `lobby_state` is "started". This
    builds one the same way `tests/test_gate_dom_lobby_dispatch.py`'s
    `started_four` helper does -- `open_new_lobby`, then a `join` per
    remaining seat, then `start` -- generalized to parameterized seat ids so
    the join-order assertion below has seats that do not already read as
    positions. Going through the real engine calls cannot drift from the
    engine's actual shape the way a hand-typed literal state dict could.
    """
    from dalmuti4.contracts import GameCommand, Variant
    from dalmuti4.engine import game as engine_game

    def _command(verb: str, actor: str) -> GameCommand:
        return GameCommand(game_id="G1", channel_id="C1", actor_id=actor,
                           verb=verb, args={}, event_id="E1", platform="slack")

    state = engine_game.open_new_lobby("C1", seats[0], Variant.GREAT_DALMUTI,
                                       None)
    for seat in seats[1:]:
        result = engine_game.apply_command(state, _command("join", seat))
        assert result.rejection is None, result.rejection
        state = result.state
    result = engine_game.apply_command(state, _command("start", seats[0]))
    assert result.rejection is None, result.rejection
    return result.state


def test_first_round_seats_in_join_order_through_the_engine() -> None:
    """D-013's join-order fallback, driven through `engine.game` itself.

    This is the clause the tagged module owns: GD-015 presupposes GD-013's
    seating draw, this engine implements no such draw, and round one therefore
    seats by lobby join order. Every other test in this file audits clause
    CITATIONS in documents -- it imports only `re`, `pathlib`, `pytest` and
    `conftest`, and never calls the engine at all -- so the requirement was
    certified without a line of `engine.game` running.

    See `decomposition/decisions.md`'s "recording a deviation" section for why
    GD-015 is a deviation citation rather than an `EXEMPT_BY_DECISION` entry:
    the clause IS covered, just differently, and this test is what covers it.
    """
    from dalmuti4.engine import game as engine_game

    state = _lobby_state(seats=("U1", "U2", "U3", "U4"))
    dealt = engine_game.deal_new_game(state, _seeded_rng())

    assert dealt["seats"] == ["U1", "U2", "U3", "U4"], (
        f"round one must seat in join order (D-013): got {dealt['seats']}")
    assert dealt["current_seat"] in range(4), (
        f"round one's lead is a random valid seat (D-031), not join order: "
        f"got {dealt['current_seat']!r}")
    # `deal_new_game` has no `hierarchy` field at all -- round one's empty
    # hierarchy is stamped as an explicit `roles: []` instead (its own
    # docstring: an EXPLICIT empty list is what lets the board tell "this
    # round has no hierarchy yet" apart from "this field was never written").
    # `roles` is the real stand-in the brief's assumed `dealt.get("hierarchy")`
    # does not match; asserting the real field keeps this from being a
    # vacuous check against a key the engine never sets. Note `roles` is a
    # hardcoded `[]` literal in `deal_new_game` -- this pins that constant,
    # not a hierarchy-dependent branch, so it cannot by itself catch round one
    # wrongly seating from a prior hierarchy; the `seats`/`current_seat`
    # assertions above are what catch that.
    assert dealt["roles"] == [], (
        f"round one's roles must be stamped as an explicit empty list, not "
        f"left unwritten: got {dealt['roles']!r}")


def test_the_engine_is_actually_entered_by_this_gate() -> None:
    """A control: this file imports the module its `# oft: impl ->` tag names.

    Before the test above existed, this file imported only `re`, `pathlib`,
    `pytest` and `conftest` -- the requirement was certified without a single
    import of `engine.game`. This does not, by itself, prove the test above
    exercises a rule; it pins the narrower, permanent fact that the module the
    tag names is the one actually on the import line -- catching a rename or a
    typo in the module path even if every assertion elsewhere in this file
    still passed.
    """
    import dalmuti4.engine.game as engine_game

    assert engine_game.__file__.endswith("engine/game.py"), (
        "this gate must import the module its `# oft: impl ->` tag names")
