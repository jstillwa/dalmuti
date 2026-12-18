"""Gate for dom.dalmuti4.rules-digest.

Verify method: parser: total, unique ids, verbatim output.
Skeletal by design at Phase 6: each function names the invariant it
will enforce once the node's body is filled.

# oft: test -> req~dom.dalmuti4.rules-digest~1
"""

from __future__ import annotations

import re
import sys
from pathlib import Path

import pytest

from conftest import VARIANTS, all_clause_ids
from dalmuti4 import commands
from dalmuti4.contracts import GameRecord, Variant
from dalmuti4.engine import variants
from dalmuti4.http_api import handle

sys.path.insert(0, str(Path(__file__).resolve().parent / "support"))
import http_support as h  # noqa: E402


def test_every_clause_id_loads() -> None:
    """Each digest parses into a clause registry keyed by unique ids.

    Derived-ness is pinned to the oracle's actual semantics, not to a
    recomputed copy of the loader's own formula: base clauses (GD-001,
    PR-001) come straight from the sourced rulebooks; derived clauses are
    rulings added by a recorded decision, suffixed with a letter
    (GD-025a, PR-009a, PR-015a). The total derived count (10 = 3 in
    dalmuti.md + 7 in president.md) is read from the vendored digests
    themselves (see task-10-report.md for the grep that established it),
    not hardcoded from the loader's letter-suffix rule.
    """
    expected = set(all_clause_ids())
    loaded: set[str] = set()
    derived_ids: set[str] = set()
    for name in ("dalmuti.md", "president.md"):
        registry = variants.load_digest(variants.digest_dir() / name)
        assert registry, f"{name} parsed to an empty registry"
        for clause_id, clause in registry.items():
            assert clause.clause_id == clause_id
            assert clause.text.strip(), f"{clause_id} has no body text"
            if clause.derived:
                derived_ids.add(clause_id)
        loaded |= set(registry)
    assert loaded == expected

    for base_id in ("GD-001", "PR-001"):
        assert base_id in loaded, f"{base_id} missing from loaded registry"
        assert base_id not in derived_ids, f"{base_id} should not be derived"
    for derived_id in ("GD-025a", "PR-009a", "PR-015a"):
        assert derived_id in loaded, f"{derived_id} missing from loaded registry"
        assert derived_id in derived_ids, f"{derived_id} should be derived"
    assert len(derived_ids) == 10, (
        f"expected 10 derived clauses (3 dalmuti.md + 7 president.md), "
        f"got {len(derived_ids)}: {sorted(derived_ids)}"
    )


def test_malformed_digest_raises_with_the_offending_line(tmp_path: Path) -> None:
    """Parsing is total: a malformed digest raises rather than returning a
    partial registry.
    """
    empty = tmp_path / "empty.md"
    empty.write_text("# no clauses here\n", encoding="utf-8")
    with pytest.raises(ValueError):
        variants.load_digest(empty)

    duped = tmp_path / "duped.md"
    duped.write_text(
        "### GD-001 | deck\nbody one\n\n### GD-001 | deck again\nbody two\n",
        encoding="utf-8",
    )
    with pytest.raises(ValueError) as exc:
        variants.load_digest(duped)
    assert "GD-001" in str(exc.value)

    # A line that looks like a clause heading (matches `^#{3,4}\s+(?:GD|PR)-`)
    # but fails the full `### GD-001 | topic` form must raise rather than be
    # silently absorbed as body text of the preceding clause — that guard is
    # the whole reason `_CLAUSE_HEADING_LIKE` exists: silent absorption would
    # lose a clause with no error, corrupting the oracle.
    bad_heading_line = "### GD-058 Missing pipe"
    malformed = tmp_path / "malformed.md"
    malformed.write_text(
        f"### GD-001 | deck\nbody one\n\n{bad_heading_line}\nbody two\n",
        encoding="utf-8",
    )
    with pytest.raises(ValueError) as exc:
        variants.load_digest(malformed)
    message = str(exc.value)
    assert "GD-058" in message or bad_heading_line in message


@pytest.mark.parametrize("variant", VARIANTS)
def test_rules_command_returns_the_digest_in_force(variant: object) -> None:
    """The rules command returns the vendored text for the game's variant,
    verbatim — and it is the *correct* variant's text, not merely some
    digest that happens to match a path both sides derive from the same
    `resolve()` call.
    """
    v = Variant(variant)
    rendered = variants.render_digest(v)
    on_disk = Path(variants.resolve(v.value).digest_path).read_text(encoding="utf-8")
    assert rendered == on_disk

    # Pin the mapping by content, not just filename: a swapped digest_path
    # in _RULESETS (great-dalmuti -> president.md and vice versa) would
    # still make the verbatim-equality assertion above pass, since both
    # sides would resolve to the same (wrong) file. Checking the filename
    # alone would also be fooled if the two files' contents were swapped on
    # disk, so check the clause-id vocabulary actually present in the text.
    #
    # This must match on clause *headings* (the same shape load_digest's
    # `_CLAUSE_HEADING` parses), not a blanket substring search: both
    # digests legitimately cross-reference the other variant's clause ids
    # in prose (dalmuti.md mentions "PR-023"; president.md mentions
    # "GD-028" and "GD-037"), so a bare `"PR-" in rendered` check would
    # false-positive on Great Dalmuti's own correctly-wired digest.
    heading_ids = re.findall(r"^#{3,4}\s+((?:GD|PR)-\d+[a-z]?)\s*\|", rendered, re.MULTILINE)
    assert heading_ids, f"{v.value} digest has no clause-heading ids"
    if v is Variant.GREAT_DALMUTI:
        assert all(cid.startswith("GD-") for cid in heading_ids), (
            f"Great Dalmuti digest headings must all be GD-, found non-GD: "
            f"{[c for c in heading_ids if not c.startswith('GD-')]}"
        )
        assert not any(cid.startswith("PR-") for cid in heading_ids), (
            "Great Dalmuti digest must not contain any PR- clause headings"
        )
    else:
        assert v is Variant.PRESIDENT
        assert all(cid.startswith("PR-") for cid in heading_ids), (
            f"President digest headings must all be PR-, found non-PR: "
            f"{[c for c in heading_ids if not c.startswith('PR-')]}"
        )
        assert not any(cid.startswith("GD-") for cid in heading_ids), (
            "President digest must not contain any GD- clause headings"
        )


def test_the_rules_verb_dispatches_to_the_digest_in_force() -> None:
    """`04_acceptance.md`'s "a player asks which rules are in force (edge)"
    scenario. The linked test called `render_digest` directly, so the
    dispatch path the scenario describes — the `rules` verb reaching the
    renderer — was never exercised.

    This file has no pre-existing GameCommand/repository fixture of its own
    (it is a pure parser-level gate), so the dispatch entry point reused here
    is `tests/support/http_support.py`'s FakeRepo, the same double
    `tests/test_verb_query_boundary.py` drives the `rules` verb through — the
    established way to dispatch a command through the real
    route()->render->deliver seam without a database.
    """
    handler = commands.resolve_handler("rules")
    assert handler is not None, "no handler serves the `rules` verb"

    config = h.build_config()
    sent: list[dict] = []
    adapter = h.slack_adapter(sent=sent)
    repo = h.FakeRepo(config)
    repo.existing_channel = GameRecord(
        "G-rules-digest", 1, Variant.GREAT_DALMUTI, "active",
        {"variant": "great-dalmuti", "seats": ["p0"], "host_seat": 0,
         "current_seat": 0})
    prior = commands._repository
    commands.bind_repository(repo)  # type: ignore[arg-type]
    try:
        # `rules full` is what now asks for the clause digest. The scenario
        # this discharges — "a player asks WHICH RULES ARE IN FORCE" — is
        # about the digest being the one for the game's own variant, so it
        # follows the digest to the command that serves it.
        response = handle(h.slack_request(h.slash_body(
            text="rules full", user_id="p0", channel_id="C1",
            team_id="T_RULES_DIGEST")), config, {"slack": adapter}, "POST",
            "/slack/commands")
        digest_sent = list(sent)
        sent.clear()
        # And plain `rules`, which answers the OTHER question a player asks.
        plain = handle(h.slack_request(h.slash_body(
            text="rules", user_id="p0", channel_id="C1",
            team_id="T_RULES_PLAIN")), config, {"slack": adapter}, "POST",
            "/slack/commands")
        plain_sent = list(sent)
    finally:
        commands.bind_repository(prior)

    assert response.status == 200
    assert digest_sent, ("the `rules` verb must actually dispatch and deliver "
                         "a view, not just be accepted")
    delivered = digest_sent[-1]["payload"]
    assert "GD-" in delivered["text"], (
        "the delivered view must carry a clause id from the digest in "
        f"force for the game's own variant (great-dalmuti); got "
        f"{delivered['text']!r}")

    assert plain.status == 200 and plain_sent
    player_text = plain_sent[-1]["payload"]["text"]
    assert "GD-" not in player_text, (
        f"plain `rules` must not answer with the clause digest — it is a "
        f"decision record, not an explanation of how to play; got "
        f"{player_text[:160]!r}")
    assert "how to play" in player_text.lower(), (
        f"plain `rules` must answer with player-facing rules; got "
        f"{player_text[:160]!r}")


def test_a_mistyped_rules_tail_refuses_instead_of_downgrading() -> None:
    """rules bogus and rules full extra: the digest fires only on a verbatim
    "full" tail, so a mistyped tail used to silently downgrade to the summary
    — the player reads the short page while believing they asked for the long
    one. The tail refuses in words now (D-019's consumption rule applies to
    queries too)."""
    handler = commands.resolve_handler("rules")
    assert handler is not None

    config = h.build_config()
    adapter = h.slack_adapter()
    repo = h.FakeRepo(config)
    repo.existing_channel = GameRecord(
        "G-rules-tail", 1, Variant.GREAT_DALMUTI, "active",
        {"variant": "great-dalmuti", "seats": ["p0"], "host_seat": 0,
         "current_seat": 0})
    prior = commands._repository
    commands.bind_repository(repo)  # type: ignore[arg-type]
    try:
        for text in ("rules bogus", "rules full extra"):
            response = handle(h.slack_request(h.slash_body(
                text=text, user_id="p0", channel_id="C1",
                team_id=f"T-{len(text)}")), config, {"slack": adapter},
                "POST", "/slack/commands")
            import json as _json
            ack = _json.loads(response.body)
            assert "is not a page" in ack["text"], (
                f"{text!r} must refuse the mistyped tail: {ack!r}")
            assert "GD-" not in ack["text"], (
                f"{text!r} must not silently serve a digest: {ack!r}")
    finally:
        commands.bind_repository(prior)


def test_a_mistyped_rules_tail_refusal_is_audited() -> None:
    """The bad-tail refusal is a terminal denial, so it emits an AuditEvent
    like every other — route's own postcondition. It sat unwritten while the
    neighboring no-game and authorization denials wrote theirs (external
    review v63, codex finding 2)."""
    handler = commands.resolve_handler("rules")
    assert handler is not None

    config = h.build_config()
    adapter = h.slack_adapter()
    repo = h.FakeRepo(config)
    repo.existing_channel = GameRecord(
        "G-rules-tail-audit", 1, Variant.GREAT_DALMUTI, "active",
        {"variant": "great-dalmuti", "seats": ["p0"], "host_seat": 0,
         "current_seat": 0})
    prior = commands._repository
    commands.bind_repository(repo)  # type: ignore[arg-type]
    try:
        response = handle(h.slack_request(h.slash_body(
            text="rules bogus", user_id="p0", channel_id="C1",
            team_id="T-audit")), config, {"slack": adapter},
            "POST", "/slack/commands")
    finally:
        commands.bind_repository(prior)

    assert response.status == 200
    denied = [a for a in repo.audits
              if getattr(a, "event", "") == "command.denied"]
    assert denied, (
        "the bad-tail refusal must be audited; "
        f"got {[a for a in repo.audits]}")
    assert denied[0].detail.get("verb") == "rules"

def test_every_variant_has_player_facing_rules() -> None:
    """No variant may ship with only a clause digest.

    Derived from the `Variant` enum rather than a hand-listed pair, so adding a
    third variant fails here rather than silently serving its players a
    decision record. The digest and the player rules answer different
    questions and neither substitutes for the other.
    """
    from dalmuti4.contracts import Variant
    from dalmuti4.engine import variants as v

    for variant in Variant:
        text = v.player_rules(variant)
        assert text and len(text) > 200, (
            f"{variant.value} has no usable player-facing rules")
        assert "GD-" not in text and "PR-" not in text, (
            f"{variant.value}'s player rules cite digest clause ids; those "
            f"belong in the digest, not in an explanation of how to play")
        # Short enough to read before a first turn. The digests run to ~24 KB;
        # the whole point of this text is that it is not that.
        assert len(text) < 4000, (
            f"{variant.value}'s player rules are {len(text)} chars — this is "
            f"meant to be a screenful, not a second digest")


def test_player_rules_name_the_roles_the_board_actually_renders() -> None:
    """The rules page and the board must agree on what people are called.

    Found by external review (kimi K-13a). The President player-rules text named
    "Neutrals, Vice-President, President" while `RuleSet.role_names` — which is
    what `presentation.render_board` annotates each seat with — says
    "Citizen, Vice-Scum, Scum". A player reading `/dalmuti rules` next to the
    board saw two different vocabularies for the same five positions.

    Derived from `role_names` rather than pinned as a literal, so the two can
    never drift again: rename a role in the registry and this fails until the
    prose follows.
    """
    from dalmuti4.contracts import Variant
    from dalmuti4.engine import variants as v

    for variant in Variant:
        text = v.player_rules(variant)
        for role in v.resolve(variant.value).role_names:
            assert role in text, (
                f"{variant.value}'s player rules never name the role {role!r}, "
                f"which is what the board labels that seat with — the rules "
                f"page and the board must use one vocabulary")
