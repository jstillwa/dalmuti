# RFI - requests for information

Append-only. Raise one whenever an artifact is ambiguous or two layers
disagree; never guess and never resolve a contradiction silently. An answered
RFI that changes a contract also gets a decisions.md entry and a rev bump.

Header grammar: `## R-00N | <date> | open|answered | scope: <node ids>`

No RFIs raised during decomposition. The rules-oracle silences found in Phase 2
were resolved as ratified decisions (D-004, D-005) rather than RFIs, because
each had a defensible ruling available at the time; see decisions.md.

## R-001 | 2026-07-20 | answered | scope: dom.dalmuti4.revolution, q.rules-fidelity

PR-020a (derived, D-005) resolves the PR-020 gap by saying President "has no
escalated or taxation-cancelling revolution beyond the four-of-a-kind
revolution pagat documents (PR-018)" — phrasing that reads as though PR-018
is in force as President's baseline revolution. But PR-018 is itself headed
`(VARIANT)` and states in its own body that it "is a pagat variation, not a
basic rule". The digest that resolves the gap and the digest clause it
resolves the gap by referencing disagree on PR-018's status. Answered by
D-008: PR-018 is not adopted, so the President baseline has no revolution at
all.

## R-002 | 2026-07-20 | answered | scope: dom.dalmuti4.play-validation, sec.input-validation, q.rules-fidelity

Three of `validate_play`'s rejections were cited against a digest clause id
that does not state the rule being enforced. Out-of-turn play cited
GD-026/PR-011: GD-026 is headed "who leads the first trick of a deal" and
PR-011 is headed "seating" (about whether players physically rearrange
chairs — "whether players physically move is cosmetic"); neither states
out-of-turn illegality as a rule. Negative-wild input cited GD-033
unconditionally, including for President games — GD-033 ("Jesters cannot
improve a set's rank") is a Great-Dalmuti-only wild-card rule, and
President has no wild cards at all (PR-027), so it can never have a
counterpart. The unheld-cards rejection cited GD-029 unconditionally —
GD-029 ("following a lead") states the rank/count rule for beating a pile,
not an anti-cheat or input-validation concern. Read end to end, neither
dalmuti.md nor president.md states out-of-turn illegality, negative
wild-count rejection, or server-side hand-possession checking as a game
rule anywhere — these are turn-order and input-validation invariants the
engine enforces, not rules either rulebook documents, so citing any digest
clause for them is wrong in both variants and misinforms a disputing
player about which rule they supposedly broke.
Answered: these three rejections now cite a `req~...~1` requirement token
instead of a digest clause id, so the citation is honest about what it is.
Out-of-turn cites `req~dom.dalmuti4.play-validation~1`, whose text states
the turn-order condition directly ("the player occupies the seat the turn
pointer names"). Negative-wild input and the unheld-cards rejection both
cite `req~sec.input-validation~1`, whose crafted-play obstacle covers both
("If a play names cards the player does not hold, or counts outside 1..hand
size, then reject with the reason"). See validation.py's REJECTION_CLAUSES
docstring and tests/test_validation_clause_ids.py, which treats a
`req~...~1` token as a distinct, allowed citation category rather than
looking it up as a digest clause id.

## R-003 | 2026-07-20 | answered | scope: dom.dalmuti4.revolution, dom.dalmuti4.role-assignment, q.rules-fidelity

`req~dom.dalmuti4.revolution~1` requires applying "the digest's consequence —
cancelling taxation, and inverting the hierarchy where the digest says so."
GD-024 ("greater revolution") is exactly the case where the digest says so:
when the declarer is specifically the Greater Peon, all players exchange
seats with their opposites, reversing the entire social order for that deal,
and the new Greater Dalmuti (the former Greater Peon) leads the first trick.
But `apply_revolution(status: RoundStatus) -> RoundStatus` takes only the
round status — its signature carries no declarer identity — so it has no way
to tell whether the declarer was the Greater Peon (GD-024's trigger) versus
any other qualifying player, and therefore no way to condition a hierarchy
inversion on that trigger. Honoring GD-024 needs an interface change, and
`apply_revolution`'s current signature is already consumed by Task 20's
revolution gate and by Task 25.
Answered by D-009, superseded by D-015: D-009 ruled GD-024's greater
revolution unimplemented, because `apply_revolution`'s signature carried no
declarer identity — a documented gap, not a missing must-have, given the
requirement's `could` priority. D-015 is a user-directed reopening of D-009
through its own stated door (the plan's Self-Review had deliberately
excluded this gap as Finding 9 and invited the override): the signature is
now `apply_revolution(status, declarer_id)`, and `hierarchy` is reversed
when `declarer_id` names its last entry, the Greater Peon — implementing
GD-024 for Great Dalmuti only (D-008 unaffected for President).

## R-004 | 2026-07-20 | answered | scope: dom.dalmuti4.standings, dom.dalmuti4.command-router, q.rules-fidelity

`update_standings`'s docstring carried a second postcondition: "replaying the
same round leaves standings unchanged." A reviewer executed it: replaying the
same `finish_order` doubles `rounds_played`, `finishes`, and `points` for
every player in that round —

```text
round 1: dev(rounds_played=1, finishes=(1,), points=4), ana(1,(2,),3), ...
replay:  dev(rounds_played=2, finishes=(1,1), points=8), ana(2,(2,2),6), ...
```

The signature `update_standings(standings, finish_order, seat_players)`
carries no round identity, so the function cannot distinguish "this round
was already recorded" from "a new round with the same outcome" — it cannot
be idempotent under replay as currently shaped. This is not merely
theoretical: `lobby.start_game` had exactly this bug (re-entrant, returned
`game_started=True` twice on a double-delivered command) and needed a state
guard to fix it; Task 25's `apply_command` is the caller that could replay
this one.
Answered by D-010: the docstring's second postcondition is reworded to state
what is actually true — recomputation from the full round history is
deterministic, but the function does not detect or reject a duplicate round.
Duplicate-round suppression is the caller's responsibility, deferred to the
command layer (`dom.dalmuti4.command-router`), specifically Task 25's
`apply_command`.
