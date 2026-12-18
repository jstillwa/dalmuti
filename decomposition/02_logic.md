# 02 — Logic models

Behavior as data, not prose: Phase 6 turns these directly into tests. State
machines follow the normative grammar (turn-model, flow-exempt, invariants,
five-column table); workflow-saga nodes carry step lists with forward and
compensating actions; pure-calculation nodes carry their laws.

---

## dom.dalmuti4.trick-cycle  [state-machine]

turn-model: current_seat -> the next seat in clockwise order that still holds cards; passing does NOT remove a seat from the trick (GD-037, PR-030), so a seat that passed is offered the turn again on the next cycle; only going out removes a seat.

invariants: current_seat never rests on a seat whose hand is empty; a seat that has passed remains eligible and current_seat returns to it on the next cycle; consecutive_passes counts passes since the most recent accepted play and any accepted play resets it to zero; when no seat holds more than the last remaining hand, current_seat is cleared and the round ends.

| state | event | guard | next | action |
| --- | --- | --- | --- | --- |
| trick_open | play_set | legal lead per GD-027/PR-021 and the hand is not emptied | trick_live | set the pile to the played set; reset consecutive_passes to 0; advance current_seat to the next seat holding cards |
| trick_open | play_set | legal lead and the play empties the hand, two or more seats still hold cards | trick_live | set the pile; append the seat to the finish order; reset consecutive_passes to 0; advance current_seat to the next seat holding cards; announce the go-out publicly |
| trick_open | play_set | the proposed lead is not a legal set | trick_open | reject naming the failing clause id; current_seat unchanged |
| trick_open | pass | none (the leader must play; there is no pile to decline) | trick_open | reject explaining that a lead cannot be passed; current_seat unchanged |
| trick_open | auto_pass | the stall threshold elapsed while this seat holds the lead | trick_open | do not play for the player; escalate to the host per req~dom.dalmuti4.stall-handling~1; current_seat unchanged |
| trick_live | play_set | the set beats the pile per the variant digest and the hand is not emptied | trick_live | replace the pile; reset consecutive_passes to 0; advance current_seat to the next seat holding cards |
| trick_live | play_set | the set beats the pile, empties the hand, and two or more seats still hold cards | trick_live | replace the pile; append the seat to the finish order; reset consecutive_passes to 0; advance current_seat to the next seat holding cards; announce the go-out publicly |
| trick_live | play_set | the set beats the pile, empties the hand, and one seat remains holding cards | round_done | append both seats to the finish order in order; clear current_seat; emit round_over to the round lifecycle; announce the go-out publicly |
| trick_live | play_set | the set does not beat the pile or is not held | trick_live | reject naming the failing clause id; current_seat unchanged |
| trick_live | pass | at least one seat holding cards has not yet passed since the last accepted play | trick_live | increment consecutive_passes; advance current_seat to the next seat holding cards |
| trick_live | pass | this pass completes a consecutive pass by every seat holding cards other than the last to play | trick_open | set the pile aside out of play for the round (GD-038); reset consecutive_passes to 0; set current_seat to the last seat that played, or, if it has gone out, to the next seat holding cards (GD-040) |
| trick_live | auto_pass | the stall threshold elapsed, `manual_pass` is false, and passing is the least destructive action | trick_live | announce the auto-pass publicly; increment consecutive_passes; advance current_seat to the next seat holding cards |
| trick_live | auto_pass | the stall threshold elapsed and `manual_pass` is true | trick_live | do not pass or escalate; deliver any remaining reminder and leave current_seat unchanged for a deliberate player click |
| round_done | play_set | none (terminal state is absorbing) | round_done | reject: the round is over; current_seat stays cleared |
| round_done | pass | none (terminal state is absorbing) | round_done | reject: the round is over; current_seat stays cleared |
| round_done | auto_pass | none (terminal state is absorbing) | round_done | ignore the stale timer; current_seat stays cleared |

---

## dom.dalmuti4.round-lifecycle  [state-machine]

turn-model: none (a single-actor lifecycle advanced by round events; seat rotation belongs to dom.dalmuti4.trick-cycle)

flow-exempt: abandon_round (players release seats until the variant minimum cannot be met; a game dissolving has no core flow. NOT IMPLEMENTED: `engine.round.abandon_round` exists and is gate-tested, but nothing in `src/` calls it, because no seat can be released mid-round -- the `leave` verb is lobby-only (`engine.game` routes it through `lobby.leave` against `min_players`) and there is no mid-round equivalent. Both rows below therefore describe a transition production cannot currently take. They are retained as the ratified design for mid-round seat release rather than deleted; the announcement each promises is part of that design and is not owed by any shipped code)

| state | event | guard | next | action |
| --- | --- | --- | --- | --- |
| dealing | begin_round | a prior round established a hierarchy and no dealt hand qualifies for the revolution clause | taxation | build the variant deck; shuffle with the injected CSPRNG; deal all cards one at a time starting at the Greater Dalmuti's seat and proceeding down the hierarchy, so an uneven deal's surplus goes to the top roles (GD-007, D-017); open the taxation exchange |
| dealing | begin_round | this is the game's first round, no hierarchy exists | playing | build the deck; shuffle; deal; there is no Greater Dalmuti yet for GD-007 to start from, so dealing falls back to join order, which is this round's seating order (D-013, D-017); the round-one LEADER is a random seat drawn from the injected rng, not join order (D-031); open the first trick |
| dealing | begin_round | a prior round established a hierarchy and a dealt hand qualifies for the revolution clause (GD-023: both Jesters, Great Dalmuti only per D-008) | dealing | build the deck; shuffle; deal all cards in hierarchy order as above (GD-007, D-017); open the declaration window naming the seat that holds the qualifying hand; take no other action until the window resolves — no taxation and no play (GD-025a: the choice sits after the deal and before taxation begins) |
| taxation | taxation_done | every required transfer in the exchange was applied | playing | seat players in role order; open the first trick |
| dealing | declare_revolution | the declaration window is open, the actor is its named seat, and that seat is the Greater Peon (the hierarchy's last-ranked seat) | playing | cancel the exchange outright; reverse the entire hierarchy so every player swaps places with their opposite (GD-024); re-derive roles from the reversed order; announce; open the first trick led by the former Greater Peon, now Greater Dalmuti (GD-026) |
| taxation | abandon_round | seated players fall below the variant minimum | abandoned | (not implemented, see the flow-exempt note above) compensate every applied transfer; mark the round abandoned; announce |
| playing | round_over | at most one seat still holds cards | complete | record the finish order; derive the next round's roles; update standings |
| playing | abandon_round | seated players fall below the variant minimum | abandoned | (not implemented, see the flow-exempt note above) mark the round abandoned; announce; retain the game record |
| complete | begin_round | the game has not reached the round limit set at lobby creation (PR-047a) | dealing | clear pile and hands; begin the next round |
| complete | round_over | none (terminal for this round; absorbing) | complete | ignore the duplicate completion |
| abandoned | begin_round | none (terminal state is absorbing) | abandoned | ignore; an abandoned game is not resumable |
| dealing | declare_revolution | the declaration window is open, the actor is its named seat, and that seat is NOT the Greater Peon | playing | cancel the exchange outright; the hierarchy and the leader are unchanged; announce; open the first trick led by the existing Greater Dalmuti (GD-026) |
| dealing | decline_revolution | the declaration window is open and the actor is its named seat | playing | run the mandatory exchange exactly as an untaxed deal that never qualified would have (GD-017); mark the window declined; seat players in role order; open the first trick |
| dealing | declare_revolution | the declaration window is open but the actor holds no seat | dealing | reject naming the required seated-player role; state unchanged (req~sec.access-control~1) |
| dealing | declare_revolution | the declaration window is open, the actor is seated, but is not its named seat | dealing | reject naming that this declaration is not the actor's to call (GD-023: it was not dealt both Jesters); state unchanged |
| dealing | declare_revolution | no declaration window is open for this deal — none was ever opened, taxation has already begun, or a declaration or decline was already recorded | dealing | reject naming the window is closed (GD-025a: no declaring after taxation begins, and declining is final); state unchanged — decline_revolution is refused by the identical guard |

Note: the five `dealing`-state rows for `declare_revolution`/`decline_revolution`
just above (after the `abandoned | begin_round` row) are appended out of state
order rather than grouped with rows 44/46/48 above them. This is deliberate,
not an oversight: `tests/test_gate_dom_round_lifecycle.py` quotes this
table's `complete | begin_round | ... | dealing | ...` row **by literal line
number** ("row 52") as a documented, plan-mandated discrepancy. Inserting any
row above that line would silently make the test's own prose reference wrong.
Every revolution-row edit in this table therefore either replaces an existing
line in place (rows 44, 46, 48) or is appended after the table's last
existing row, never inserted above it — if you add or reorder a row here,
preserve that constraint or update the test's line-number reference in the
same change.

Separately: the `begin_round` row above whose guard is "a dealt hand
qualifies for the revolution clause" is a self-transition — `dealing` to
`dealing` — rather than an advance to `taxation` or `playing`. That
self-transition is what makes the declaration window a real, committable
pause rather than an instantaneous event: `advance_to_next_round`'s
postcondition widened to admit it (see feat.rounds.revolution in
05_flows.md), because GD-025a's window can only be honoured if dealing and
taxing are genuinely separable moments, not one synchronous call.

That pause is escaped unattended by the stall handler, and needs no row of its
own here: an unanswered window past the stall threshold is resolved by routing
`decline_revolution` — the same verb a human clicks — so the
`dealing | decline_revolution | the declaration window is open and the actor is
its named seat` row above already describes the transition it takes, guard and
action alike (D-016). That the stall path adds no new state transition is the
point of routing the real verb rather than writing state: there is no second
way out of `dealing`, so there is no second behaviour to keep in step.

---

## dom.dalmuti4.lobby  [state-machine]

turn-model: host_seat -> the seat holding lobby-management rights; when the player at host_seat leaves, or a started game's stalled lead crosses the stall threshold (the escalation row 22 ratifies, per D-024), host_seat is unset and any remaining seated player may claim it.

invariants: host_seat always names a currently seated player or is unset; it is never a stale reference to a departed player; an unset host_seat blocks no action that a seated player may claim, and cancellation remains available so an absent host can never deadlock the lobby.

flow-exempt: leave (voluntary departure is fully specified by the table and appears in no core flow)
flow-exempt: host_inactive (timer path, driven by dom.dalmuti4.scheduler — the STARTED branch via `Scheduler._escalate_to_host`, the OPEN branch via `Scheduler._expire_open_lobby`, which classifies `AutoAction.EXPIRE_LOBBY` off a lobby deadline written by `commands.route` and persists `lobby_state="cancelled"` with `pacing.notify_lobby_expired`)
flow-exempt: claim_host (recovery path reachable only after host_inactive)
flow-exempt: update_settings (lobby management, not part of any core flow: the host retunes an open lobby's terms before start via engine `lobby.update_settings`, announced by `pacing.notify_settings_changed`)

| state | event | guard | next | action |
| --- | --- | --- | --- | --- |
| absent | open_lobby | the channel holds no active game | open | create the lobby; seat the creator at index 0; set host_seat to that seat; announce the new game publicly, naming the creator and the `join` verb |
| absent | open_lobby | the channel already holds an active game | absent | reject naming the existing game; host_seat unchanged |
| open | join | the player holds no seat and the variant maximum (8 per GD-005a) is not reached | open | seat the player at the next free index; host_seat unchanged; announce the joiner publicly with the seated count, naming the start minimum while the table is short |
| open | join | the player already holds a seat | open | no-op with an informational reply; host_seat unchanged |
| open | join | the variant maximum is already seated | open | reject naming the maximum; host_seat unchanged |
| open | leave | the departing player is not the one at host_seat | open | release the seat and compact seat indices; host_seat unchanged |
| open | update_settings | the actor is at host_seat and the setting is well-formed | open | apply the setting (round_limit for `rounds`; the flags for manual-pass, taxation-choice, and lesser-roles); announce the change publicly with the new settings |
| open | update_settings | the actor is not at host_seat, or the lobby is not open, or the setting is malformed | open | reject naming what was wrong (the host role, the open-lobby precondition, or the setting's own grammar); nothing changes |
| open | leave | the departing player is the one at host_seat | open | release the seat; unset host_seat so it becomes claimable |
| open | start_game | the actor is at host_seat and seated players >= the variant minimum (4) | started | freeze the roster; emit begin_round to the round lifecycle; host_seat retains management rights |
| open | start_game | the actor is not at host_seat | open | deny naming the required host role; host_seat unchanged |
| open | start_game | seated players < the variant minimum | open | reject naming the minimum player count; host_seat unchanged |
| open | cancel | the actor is at host_seat, or host_seat is unset and the actor holds a seat | cancelled | discard the lobby and announce; clear host_seat |
| open | host_inactive | no host action for the open-lobby inactivity threshold (7 days per D-003) | cancelled | auto-cancel the lobby and announce; clear host_seat |
| open | claim_host | host_seat is unset and the actor holds a seat | open | set host_seat to the actor's seat and announce the takeover |
| started | claim_host | host_seat is unset and the actor holds a seat | started | set host_seat to the actor's seat and announce the takeover |
| started | host_inactive | a stalled lead past the stall threshold (48h per D-003 as amended by D-024) | started | unset host_seat so any seated player may claim it |
| started | open_lobby | none (a channel holds at most one active game) | started | reject naming the active game; host_seat unchanged |
| started | cancel | the actor is at host_seat | cancelled | end the game and announce; clear host_seat |
| cancelled | open_lobby | none (terminal state is absorbing) | cancelled | ignore; a new lobby is a new game record |

---

## dom.dalmuti4.taxation  [workflow-saga]

Idempotency key: (game_id, round_number, "taxation"). Replaying a completed
exchange is a no-op returning the recorded outcome.

Steps, forward and compensating:

1. **resolve-schedule** — forward: read the variant's taxation schedule and the
   current hierarchy to produce the ordered transfer list (Greater Peon → Greater
   Dalmuti 2 cards, Lesser Peon → Lesser Dalmuti 1 card in Great Dalmuti;
   PR-009a/PR-017a pairs in President). Compensating: none (pure read).
2. **collect-required** — forward: remove each low-role player's required *best*
   cards, chosen automatically because the digest gives the giver no choice, and
   hold them in escrow. Compensating: return every escrowed card to the hand it
   came from.
3. **await-returns** — forward: apply the digest's default selection (the
   player's lowest-value cards) for every high-role player and hold the
   choices in escrow. Compensating: release escrow and restore both hands.
   In a game created WITHOUT `taxation-choice` the exchange is HEADLESS
   (D-016(c)): `engine_game.settle_taxation` calls `await_returns(chosen={},
   stalled_seats=())` inside the committing transaction, so no committed
   state awaits a taxation choice and there is no stall path to run. A game
   created WITH the flag (D-023, amending that clause) instead commits an
   open `taxation_window`: each high-role seat is prompted to pick its
   sends, picks accumulate outside the hands, and the settle folds
   `taxation_chosen` into this same `await_returns` call — whose `chosen`
   and `stalled_seats` parameters were built for exactly that — either on
   the commit that completes the last pick or by the scheduler's stall
   default (see the stall saga below).
   A seat sends its picks by pressing the picker or by typing several ranks in
   one command with a game token, which works from the direct message the
   picker arrives in. The multi-rank loop is COMMANDS-layer work over the
   engine's one-pick call, inside one route commit: each named rank is one
   `_apply_taxation_command`, the loop stops at the first refusal, and the ack
   names what moved and what did not — so the engine's one-card rule is never
   widened. Re-prompting after a pick reaches only the seat whose remaining
   count changed; the window's own reminder is what re-prompts every still
   owing seat.
4. **apply-transfers** — forward: move all escrowed cards to their destination
   hands in one transaction. Compensating: reverse every transfer in the same
   transaction; the inverse is exact because transfers are multiset moves.
5. **commit** — forward: mark taxation done, emit taxation_done. Compensating:
   none (terminal).

Invariant across all steps: the multiset union of every hand plus escrow is
constant and equals the dealt deck. A failure at any step leaves that union
unchanged after compensation.

---

## dom.dalmuti4.stall-handling  [workflow-saga]

Idempotency key: (game_id, game_version, "stall"). A second evaluation at the
same game version takes no action.

Steps:

1. **detect** — forward: compare the awaited action's stored deadline against
   the tick's clock; produce a due-action list. Compensating: none (pure read).
   The awaited action is whatever the game is waiting on — a seat's turn, or the
   revolution declaration a paused round owes (D-016); the latter names no
   current seat, so a deadline keyed only to a current seat would never detect
   it.
2. **classify** — forward: determine the least destructive documented action —
   an unanswered revolution declaration window resolves to a DECLINE, a live
   trick to an auto-pass unless `manual_pass` is enabled (then it remains
   pending), and an awaited lead to host escalation. Compensating: none. Rule: a discretionary card play is never auto-taken, and neither is a
   rules-OPTIONAL act: GD-023's revolution may be declined for a silent holder
   (not answering is declining) but never declared for one. The window is
   classified before the trick state, because a paused round still carries an
   open trick and would otherwise be read as a stalled lead (D-016).
   Taxation joins the classifications only for a game created with
   `taxation-choice` (D-023, amending D-016 (c)): such a game commits an open
   `taxation_window`, and past the stall threshold `classify_due_action`
   returns TAXATION_DEFAULT — classified above the null-seat guard, since a
   paused exchange awaits several seats and no single one. The scheduler
   applies the digest default by direct commit (`_apply_taxation_default`),
   carrying the resumed round's deadline in the same transaction and
   announcing the settlement. In a game without the flag the exchange runs
   headlessly inside the round's own commit, so no committed state awaits a
   choice and no deadline ever fires — the saga's own **await-returns** step
   is the default's agent there.
3. **apply** — forward: submit the auto-action through the same command path a
   player would use, so it passes the same validation. Compensating: the command
   layer's transaction rolls back; the deadline stays in place for the next tick.
   The auto-decline routes `decline_revolution`, the same verb a human clicks,
   so an auto-action addressed to the wrong seat is refused by the engine rather
   than applied on that player's behalf.
4. **announce** — forward: post publicly that the system acted and why.
   Compensating: none (an announcement of a rolled-back action is never posted
   because announce follows a committed apply). An auto-decline's announcement
   never names the holder — which player was dealt both Jesters is hidden
   information (req~q.security~1) — and has two shapes by outcome: the
   headless settle's text names the new leader, while the `taxation-choice`
   outcome (D-023) seats no leader, so its text names nobody at all (no
   leader exists yet, and naming any seat risks naming the holder). A human
   decline is announced not at all, so this surface reports only that the
   SYSTEM acted.

---

## dom.dalmuti4.scheduler  [workflow-saga]

Time-triggered specialization. Tick interval 5 minutes (D-003).

Steps:

1. **wake** — forward: fire on the interval. Compensating: none.
2. **scan** — forward: select games whose stored absolute deadline (reminder or
   stall) has passed. Due-ness is computed from stored deadlines, never from
   elapsed tick count, so a tick missed during a restart loses nothing.
   Compensating: none (pure read).
3. **dispatch** — forward: hand each due game to the reminder or stall workflow,
   keyed for idempotency by (game_id, game_version). Compensating: none needed —
   the downstream workflows own their own compensation.
4. **record** — forward: persist the new deadline for each game acted on.
   Compensating: leave the old deadline in place, so the next tick retries.

Catch-up policy: on the first tick after startup, all overdue deadlines are
processed in one pass rather than one per interval. Overlapping ticks are
prevented by the idempotency key, not by a lock.

---

## Pure-calculation laws

- **dom.dalmuti4.deck** — conservation: `sum(counts) == digest_total`;
  determinism: deck(variant) is constant; per-rank multiplicity matches the
  digest exactly (Great Dalmuti: rank r has r copies, plus 2 Jesters, 80 total).
- **dom.dalmuti4.rank-ordering** — strict total order per variant: irreflexive,
  transitive, and total over distinct ranks; direction is variant data
  (Great Dalmuti low-is-strong per GD-028, President high-is-strong per PR-023);
  comparing ranks across variants raises.
- **dom.dalmuti4.hand** — multiset laws: `remove(add(h, c), c) == h`; counts are
  never negative; `size(h) == sum(counts(h))` after any operation sequence.
- **dom.dalmuti4.deal** — partition: the union of dealt hands equals the deck
  multiset exactly; balance: max hand size minus min hand size <= 1; randomness
  is injected, never ambient; order: dealt position i belongs to the seat at
  hierarchy position i, so the deal starts at the Greater Dalmuti (GD-007) and
  an uneven deal's surplus follows the hierarchy rather than the join order.
  An EMPTY hierarchy — round one, which has none (D-013) — falls back to join
  order; the mapping is a permutation of the seats in every case, so partition
  survives it (D-017).
- **dom.dalmuti4.role-assignment** — bijection: finish order maps onto the role
  list one-to-one for every supported player count; the first to finish takes
  the highest role and the last the lowest.
- **dom.dalmuti4.reminders** — idempotence over an interval: evaluating the
  policy twice within one interval yields at most one reminder per player;
  monotonicity: taking the awaited action stops all further reminders.
- **dom.dalmuti4.revolution** — detection is a pure predicate over a dealt hand,
  true only for Great Dalmuti's two-Jester hand (GD-023; D-008 excludes
  President, whose own four-of-a-kind PR-018/PR-019 rank inversion is a
  distinct, unadopted mechanic); applying cancels taxation before any
  transfer is applied, and additionally reverses the whole hierarchy when,
  and only when, the declaring seat is specifically the Greater Peon
  (GD-024) — any other qualifying declarer leaves the hierarchy and the
  leader unchanged.
