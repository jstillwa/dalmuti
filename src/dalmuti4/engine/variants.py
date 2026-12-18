"""Variant registry and the vendored rules-digest clause registry.

# oft: impl -> req~dom.dalmuti4.variant-registry~1
# oft: impl -> req~dom.dalmuti4.rules-digest~1

Shapes: rules-engine (the registry — a variant's behavior is data) and
parser-validator (the digest loader — vendored markdown in, clause registry
out, every rejection naming what failed).
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from types import MappingProxyType

from ..contracts import Variant

_CLAUSE_HEADING = re.compile(r"^#{3,4}\s+((?:GD|PR)-\d+[a-z]?)\s*\|\s*(.+?)\s*$")
_CLAUSE_HEADING_LIKE = re.compile(r"^#{3,4}\s+(?:GD|PR)-")


@dataclass(frozen=True)
class Clause:
    """One numbered rule from a vendored digest.

    `clause_id` is the citation key conformance tests use (GD-028, PR-023,
    GD-025a for rulings recorded in decisions.md).
    """

    clause_id: str
    topic: str
    text: str
    derived: bool


@dataclass(frozen=True)
class RuleSet:
    """Everything that makes one variant behave differently from another.

    Adding a variant means adding one of these, never editing engine control
    flow (req~dom.dalmuti4.variant-registry~1).
    `min_players`/`max_players` are the variant's supported player-count
    range: 4-8 for Great Dalmuti (GD-004, GD-005a) and 4-7 for President
    (PR-005). `role_names` is the role roster from highest to lowest, one
    name per hierarchy rank — exactly one top and one bottom role at every
    seat count, with every seat between them named in strictly descending
    order (GD-011, PR-008, PR-009a).
    """

    variant: Variant
    display_name: str
    min_players: int
    max_players: int
    low_is_strong: bool
    counts_must_match: bool
    wild_rank: int | None
    role_names: tuple[str, ...]
    taxation_schedule: tuple[tuple[int, int], ...]
    digest_path: str


def digest_dir() -> Path:
    """The single vendored-digest location (D-006).

    Postcondition: the returned directory ships inside the installed package,
    so the rules command works in a deployed artifact.
    """
    return Path(__file__).resolve().parent.parent / "rules"


_RULESETS: dict[str, RuleSet] = {
    "great-dalmuti": RuleSet(
        variant=Variant.GREAT_DALMUTI,
        display_name="The Great Dalmuti",
        min_players=4,
        max_players=8,
        low_is_strong=True,
        counts_must_match=True,
        wild_rank=13,
        role_names=("Greater Dalmuti", "Lesser Dalmuti", "Merchant",
                    "Lesser Peon", "Greater Peon"),
        taxation_schedule=((0, 2), (1, 1)),
        digest_path=str(digest_dir() / "dalmuti.md"),
    ),
    "president": RuleSet(
        variant=Variant.PRESIDENT,
        display_name="President",
        min_players=4,
        max_players=7,
        low_is_strong=False,
        counts_must_match=True,
        wild_rank=None,
        role_names=("President", "Vice-President", "Citizen",
                    "Vice-Scum", "Scum"),
        taxation_schedule=((0, 2), (1, 1)),
        digest_path=str(digest_dir() / "president.md"),
    ),
}


def resolve(variant_id: str) -> RuleSet:
    """Resolve a player-typed variant identifier to its rule set.

    Postcondition: raises KeyError naming the supported variants when
    `variant_id` is not registered — an unknown variant never falls back to a
    default, because silently playing the wrong game is worse than refusing.
    """
    try:
        return _RULESETS[variant_id]
    except KeyError:
        raise KeyError(
            f"unknown variant {variant_id!r}; supported: "
            f"{', '.join(supported_variants())}"
        ) from None


def supported_variants() -> tuple[str, ...]:
    """Every registered variant identifier, for error messages and pickers."""
    return tuple(sorted(_RULESETS))


def schedule_pairs(hierarchy: tuple[int, ...],
                   schedule: tuple[tuple[int, int], ...]
                   ) -> tuple[tuple[int, int, int], ...]:
    """Resolve a taxation schedule's depth/cards entries to seat-index pairs.

    `hierarchy[i]` is the seat index holding hierarchy rank `i` (0 = highest
    role), matching both `roles.seat_order_for_round`'s output and a round's
    `finish_order`. This is the single source of truth for the (top, bottom)
    pairing both `roles.assign_roles` and `taxation.resolve_schedule` derive
    from `taxation_schedule` — factored here so the two copies cannot drift.
    Postcondition: stops at the first entry whose top and bottom hierarchy
    ranks meet or cross, so a schedule longer than the seat count leaves every
    neutral middle seat out of every pair (GD-019, PR-009a).
    Postcondition: every returned pair names actual seat indices (via
    `hierarchy[top]` / `hierarchy[bottom]`), never a raw hierarchy rank.
    """
    n = len(hierarchy)
    pairs: list[tuple[int, int, int]] = []
    for depth, cards in schedule:
        top, bottom = depth, n - 1 - depth
        if top >= bottom:
            break
        pairs.append((hierarchy[top], hierarchy[bottom], cards))
    return tuple(pairs)


@lru_cache(maxsize=8)
def load_digest(digest_path: Path) -> Mapping[str, Clause]:
    """Parse a vendored digest into a clause registry keyed by clause id.

    Precondition: `digest_path` is a vendored file under src/dalmuti4/rules/.
    Postcondition: total — a malformed digest raises with the offending line,
    never returns a partial registry. A line that looks like a clause heading
    (`### GD-` / `### PR-`) but fails the full heading pattern raises rather
    than being silently absorbed as body text of the preceding clause.
    Postcondition: clause ids are unique; duplicates raise.
    Postcondition: the returned mapping is immutable (a `MappingProxyType`),
    so a caller mutating one lookup's result cannot poison this function's
    `lru_cache` for every later call with the same `digest_path`.
    """
    text = Path(digest_path).read_text(encoding="utf-8")
    clauses: dict[str, Clause] = {}
    current: str | None = None
    body: list[str] = []
    topic = ""
    for line in text.splitlines():
        m = _CLAUSE_HEADING.match(line)
        if m:
            if current:
                clauses[current] = Clause(current, topic, "\n".join(body).strip(),
                                          current[-1].isalpha())
            current, topic, body = m.group(1), m.group(2), []
            if current in clauses:
                raise ValueError(
                    f"duplicate clause id {current} in {digest_path}: {line!r}"
                )
            continue
        if _CLAUSE_HEADING_LIKE.match(line):
            raise ValueError(
                f"malformed clause heading in {digest_path}: {line!r}"
            )
        if current:
            body.append(line)
    if current:
        clauses[current] = Clause(current, topic, "\n".join(body).strip(),
                                  current[-1].isalpha())
    if not clauses:
        raise ValueError(f"no clauses parsed from {digest_path}: file is empty "
                          f"or contains no clause headings")
    return MappingProxyType(clauses)


def clause_ids(digest_path: Path) -> tuple[str, ...]:
    """Every clause id in a digest, for the conformance-coverage check.

    Postcondition: this is the enumeration req~q.rules-fidelity~1's gate is
    parameterized over — one test citation required per id.
    """
    return tuple(load_digest(digest_path))


def render_digest(variant: Variant) -> str:
    """The digest in force for `variant`, as text for the rules command.

    Postcondition: returns the vendored text verbatim, so a player disputing a
    ruling sees the exact rule the engine applied.
    """
    return Path(resolve(variant.value).digest_path).read_text(encoding="utf-8")


_PLAYER_RULES: dict[str, str] = {
    "great-dalmuti": """**The Great Dalmuti — how to play**

*Goal:* be the first to run out of cards. Do that and you rule the next round.

**Lower is stronger.** Rank 1 is the single most powerful card; rank 12 is the
weakest number. There are as many copies of a rank as its number — one 1, two
2s, ... twelve 12s — so strong cards are rare and weak ones are plentiful.
Two Jesters are wild.

**Taking a turn.** The leader plays a *set*: any number of cards of the SAME
rank. Everyone after them must play the same NUMBER of cards at a strictly
lower rank — or pass. Three 8s can only be beaten by three of something lower,
never by two 4s and never by another three 8s (a tie does not beat).

**Passing** is always allowed, even if you could play. Passing does not put you
out of the round — when everyone else passes in a row, the last player to play
wins the trick and leads the next one.

**Jesters** are wild when played alongside other cards: a Jester with two 6s
makes three 6s. A Jester cannot make a set *better*, only bigger. A lone Jester
is the weakest card in the game and loses to everything.

**Taxes.** Between rounds your finishing position becomes your rank: Greater
Dalmuti, Lesser Dalmuti, Merchants, Lesser Peon, Greater Peon. Before the next
round the Greater Peon must hand their two BEST cards to the Greater Dalmuti,
who returns any two of their choosing; the Lesser Peon and Lesser Dalmuti do
the same with one card. Peons have no say in what they give.

**Revolution.** Dealt both Jesters? You may call a revolution and cancel taxes
for that deal entirely. You do not have to.

Type `/dalmuti help` for the command list, or `/dalmuti rules full` for the
complete clause-by-clause reference.""",

    "president": """**President — how to play**

*Goal:* shed every card. Finish first and you are President next round.

**Higher is stronger,** the opposite of The Great Dalmuti. A standard 52-card
deck: 3 is the weakest card, then up through King, Ace, and 2 as the strongest.

**Taking a turn.** The leader plays a *set*: any number of cards of the SAME
rank. Everyone after must play the same NUMBER of cards at a strictly higher
rank — or pass. A tie does not beat.

**Passing** is always allowed. When everyone else passes in a row, the last
player to play takes the trick and leads again.

**Exchange.** Finishing order sets the next round's roles: President,
Vice-President, Citizen, Vice-Scum, Scum — the same names the board shows. The
Scum gives their two BEST cards to the President, who returns any two; the Vice
pair exchange one. The lower ranks have no choice about what they give up.

Type `/dalmuti help` for the command list, or `/dalmuti rules full` for the
complete clause-by-clause reference.""",
}


def player_rules(variant: Variant) -> str:
    """A short, player-facing "how to play" for `variant`.

    Distinct from `render_digest`, and the distinction matters. The digest is a
    DECISION RECORD: eighty-odd numbered clauses, each resolving one question
    against the published rulebook, several annotated `[SOURCE SILENT]` where
    the book does not say and this build had to choose. It exists so a ruling
    can be traced to the rule that produced it, and `rejection_text` names its
    clause ids for exactly that reason.

    It is the wrong thing to hand a player who typed `rules` wanting to know
    how to take a turn — which is what happened, because the rules command
    served the digest and nothing else existed. That is a spec sheet answering
    a question nobody asked.

    So: this is the default answer, the digest is `rules full`, and the two are
    not redundant. Kept deliberately short — a screenful a new player reads
    before their first turn, not a reference.
    """
    return _PLAYER_RULES[resolve(variant.value).variant.value]
