# Exclusions

Concern-level exclusions ratified at Phase 1 triage (2026-07-18):

- q.portability: single deployment target (Railway); environment portability covered by rt.config + rt.dependencies
- sec.session: no self-managed sessions; every inbound request independently verified via platform signature/token
- sec.crypto: low data sensitivity; TLS terminated by Railway/platforms; secrets handled via environment (rt.config)
- ops.performance-efficiency: trivial load; smallest instance; sizing folded into ops.cost
- data.retention: no regulated data; finished-game pruning is domain housekeeping, not a retention policy
- if.i18n: English-only v1

---

Symbol-level exclusions ratified at close-out (2026-08-04), from
`/decomp_validation` check 8 ("every symbol the decomposition names is
reachable from production code"). Each is a `src/` function some decomposition
artifact names that no `src/` code calls or registers. Recorded here so the
check has an explicit answer rather than a standing silent NO.

- `engine.round.abandon_round` (`src/dalmuti4/engine/round.py`) — named by
  `02_logic.md`, 2 test references, no production caller. Unreachable BY
  CONSTRUCTION: no seat can be released mid-round, because `leave` is
  lobby-only (`engine.game` routes it through `lobby.leave` against
  `min_players`) and there is no mid-round equivalent. `02_logic.md`'s
  flow-exempt note already states this and retains the two `abandon_round` rows
  as the ratified design for mid-round seat release. The announcement each row
  promises is part of that design and is not owed by any shipped code — which
  is also why those two rows are the only entries in check 7's
  `logic_effect_gaps` that are real rather than classification artifacts.
  Reopening condition: a mid-round `leave` is added.

- `engine.taxation.compensate` (`src/dalmuti4/engine/taxation.py`) — named by
  `02_logic.md` and `05_flows.md`, 5 test references, no production caller.
  Unreachable for the same reason: its only caller in the design is the
  `taxation | abandon_round` row above. It is the compensating half of the
  taxation saga and is kept tested so that the saga is complete the day
  `abandon_round` becomes reachable; a saga with an untested compensation is
  worse than one with an uncalled one. Reopening condition: as above.

- `pacing.resume_after_restart` (`src/dalmuti4/pacing.py`) — no production
  caller. It NAMES the active games still awaiting a turn, which are the ones
  whose prompt would be re-issued on boot; it re-issues none, and
  `app.build_app` starts the scheduler without a boot pass. Kept unwired
  deliberately: `req~dom.dalmuti4.notifications~1`'s obstacle asks that a lost
  prompt be recorded and re-issued "on the player's next interaction", and the
  reminder interval plus the next commit already do the re-issuing — a
  startup sweep would re-post prompts nobody asked for after every deploy,
  which is a behaviour change the obstacle does not call for. Its sibling
  `record_delivery_failure` IS wired now (both delivery loops, through
  `http_api._record_prompt_delivery_failure`), so the "recorded" half is
  discharged by shipped code. Reopening condition: a deployment reports lost
  prompts surviving past one reminder interval.

- `telemetry.reset` (`src/dalmuti4/telemetry.py`) — named by `02_logic.md`,
  6 test references, no production caller. Test support by design, and its own
  docstring says so ("Zero every counter. Test support only."). Production must
  never zero its counters, so a production caller would be the defect. Not
  reopening; this one is correct as it stands.
