# 05 — Core flows

One or two flows per headline feature, over node-id vocabulary. Failure and
edge branches appear as `alt`/`else`/`opt` so the obstacle pass reaches the
wiring rather than staying on paper. Every acceptance scenario is named by some
flow's `covers` line.

## flow: feat.lobby.create-and-start

covers: host opens a lobby and starts a game; the channel is told a table is forming (edge)

```mermaid
sequenceDiagram
participant slack as dom.dalmuti4.adapter-slack
participant router as dom.dalmuti4.command-router
participant lobby as dom.dalmuti4.lobby
participant round as dom.dalmuti4.round-lifecycle
participant store as dom.dalmuti4.repository
participant view as dom.dalmuti4.rendering
participant plat as dom.dalmuti4.adapter-interface
slack->>router: create_game
router->>store: load_channel_state
router->>lobby: open_lobby
view->>plat: post_public (announcement: creator opened a game, naming `join`)
slack->>router: join_game
router->>lobby: join
view->>plat: post_public (announcement: joiner and seated count, start minimum while short)
slack->>router: start
router->>lobby: start_game
lobby->>round: begin_round
router->>store: commit_turn
router->>view: render_board
view->>plat: post_public
```

## flow: feat.lobby.rejections

covers: start below the minimum player count (edge); duplicate join is a no-op (edge); non-host attempts to start (failure)

```mermaid
sequenceDiagram
participant slack as dom.dalmuti4.adapter-slack
participant router as dom.dalmuti4.command-router
participant lobby as dom.dalmuti4.lobby
slack->>router: start
router->>lobby: start_game
alt seated players are below the variant minimum
lobby->>router: reject_below_minimum
else the actor is not the seat at host_seat
lobby->>router: deny_not_host
else the joining player already holds a seat
slack->>router: join_game
router->>lobby: join
lobby->>router: noop_already_seated
end
opt the host discards the lobby
slack->>router: cancel_game
router->>lobby: cancel
end
router->>slack: ephemeral ack (denial text, or confirmation when the host cancels)
```

## flow: feat.play.turn

covers: a player beats the pile and the turn advances

```mermaid
sequenceDiagram
participant slack as dom.dalmuti4.adapter-slack
participant router as dom.dalmuti4.command-router
participant trick as dom.dalmuti4.trick-cycle
participant rules as dom.dalmuti4.play-validation
participant store as dom.dalmuti4.repository
participant notify as dom.dalmuti4.notifications
participant view as dom.dalmuti4.rendering
participant legal as dom.dalmuti4.legal-plays
participant plat as dom.dalmuti4.adapter-interface
slack->>router: play_cards
router->>store: load_game
router->>trick: play_set
trick->>rules: validate_play
router->>store: commit_turn
router->>notify: turn_advanced
notify->>view: render_turn_prompt
view->>legal: enumerate_legal_plays
view->>plat: send_private
```

## flow: feat.play.edges-and-failure

covers: a passed player is offered the turn again in the same trick (edge); a player empties their hand and goes out (edge); a set completed by a wild is counted at its real size (edge); the recap reads in the order the round happened (happy); an incomplete window marks each elision at its own end (edge); a pass the table made reads as an ordinary pass (edge); a play naming cards not held is rejected (failure)

```mermaid
sequenceDiagram
participant slack as dom.dalmuti4.adapter-slack
participant router as dom.dalmuti4.command-router
participant trick as dom.dalmuti4.trick-cycle
participant rules as dom.dalmuti4.play-validation
participant store as dom.dalmuti4.repository
participant view as dom.dalmuti4.rendering
slack->>router: pass_turn
router->>trick: pass
alt a later seat plays and resets the consecutive-pass count
slack->>router: play_cards
router->>trick: play_set
trick->>router: offer_turn_to_passed_seat
else the accepted play empties the hand
trick->>router: seat_went_out
else the named cards are not held by the seat
trick->>rules: validate_play
trick->>router: reject_cards_not_held
end
opt the accepted set was completed by a wild
router->>store: lead_sequences (the standing trick's number; the folded SIZE comes from the pile's own count in state)
router->>view: render_board (every surface names the set at the size the pile was set to, wild counted in)
end
opt the next seat missed plays while it was away
router->>store: plays_from (window anchored at that seat's own last turn)
router->>view: render_recap (one labelled block per trick, oldest first, ending on the trick the prompt is about)
view->>slack: recap DM (each elision marked at the end it describes) delivered before the turn prompt
end
router->>slack: ephemeral ack (confirmation on an accepted play; denial text when the cards aren't held)
```

## flow: feat.variants.deck-and-rules

covers: the great-dalmuti deck is built exactly; rank power runs opposite between variants (edge); a player asks which rules are in force (edge); President cards are named by their faces, never their ranks (edge); an unknown variant is refused (failure)

```mermaid
sequenceDiagram
participant slack as dom.dalmuti4.adapter-slack
participant router as dom.dalmuti4.command-router
participant round as dom.dalmuti4.round-lifecycle
participant registry as dom.dalmuti4.variant-registry
participant deck as dom.dalmuti4.deck
participant order as dom.dalmuti4.rank-ordering
participant digest as dom.dalmuti4.rules-digest
participant view as dom.dalmuti4.rendering
participant plat as dom.dalmuti4.adapter-interface
slack->>router: create_game
router->>round: begin_round
round->>registry: resolve_variant
alt the named variant is registered
round->>deck: build_deck
deck->>order: read_rank_direction
else the named variant is not registered
round->>registry: resolve_unknown_variant
end
opt a player asks which rules are in force
slack->>router: show_rules
router->>view: render_rules
view->>digest: read_clauses
view->>plat: send_private
end
opt the variant is president
router->>view: render_board
view->>deck: rank_label (every surface prints 3-10, then J/Q/K/A/2, never the internal rank)
slack->>router: play_cards (naming a face)
router->>deck: rank_from_label (the typed face reaches the card it means)
end
```

## flow: feat.rounds.complete-and-tax

covers: a round completes and roles are reassigned; taxation exchanges cards between the ends of the hierarchy (edge); the first round has no hierarchy (edge); a chooser sends both owed cards in one typed command (edge); a taxation transfer fails midway (failure)

```mermaid
sequenceDiagram
participant slack as dom.dalmuti4.adapter-slack
participant router as dom.dalmuti4.command-router
participant round as dom.dalmuti4.round-lifecycle
participant tax as dom.dalmuti4.taxation
participant hand as dom.dalmuti4.hand
participant trick as dom.dalmuti4.trick-cycle
participant roles as dom.dalmuti4.role-assignment
participant store as dom.dalmuti4.repository
participant view as dom.dalmuti4.rendering
participant plat as dom.dalmuti4.adapter-interface
router->>round: begin_round
alt a prior round established a hierarchy
round->>tax: resolve_schedule
tax->>hand: collect_required_cards
tax->>hand: apply_transfers
tax->>round: taxation_done
else this is the game's first round
note over round: no call: round one has no hierarchy to derive seating from, so seat order IS the join order already held in D-011's `seats` map, built by `lobby.open_lobby`/`lobby.join`. `roles.assign_roles` runs only once a finish order exists
end
note over tax,hand: this path never partially commits, so it needs no compensation:<br/>engine_game.advance_to_next_round runs entirely in memory and returns a state only at<br/>a point where nothing is half-done — after apply_transfers has proved conservation,<br/>or, when the deal opens GD-025a's declaration window, BEFORE taxation has begun at<br/>all, or, in a `taxation-choice` game (D-023), with an OPEN taxation_window committed<br/>and every hand exactly as dealt — picks accumulate outside the hands until the settle<br/>folds them into await_returns, so a half-made choice is never a half-applied exchange.<br/>All three exits are clean, so a fault leaves the prior round untouched.<br/>taxation.compensate exists and is tested as the inverse, but has no production call<br/>site — the shipped interactive exchange escrows nothing, so there is nothing for it<br/>to undo on this edge
opt a chooser names both owed ranks in one typed command
slack->>router: tax_cards
router->>tax: await_returns (both ranks apply as two engine picks inside one commit)
router->>store: commit_turn
router->>view: render_taxation_prompt (re-issued to the chooser alone, whose remaining count changed)
end
trick->>round: round_over
round->>roles: assign_next_roles
router->>store: commit_turn
router->>view: render_round_summary
view->>plat: post_public
```

## flow: feat.rounds.revolution

covers: a greater revolution reverses the hierarchy and taxation is cancelled; a non-Greater-Peon revolution cancels taxation without reversing the order (edge); declining a revolution is final for the deal (edge); a player without both jesters cannot declare a revolution (failure)

```mermaid
sequenceDiagram
participant slack as dom.dalmuti4.adapter-slack
participant router as dom.dalmuti4.command-router
participant round as dom.dalmuti4.round-lifecycle
participant rev as dom.dalmuti4.revolution
participant tax as dom.dalmuti4.taxation
participant roles as dom.dalmuti4.role-assignment
participant http as if.api-contract
participant view as dom.dalmuti4.rendering
participant plat as dom.dalmuti4.adapter-interface
round->>rev: detect_revolution (per dealt hand, Great Dalmuti only — D-008)
opt a dealt hand holds both Jesters (GD-023)
note over round: the round PAUSES here, committed with no current_seat — GD-025a's window
http->>view: render_revolution_prompt
view->>plat: send_private (to the holder alone; the pending window itself is never announced PUBLICLY)
alt the holder declares and is the Greater Peon
slack->>router: declare_revolution
router->>rev: apply_revolution
rev->>roles: assign_roles (reversed order — GD-024)
round->>router: cancel taxation; the former Greater Peon leads as Greater Dalmuti (GD-026)
else the holder declares and is not the Greater Peon
slack->>router: declare_revolution
router->>rev: apply_revolution
round->>router: cancel taxation; hierarchy and leader unchanged (GD-026)
else the holder declines
slack->>router: decline_revolution
round->>tax: resolve_schedule
tax->>round: taxation_done
note over rev: window flips open -> declined in the same call that taxes;<br/>a further declare_revolution from the same holder is now refused (GD-025a)
else a seated player who was not dealt both Jesters attempts to declare
slack->>router: declare_revolution
router->>rev: refuse (GD-023: not this seat's revolution to call)
end
end
router->>slack: ephemeral ack (declared / declined / refusal text)
```

Extended commentary on the two inline notes above (the `round` pause and the
`rev` decline window), kept as prose because it is explanation, not diagram
structure:

On the `round` pause: the prompt that follows is rendered off that committed
pause by the same `commands` -> `presentation` view path every other rendered
surface takes (`http_api.render_view` dispatching to
`presentation.render_revolution_prompt`), which is why the arrow is drawn from
`router` rather than from `round` — the engine emits no views of its own.

This flow no longer has an unanswered-window gap, and the gap list below is
deliberately shorter than it was. A committed window writes a pacing
deadline whose `awaiting_seat` is the holder, so this pause enters
`feat.pacing.notify-and-stall`'s reminder/stall path like any other awaited
action: the holder is privately re-prompted at the reminder interval, and past
the stall threshold the scheduler resolves the window by routing
`decline_revolution` as the holder — GD-023's own default, since a revolution
may be declined but never declared for a silent player (D-016).

Known, deliberately open gap (tracked separately, not this flow's to close):

1. The refusal text itself is a private, one-bit side channel: a seated
   player who is not the window's named seat and attempts `declare_revolution`
   receives a refusal that distinguishes "a window is open, and it is not
   yours" (GD-023) from "no window is open" (GD-025a) — telling that
   *specific querying player*, privately, whether some seat currently holds
   both Jesters. "Never announced PUBLICLY" above is deliberately scoped: it
   promises no channel-wide post, not that no seated player can ever infer
   anything by asking. See `req~dom.dalmuti4.revolution~1`'s Obstacles in
   `01_spec.md` for why this is accepted rather than closed.

Do not read this diagram as showing every exit from the paused state — it
shows only the two answers a holder can give, not the third exit when nobody
answers at all (the scheduler's auto-decline, drawn in
`feat.pacing.notify-and-stall` below) or what a wrong-seat query leaks.

## flow: feat.pacing.notify-and-stall

covers: the player whose turn it is is notified privately; a reminder is issued at most once per interval (edge); the process was down when an action came due (edge); a round paused on its exchange runs on the window's own clocks (edge); a stalled player is passed for, never played for (failure)

```mermaid
sequenceDiagram
participant sched as dom.dalmuti4.scheduler
participant store as dom.dalmuti4.repository
participant remind as dom.dalmuti4.reminders
participant stall as dom.dalmuti4.stall-handling
participant notify as dom.dalmuti4.notifications
participant trick as dom.dalmuti4.trick-cycle
participant rev as dom.dalmuti4.revolution
participant tax2 as dom.dalmuti4.taxation
participant view as dom.dalmuti4.rendering
participant plat as dom.dalmuti4.adapter-interface
sched->>store: scan_due_deadlines
sched->>remind: evaluate_reminder_policy
remind->>notify: issue_reminder
notify->>view: render_turn_prompt
view->>plat: send_private
opt the SECOND reminder, for an ordinary turn wait (D-027)
remind->>view: render_announcement (public mention naming the awaited seat — already the board's own "Turn:" line; a PAUSED round gets no mention, its awaited seat may be the hidden holder)
view->>plat: post_public
end
alt the stall threshold elapsed during a live trick
sched->>stall: classify_due_action
stall->>trick: auto_pass
stall->>view: render_announcement
view->>plat: post_public
else the awaited action is a revolution declaration nobody answered
sched->>stall: classify_due_action (window checked BEFORE trick_state — a paused round still reads trick_open)
stall->>rev: decline_revolution (routed as the holder, not written — GD-023's default; never declared for them)
stall->>view: render_announcement
view->>plat: post_public (never the holder — req~q.security~1; names the new leader on a settle, and NOBODY when the decline opens a taxation-choice window, since no leader exists yet)
else the awaited action is a lead that cannot be auto-played
stall->>view: escalate_to_host
else the awaited action is a taxation choice nobody finished (a `taxation-choice` game, D-023)
sched->>stall: classify_due_action (window checked ABOVE the null-seat guard — several seats are owed, no single one is "the" awaited seat)
stall->>tax2: taxation_default (direct commit; every made pick kept, every absent one takes the digest default; the resumed round's deadline rides the same commit)
stall->>view: render_announcement
view->>plat: post_public (names the new leader, never a card)
else the awaited action is a host who never started an OPEN lobby (7 days, D-003)
sched->>stall: classify_due_action
stall->>view: expire_lobby (direct commit: lobby.host_inactive's open branch auto-cancels; announced)
view->>plat: post_public
end
opt the process was down when a deadline came due
sched->>store: read_absolute_deadlines
end
```

## flow: feat.recovery.status

covers: a player whose turn prompt is gone asks where the game stands; a code names the game from a direct message that holds none (edge); a player in two games can tell which game a message came from; a status changes nothing and reaches nobody else (edge)

```mermaid
sequenceDiagram
participant slack as dom.dalmuti4.adapter-slack
participant http as if.api-contract
participant router as dom.dalmuti4.command-router
participant codes as dom.dalmuti4.game-codes
participant recover as dom.dalmuti4.recovery
participant store as dom.dalmuti4.repository
participant view as dom.dalmuti4.rendering
participant plat as dom.dalmuti4.adapter-interface
slack->>http: status
http->>router: route
alt the command names a game by its token
router->>codes: looks_like_code
router->>store: load_live_game (a code or an id, under the same live-status filter)
router->>codes: token_resolved_to_game_id (once, the moment the record is confirmed; everything downstream reads an id)
else the command names nothing
router->>store: load_by_channel
end
router->>recover: status_answer (returns before apply_command and commit_turn, so no version moves)
router->>store: write_audit
opt something is pending on the caller's own seat
recover->>view: render_turn_prompt (to the caller alone; no other seat is prompted)
view->>plat: send_private (named for its game on the first line, as every private message is: a DM has no channel around it to say which game sent it)
end
http->>view: render_status (the table in the board's own words, and the caller's hand)
http->>slack: private response
```

## flow: feat.recovery.refusals-and-reissue

covers: a taxation pick refused as stale gets its picker back (edge); a token naming no live game is refused (failure); a stranger who knows the code is still denied (failure)

```mermaid
sequenceDiagram
participant slack as dom.dalmuti4.adapter-slack
participant router as dom.dalmuti4.command-router
participant access as sec.access-control
participant recover as dom.dalmuti4.recovery
participant store as dom.dalmuti4.repository
participant view as dom.dalmuti4.rendering
participant plat as dom.dalmuti4.adapter-interface
slack->>router: status or tax, naming a game by its token
router->>store: load_live_game
alt the token matches no live game
router->>store: write_audit (command.no_game)
router->>slack: refused naming the token (an ended game's code has returned to the namespace)
else the caller holds no seat in the named game
router->>access: authorize
access->>router: deny_not_seated (the token buys its holder nothing a seat does not already give)
router->>slack: denial text
else a taxation pick claims a version the window has moved past
router->>recover: stale_taxation_reissue (rendered from the current aggregate, so the buttons are live)
recover->>view: render_taxation_prompt
view->>plat: send_private
router->>slack: refused stale, carrying the fresh picker in the same delivery and committing nothing
end
```

## flow: feat.achievements.earn-and-tell

covers: a first finished game unlocks its badges for their earner; a badge already held is claimed no second time (edge); two turns cross one bar at the same instant (failure); a fold that fails part-way costs the badges and not the turn (failure); a lost commit never reaches the fold (failure)

```mermaid
sequenceDiagram
participant slack as dom.dalmuti4.adapter-slack
participant router as dom.dalmuti4.command-router
participant badges as dom.dalmuti4.achievements
participant legal as dom.dalmuti4.legal-plays
participant store as dom.dalmuti4.repository
participant view as dom.dalmuti4.rendering
participant plat as dom.dalmuti4.adapter-interface
slack->>router: play_cards
router->>badges: fold (this turn's plays into one delta per player)
badges->>legal: enumerate_legal_plays (the held-a-legal-reply measure, restated here so no edge runs back)
router->>store: commit_turn_with_stats (the deltas ride the turn's own transaction)
alt the commit reaches the claim
store->>badges: apply_delta (under each player's row lock, taken in player order)
store->>badges: evaluate (which bars the merged counters now clear)
alt a claim row is inserted
store->>router: new_claims
router->>view: render_achievement_unlocks
view->>plat: send_private (one private notice per earner, no action to press, nothing in the channel)
else the badge is already held, or a sibling transaction inserted it first
store->>router: no_new_claims (the counters still move; exactly one transaction has anything to tell)
else the fold raises part-way
store->>router: badges_rolled_back (no player keeps a row, and the turn keeps its receipt)
end
else the commit is refused on a version conflict
store->>router: version_conflict (no player row is even locked, and earlier badges stand unchanged)
end
router->>slack: ephemeral ack
```

## flow: feat.achievements.browse

covers: a player who has never played has a record to read (edge); a player browses their badges where there is no game at all; a locked secret's solution reaches nobody who has not earned it; a record that cannot be read is not reported as an empty one (edge); an erased player's career is deleted outright (edge)

```mermaid
sequenceDiagram
participant slack as dom.dalmuti4.adapter-slack
participant http as if.api-contract
participant authn as sec.authn
participant router as dom.dalmuti4.command-router
participant badges as dom.dalmuti4.achievements
participant store as dom.dalmuti4.repository
participant privacy as data.privacy
participant view as dom.dalmuti4.rendering
slack->>http: achievements
http->>authn: verify_request
http->>router: route (answered before any game is loaded, and open to anyone by declaration)
router->>store: write_audit (accepted; no game loaded and nothing committed)
alt the workspace has an installation and both reads carry
http->>store: load_achievement_state
http->>badges: evaluate (an all-zero record earns nothing; a locked secret's row carries its hint alone)
http->>view: render_achievements_page (the index, or one named category, within one message)
else the workspace holds no installation, or the repository carries neither read
http->>view: render_achievements_page (the zero-state page, naming what to do to open it)
else a read that exists fails
http->>slack: the read says so rather than reporting no badges, and is counted as the fault it is
end
opt the player is erased
store->>privacy: stats_and_claims_deleted_outright (an explicit DELETE per table, across every installation; another player's record survives)
end
http->>slack: private response
```
