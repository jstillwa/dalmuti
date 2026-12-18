# Decisions

## D-001 | 2026-07-18 | ratified | scope: q.compatibility, if.api-contract

Decision: ship both Slack and Mattermost adapters in v1, behind one
intent-level adapter interface (prompt turn, show hand privately, announce
publicly); the game engine contains no platform-specific code.
Driver: user intake answer "Both, via abstraction"; goal g.play-anywhere.
Alternatives rejected: Slack-only (halves reach; Mattermost users excluded),
sequential rollout (adapter interface would ossify around one platform's
shapes).
Consequence: none (initial requirement revisions).
Door: two-way (revisit: adapter maintenance burden exceeds one platform's
actual usage).
Defers: none (no work moved outside the pipeline).

## D-002 | 2026-07-19 | ratified | scope: rt.dev-prod-parity, rt.backing-services, data.persistence, ops.reliability-backups

Decision: PostgreSQL (Railway managed) is the datastore; the gate suite runs
repository contract tests against a real PostgreSQL instance in CI, and that
lane is required rather than optional.
Driver: rt.processes-stateless requires a concurrency-safe store for
per-game optimistic locking; verifying that behaviour against an in-memory
substitute would leave the property we depend on untested.
Alternatives rejected: SQLite (single-writer semantics do not exercise the
concurrent-update path; Railway filesystem is ephemeral), in-memory only
(loses state on every redeploy, contradicting q.reliability).
Consequence: none (initial requirement revisions).
Door: one-way (ratified by user).
Defers: none (no work moved outside the pipeline).

## D-003 | 2026-07-19 | ratified, amended by D-024, taxation-window pacing amended by D-029 | scope: dom.dalmuti4.reminders, dom.dalmuti4.stall-handling, dom.dalmuti4.scheduler, dom.dalmuti4.lobby, sec.access-control

Decision: the pacing timers are fixed at reminder interval 24h (private nudge),
second reminder 48h (public mention), stall auto-action threshold 48h, host
inactivity threshold 72h for host-control takeover in a started game and 7 days
for auto-cancelling an open lobby, and a scheduler tick of 5 minutes.
The reminder interval, the second-reminder slot and the stall threshold above
pace a TURN wait. A round paused on an open taxation window is paced instead by
D-029's own faster pair — 4h nudge, 24h settle-on-the-digest-default — which
amends those three clauses for that wait and no other. The 7-day open-lobby
expiry and the 5-minute tick stand for every wait, unchanged by that amendment.
Driver: A-002's async cadence (2-8h per turn, 1-3 days per round) requires
timers on the order of days, not minutes, and the tick must be far shorter than
the shortest deadline it enforces so due-ness is detected promptly.
Alternatives rejected: per-game configurable timers in v1 (config surface
without evidence anyone wants it — flexibility vs simplicity tension resolved
toward simplicity), tick-per-minute (20x the wakeups for no gain against
day-scale deadlines, and it fights the ops.cost idle target).
Cross-checked against A-001, A-002 and req~q.performance~1: the 5-minute tick
is three orders of magnitude below the 24h reminder interval and unrelated to
the 500ms interaction ack path, which is request-driven rather than scheduled;
takeover (72h) is strictly greater than the stall threshold (48h), so a game
auto-passes before it concludes its host is gone.
Consequence: none (initial requirement revisions).
Door: two-way (revisit: real cadence observed in A-002's validation differs
from 2-8h per turn by more than one order of magnitude).
Defers: none (no work moved outside the pipeline).

## D-004 | 2026-07-19 | ratified | scope: q.rules-fidelity, dom.dalmuti4.rules-digest, dom.dalmuti4.revolution, dom.dalmuti4.deck, dom.dalmuti4.trick-cycle

Decision: rulings on the Great Dalmuti clauses the vendored digest marks
[SOURCE SILENT], each added to dalmuti.md as a derived clause so conformance
tests can cite it:
  GD-025a revolution declaration window (resolving the GD-025 gap) — a
    player holding both Jesters declares immediately after the deal and
    before taxation begins; declining is final for that deal (no declaring
    after seeing tax cards).
  GD-035a Jester-only sets (resolving the GD-035 gap) — two Jesters may be
    played together as a set at nominal rank 13, consistent with the
    lone-Jester rank-13 rule, and are therefore the weakest playable set.
  GD-005a player count — the supported range is 4 to 8 players, so the
    rulebook's unspecified 9+ deck adaptation never arises; a lobby above 8
    is refused.
Driver: q.rules-fidelity's silent-oracle obstacle requires a recorded ruling
with a clause id before implementation; an implementor resolving these
silently would be choosing the oracle themselves.
Alternatives rejected: treating Jester-only sets as illegal (a special case
with no textual support), supporting 9+ players by inventing a deck adaptation
(invention presented as rules).
Consequence: none (initial requirement revisions).
Door: two-way (revisit: players report a ruling contradicts how their group has
always played, or a better-sourced edition of the rulebook surfaces).
Defers: none (no work moved outside the pipeline).

## D-005 | 2026-07-19 | ratified | scope: q.rules-fidelity, dom.dalmuti4.rules-digest, dom.dalmuti4.role-assignment, dom.dalmuti4.taxation, dom.dalmuti4.trick-cycle, dom.dalmuti4.revolution, dom.dalmuti4.round-lifecycle

Decision: rulings on the President clauses the vendored digest marks
[SOURCE SILENT], plus the one sourced conflict, each added to president.md as
a derived clause:
  PR-009a role composition (resolving the PR-009 gap) — exactly one
    President and one Scum at every count; Vice-President and Vice-Scum
    exist at 5 or more players; all remaining players are Citizens who
    exchange no cards. At 4 players the roles are President, Vice-President,
    Vice-Scum, Scum.
  PR-014a who leads subsequent hands (resolving the PR-014 source conflict)
    — the President leads, following Wikipedia; pagat records Scum-leads
    only as "some play", making it a variant rather than the baseline.
  PR-017a exchange ordering (resolving the PR-017 gap) — the Scum's required
    best cards are surrendered first, then the President chooses what to
    return; President/Scum and Vice-Scum/Vice-President exchanges resolve
    simultaneously. This mirrors the Great Dalmuti taxation order, keeping
    one implementation for both variants.
  PR-020a greater revolution (resolving the PR-020 gap) — none exists in
    President; the four-of-a-kind revolution pagat documents is the only
    revolution in this variant.
  PR-038a last-card restrictions (resolving the PR-038 gap) — none; a player
    may go out on any legal play, including a lead.
  PR-047a session terminal state (resolving the PR-047 gap) — a session ends
    when the host ends it or when the round limit chosen at lobby creation is
    reached; unlimited is the default.
Driver: same silent-oracle obstacle as D-004. PR-014a additionally resolves a
genuine source disagreement rather than a silence.
Alternatives rejected: importing Wikipedia's variant rules (no-leading-2s,
compulsory beating) into the baseline — pagat's basic game is the declared
oracle and both are recorded there as variants.
Consequence: none (initial requirement revisions).
Door: two-way (revisit: same trigger as D-004).
Defers: none (no work moved outside the pipeline).

## D-006 | 2026-07-20 | ratified | scope: dom.dalmuti4.rules-digest, q.rules-fidelity, ops.deployment

Decision: the vendored digests live at src/dalmuti4/rules/*.md as package data
and are shipped in the wheel. decomposition/rules/ is retired as a location;
there is exactly one copy, so the oracle and the runtime data cannot drift.
Driver: render_digest serves the in-chat rules command at runtime, and
req~q.rules-fidelity~1 makes the digest the binding oracle; a copy that ships
separately from the copy tests cite would let the two diverge silently.
Alternatives rejected: two copies with a byte-equality test (guards drift
rather than preventing it), reading from decomposition/ at runtime (absent
from an installed wheel, so the rules command would fail in production).
Consequence: none (no requirement meaning changed).
Door: two-way (revisit: digests need to be editable without a redeploy).
Defers: none (no work moved outside the pipeline).

## D-007 | 2026-07-19 | ratified | scope: q.rules-fidelity, dom.dalmuti4.taxation, dom.dalmuti4.role-assignment

Decision: PR-016's two-card President/Scum exchange plus the one-card
Vice-President/Vice-Scum exchange is this project's baseline President
exchange, superseding PR-015's one-card basic exchange as the implemented
rule. Recorded in president.md as derived clause PR-015a.
Driver: PR-009a and PR-017a, both ratified in D-005, presuppose Vice
exchanges — PR-009a makes Vice-President and Vice-Scum baseline roles at 5
or more players, and PR-017a specifies that President/Scum and
Vice-Scum/Vice-President exchanges resolve simultaneously and explicitly
seeks one taxation implementation shared by both variants. PR-015 as
baseline would leave those Vice roles exchanging nothing, contradicting
both clauses.
Alternatives rejected: adopting PR-015's one-card exchange as baseline,
which would require amending PR-009a (to drop Vice roles as baseline) and
PR-017a (to drop the Vice exchange it schedules) — undoing two already
ratified clauses to prefer the source's base case over its own variant
section.
Consequence: none (initial requirement revisions).
Door: two-way (revisit: PR-009a or PR-017a are themselves revisited).
Defers: none (no work moved outside the pipeline).

## D-008 | 2026-07-20 | ratified | scope: q.rules-fidelity, dom.dalmuti4.revolution

Decision: PR-018's revolution is not adopted in the implemented baseline, so
the President variant has no revolution. `detect_revolution` returns False for
Variant.PRESIDENT on every hand; revolution remains a Great-Dalmuti-only
mechanic.
Driver: PR-018's `(VARIANT)` label and its own text ("This is a pagat
variation, not a basic rule"), plus PR-020a's ruling that President has "no
escalated or taxation-cancelling revolution"; and the digests' explicit
warning against conflating the two variants' mechanics (PR-019: "this is a
*different* rule from PR-018 and the two must not be conflated"; PR-018
itself: "mechanically unrelated to The Great Dalmuti's two-Jester revolution
despite the shared name — Dalmuti's revolution cancels taxation, President's
reverses card ranking and turn direction").
Alternatives rejected: implementing PR-018 faithfully (reverse turn
direction and card ranking — a significant scope increase requiring
trick-cycle integration), and keeping the plan's hand-based
taxation-cancelling version for both variants (ships a rule the digest calls
an invention).
Consequence: none (implementation correction; no requirement meaning
changed).
Door: two-way (revisit: PR-018 is separately decided as an adopted variant
feature, with its reverse-ranking/reverse-direction mechanics implemented
against the trick cycle).
Defers: none (no work moved outside the pipeline).

## D-009 | 2026-07-20 | superseded by D-015 | scope: q.rules-fidelity, dom.dalmuti4.revolution, dom.dalmuti4.role-assignment

Decision: greater revolution (GD-024) is not implemented in this engine
iteration; a declared revolution cancels taxation but does not invert the
hierarchy.
Driver: `apply_revolution`'s signature carries no declarer identity, and
GD-024 is conditioned on the declarer being specifically the Greater Peon;
the requirement's priority is `could`.
Alternatives rejected: widening the signature to accept the declarer (ripples
into Tasks 20 and 25, which consume it), and inverting the hierarchy
unconditionally (wrong — GD-024 applies only when the Greater Peon declares).
Consequence: none (implementation correction; no requirement meaning
changed).
Door: two-way (revisit: `apply_revolution`'s signature is widened to carry
declarer identity, implementing GD-024's hierarchy inversion against the
trick cycle).
Defers: none (no work moved outside the pipeline).
Superseded: the revisit condition named above was met — a user override of
the plan's Self-Review (which had deliberately excluded this gap as Finding
9 and invited exactly this override) directed `apply_revolution`'s signature
to be widened to carry the declarer. See D-015, which implements GD-024 and
records the reopening; this entry's text stands as history — it recorded a
genuine gap, correctly, until its own named door was walked through.

## D-010 | 2026-07-20 | ratified | scope: dom.dalmuti4.standings, dom.dalmuti4.command-router, q.rules-fidelity

Decision: `update_standings` is not idempotent under replay; duplicate-round
suppression is the caller's responsibility and belongs to the command layer,
not to the standings projection.
Driver: the signature carries no round identity, so the function cannot
detect a duplicate round; a double-delivered command is a real failure mode
already observed in `lobby.start_game`, which needed a state guard for
exactly this class of bug.
Alternatives rejected: widening the signature to accept a round id (ripples
into Task 25, which consumes `update_standings`'s current signature), and
having the function store seen rounds internally (would make a pure
projection function stateful across calls).
Consequence: none (implementation correction; no requirement meaning
changed).
Door: two-way (revisit: `update_standings`'s signature is widened to carry a
round id, letting the projection itself reject a replayed round).
Defers: duplicate-round suppression, to Task 25's apply_command, which sees the full command stream and can detect a re-delivered command before it reaches the projection -> dom.dalmuti4.command-router

## D-011 | 2026-07-20 | ratified | scope: q.rules-fidelity, dom.dalmuti4.rules-digest, dom.dalmuti4.deal, ux.presentation

Decision: clause ids covering table etiquette, physical card handling, and
decorative flavor that the digests record but a chat-mediated, server-dealt
game cannot exhibit and need not enforce are cited in this decision rather
than in code; the clause-coverage gate accepts a decisions.md citation as
coverage. Specifically: GD-002 (decorative rank titles carry no mechanical
weight and are a presentation concern, not engine state); GD-009 (looking at
cards "while still being dealt" describes a physical deal in progress — this
engine deals a hand as one atomic, private operation, so there is no
in-progress state to look at); GD-010 and GD-050 (an "exposed card" is a
physical-table accident with no digital counterpart — `round.deal` either
conserves the deck exactly or raises, per req~dom.dalmuti4.deal~1, so no
misdeal state can arise for a rendering layer to adjudicate); GD-054
(explicitly flavor text with "no mechanical effect", listed by the digest
itself only so an implementer does not mistake it for state).
Driver: req~q.rules-fidelity~1 requires every clause to be accounted for; a
clause the software deliberately does not implement because it has no
digital referent is accounted for by a recorded ruling, not by silence.
Alternatives rejected: inventing a mechanical stand-in for a physical-table
concept (e.g. simulating "looking at cards mid-deal" with an artificial
delay serves no player), deleting the clauses from the digests (the digest
is the vendored oracle and is immutable).
Consequence: none (no requirement meaning changed).
Door: two-way (revisit: a listed clause becomes implementable, e.g. a
rendering surface that displays decorative rank titles).
Defers: none (no work moved outside the pipeline).
Clauses: GD-002, GD-009, GD-010, GD-050, GD-054

## D-012 | 2026-07-20 | ratified | scope: q.rules-fidelity, dom.dalmuti4.rules-digest, dom.dalmuti4.revolution, dom.dalmuti4.deck, dom.dalmuti4.trick-cycle, dom.dalmuti4.round-lifecycle

Decision: clause ids the digests themselves label OPTIONAL or VARIANT, and
which this baseline does not adopt, are recorded here rather than cited as
implemented, extending the same not-adopted-unless-ratified pattern already
used for revolution in D-008. Specifically: GD-005 (stripped decks for four
or five players — `deck.build_deck` always returns the full 80-card deck
regardless of seat count; GD-005a already fixes the supported range at 4-8
without a deck adaptation); GD-016 (First Deal Revolution — `round.begin_round`
never auto-declares a revolution; `detect_revolution` only ever inspects a
dealt hand for two Jesters, per GD-023); GD-022 (Merchant Exchange —
`taxation.resolve_schedule` only ever pairs the top/bottom hierarchy ranks
named by a variant's `taxation_schedule`; no Merchant-to-Merchant transfer
exists); GD-049 (Philanthropic Scoring — `roles.update_standings` computes
one points-per-position value per round and has no bonus-point layer for a
Dalmuti/Peon status change); PR-004 (multiple decks for large groups —
`deck.build_deck` returns exactly one 52-card deck for President); PR-013
(lowest-card-first lead — `round.begin_round`/`roles.seat_order_for_round`
always seat by hierarchy rank, never by locating a specific card); PR-022
(restrictions on leading 2s or bombs — `validation.validate_play` places no
restriction on which rank may lead); PR-028 (bombs — no play type clears a
trick outright; every play is checked by the ordinary `beats_pile` rank/count
rule); PR-031 (compulsory beating — `trick.apply_pass` permits a pass
whenever it is legal to pass at all, never conditioning it on whether the
seat holds a beating play; this is the direct opposite of PR-031 and is
GD-036/PR-029's basic-game rule instead); PR-035 (consecutive plays after
everyone passes — `trick.apply_pass`'s ended branch always reopens the trick
for a fresh lead rather than letting the winner keep playing without
leading).
Driver: req~q.rules-fidelity~1's obstacle text requires a recorded ruling for
every deviation from, or silence in, a digest clause before implementation;
an OPTIONAL/VARIANT clause this baseline skips is exactly such a deviation.
Alternatives rejected: implementing every optional/variant rule alongside
the basic game (scope increase with no ratified demand), leaving these
clauses uncited (indistinguishable from an unnoticed gap).
Consequence: none (no requirement meaning changed; these clauses were never
part of either digest's basic-game baseline).
Door: two-way (revisit: any of these variants is separately ratified as an
adopted feature).
Defers: none (no work moved outside the pipeline).
Clauses: GD-005, GD-016, GD-022, GD-049, PR-004, PR-013, PR-022, PR-028, PR-031, PR-035

## D-013 | 2026-07-20 | ratified, round-one lead amended by D-031 | scope: q.rules-fidelity, dom.dalmuti4.rules-digest, dom.dalmuti4.lobby, dom.dalmuti4.round-lifecycle, dom.dalmuti4.role-assignment

Decision: this engine does not implement GD-013's pre-game card draw for
first-session seating, GD-014's tie-break for that draw, or GD-051's
cross-referenced seating-draw ties; first-session seating is instead
assigned by lobby join order (`lobby.open_lobby`/`lobby.join`), and the
first round plays with whatever hierarchy that produces (empty, for a brand
new game). One direct consequence is a documented deviation from GD-015:
GD-015 states the first deal is "not special" specifically *because* GD-013's
draw already established a full hierarchy before any card is dealt, so
taxation still runs; this engine's first round instead has an empty
hierarchy (no draw ever ran) and `round.begin_round` skips straight to
PLAYING, skipping taxation for that one round. This same "no hierarchy yet"
shape happens to match President's own base rule directly and without
deviation — PR-012 states the first hand has no exchange and is led from
the dealer's left, with no draw involved at all. Separately, this engine
does not implement GD-006's mid-deal joining of a new player as a Merchant;
`lobby.join` only accepts new seats while the lobby is OPEN, before the
first `begin_round`.
Driver: req~q.rules-fidelity~1 requires every deviation from a digest clause
to be a recorded decision, not a silent gap; GD-013/GD-014/GD-015/GD-051 are
a rule this baseline does not implement (a physical seating draw has no
clean digital analogue at a lobby's join-then-start flow), and GD-006 is a
feature this baseline does not implement (mid-session seat changes ripple
into hand sizes and taxation math this plan does not scope).
Alternatives rejected: simulating a seating draw with a server-side RNG
(invents a mechanic with no player-facing card draw, and D-004/D-005 already
establish that inventing digest behavior is worse than a recorded decision),
running taxation in round one against an empty hierarchy (there are no top
or bottom hierarchy ranks yet to pair — `schedule_pairs` would have nothing
to pair against).
Consequence: none (implementation clarification; no requirement meaning
changed).
Door: two-way (revisit: a first-session seating draw or mid-game joining is
separately ratified as an adopted feature).
Defers: none (no work moved outside the pipeline).
Clauses: GD-006, GD-013, GD-014, GD-015, GD-051

## D-014 | 2026-07-20 | ratified | scope: q.rules-fidelity, dom.dalmuti4.standings, dom.dalmuti4.role-assignment

Decision: `update_standings` adopts GD-048's optional scoring formula for
both variants: as each player goes out, they score one point for every
player still holding cards at that moment, and the last player to go out
scores 0 — the finisher at 0-indexed `position` in an `n`-player round
scores `n - 1 - position`. This is GD-048 verbatim for Great Dalmuti, and a
legitimate scheme under PR-042 ("Any of these is a legitimate choice; none
is uniquely canonical") for President. Scoring is adopted at all — a
deliberate deviation from GD-047's "the base game has NO scoring and NO
victory condition" — because a persistent cross-session leaderboard
requires it.
Driver: the product requires a persistent cross-session leaderboard, which
cannot exist without some scoring rule; GD-048 is the digest's own optional
scoring clause and needs no invention to satisfy that requirement, unlike
the scheme it replaces.
Alternatives rejected: the prior `n - position` scheme (an off-by-one
variant of GD-048 with no textual basis in either digest, previously
justified by a docstring that misattributed PR-042's "not uniquely
canonical" latitude to GD-048, which grants none); implementing no scoring
per GD-047 (leaves the product with no leaderboard, contradicting the
cross-session leaderboard requirement).
Consequence: none (implementation correction; no requirement meaning
changed — req~dom.dalmuti4.standings~1 requires accumulating finish
positions and derived points without specifying a formula).
Door: two-way (revisit: a different scoring scheme, e.g. one of PR-042's
other recorded alternatives or GD-049's Philanthropic layer, is separately
ratified as an adopted feature).
Defers: none (no work moved outside the pipeline).

## recording a deviation

A rules-digest clause this engine does not implement as written is recorded in
exactly one of two ways, and which one is not a matter of taste:

- **Exemption** — the clause is *not implemented at all*, and a ratified
  decision says so. The clause id goes in `tests/test_gate_q_rules_fidelity.py`'s
  `EXEMPT_BY_DECISION`, keyed by the decision id that ratified it, and the gate
  skips it. GD-006, GD-013, GD-014 and GD-051 are exempt under D-013: this
  engine implements no first-session seating draw, so their tie-breaks and
  orderings have nothing to attach to.
- **Deviation citation** — the clause *is* implemented, but differently from
  the digest, and the difference is documented at the implementation. GD-015 is
  the live case: the digest has taxation running on the first deal because
  GD-013's draw already built a hierarchy. This engine runs no draw, so round
  one's hierarchy is empty and `begin_round` skips taxation for that round
  (D-013). The deviation is named at the implementation —
  `engine.round.RoundStatus`'s docstring cites D-013 — and pinned by
  `test_first_round_skips_taxation`. GD-015 is deliberately absent from
  `EXEMPT_BY_DECISION` — it is covered, not skipped, and listing it there
  would claim otherwise.

The discriminator is whether the gate can exercise the clause at all. If it
can, cite the deviation at the implementation; if it cannot, exempt it and name
the decision. A third case — a clause partially implemented, where the gate
exercises some of it — does not exist here yet. When it appears, it takes a
third mechanism rather than being forced into either of these two, because both
of the above are all-or-nothing by construction: `EXEMPT_BY_DECISION` skips the
whole clause and a deviation citation claims the whole clause is covered.

## D-015 | 2026-07-29 | ratified | scope: q.rules-fidelity, dom.dalmuti4.revolution, dom.dalmuti4.role-assignment

Decision: implement GD-024's greater revolution. `apply_revolution` is
widened to `apply_revolution(status, declarer_id)`, a required (not
optional/defaulted) parameter. When `status.variant` is
`Variant.GREAT_DALMUTI`, `status.hierarchy` is non-empty, and `declarer_id`
equals its last entry (the Greater Peon), `hierarchy` is replaced by
`tuple(reversed(hierarchy))`, reversing the entire social order for the deal
— the former Greater Peon becomes `hierarchy[0]`, the new Greater Dalmuti,
who leads the first trick (GD-026: "After a greater revolution, this is the
player who was the Greater Peon before the reversal"; `RoundStatus` carries
no separate leader field, so the reversed head is that answer). Any other
qualifying declarer, or any declarer at all for `Variant.PRESIDENT`, still
cancels taxation (GD-023) without touching `hierarchy`. Round one's empty
hierarchy (D-013) can never satisfy the Greater-Peon condition, so a greater
revolution cannot fire there, and `hierarchy` is never fabricated.
Great-Dalmuti-only by construction: the function checks
`status.variant is Variant.GREAT_DALMUTI` directly, so D-008 is enforced by
`apply_revolution` itself rather than resting solely on the convention that
callers gate on `detect_revolution` first.
Driver: this is a user-directed reopening of D-009 through its own stated
door. The plan's Self-Review deliberately excluded this gap (Finding 9) and
invited the user to override it; the user overrode, meeting D-009's own
named revisit condition ("`apply_revolution`'s signature is widened to
carry the declarer"). Re-answers rfi.md R-003.
Alternatives rejected: an optional `declarer_id` parameter defaulting to
`None` (silently reproduces D-009's non-greater behaviour for any caller
that forgets to pass it — precisely the class of defect this remediation
branch exists to eliminate); inverting `hierarchy` whenever any qualifying
Jester-holder declares, not just the Greater Peon (wrong — GD-024 fires
only for the Greater Peon specifically, the same rejection D-009 already
recorded and still correct).
Consequence: none (implementation addition; no requirement meaning
changed — req~dom.dalmuti4.revolution~1 already required applying "the
digest's consequence... inverting the hierarchy where the digest says so").
The two downstream consumers D-009 named as the cost of this widening
("ripples into Tasks 20 and 25") were both updated in the same change:
`tests/test_gate_dom_revolution.py` and `tests/test_e2e_revolution.py` now
pass `declarer_id=` at every `apply_revolution` call site. There is no
remaining caller on the old arity — the parameter is required rather than
defaulted precisely so that a missed one is an error, not a silent revert to
D-009's behaviour.
Door: two-way (revisit: a caller is found where `declarer_id` cannot be
determined at the call site, or GD-024's leader determination is found to
need a field `RoundStatus` does not carry).
Defers: none (no work moved outside the pipeline).
Supersedes D-009: D-009's text is retained in place as history — it
recorded a genuine gap, correctly, until its own named revisit condition
was met.

## D-016 | 2026-07-29 | ratified, clause (c) amended by D-023 | scope: dom.dalmuti4.stall-handling, dom.dalmuti4.scheduler, dom.dalmuti4.revolution, dom.dalmuti4.taxation

Decision: an unanswered GD-025a declaration window is resolved by the stall
handler as a DECLINE, applied by routing the ordinary `decline_revolution`
verb as the holder. Three contract amendments make that reachable:
(a) `pacing.Deadline.awaiting_seat` means "the seat the game is waiting on",
not the narrower "the seat whose turn it is" — for a round paused at the
window that is the seat owed the declaration, since such a round has no
current seat at all. `commands.route` correspondingly writes a deadline when
the committed state is active and its window is open, not only when
`current_seat is not None`.
(b) `pacing.classify_due_action` returns a new `AutoAction.DECLINE_REVOLUTION`
when the window is open, tested BEFORE the trick-state branches: a paused
round still carries `trick_state == "trick_open"` from the deal, so the trick
branches would read it as a stalled lead and escalate to the host — which
unsets `host_seat` and clears the deadline, after which nothing could resolve
the window at all.
(c) `classify_due_action` no longer returns `AutoAction.TAXATION_DEFAULT`. It
branched on `state["round_state"] == "taxation"`; nothing in `src/` has ever
written a `round_state` key, and nothing can, because taxation in this build
is headless — `engine_game.settle_taxation` runs the whole exchange inside
the committing transaction, so no committed state ever awaits a taxation
choice for a deadline to fire against. The enum member is retained: it names
a real default that `taxation.await_returns` genuinely applies, just not one
the scheduler is ever the agent of.
Driver: GD-025a requires the window (declare after the deal, before taxation;
declining is final), and the wiring that created it left `current_seat` None,
so `route` wrote no deadline, so no tick ever fired and an unanswered window
waited forever. req~dom.dalmuti4.stall-handling~1's "never leave the round
blocked" is unmet without this.
Alternatives rejected: auto-DECLARING (GD-023 says a qualifying player "may,
but is not required to" call a revolution, so declaring is the optional act
and taking it for a player is exactly what this saga's "never play cards of
the player's choosing" rule forbids in spirit — declining is the rule's own
default and takes no discretion); a second `Deadline` field naming why a seat
is awaited (a persisted-schema migration for information every consumer
derives from the state it already loads); having the scheduler write
`revolution` and `hands` directly (a privileged back door — the routed verb is
what makes the auto-action pass the same authorization and the same
window/holder checks a human click passes, and what makes a misaddressed
deadline produce a refusal instead of a deal settled on the wrong player's
behalf); making the `round_state` branch reachable by introducing an
interactive taxation phase (a behaviour change, and contrary to
`settle_taxation`'s documented headless design).
Consequence: amends the ratified postcondition of `classify_due_action` and
the ratified precondition of `auto_action_command`, both enumerations that
were exhaustive and are no longer; amends this saga's **classify** step in
02_logic.md, whose "default taxation selection when an exchange is awaited"
described the branch (c) removes.
REQUIREMENT TEXT DOES CHANGE, in req~dom.dalmuti4.stall-handling~1, and an
earlier draft of this entry wrongly said it did not. The "least destructive
documented action ... announce it publicly ... never play cards of the
player's choosing" framing does accommodate all of this unchanged — but two
narrower clauses did not, and both are amended:

- its Obstacles said auto-action "is limited to passing and to taxation
    defaults". That is an EXHAUSTIVE scope statement, and a third auto-action
    now exists, so the code exceeded the stated limit. The enumeration now
    includes declining, with GD-023's justification and the reason a decline
    is recoverable (it costs the player only a revolution they never asked
    for; the next deal is unaffected). Its "If an auto-action would be a
    discretionary card play" conditional is widened to cover taking a
    rules-OPTIONAL action too, which is the actual rule that forbids
    auto-declaring — the old wording forbade only card plays and would not
    have caught it.
- its body enumerated "applying the digest's default selection during
    taxation" as a stall action, which branch (c) establishes the stall
    handler is never the agent of. The body now names the taxation default as
    a real default applied by req~dom.dalmuti4.taxation~1's own await-returns
    step, not by this one.
Its Acceptance line also gains the decline/never-declare assertion, which
`tests/test_dispatch_revolution.py` already carries.
Recording it this way rather than silently: a ratified requirement whose
stated limit the code exceeds, filed under a decision claiming nothing
changed, is exactly the defect class this branch exists to catch.
Announcement: the auto-decline IS announced publicly, satisfying this saga's
**announce** step, and never names the holder — who holds both Jesters stays
hidden information (req~q.security~1). The text has two shapes by outcome:
the headless settle names the new leader (already public — the board's own
"Turn:" line); the `taxation-choice` outcome (D-023) seats no leader, so its
text names nobody at all — no leader exists yet, and naming any seat risks
naming the holder. A HUMAN
decline stays silent, so the announcement is emitted by the scheduler rather
than by `route`: it reports that the SYSTEM acted, which is the only new fact.
Publishing it leaks nothing the channel could not already see, because the
board renders `Turn: nobody` for the whole pause.
Door: two-way (revisit: an interactive taxation phase is separately ratified,
which would make a `round_state`-style awaiting-taxation state real and bring
branch (c) back; or a persisted deadline is found to need to distinguish WHY a
seat is awaited, which (a) deliberately does not).
Defers: none (no work moved outside the pipeline).

## D-017 | 2026-07-30 | ratified | scope: q.rules-fidelity, dom.dalmuti4.rules-digest, dom.dalmuti4.deal, dom.dalmuti4.round-lifecycle, dom.dalmuti4.role-assignment

Decision: the deal starts at the Greater Dalmuti's seat. `round.deal`'s
dealt index i goes to the seat at hierarchy position i — the order
`roles.seat_order_for_round` computes — rather than to join-order seat i,
which is what `game.deal_next_round` did until now. Round one has no
hierarchy at all (D-013), so there is no Greater Dalmuti for the clause to
name; that case falls back EXPLICITLY to join order, through the same
`game._deal_seat_order` helper, which is handed the empty hierarchy rather
than bypassed. `seat_order_for_round(())` returns `()`, so the helper's
"then every seat the hierarchy does not name, in join order" tail is what
makes the fallback total: it always returns a permutation of the seats, and
therefore can never drop or duplicate a hand however partial the hierarchy
is. GD-023's declaration window is remapped with the hands, naming the seat
that holds both Jesters rather than the dealt position.
Driver: GD-007 states "Dealing starts with the Greater Dalmuti and proceeds
clockwise, one card at a time, until the deck runs out." Only the second
half held. Because GD-008 deals the whole deck and 80 is indivisible by most
player counts, the starting seat is OBSERVABLE, not cosmetic: it decides who
receives the surplus card. Affected seat counts are 6 and 7 in Great Dalmuti
(80 = 13*6 + 2, 11*7 + 3) and 5, 6 and 7 in President; 4 and 8 divide the
deck evenly and were never affected. `round.deal`'s own docstring already
named this as a caller precondition — "once the caller has seated players in
hierarchy order via `roles.seat_order_for_round`" — and the only caller had
never met it, so this closes a gap between two ratified contracts rather
than changing either one's meaning.
Alternatives rejected: ratifying the deviation as a recorded decision (the
project owner chose to fix the code; the deviation has no rules-fidelity
justification, since the surplus card is a real advantage GD-008 deliberately
distributes unfairly BY RANK — "life isn't fair" is the clause's own reason,
and handing the surplus to whoever happened to join first substitutes a
different unfairness for the digest's); physically renumbering seats into
hierarchy order at the round boundary (PR-011 rules that re-seating by rank
is cosmetic and D-011's `seats` map is join order by construction — every
consumer keys hands, hierarchy and standings off the original seat index,
and renumbering would break all of them); doing this inside `round.deal`
(it takes a seat COUNT, not a seat order, and giving it one would push the
round-one fallback down into a function that has no way to know a hierarchy
is absent by design rather than by mistake).
Consequence: PRODUCTION BEHAVIOUR CHANGES — this is the only behaviour
change on this branch. Which seat holds which cards after a deal differs at
uneven seat counts. No requirement text changes: req~dom.dalmuti4.deal~1's
partition, balance and injected-randomness postconditions are all preserved
(the mapping is a permutation), and this satisfies a clause that was
previously unsatisfied rather than restating one. 02_logic.md's three
`dealing | begin_round` rows and its `dom.dalmuti4.deal` invariant are
amended to state the starting seat, which they did not previously fix in
either direction.
Two existing fixtures encoded the old mapping and were corrected:
`tests/test_advance_to_next_round.py` reconstructed the pre-tax hands keyed
by join-order seat, so it compared the exchange against the wrong hands; and
`tests/test_dispatch_revolution.py`'s pinned seed now determines the Jester
holder's RANK rather than its seat, so the greater- and ordinary-revolution
scenarios need one seed each. Neither assertion was loosened.
`tests/test_conformance_round.py`'s GD-007 test previously conceded this
non-conformance in its own docstring while the gate reported the clause
satisfied; the concession is replaced by a test that pins the mapping, and
`test_pr011` is strengthened from the key SET (satisfied by any keying
scheme, per FINAL-conformance.md M-2) to the mapping itself.
Door: two-way (revisit: a first-session seating draw is separately ratified
per D-013's own door, which would give round one a real hierarchy and remove
the fallback branch's only reachable case).
Defers: none (no work moved outside the pipeline).
Clauses: GD-007, GD-008, PR-006

## D-018 | 2026-07-30 | ratified | scope: q.rules-fidelity, dom.dalmuti4.rules-digest, dom.dalmuti4.deck, dom.dalmuti4.trick-cycle

Decision: GD-034's final sentence — "but nothing can be played on it except a
pass, since no rank is worse than 13" — is an ERROR in the vendored digest, and
the engine's contrary behaviour is correct: a lone Jester on the table is beaten
by any matching-count single of a numbered rank. The clause's first two
sentences are ratified as written and are what the engine implements.
Driver: the sentence contradicts its own clause. GD-034's second sentence states
a single Jester "is a one-card set of rank 13, which loses to every other single
card in the deck". GD-029 requires a following play to be "the same number of
cards ... at a strictly better (lower) rank, or pass", and every numbered rank
(1-12) is better than 13. A card that "loses to every other single card in the
deck" is therefore beaten by every other single card WHEN LED, which is exactly
what the final sentence denies. The error is a direction confusion: the digest's
author read "no rank is worse than 13" as "nothing can follow it", when in this
game's inverted ordering it means the opposite — everything can follow it. The
clause is self-refuting, so no external source is needed to settle it. GD-003
settles it a second time from outside the clause: a lone Jester "counts as a card
of rank 13 — that is, strictly worse than a Peasant (12), and therefore the
weakest card in the deck", quoting the rulebook directly. The weakest card in the
deck cannot also be an unbeatable lead.
Alternatives rejected: implementing the final sentence literally (it would make
a lone Jester an unbeatable lead — effectively the STRONGEST card in the deck
when led — directly inverting GD-003 and handing the deck's two worst cards a
guaranteed trick win, which no reading of the rules supports); annotating the
vendored digest inline at `src/dalmuti4/rules/dalmuti.md` (the project owner
chose the decisions.md-only option: the digest is a vendored source and stays
byte-identical to what was vendored, so a re-vendor can be diffed cleanly);
raising it as an RFI (the contradiction is internal to the clause and resolvable
from the clause plus GD-029, so there is no open question to defer).
Consequence: none. The engine already behaves this way and no code, requirement
or contract changes. `deck.beats` returns True for every numbered rank against
`JESTER_RANK` and False in the reverse direction, pinned by
`tests/test_conformance_deck.py::test_lone_jester_is_the_weakest_single`, whose
docstring carried this ruling before this entry existed — this decision moves
the ruling to where every other ruling of its weight lives, and the docstring is
now the ruling's test, not its only record. Consistent with GD-035a, the derived
clause D-004 already ratified: it reads a two-Jester set as "the weakest playable
two-card set ... beaten by any two-card set of a numbered rank" and cites
"GD-034's lone-Jester rank-13 rule" as its own basis — i.e. the digest already
applies at count 2 the ordering this entry ratifies at count 1, which is further
evidence the count-1 final sentence is the outlier rather than the rule.
Door: two-way (revisit: a corrected upstream digest is vendored, at which point
this entry is either confirmed by the new text or reopened against it).
Defers: none (no work moved outside the pipeline).
Clauses: GD-034, GD-029, GD-003, GD-035a

## D-019 | 2026-08-04 | ratified | scope: dom.dalmuti4.lobby, dom.dalmuti4.round-lifecycle, dom.dalmuti4.command-router, q.rules-fidelity

Decision: supersedes PR-047a's "Unlimited is the default". A `create` that
names no round limit gets `DEFAULT_ROUND_LIMIT` (4), not an unbounded game.
PR-047a's other half — that the limit is "chosen at lobby creation" — is
ratified as written and is now actually reachable: both adapters parse
`create <variant> <rounds>` and pass it through as `args["round_limit"]`, and
`/dalmuti help` documents it.
Driver: an unlimited game never terminates, and termination is load-bearing for
two things beyond taste. Standings render only on a game reaching `complete`,
so an unlimited game accumulates rounds a player can never see totalled; and
the partial unique index `one_live_game_per_channel` means a live game holds
the channel's ONE game slot, so an unlimited game that everyone abandoned locks
its channel until a human cancels. `route()`'s multi-round loop advances until
`round_number >= round_limit`, so "unlimited" is not a longer game — it is a
game with no defined end state for the code below that loop to reach.
Four is deliberately small and fixed, independent of the eventual seat count
(unknown when the creator opens the lobby alone): enough rounds to rotate roles
and accumulate standings, few enough to reach a winner promptly. An explicit
larger value is honoured verbatim.
Alternatives rejected: passing `round_limit=None` for unlimited, which is what
the external review proposed — `route()` still floors a None limit at
`DEFAULT_ROUND_LIMIT`, so the option would be a lie at the parser and true
unlimited would mean deleting a passing assertion that the game terminates,
not adding behaviour; making the default depend on seat count (the seat count
is not known at `create`, which is the only place the limit is settled);
leaving the argument undocumented and unreachable while route() parsed it
anyway (the state this entry ends — an argument implemented at one end of the
wire and silently dropped at the other).
Consequence: `create president 10` now produces a 10-round game where it
previously produced a 4-round one, silently. No requirement text changes;
PR-047a's default clause is superseded here rather than edited in the vendored
digest, matching D-018's precedent that a vendored source stays byte-identical
so a re-vendor can be diffed cleanly. `tests/test_gate_dom_rules_digest.py`
pins the clause COUNT at 10, not the text, so this entry adds no clause.
Door: two-way (revisit: standings gain a mid-game rendering and the channel's
one-game slot gains an expiry, at which point an unbounded game has no
remaining cost and the default can be reopened).
Defers: none (no work moved outside the pipeline).
Clauses: PR-047a

## D-020 | 2026-08-04 | ratified | scope: dom.dalmuti4.adapter-mattermost, ux.presentation, q.reliability

Decision: a Mattermost PRIVATE intent is delivered as a DIRECT MESSAGE first,
falling back to an ephemeral post only when the DM is refused. This inverts the
previous order and supersedes its stated rationale — that an ephemeral post
"leaves no residue in a player's message history" and was therefore the better
surface wherever the permission existed.
Driver: an ephemeral post is never written to the posts table. Mattermost
pushes it over the recipient's websocket, and it exists only in that client's
memory. A player who reloads, switches device, or is simply logged out when it
arrives therefore LOSES their turn prompt — and with it their hand and their
buttons. The only healing paths are the 24h reminder or somebody else's next
commit, which is a whole turn cycle of a game sitting on a player who cannot
see what they are being asked. For a turn-based game whose prompt IS the
interface, tidy message history does not buy that.
Verified against the live server rather than inferred: posting an ephemeral to
`mattermost.example.com` returns 201 with a real post id, and the channel's
`/posts` listing does not contain it. The same probe confirmed the deployment's
bot holds `system_admin`, which is why the ephemeral endpoint had been
succeeding there and the DM branch was dead code in production.
Alternatives rejected: removing `system_admin` from the bot so the ephemeral
endpoint 403s and the existing fallback fires (this expresses a preference by
BREAKING the preferred path — the ordering is the thing that was wrong, not the
role, and a bot that legitimately needs admin for something else would silently
re-acquire the defect); a config switch selecting the private surface (nothing
asked for two behaviours, and the repo's YAGNI discipline applies — the right
answer here is one behaviour, not a knob); dropping the ephemeral path entirely
(a server policy can restrict direct messages, so the fallback is real; and
both surfaces are PRIVATE, so falling back between them never risks the
public-downgrade req~q.security~1 forbids).
Consequence: every private surface — turn prompt, hand, rules digest — now
arrives as a persistent DM the player can scroll back to on any device. Three
ordering assertions in `tests/test_gate_dom_adapter_mattermost.py` invert with
the behaviour they pin; each remains exact, and the fallback DIRECTION is still
covered, by a new test driving a server that refuses `channels/direct`. This
also makes `pacing.record_delivery_failure`'s ratified degradation (D-009-style
reasoning recorded at that function) materially less load-bearing: a lost
prompt was the common case under ephemeral and is now the rare one.
Not changed here: a DM gives every private post a real, updatable `message_ref`,
so a turn prompt could be edited in place rather than posting one per turn. That
is a genuine follow-up, not part of this decision.
Door: two-way (revisit: Mattermost gains a persistent ephemeral, or a
deployment reports DM volume as the dominant complaint).
Defers: prompt-update-in-place — a DM carries a real, updatable message_ref, so a turn prompt could be edited in place instead of posting one per turn; the adapter that would call the update endpoint owns that work -> dom.dalmuti4.adapter-mattermost
Clauses: none (delivery-surface decision, no rules clause implicated)

## D-021 | 2026-08-05 | ratified | scope: sec.authn, dom.dalmuti4.adapter-mattermost, dom.dalmuti4.repository

Decision: a Mattermost interactive action's `context` is a SCOPED CAPABILITY, not a bearer token.
The signature (scheme `mmv3`) covers seven fields: `action`, `value`, `action_id`, `recipient_id`,
`ch` (the game channel), `v` (the game version) and `g` (the game id). Everything the resulting
`GameCommand` derives from is signed; the callback envelope is consulted for exactly one thing, the
presser's `user_id`, which must match the signed recipient. The action idempotency key is
`(action_id, g, recipient_id, v)` — signed fields only.
Driver: a Mattermost action callback carries NO token, so whatever the signature does not cover is
attacker-supplied. Two independent external reviewers (Codex gpt-5.6-sol with repo access, Gemini
3.1-pro) both returned APPROVE WITH CHANGES and both led with the same finding: the key was derived
from `post_id`, which is unsigned, so one captured context replayed with a mutated `post_id` minted a
fresh key every time and bypassed the receipt check.
Alternatives rejected:

- Signing `post_id` (Gemini's stated fix): UNIMPLEMENTABLE. The button is signed inside the payload
   that CREATES the post, so `post_id` does not exist at signing time.
- Wall-clock expiry (`exp`) on the capability: needs clock handling and an arbitrary TTL, while the
   game version is the exact fact that makes a prompt stale — and it yields a better player-facing
   message ("the table has moved on") than a rules refusal. Realized instead as
   `GameCommand.expected_version`, refused in `route()`.
- A stateful one-time token table: strong one-time semantics, but adds a table, cleanup and a DB
   round trip to a verification path that currently survives a Postgres outage.
- Post-provenance lookup via the Mattermost API on each callback: stronger, but adds latency and
   makes every click fail during Mattermost degradation.
- A separately derived signing key: real hygiene, but key rotation is not otherwise addressed here
   and a half-measure would give false comfort.
- Signing the workspace: the adapter does not know one at render time (`MattermostCredentials`
   carries none, and a server hosts many teams). `workspace_id` was DELETED from the action path
   instead — the rate limiter falls back to the signed channel and self-install is correctly skipped,
   since an action targets a game that already exists.
Consequence: keying on `g` was NOT in the original plan and was added after review. The plan's first
key, `(action_id, ch, recipient_id, v)`, collided across two SEQUENTIAL games in one channel: a
rematch restarts at version 1, `_button_id("pass","")` is the constant "pass", `event_receipts` is
keyed `(platform, event_id)` with `game_id` stored but never looked up, and receipts are never pruned.
The second game's presses would have been swallowed as replays — success ack, no turn applied, no
audit row — in ordinary play with no attacker. That is worse than the replay hole being closed, and
it was caught by review, not by the plan's author.
Also ratified here: public actionable intents are refused at RENDER (`_actions_to_attachments`
raises), because verification now accepts exactly one recipient form and a public button could never
be pressed; NUL is rejected in every signed field, since the signing base is NUL-joined; and
`ACTION_SIGNATURE_VERSION` stays `mmv3` across this branch because mmv3 had not shipped when its
field set was being assembled — the constant's "bump on any field-set change" rule applies between
releases, not within one.
Verified live: a full 2-round game, 586 button presses through Mattermost's own
`POST /posts/{post_id}/actions/{action_id}`, 583 accepted and 492 plays committed. The three refusals
were pre-mmv3 buttons from earlier games, correctly rejected — which is the deployment note below,
observed rather than predicted.
Door: two-way (revisit: a capability needs revocation, or per-workspace OAuth replaces the single
shared webhook token, at which point key derivation and rotation should be reconsidered together).
Defers: none.
Clauses: none (authentication mechanism; no rules clause implicated)

Deployment note for any future signed-field change: every outstanding button stops verifying, and
D-020 delivers prompts as persistent DMs, so dead buttons remain visible in players' history. Cancel
or complete live games before deploying. With real players the correct sequence is: deploy a verifier
accepting both the old and new scheme, start emitting the new one, reissue active turn prompts, then
retire the old verifier after a defined window.

---

## D-022 — Auto-pass a seat with no legal play, and give it a play log to sit on

Status: accepted. Supersedes nothing.

**Decision.** A seat with no legal reply is passed automatically. Every play and pass is recorded
durably, and a player's private turn prompt now opens with what happened since they last acted.

**Boundary, and it is the whole decision.** The digest permits passing at any time, *including while
holding a legal play*, so passing is normally a real strategic choice. It stops being one in exactly
one case: `enumerate_legal_plays` returns empty. Auto-pass fires there and nowhere else. If a seat
holds even one legal play, it is still asked. Measured motivation: in a 6-player game, 99 of 147
button presses were passes, and in async chat each one can cost hours.

**Cost, stated plainly.** This leaks information the physical game does not. A pass at a real table is
ambiguous between "couldn't" and "chose not to"; an instant automatic one proves the seat held no
legal play. Async play muddies that — a human pass may also arrive instantly — but does not erase it.
The judgement is that the pacing win exceeds the leak for most tables, and that tables which disagree
should not have to accept it.

**`manual_pass` is per GAME, not per deployment.** `/dalmuti create great-dalmuti 4 manual-pass` keeps
every pass a deliberate click for that table. Same shape as the round limit: a property of a table,
chosen by whoever opens it, not an operator setting imposed on every game in the install.

**The summary shipped FIRST, deliberately.** Auto-pass without it makes the game faster and less
legible at the same time — seats move without the player seeing why. The play log existed as dead
code (`append_play` had no caller); it was revived and moved INSIDE the committing transaction, so a
play and the state it produced can never disagree.

**Four defects were fixed after the first implementation, and they are worth recording because three
of them passed every test.**

1. The synthetic auto-pass inherited `expected_version` from the triggering command. Every button
   press carries one, and the router refuses a command whose claim no longer matches the freshly
   loaded record — which it never does, because the triggering turn just advanced it. Auto-pass was
   refused as `stale_capability` on its first iteration and did **nothing in production**, while
   every test passed, because a test-constructed command carries no version claim. Measured: a
   versioned command committed `[1]` where a bare one committed `[1, 2, 3]`.
2. The loop recursed through the router, which re-runs the same loop, so the seat-count bound applied
   per level and nothing bounded the depth. It raised `RecursionError` against a store whose commit
   does not advance — under a comment asserting it could not spin. One loop now drives a request, and
   a version-advance check stops it the moment progress stops.
3. The test meant to prove where the cascade STOPS led a lone rank 1 and claimed the next seat could
   answer it. Low is strong and the comparison is strict, so rank 1 does not beat rank 1: that seat
   was forced too. Asserting only "at least three commits", it passed while proving nothing.
4. An auto-pass advanced the passed seat's own summary watermark — to the auto-pass's own sequence —
   so the next prompt began *after* it. The one player who needed to know they had been skipped was
   the only one never told, which hollowed out the summary that justifies auto-pass in the first
   place. The watermark now tracks VOLUNTARY action only.

**Deliberately not done.** The nested dispatches' views are discarded, so the CHANNEL is never told
which seats were skipped; only the play log records it. `notify_auto_passed` says the seat "has not
acted in time", which would be false here, and inventing a public per-skip announcement would make
a fast trick noisier than the manual one it replaced. The awaited player still learns of every skip
through their own summary.

Door: two-way (revisit: if players report that silent skipping reads as a bug, the channel-side
announcement is the first thing to add).
Defers: none.
Clauses: GD-036 (a player may pass at any time) bounds when auto-pass may fire.

---

## D-023 — Interactive taxation for the high roles, opt-in

Status: accepted. Amends D-016 clause (c): the headless-exchange ratification —
"no committed state ever awaits a taxation choice" and "`classify_due_action`
[never returns] `AutoAction.TAXATION_DEFAULT`" — holds only for games created
WITHOUT `taxation-choice`. An opted-in game persists an open `taxation_window`,
`classify_due_action` classifies it past the stall threshold, and the scheduler
applies the digest default by direct commit. Supersedes nothing else.

**Decision.** A table may open a game with `taxation-choice`. In such a game the round PAUSES after
the deal and each high-role seat picks, one card per press, which cards it sends down. Every game
without the flag settles automatically exactly as before.

**Only the high roles choose, and that is the rule rather than a shortcut.** GD-018 is explicit that
the asymmetry is deliberate — the Peon must give their BEST cards, the Dalmuti gives ANY — so an
implementation that let the Peon choose which cards to surrender would be *wrong*. The Peon's
surrender stays forced and automatic. What was defaulted away was the high side's free choice, and
that is what this restores.

**The engine was already built for it.** `taxation.await_returns` has always taken a `chosen` map,
validated each seat's count, and recorded `defaulted_seats` "so a caller can announce the default
without blocking the round". `settle_taxation` simply called it with `chosen={}`. This wires an
existing saga to a surface rather than inventing a mechanism.

**The pause reuses GD-025a's shape.** `advance_to_next_round` already deals, checks the revolution
window, and returns without settling when a choice is owed. Taxation is the second such window, not
a parallel mechanism. Nothing is escrowed while it is open: picks accumulate separately, so a
half-made choice is never a half-applied exchange and a seat that stops halfway leaves every hand
exactly as dealt.

**OPT-IN, and this is a deliberate departure from the plan, which made it unconditional.** Default-on
is the higher-fidelity reading of GD-018. But making it unconditional turned 30 gates red — including
security and conformance gates that build a round through `advance_to_next_round` and reasonably
expect a playable seat back. Those tests assert today's contract correctly. Shipping a brand-new
pausing state machine as the default for every game, where a bug means a round hangs forever, is not
the risk to take into a launch. Tables ask for it, it gets proven in real play, and the default flips
afterwards. **That flip is the intended end state, not an open question.**

**One card per press, weakest first.** The Greater Dalmuti owes 2 from a 13-card hand, so enumerating
every legal PAIR is a combinatorial explosion where enumerating distinct ranks is at most twelve, and
it reuses the rank-picker interaction the turn prompt already uses. The buttons offer the WEAKEST
ranks first: low is strong here, so a seat sending cards down almost always sends its worst, and
putting the lowest ranks under the easiest click would bury the cards a player wants behind the ones
they are trying to keep. `/dalmuti tax <rank>` reaches anything the five buttons cannot show.

**The stall deadline shipped in the same change as the pause, on purpose.** `AutoAction.TAXATION_DEFAULT`
existed from the day the enum was written and its own docstring recorded it as unreachable, because
taxation ran headless. A pause without a deadline is a new way for one absent player to block the
table indefinitely, so the window and its rescue landed together. It is classified ABOVE the
null-seat guard because several seats owe a return and no single one is "the" awaited seat — below
that guard the branch would have been unreachable for exactly the state it exists to rescue, which is
the same shape of bug the lobby branch beside it records having had twice.

**Announcing the exchange shipped first and stands alone.** Nothing in `src/` announced taxation at
all: a player's hand changed between rounds and they were never told what left or arrived. That is a
plain defect for every table, including one that never opts into choosing, and it was fixed
independently. It is recorded from the saga's own escrow rather than by diffing hands before and
after — a diff cannot distinguish "traded identical cards" from "did not trade", and a Greater
Dalmuti choosing its two lowest ranks was observed receiving exactly those ranks back.

Door: two-way (revisit: flip the default to on once real tables have played it, which is the
intended end state).
Defers: the default flip.
Clauses: GD-017 (taxation is mandatory, not declinable), GD-018 (the asymmetry — Peon gives best,
Dalmuti gives any), GD-019 (neutral middle roles exchange nothing), GD-025a (the pause pattern).

---

## D-024 — There is no second, longer host-takeover clock; D-003's 72h clause is withdrawn

Status: accepted. Amends D-003.

**Decision.** Host controls in a started game become claimable when the table's stalled LEAD crosses
the stall threshold (48h) — the escalation `02_logic.md` row 22 has always ratified — and at no other
time. D-003's separate "host inactivity threshold 72h for host-control takeover in a started game"
clause, and the ordering rationale derived from it ("takeover is strictly greater than the stall
threshold"), are withdrawn. The 7-day open-lobby expiry and every other D-003 timer stand.

**Why the clause and not the code.** The 72h row was never implemented: no host-activity clock exists
to measure it against, `HOST_TAKEOVER_HOURS` was parsed, validated, and read by nothing, and the only
deadline an active game ever carries is `stall_due_at`. The corpus was internally contradictory —
`02_logic.md` row 22 and req~dom.dalmuti4.stall-handling~1 ratify escalate-at-stall-threshold, while
D-003 and the lobby table's old row 124 promised a longer clock nobody kept — and the tests pin the
implemented behaviour. Two external review rounds filed the contradiction (codex v1 P1, kimi K-02 and
V2-06). The code's semantics are also the better rule: a lead that cannot be auto-played is the one
place the table needs a human hand, and it is the TABLE's stall that proves one is needed — a host
who is present but not the stalled seat loses nothing, because claim_host merely reopens controls any
seated player (host included) may take.

**What escalation means, precisely.** At the stall threshold a seat mid-trick is auto-passed unless
the table has `manual_pass` enabled. A manual-pass table delivers any remaining reminder and leaves
the turn pending for the player's deliberate click; it does not make host controls claimable. A
stalled lead unsets `host_seat` so any seated player may claim the controls. After that escalation the
deadline is cleared and a human resolves the lead. The dead `HOST_TAKEOVER_HOURS` variable is absent
rather than promising a threshold the system does not honour (README, "Pacing" section).

Door: two-way (revisit: implement a genuine host-activity clock if real tables show the stall
escalation firing on hosts who were actively present — that clock would need host-activity tracking,
which does not exist).
Defers: none.
Clauses: none (pacing policy, not a digest ruling).

---

## D-025 — 2026-08-17 — Live-game identity is channel-scoped, ratified against platform-unique channel ids

Status: accepted. Supersedes nothing.

**Decision.** A live game is identified by its `channel_id` alone: the partial unique index
`one_live_game_per_channel` and `Repository.load_by_channel` both key on the bare channel id, with no
installation or workspace qualifier. This is ratified as correct FOR THE DEPLOYMENT SHAPES THIS BUILD
SUPPORTS, and the assumption it rests on is recorded here so a future multi-workspace change cannot
arm the latent collision unknowingly.

**The assumption.** Both platforms' channel ids are server-authoritative and unique beyond any one
workspace: Slack channel ids are globally unique, and Mattermost ids are unique per server. A
deployment holds one Slack app (one signing secret, one bot token) and one `MATTERMOST_URL`, so
within a deployment no two channels can share an id and a channel id resolves to at most one
installation. No caller can influence either id — they are read from verified platform payloads
(Slack's signed body; Mattermost's signed `ch` context field).

**What would break it.** Supporting several Mattermost SERVERS in one deployment, or any platform
whose channel ids are client-influenced or workspace-scoped. The `installations` table and the lazy
self-install exist to support multiple workspaces of one platform, which the assumption tolerates —
one Slack workspace's `C…` id never collides with another's — but a second Mattermost server is a
different credential set and a different id namespace, and would require scoping live-game identity
by installation end to end (index on `(installation_id, channel_id)`, lookups keyed by both) BEFORE
launch. Filed by three of four external reviewers (codex v2 #1, glm v2 #5, kimi V2-08, qwen v2 #5);
all four rate it unreachable in the supported shapes, and this record is the resolution the majority
proposed.

Door: two-way (revisit: the moment a second same-platform credential set is configured).
Defers: installation-scoped identity, until a deployment shape needs it.
Clauses: none.

---

## D-026 — 2026-08-17 — Slack buttons carry no freshness claim; the weaker staleness guarantee is accepted

Status: accepted. Supersedes nothing.

**Decision.** Slack interaction commands carry `expected_version=None` and `game_id=""`: neither the
router's stale-capability guard nor its game-mismatch guard can fire for a Slack button, and this is
accepted for now rather than fixed. Mattermost buttons carry both signed claims (mmv3's `v` and `g`),
because D-020 made its prompts persistent DMs that outlive their turn by design; Slack prompts are
ephemeral messages that vanish on reload, so its stale-button window is real but structurally narrow.

**What the acceptance costs.** A Slack ephemeral button that survives (the client keeps it until
reload) can apply a stale intent to whatever live state its channel holds, subject to every check
that still stands: Slack's whole-body v0 signature binds the actor, `authorize` requires the actor
hold the acted seat, the receipt dedup absorbs re-clicks, and the engine re-validates the play. The
residual is the signed recipient's own stale click consuming a real turn — the same bounded residual
the reviewers rated Minor-to-Major with no privilege escalation.

**Why not fix it now.** Slack integration work is explicitly deferred at this time; the fix
(rendering a version/game claim into `action_id` or `value` and reading it back) touches every Slack
surface renderer and its tests for a platform whose deployment is not the primary target. The
Mattermost half — the primary target — is fixed and gate-tested.

Door: two-way (revisit: when Slack work resumes, mirror mmv3's claims into the interaction payload
and let the existing router guards do the rest).
Defers: the Slack freshness claim, to the next Slack work package.
Clauses: none.

---

## D-027 — The second reminder's public mention, and what the default tie means

Status: accepted. Interprets D-003's cadence; supersedes nothing.

**Decision.** The second reminder escalates to a public mention (req~dom.dalmuti4.reminders~1) for
an ORDINARY turn wait: a channel announcement naming the awaited seat — already public as the
board's own "Turn:" line — alongside the private re-prompt. A round PAUSED at a window gets no
mention at all, one rule for every window rather than a per-window carve-out: a revolution window's
awaited seat is the hidden Jester holder (req~q.security~1, the leak would be total), and a taxation
window awaits several seats with no single "the" awaited one. Window waits keep their private
re-prompts and their stall defaults.

**The default tie, ratified.** At D-003's default cadence the second reminder slot (48h) coincides
with the stall threshold (48h), and `classify_due_action`'s non-NONE classification supersedes the
reminder — so at defaults the mention never fires, and the auto-action's own public announcement is
the escalation step delivered at that instant. That is not a gap but an equivalence: both surfaces
say publicly, at the same tick, that the table waited too long and what happens next; posting both
would announce the same fact twice. The mention is live in every configuration where the second
slot precedes the stall threshold (any `STALL_THRESHOLD_HOURS` above twice
`REMINDER_INTERVAL_HOURS`).

Door: two-way (revisit: if real tables read the auto-action announcement as too abrupt without a
prior public warning, shorten the reminder interval or raise the stall threshold — the mention
then fires with no code change).
Defers: nothing.
Clauses: none (pacing policy, not a digest ruling).

---

## D-028 — The 52-card variant is named `president`, and the vendored digest is edited to match

Status: accepted. Departs from D-018's byte-identical-vendored-source precedent, within the bound
stated below; supersedes nothing.

**Decision.** The 52-card variant's name is `president` on every surface a player or an operator
can see: `contracts.Variant`'s value (which is also the string persisted in `games.variant` and
`games.state->>'variant'`), the `create` grammar, the board headline, the acks, the rules a player
is served, and the requirement artifacts in `decomposition/`. The retired name is not an accepted
input and not an alias — typing it is an unknown-variant refusal like any other unregistered word,
because a rename that keeps answering to the old name has not removed it from the vocabulary.

**The digest edit, and its bound.** `src/dalmuti4/rules/president.md` is a vendored source, and
D-018 chose to keep such a source byte-identical to what was vendored so a re-vendor diffs cleanly.
That property is given up here for one word and no others. Where the word is the digest's own
prose it is removed or replaced by the title this project uses (Scum). Where it falls inside a
quotation it is elided as `[…]` or replaced in brackets by another title the SAME source uses for
the same player, never by an invented one; the digest's header states this convention, so a
re-vendor still diffs against a stated rule rather than an unexplained difference. No clause id, no
rule, no number, no source URL and no ruling changes, and `tests/test_variant_president_rename.py`
holds the served rules to zero instances of the retired word.

**Consequence.** `Variant('<retired name>')` now raises, so every read path for a row written
before the rename would fail on load — the reason migration `0008_president_variant.sql` rewrites
both stored places and is not optional. `audit_log.detail` keeps the value each `game.created`
event named at the time: nothing reads it back, and an append-only forensic record edited to match
today's vocabulary is no longer a record of what happened.

Door: one-way in the data (reverting the name is mechanical, but the stored values would need a
second migration; the digest's quotation convention would also have to be withdrawn).
Defers: nothing.
Clauses: none changed; every PR-nnn id and its text are as vendored apart from the bound above.

---

## D-029 — A paused taxation exchange gets its own, faster pacing pair

Status: accepted. Amends D-003 for the taxation window only; every other D-003 timer stands.

**Decision.** A round paused on GD-018's taxation returns is paced by `TAXATION_REMINDER_INTERVAL_HOURS`
(default 4h, the private re-prompt to every still-owing seat) and `TAXATION_STALL_THRESHOLD_HOURS`
(default 24h, the settle-on-the-digest-default), not by the turn pair D-003 fixes. The turn pair is
unchanged at 24h/48h, and so is the 7-day open-lobby expiry and the 5-minute tick.

**Why the two waits are priced differently.** D-003 derived its timers from A-002's observed cadence
of 2-8h per turn, which is a cadence of *decisions*: which cards to spend is the whole game, and
hurrying that is hurrying the thing the player came to do. A taxation return is not that decision.
The digest gives the high roles a choice among cards they already hold, one press each, and the low
roles no choice at all — and until the last owed card arrives, `current_seat` is None and NOBODY at
the table can act. So the window prices a cheap answer that blocks four players, where a turn prices
a considered answer that blocks the one seat after it. Borrowing the turn pair meant one absent
chooser held a whole table for two days over a press worth seconds.

**Mechanism, and what did not change.** `pacing.next_deadline` branches on
`engine.game.taxation_window_is_open` — the same read `classify_due_action` already branches on, so
a row's threshold and the classification it later receives cannot disagree about which kind of wait
it is — and stamps the window pair into the row's absolute `reminder_due_at` / `stall_due_at`.
`classify_due_action`, the scan, and the settle read those absolute times and know nothing about
either pair, so none of them changed. `Scheduler._send_reminder` did change: its bump advanced every
row by the turn interval, which on a window row would land the next nudge at or past the window's own
threshold, where the settlement supersedes the reminder — one nudge however long the window sat.

**Consequence.** A deadline row is a pair of absolute instants, not a reference to a config value, so
a row written before this ships keeps the times already stamped on it — and its two halves then
behave differently. Its `stall_due_at` stays on the old 48h until a commit rewrites the row, so such
a window settles at most one turn-threshold late, once. Its `reminder_due_at` converts to the new
cadence on the FIRST post-deploy bump, because the bump adds one interval to the STORED value and
now reads the window interval: the nudge after that lands at the old mark plus 4h, not plus 24h.
Both halves are acceptable and deliberately not migrated.

Door: two-way (both numbers are environment variables; changing either takes no code change, and a
deployment that wants the old behaviour sets 24 and 48).
Defers: nothing.
Clauses: none (pacing policy, not a digest ruling).

---

## D-030 — Achievements: atomic claims, best-effort private notices, deploy-forward counting

Status: accepted. Supersedes nothing. Extends D-025's identity analysis and D-010's atomicity argument.

**Decision.** Lifetime player statistics and badge claims are keyed `(installation_id, player_id)`.
D-025 ratifies bare channel ids for LIVE-game identity within one deployment and explicitly warns
that the id namespace breaks against a second same-platform credential set; a table that outlives
every game inherits that warning in full, so the installation qualifier is present from migration
0009 rather than added after two strangers' careers have merged. Claims are folded and inserted
inside the turn's own transaction, beside the receipt, the audits, the deadline and the play row: a
claim written after the commit can be lost to a crash and never retried, because a redelivery
replays through the receipt short-circuit, and one written before it can survive a rollback and
celebrate a turn that never happened. That makes the award exactly-once by construction — replay
cannot re-fold, and a `VersionConflict` takes the counters back with the turn.

**An achievements fault costs badges, never the turn.** The atomicity above is about ORDER: no claim
without its committed turn, no claim twice. It is not a promise that a bug in the catalog can refuse a
move. A counter meeting a state shape nobody anticipated raises on the same state and the same command
every time, so a fold whose fault reached the player would refuse that player's every retry and brick
a live game for an adornment. Both halves of the fold are therefore isolated: `commands.route` wraps
the pure `achievements.fold` so a raise yields no deltas, and `store.commit_turn_with_stats` runs the
claim fold inside a SAVEPOINT so a raise discards the WHOLE fold — every player's counters and claims
— and returns nothing to announce while the turn commits. The whole fold is the unit because a
half-applied one would credit the player it reached and not the rest of the table. A driver error or a
lost version race is not an achievements fault and still takes everything back, which is what keeps
D-010's no-half-commit rule intact. The cost is a dropped badge, and the next qualifying commit
re-crosses the same bar.

**Statistics are a JSONB dict, not a wide row.** The catalog names 34 counters today and the next
badge names more. A column per counter would cost a migration per badge and would put the MEANING of
a counter in the schema, where the pure catalog module — the only thing that can say what
`last_streak_best` is — cannot reach it. The three merge rules (sum, greater-of, streak event) live
in `achievements.apply_delta` instead, which runs under the row lock; a streak is a read-modify-write
over two counters, trivial in Python and awkward as an upsert. This is also how the project already
stores the game itself (`games.state`).

**No outbox, deliberately.** The award is atomic; the unlock notice is a best-effort post-commit
private view, delivered by the same path as every other message this system sends. Turn prompts,
boards, taxation notices and round announcements are ALL best-effort post-commit today: a crash
between commit and delivery loses the message and never the state, and replay short-circuits on the
receipt without re-emitting. A durable unlock notice would therefore be the single most reliable
message in the product while the turn prompt beside it stayed lossy — an inversion no player would
recognise as an improvement. The browse command is the self-heal: the badge shows earned whether or
not its notice arrived. This also removes any reason to port the notify-gate, backfill and
reconcile-claims machinery from the system this catalog is modelled on; that apparatus exists to
serve retroactive seeding, which is the next paragraph's decision.

**Counting starts at deploy.** No backfill, no boot seed. The `plays` table and `audit_log` could in
principle reconstruct some history, but not the facts the catalog actually reads (pre-state hands, a
pile answered, a stall distinguished from a forced skip), so a backfill would award a biased subset
of badges and silently withhold the rest. An empty table on the first deploy is honest; a partial
history is not.

**Scheduler direct commits fold nothing.** `_apply_taxation_default`, `_expire_open_lobby` and
`_escalate_to_host` commit outside `commands.route`. Lobby expiry and host escalation carry no
player-positive fact; the taxation default does settle an exchange for seats that never chose, and v1
deliberately does not fold there. The binding consequence for the catalog: no badge may count a
system-defaulted settlement, and taxation badges key on a player's own `tax` commit or on the
round-boundary facts the router already sees.

**Retention and erasure.** These are the first rows in the schema not owned by a game, so
`exclusions.md`'s `data.retention` line — finished-game pruning as domain housekeeping — does not
reach them. They are derived play aggregates carrying no regulated data, and they are erased rather
than anonymized: a lifetime counter holds no shared history for another player to lose, so
`anonymize_player` DELETES both tables' rows for the named player, and `delete_installation` cascades
through both foreign keys unchanged.

**Announcements are private.** Several badges are records of failure, and all of them are one
player's own history. An unlock is delivered to its earner alone, carries no action to press, and
never enters a channel.

Door: two-way (revisit: an outbox if real unlock-notice loss is ever observed; a fold hook in
`pacing` if a later catalog needs scheduler-committed facts; SQL-visible counter columns as an
additive migration if a leaderboard ever needs to sort on one).
Defers: retroactive seeding, cross-installation badge merge, public brag posts, leaderboards.
Clauses: none. The vendored digests govern rules fidelity only and say nothing about meta-features;
no badge alters a deal, a legal play, an exchange or a score, so none is owed a clause citation.

## D-031 — Round one's leader is a random draw, not join order

Status: accepted (user request, 2026-08-27). Amends D-013's round-one lead and supersedes its
"alternatives rejected" entry rejecting a server-side RNG draw — for the LEAD only; seating and the
empty round-one hierarchy stand as D-013 ratified them.

**Decision.** `engine.game.deal_new_game` draws round one's `current_seat` from the same injected rng
that shuffles the deck, after the deal, so the same seed still deals the same hands whatever leader it
draws. Until now round one always led at seat 0 — the creator — because with no hierarchy (D-013)
there was no rule to elect a leader and join order was the fallback (02_logic.md's `begin_round`
row). Join order made the creator's first-lead advantage structural: they led every game's first
trick, and leading the opening trick is the strongest opening position in a shedding game. A random
draw is the digital analogue GD-013's seating draw provides at a physical table, without inventing a
player-facing mechanic: no hierarchy is created, taxation is still skipped, and every later round
still leads from the finished round's hierarchy, unchanged. The DEAL order is untouched — GD-007's
dealing start has no seat to name in round one (D-017), and the surplus-card allocation it governs
stays join-order based.

**Driver.** The user, after live play: "First round should be random on the order." D-013's own door
("a first-session seating draw is separately ratified as an adopted feature") is exactly this
ratification, so the change is a decision recorded rather than a silent gap reopening.

**Consequence.** Tests that pinned `current_seat == 0` after a start now pin `current_seat` as a
valid seat index; seeded tests get a deterministic leader per seed. No persisted shape changes —
in-flight games keep whatever state they hold, and `advance_to_next_round` ignores round one's
leader the moment a finish order exists.
