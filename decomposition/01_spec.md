# 01 — Specification (EARS)

Draft accumulated during the Phase 1-2 checkpoint walk; completed in Phase 3.
One requirement per retained/domain node; formats per references/ladder.md.

## Ontology-tier requirements (Phase 1)

### req~q.functional-suitability~1  [priority: must]

The system shall provide complete async games of the selected variant — lobby
creation through round completion and standings — where every player-visible
message is derived solely from validated, server-side game state.
Acceptance: every headline feature has Gherkin scenarios in 04_acceptance.md,
each backed by an executable acceptance test.
  [test: tests/test_gate_q_functional_suitability.py::test_every_feature_has_scenarios_each_linking_a_collectable_test]
Obstacles: unclassifiable play (If a play cannot be validated against the
           selected variant's ruleset, then the system shall reject it, leave
           game state unmodified, and log an integrity event);
           mid-update crash (If processing fails after a play is accepted but
           before state is fully written, then the system shall present the
           game in its pre-play state — state transitions are atomic).

### req~q.performance~1  [priority: should]

When a platform interaction (slash command, button press) arrives, the system
shall acknowledge it within the platform's response deadline, delivering any
slow work as a follow-up message.
Fit: scale=interaction ack latency; meter=p95 over an integration run against
a local platform mock; target=ack <= 500 ms p95 (Slack hard deadline: 3 s).
Acceptance: integration test drives 100 interactions through the local mock
and asserts ack p95 <= 500 ms; load envelope per A-001.
Obstacles: slow downstream work (If an interaction's processing cannot
           complete within the ack deadline, then the system shall acknowledge
           immediately and post the outcome asynchronously via the platform's
           follow-up mechanism).

### req~q.compatibility~1  [priority: must]

The system shall interoperate with Slack (slash commands, interactivity, Web
API) and Mattermost (slash commands, interactive message actions, REST API)
through a platform-adapter interface defined in game intents (prompt turn,
show hand privately, announce publicly), such that the game engine contains no
platform-specific code. The Slack Events API is deliberately NOT among these:
nothing handles `url_verification` or `event_callback`, so no `/slack/events`
route is declared and a POST to that path is refused 404 rather than
advertising a capability the system does not have.
Acceptance: per-platform contract tests run documented payload fixtures
through each adapter; the engine test suite imports no platform SDK.
  [test: tests/test_gate_q_compatibility.py::test_engine_imports_no_platform_sdk]
Obstacles: platform schema drift (If an inbound payload fails the adapter's
           schema expectations, then the system shall reject it, log the
           mismatch, and answer with an "unsupported action" message);
           feature asymmetry (If a platform lacks a capability an intent
           needs, then its adapter shall render the documented fallback,
           never silently dropping the intent);
           inbound redelivery (If the platform redelivers an already-processed
           event, then the system shall process it idempotently, deduplicating
           by platform event id).

### req~q.security~1  [priority: must]

The system shall treat player hands and undisclosed piles as access-controlled
data: hand contents are disclosed only to the owning player via
platform-private delivery, and no public message, log line, or error output
shall reveal hidden card information. Concrete controls delegate to the sec.*
subtree.
Where a variant renders a rank as something other than its number
(req~ux.presentation~1's card faces), the disclosure check shall recognize a
hidden card by BOTH spellings — its internal number and its face — so a
rendering decision cannot narrow what the check can see.
Acceptance: leak test renders every public outbound intent from populated game
states and asserts no hidden-card identifiers appear, in each variant's own
vocabulary; log-scrub audit covers hand contents.
  [test: tests/test_gate_q_security.py::test_public_intents_leak_no_hidden_cards]
  [test: tests/test_president_faces.py::test_a_leaked_deuce_is_caught_by_its_face_not_its_number]
  [test: tests/test_president_faces.py::test_great_dalmutis_gate_behaviour_is_unchanged]
Obstacles: a leak gate blinded by a display change (the check compares hidden
           ranks against the text of a public surface; If a surface spells a
           rank as a face, then a leak carrying only that face matches no
           numeral and the gate goes quietly blind for a whole variant, so both
           spellings are checked and the variant whose ranks are its own numbers
           is pinned to unchanged behaviour);
           leak via diagnostics (If an error or log entry serializes game
           state, then hand and pile contents shall be redacted);
           private surface degrading to public (If private delivery of hand
           data fails, then the system shall withhold the disclosure entirely,
           never falling back to a public surface);
           predictable shuffle (the deal shall use a cryptographically secure
           RNG; If a deterministic seed is configured outside test mode, then
           the system shall refuse to start).

### req~q.usability~1  [priority: should]

The system shall make a turn playable from the channel context in at most two
interactions (open turn prompt, then choose play), with current table state
summarized in the prompt.
Acceptance: flow walkthrough of the turn prompt confirms two-interaction play
for every legal-play class in both variants.
Obstacles: oversized option set (If the legal-play set cannot fit a single
           message's controls, then the adapter shall present a structured
           picker — rank, then count — rather than silently truncate options).

### req~q.reliability~1  [priority: should]

While a game is active, the system shall resume correct operation after a
process restart or redeploy with no loss of confirmed plays (recovery point =
last acknowledged action).
Acceptance: restart test — kill the process mid-game after an acknowledged
play, restart, and assert the game resumes with that play applied.
Obstacles: lost turn prompt (If a turn prompt was not deliverable, then the
           system shall re-issue it at next startup or on the next inbound
           event touching that game).

### req~q.maintainability~1  [priority: should]

The system shall keep three module seams inviolate: the engine (pure rules)
imports no storage or platform code; adapters touch the engine only through
the intent interface; construction happens only in the composition root.
Acceptance: import-contract check runs in the gate suite and fails on any
cross-seam import.
Obstacles: seam erosion (If a forbidden cross-seam import appears, then the
           lint gate shall fail the build).

### req~q.rules-fidelity~1  [priority: must]

The system shall implement each variant in conformance with its vendored,
clause-numbered rules digest — Great Dalmuti per the official Wizards of the
Coast rulebook PDF (Garfield, 1995 edition), President per the
pagat.com "President" basic game, both cross-checked against Wikipedia and
retrieved 2026-07-19 — and every deliberate deviation from, or ruling on a
silence in, a digest clause shall be recorded in decisions.md before
implementation (see D-004, D-005).
The vendored digests (src/dalmuti4/rules/dalmuti.md, president.md) are the
oracles; live sources are not.
Acceptance: every digest clause maps to >= 1 conformance test citing its
clause id; a clause-coverage check fails on uncited clauses.
  [test: tests/test_gate_q_rules_fidelity.py::test_every_digest_clause_cited_by_a_test]
Obstacles: silent oracle (If the digest does not decide a case the engine must
           decide, then the ruling shall be recorded as a decision with a new
           clause id before implementation);
           house-rule expectations (If a player disputes a ruling, then the
           in-chat rules command shall display the exact digest in force);
           live-source drift (the digest is vendored and immutable; updating
           it is a decision, not a fetch).

### req~sec.authn~1  [priority: must]

The system shall authenticate every inbound HTTP request as originating from a
configured workspace — Slack via signing-secret HMAC verification (v0 scheme,
timestamp-window checked, constant-time compare), Mattermost via per-webhook
token comparison — and shall take player identity exclusively from the
authenticated payload's platform user id, never from a user-supplied field.
Acceptance: signature tests — valid signature accepted; tampered body, stale
timestamp, and wrong token each rejected with 401 before any game-state read.
  [test: tests/test_gate_sec_authn.py::test_tampered_and_stale_requests_rejected]
Obstacles: replay (If a Slack request's timestamp is outside the +/-5-minute
           window, then the system shall reject it before parsing the body);
           unauthenticated route added later (If a route is not explicitly
           wrapped by platform authentication, then requests to it shall be
           rejected — deny-by-default middleware, health endpoint exempted
           explicitly);
           missing secret (If a required signing secret or token is absent at
           startup, then the system shall refuse to start naming the variable
           — see rt.config).

### req~sec.access-control~1  [priority: must]

The system shall enforce action-level authorization on every command: lobby
management (start, cancel, kick) is host-only; play/pass is
current-seated-player-only; hand viewing is owning-player-only; joining an
open lobby is any channel member. Authorization denials shall name the
required role.
Acceptance: authz matrix test exercises every command x role cell for
allow/deny as specified.
  [test: tests/test_gate_sec_access_control.py::test_authz_matrix]
Obstacles: absent host (If the host is inactive past a configured threshold,
           then host controls shall become claimable by any seated player;
           open lobbies auto-cancel instead — thresholds pinned in the
           dom stall-handling node);
           authz drift (If a command handler declares no required role, then
           dispatch shall reject the command — deny-by-default);
           actor spoofing (identity always from the authenticated payload —
           discharged by sec.authn).

### req~sec.input-validation~1  [priority: must]

The system shall validate every inbound payload against a typed schema before
dispatch — platform envelope in the adapter, command arguments and card
selections in the command layer — rejecting unparseable or out-of-domain input
with a user-visible reason and no state change.
Acceptance: fuzz/negative tests — malformed envelopes, unknown actions, and
out-of-domain card selections are rejected without touching game state.
  [test: tests/test_gate_sec_input_validation.py::test_malformed_input_rejected_without_state_change]
Obstacles: crafted play payloads (If a play names cards the player does not
           hold, or counts outside 1..hand size, then reject with the reason;
           validation runs against the server-held hand, never client-supplied
           state);
           oversized bodies (If a request body exceeds the configured cap of
           100 KB, then reject before parsing);
           markup injection (If user-controlled text is interpolated into an
           outbound message, then it shall be escaped for the target
           platform's markup, and broadcast mentions shall never be emitted
           from user input).

### req~sec.errors-logging~1  [priority: should]

The system shall emit a structured audit event for every authentication
failure, authorization denial, and rejected play, carrying game id, platform
user id, and outcome — and never carrying hand contents, signing secrets, or
bot tokens.
Acceptance: log-scrubbing test asserts secret and hand values never appear in
emitted records, including exception paths.
Obstacles: leak via exception traces (If an unhandled exception is logged,
           then its payload shall pass the same redaction filter as normal
           records).

### req~sec.api~1  [priority: should]

Where the service exposes HTTP endpoints, the system shall accept only the
declared platform webhook routes plus a health endpoint, applying
authentication middleware to all non-health routes and rate-limiting inbound
requests per workspace.
Acceptance: route inventory test asserts no undeclared route responds, and a
burst test confirms limiting engages at the configured threshold.
Obstacles: unbounded inbound burst (If a workspace exceeds the configured
           request rate, then the system shall shed excess requests with a
           retry-after response rather than degrade all games).

### req~rt.config~1  [priority: should]

The system shall read all deployment configuration — platform credentials,
database URL, port, timers — from environment variables validated against a
declared schema at startup, with no secret committed to the repository.
Acceptance: config-load test — a complete environment boots; each missing or
malformed variable produces a named startup failure.
Obstacles: canned config (If a configured value is absent, unparseable, or
           recognized-but-unusable — e.g. a well-formed database URL whose
           driver is not installed — then the system shall refuse to start,
           naming the offending variable, and shall never fall back silently
           to a default).

### req~rt.backing-services~1  [priority: should]

The system shall attach its datastore as a resource resolved from
configuration and injected at the composition root, so that swapping the
backing instance requires no code change.
Acceptance: swap test — the suite runs the same repository contract tests
against two distinct configured instances.
Obstacles: backing service unavailable (If the datastore is unreachable when
           handling an interaction, then the system shall acknowledge, report
           a transient failure to the player, and leave state unchanged).

### req~rt.processes-stateless~1  [priority: should]

The system shall hold no game state in process memory across requests: every
interaction loads state from the datastore and writes it back before
responding.
Acceptance: restart-preserves-state test — restart between two interactions of
the same game and assert identical outcomes.
Obstacles: concurrent interactions on one game (If two interactions mutate the
           same game concurrently, then the second shall be serialized or
           rejected — no lost update; enforced by the persistence node's
           optimistic-version check, req~data.persistence~1).

### req~rt.logs-as-streams~1  [priority: could]

The system shall write structured JSON log lines to stdout as an unbuffered
event stream, with no log file management or rotation in-process.
Acceptance: log-format test asserts every emitted line parses as JSON with the
declared required keys.

### req~rt.disposability~1  [priority: must]

When the process receives SIGTERM, the system shall (a) stop accepting new
connections, (b) allow in-flight requests to finish their state write or roll
back cleanly within a 10-second drain window, and (c) exit with status 0.
The system shall additionally become health-ready within 10 seconds of start.
Each of the three shutdown clauses is owned by its own contract line; none may
be discharged by another.
Acceptance: boot_check spawns the entrypoint, probes health, sends SIGTERM,
and asserts exit 0 within the deadline; a unit test asserts the listener stops
accepting before the drain begins.
  [test: tests/test_gate_rt_disposability.py::test_sigterm_stops_accepting_then_drains_then_exits_zero]
Obstacles: SIGTERM mid-write (If the process is signalled while a request is
           writing game state, then that write shall complete or roll back
           whole — no partial game state is ever persisted);
           drain overrun (If in-flight requests do not finish within the drain
           window, then the system shall log the abandoned request count and
           exit anyway, rather than hang until the platform SIGKILLs it).

### req~rt.build-release-run~1  [priority: must] [shape: composition-root]

The system shall provide a single declared entrypoint, `python3 -m dalmuti4`,
that reads validated configuration, constructs the datastore, rule engines,
and enabled platform adapters, serves the health endpoint at
`http://127.0.0.1:8000/healthz`, and installs the signal handling required by
req~rt.disposability~1. Construction happens only here.
Acceptance: boot_check — spawn entrypoint, probe health, SIGTERM, exit 0.
  [test: tests/test_gate_rt_build_release_run.py::test_entrypoint_boots_and_serves_health]
Obstacles: unconstructed dependency (If a required dependency cannot be
           constructed at startup, then the process shall exit non-zero with
           the failing component named, never serving health while degraded);
           health lying (the health endpoint answers 200 once the process is
           live and composition succeeded, and reports each dependency's
           readiness explicitly in its body; If a dependency's readiness check
           fails or is unavailable, then that dependency shall be reported
           not-ready rather than omitted or assumed healthy — the endpoint
           never claims a readiness it has not verified).

### req~rt.dependencies~1  [priority: should]

The system shall declare every runtime dependency in `pyproject.toml` with a
committed `uv.lock`, such that a clean environment installs and imports the
package with no additional steps.
Acceptance: CI performs a clean-environment install from the lock file and a
cold import of the package.
Obstacles: undeclared transitive import (If a module imports a package absent
           from the manifest, then the clean-environment gate shall fail
           rather than the production boot).

### req~rt.dev-prod-parity~1  [priority: should]

The system shall execute its gate suite against the same datastore driver
production declares — PostgreSQL per D-002 — so that no persistence behaviour
is verified only against a substitute.
Acceptance: repository contract tests run against a real PostgreSQL instance
in CI; the lane is required, not optional.
Obstacles: substitute-only verification (If the production driver lane is
           unavailable, then the suite shall fail rather than silently pass on
           an in-memory substitute).

### req~ops.observability~1  [priority: should]

The system shall emit structured stdout logs plus counters for games created,
plays accepted, plays rejected, and platform API failures, and shall expose
current counter values on the health endpoint.
Acceptance: telemetry smoke test drives a game and asserts each counter
advances as specified.
Obstacles: silent stall (If a game remains in one state past its reminder
           threshold, then that condition shall be observable as a metric, not
           only as an unread channel message).

### req~ops.reliability-backups~1  [priority: could]

The system shall rely on the managed PostgreSQL provider's automated backups,
targeting RPO 24 hours and best-effort RTO, with the restore procedure
documented in the runbook.
Acceptance: runbook restore steps are documented and reviewed.

### req~ops.cost~1  [priority: could]

The system shall operate within a target of USD 20 per month at the A-001 load
envelope, on one smallest-tier Railway instance plus managed PostgreSQL, with
no polling loop that prevents the service from idling between turns.
Acceptance: cost report reviewed against the target after the first month.

### req~ops.deployment~1  [priority: must]

The system shall build and start from committed artifacts alone: a clean clone
plus configured environment variables shall produce a running service using
the committed Railway configuration, `pyproject.toml`, and `uv.lock`, with no
undocumented manual step. Required environment variables and platform app
registration (Slack scopes, Mattermost slash-command setup) shall be
documented in the README.
Acceptance: clean-clone build followed by boot_check against the shipped
artifact.
  [test: tests/test_gate_ops_deployment.py::test_clean_clone_builds_and_boots]
Obstacles: undocumented manual step (If deployment requires a step absent from
           committed artifacts or the README, then the clean-clone gate shall
           fail);
           schema drift on deploy (If pending migrations exist, then they
           shall be applied as an explicit release step before the new process
           serves traffic, never lazily on first request).

### req~data.model~1  [priority: must]

The system shall model game state as a Game aggregate root — channel-scoped,
carrying variant, lifecycle status, options, and a monotonic version — with
Installation, Seat, Round, Hand, Trick, Play, and EventReceipt as its related
entities. Cards shall be represented as rank-with-multiplicity (not distinct
instances), and hand mutation shall be multiset arithmetic. Plays shall be an
append-only record.
Acceptance: schema review confirms every entity, relation, and key; a
round-trip test constructs each entity and reloads it unchanged.
  [test: tests/test_gate_data_model.py::test_entity_round_trip]
Obstacles: duplicate-rank ambiguity (If a play names a rank the seat holds
           multiple copies of, then the selection shall be resolved by rank
           and count, never by card instance identity);
           orphaned game (If the owning installation or channel is no longer
           reachable, then the game shall be marked terminal rather than left
           resumable).

### req~data.persistence~1  [priority: must]

When an interaction mutates a game, the system shall load the Game aggregate
at version N, apply the action, and commit the new state with the appended
Play record in one transaction at version N+1; if the stored version is no
longer N, the system shall reject the action and re-prompt with current state.
Acceptance: round-trip and concurrency tests — state survives restart;
simultaneous mutations produce exactly one winner and no lost update.
  [test: tests/test_gate_data_persistence.py::test_concurrent_mutations_no_lost_update]
Obstacles: concurrent plays (If two interactions mutate one game
           concurrently, then the loser shall receive a "table has moved"
           response and the game state shall reflect exactly one of them);
           duplicate delivery (If an inbound platform event id already has an
           EventReceipt, then the system shall replay the recorded outcome
           instead of applying the action again);
           partial write (If the process dies mid-commit, then no partial game
           state shall be observable — the transaction boundary is the whole
           mutation; this discharges req~q.functional-suitability~1's
           mid-update-crash obstacle and req~rt.disposability~1's
           SIGTERM-mid-write obstacle).

### req~data.migration~1  [priority: should]

The system shall evolve its schema through versioned migration scripts applied
as an explicit release step, each with a tested forward path and a documented
rollback.
Acceptance: forward/back migration test runs each migration against a real
PostgreSQL instance.
Obstacles: failed migration (If a migration fails partway, then the schema
           shall remain at a known version and the release shall abort before
           the new process serves traffic).

### req~data.privacy~1  [priority: could]

The system shall store only the platform user id and cached display name as
personal data, no message content beyond game commands, and shall delete an
installation's games and seats when that installation is removed.
Acceptance: erasure round-trip test — removing an installation leaves no rows
referencing its users.
Obstacles: erasure destroying others' history (If a user requests erasure,
           then their seats shall be anonymized rather than their games
           deleted, preserving other players' records).

### req~if.api-contract~1  [priority: should]

The system shall document its external surface — the inbound platform webhook
routes and the health endpoint — with each route's expected payload shape and
response contract, and shall define the internal platform-adapter surface as
typed intents (prompt turn, show hand privately, announce publicly).
Acceptance: contract tests replay recorded platform payload fixtures through
each route and assert the documented responses.
Obstacles: platform payload drift (If a recorded fixture no longer matches the
           declared shape, then the contract test shall fail rather than the
           behaviour degrading in production).

### req~ux.accessibility~1  [priority: could]

The system shall render every game surface as text-first content: no meaning
carried by color or emoji alone, all card and turn state legible as plain
text, and all interactive elements labeled.
Acceptance: accessibility checklist review of each rendered surface.

### req~ux.presentation~1  [priority: must]

The system shall present six surfaces: a public channel game board updated in
place (variant, seat order with roles, current turn, pile to beat, cards
remaining per seat), a private hand view (cards grouped by rank with counts
plus legal plays), a private actionable turn prompt, a private recap of the
plays a seat missed since its last turn (delivered immediately before its
prompt whenever the window is non-empty), and public announcements for plays,
passes, trick wins, round end with the new hierarchy, and taxation.
Each message shall be self-sufficient — readable without reference to earlier
messages; for the history a seat missed, self-sufficiency belongs to the
prompt and recap delivered together, so history length never competes with
the prompt's actionable lines for one message budget.
The recap shall read OLDEST FIRST — one block per trick in the order the
round happened, ending on the trick the seat is being asked to answer, so that
the block nearest the prompt is the one the prompt is about. Each block shall
carry an emphasised label naming its trick and one line per row, so that a
player scans a column of plays and finds the trick boundaries in it, rather
than parsing a joined stream back into events. Where the window is incomplete,
each elision shall be marked against the end it describes: rows the delivery
cap dropped are named after the newest visible trick, and whole tricks the
message budget dropped are counted under the heading, in place of the tricks
they replaced — a trick spans several lines, so what the budget drops and what
the count names is the TRICK, never the line. Where a single trick exceeds the
budget on its own, and dropping tricks therefore cannot help, that trick's
OLDEST rows are dropped instead and counted in their place, so the newest state
always survives whole.
A pass the table made shall be named only to the seat it was made for, and
shall read as an ordinary pass to every other seat, so that no surface reports
that a seat held no legal reply. The play log keeps the distinction for the
dispute record; the recap withholds it, because a chosen pass carries no such
tell and the two must be indistinguishable for either to stay unreadable.
A set completed by wild cards is ONE set, and every surface naming its size —
board, pile line, this-trick line and the play log's recap — shall state the
folded total of naturals plus wilds, because that is the size the pile itself
was set to; a recap short by its wilds describes a play the rules would have
rejected.
Where a variant's ranks are an internal encoding rather than its card names,
every player-visible surface shall print the card face (President: 3-10, then
J, Q, K, A, 2) while every wire value, signed button context and parsed
contract stays internal. Great Dalmuti's ranks are its card names, so its
surfaces render unchanged.
The face vocabulary shall run in BOTH directions from one mapping: a player may
type back exactly what a surface printed for them, case-insensitively, and the
typed face shall resolve to its internal rank on every rank-naming argument of
the verbs that take one — `play`, and BOTH ranks of the typed taxation grammar
— before the engine or any rule contract sees the command. A vocabulary a
player can read but not type is half a vocabulary, and the player who types
what they were shown is answered by the card they meant. The resolution belongs
to the command layer rather than the adapters, because the variant is game
state: an adapter has not loaded the game and cannot know which deck's
vocabulary it is holding. Internal numbers stay accepted, so a surface printed
before the faces existed still works. Where a variant does not name a token, it
shall be passed through UNCHANGED to the engine's own unknown-rank refusal,
which names it back to the player, rather than mapped into some other card —
which is what makes a face token in Great Dalmuti a clean refusal instead of a
silent substitution.
Acceptance: flow walkthrough renders every surface from fixture game states
and confirms each is self-sufficient and complete; a wild-carrying recap is
rendered at the pile's own size; a multi-trick recap is asserted as a whole
block, because the reading order IS the contract and no fragment assertion
pins it; a capped window is asserted to mark each elision at its own end; a
recap holding both a chosen pass and a skip is asserted to render them alike
for every seat but the skipped one; a
sweep asserts no surface of a President game names an internal rank; the two
directions of the mapping are asserted separately and as a round trip over
every dealt rank of each variant.
  [test: tests/test_gate_ux_presentation.py::test_surfaces_render_self_sufficient]
  [test: tests/test_wilds_in_recap.py::test_the_recap_names_the_wild_a_set_was_completed_with]
  [test: tests/test_turn_recap.py::test_each_trick_gets_its_own_numbered_line_oldest_first]
  [test: tests/test_turn_recap.py::test_a_capped_window_keeps_the_marker_and_marks_the_elision]
  [test: tests/test_turn_recap.py::test_another_seats_skip_is_indistinguishable_from_a_pass]
  [test: tests/test_turn_recap.py::test_the_recap_tells_you_when_the_table_passed_for_you]
  [test: tests/test_rank_labels.py::test_president_ranks_render_as_card_faces]
  [test: tests/test_rank_labels.py::test_a_typed_face_resolves_to_its_internal_rank]
  [test: tests/test_rank_labels.py::test_typed_faces_are_case_insensitive]
  [test: tests/test_rank_labels.py::test_internal_numbers_stay_accepted_in_president]
  [test: tests/test_rank_labels.py::test_great_dalmuti_input_is_unchanged_and_rejects_faces]
  [test: tests/test_rank_labels.py::test_label_and_lookup_round_trip_for_every_dealt_rank]
  [test: tests/test_president_faces.py::test_a_typed_face_and_its_internal_number_are_one_command]
  [test: tests/test_president_faces_seam.py::test_no_surface_of_an_president_game_shows_an_internal_rank]
Obstacles: one direction edited without the other (the label and the lookup are
           one mapping; If either half changes, then the round-trip check over
           every dealt rank of each variant shall fail, rather than the system
           accepting a token no surface prints or printing a face nothing
           accepts);
           two vocabularies in one post (a renderer handed no variant prints
           internal ranks beside faces printed elsewhere, so a player is
           answered "you played 11" under a hand line reading J; If a surface
           names a rank, then the variant shall travel to it — with the intent
           and with the dispatch's own record — rather than being inferred or
           defaulted);
           a log row written before its field existed (If a stored play carries
           no wilds count, then it shall render exactly as it did before the
           field existed rather than as a play of unknown size);
           stale board (If a board render is produced from a game version
           older than the stored one, then it shall be discarded rather than
           overwrite the newer board);
           message-length limits (If a rendered surface would exceed the
           platform's message size limit, then it shall degrade to a compact
           rank-count rendering, never truncate mid-content);
           lost ephemeral prompt (If a player dismisses or loses their turn
           prompt, then a command shall re-issue it on demand).

## Domain-tier requirements (Phase 2)

### req~dom.dalmuti4.deck~1  [priority: must]

Where a variant is selected, the system shall construct that variant's deck
exactly as its digest specifies — Great Dalmuti: 78 numbered cards where rank r
has exactly r copies for r in 1..12, plus 2 Jesters, totalling 80 (GD deck
clause); President: a standard 52-card deck (PR deck clause) — and the deck's
card count shall be conserved across dealing and play.
Acceptance: property tests — per-rank multiplicity matches the digest, total
count matches, and deck composition is a pure function of variant alone.
  [test: tests/test_gate_dom_deck.py::test_deck_composition_matches_digest]
Obstacles: player-count adaptation (If the variant's digest requires removing
           or adding cards at a given player count, then deck construction
           shall apply that rule and the resulting count shall still be
           conserved);
           silent deck drift (If a constructed deck's multiset does not match
           the digest, then construction shall raise rather than deal a
           malformed deck).

### req~dom.dalmuti4.rank-ordering~1  [priority: must]

The system shall compare card ranks in the direction its variant's digest
declares — in Great Dalmuti a LOWER rank number is MORE powerful (rank 1, the
Dalmuti, beats rank 12, the Peon); in President a HIGHER card rank is MORE
powerful — such that "beats" is a strict total order over ranks within a
variant, with wild cards excluded from the ordering and resolved by
req~dom.dalmuti4.play-validation~1.
Acceptance: property tests — for distinct ranks exactly one of beats(a,b) /
beats(b,a) holds; the ordering is transitive and irreflexive; the digest's
designated most-powerful rank beats every other rank in that variant.
  [test: tests/test_gate_dom_rank_ordering.py::test_beats_is_strict_total_order_per_variant]
Obstacles: direction inversion (the single highest-consequence defect in this
           system — a game that runs but is backwards; If the ordering's
           direction disagrees with the variant digest's stated direction,
           then the property test shall fail, and the direction shall be
           declared as data per variant, never as a comparison operator
           hardcoded in shared logic);
           cross-variant comparison (If two ranks from different variants are
           compared, then the system shall raise rather than return a
           meaningless result).

### req~dom.dalmuti4.deal~1  [priority: must]

When a round begins, the system shall shuffle the constructed deck using a
cryptographically secure random source and distribute all cards one at a time
in seat order, such that every card is dealt exactly once and hand sizes differ
by at most one.
Acceptance: property tests — dealt hands partition the deck exactly; hand-size
spread <= 1; shuffle draws from a CSPRNG; a seeded deterministic source is
available only under an explicit test flag.
  [test: tests/test_gate_dom_deal.py::test_deal_partitions_deck_and_balances_hands]
Obstacles: predictable shuffle (If a deterministic seed is configured outside
           test mode, then the system shall refuse to start — discharges
           req~q.security~1's predictable-shuffle obstacle);
           card loss or duplication (If the union of dealt hands is not
           exactly the deck multiset, then the deal shall fail before any
           state is persisted).

### req~dom.dalmuti4.hand~1  [priority: must]

The system shall represent a hand as a multiset of rank-to-count entries and
shall support only total operations over it: add, remove-if-held, count-of-rank
and size — where removing cards a hand does not hold is rejected rather than
producing a negative count.
Acceptance: property tests — remove(add(h, c), c) == h; counts never negative;
size equals the sum of counts after any operation sequence.
  [test: tests/test_gate_dom_hand.py::test_hand_multiset_laws]
Obstacles: over-removal (If a removal names more copies of a rank than the
           hand holds, then the operation shall be rejected and the hand left
           unchanged);
           identity confusion (hands hold ranks with counts, never card
           instances — discharges req~data.model~1's duplicate-rank-ambiguity
           obstacle).

### req~dom.dalmuti4.play-validation~1  [priority: must]

When a player submits a play, the system shall accept it only if all hold: the
player occupies the seat the turn pointer names; every named card is held in
the required count; the play is a set of one rank (optionally completed by
wild cards); and either the trick is open (any set is a legal lead) or the play
beats the current pile per the variant's digest — matching the pile's card
count where the digest requires it, and out-ranking it per
req~dom.dalmuti4.rank-ordering~1. Rejections shall name the failing condition.
Acceptance: table-driven tests over the digest's legal and illegal play cases
per variant, plus property tests that acceptance implies the hand contains the
cards.
  [test: tests/test_gate_dom_play_validation.py::test_legal_and_illegal_plays_per_digest]
Obstacles: count mismatch (If the play's card count differs from the pile's
           and the digest requires matching counts, then reject naming the
           required count);
           cards not held (If the play names cards absent from the
           server-held hand, then reject without state change — never trust a
           client-supplied hand; discharges req~sec.input-validation~1's
           crafted-play obstacle);
           wild misuse (If wild cards are used in a way the digest forbids —
           for example an all-wild set where prohibited — then reject citing
           the digest clause).

### req~dom.dalmuti4.trick-cycle~1  [priority: must]

While a round is in its playing state, the system shall run tricks: the seat
the turn pointer names either plays a legal set or passes; passing does NOT
remove that seat from the trick — a player who passed shall be offered the turn
again when the pointer next reaches them, per GD-037 and PR-030; the trick ends
only when every player still holding cards passes consecutively following the
most recent play, and any intervening play resets that consecutive-pass count;
the player who made the last play then leads the next trick; and a player whose
hand empties goes out, is appended to the round's finish order, and is removed
from play permanently for that round.
Acceptance: transition-table tests covering every state/event/guard row, plus
rejection tests for out-of-turn and illegal events, and an explicit test that a
passed player is offered the turn again in the same trick.
  [test: tests/test_gate_dom_trick_cycle.py::test_transition_and_rejection_tables]
Obstacles: pass treated as elimination (the single most common house-rule
           error; If a seat that passed is skipped for the remainder of the
           trick, then the conformance test citing GD-037/PR-030 shall fail —
           only going out removes a seat from a trick);
           pointer over players who went out (If the pointer would advance to a
           seat with no cards, then it shall skip to the next seat still
           holding cards, and if none remains the round shall end — specified
           as an invariant in 02_logic.md);
           winner went out (If the player entitled to lead the next trick has
           emptied their hand, then the lead shall pass in seat order to the
           next player still holding cards, per GD-040);
           all remaining players pass (If every player still holding cards
           passes consecutively after the most recent play, then the trick
           ends, the pile is set aside out of play, and the last player to
           play leads).

### req~dom.dalmuti4.round-lifecycle~1  [priority: must]

The system shall run a round through the states dealing, taxation, playing and
complete: dealing distributes hands, taxation exchanges cards where a
hierarchy exists, playing runs tricks until at most one player holds cards, and
complete records the finish order and derives the next round's roles. Where
the variant defines a revolution, dealing can pause after hands are
distributed and before taxation begins, holding no current turn until that
declaration window resolves (req~dom.dalmuti4.revolution~1).
Acceptance: transition-table tests for the round machine, including the first
round (no hierarchy, taxation skipped) and the terminal transition.
  [test: tests/test_gate_dom_round_lifecycle.py::test_round_transitions]
Obstacles: first round has no hierarchy (If no prior round exists, then
           taxation shall be skipped and seat order shall be the join order or
           a random draw per the digest);
           round cannot complete (If players leave until fewer than the
           variant's minimum remain, then the round shall terminate as
           abandoned and the game shall not silently continue).

### req~dom.dalmuti4.taxation~1  [priority: must]

When a round with an established hierarchy begins, the system shall run the
card exchange its digest specifies — each lower-ranked player surrenders their
required number of best cards to the matching higher-ranked player, who returns
freely chosen cards — as an all-or-nothing exchange: either every required
transfer is applied or none is.
A high role choosing its own returns (the `taxation-choice` shape, D-023) may
send them one press at a time or name several ranks in one typed command on the
private surface the picker arrives on, with a game token so the command works
from a direct message that holds no game. Each named rank applies as one engine
pick inside a single commit. One picker is issued per owing seat per window, and
a pick re-prompts only the seat whose remaining count changed, so one seat's
press does not reach every other chooser's private surface.
Acceptance: saga tests — a completed exchange conserves every card and
transfers exactly the required counts; an aborted exchange restores all hands
to their pre-exchange state; typed-grammar tests assert two ranks apply as two
engine picks in one commit and that a pick re-prompts only the changed seat.
  [test: tests/test_gate_dom_taxation.py::test_exchange_is_atomic_and_conserves_cards]
  [test: tests/test_typed_taxation.py::test_two_ranks_apply_as_two_engine_picks_in_one_commit]
  [test: tests/test_typed_taxation.py::test_a_pick_re_prompts_only_the_seat_whose_count_changed]
Obstacles: a rank refused mid-command (If a rank named after an accepted one is
           refused, then the accepted picks shall stand and the acknowledgement
           shall name both what moved and what did not — discarding a pick the
           player made correctly would be a worse answer than a partial one;
           where the FIRST named rank is refused nothing has applied, so the
           whole command is an ordinary refusal, audited and receipted like any
           other);
           participant never responds (If a player owing a chosen return has
           not acted within the stall threshold, then the system shall apply
           the digest's default selection on their behalf and announce that it
           did so — never leaving the round blocked indefinitely);
           partial exchange (If any transfer in the exchange fails, then all
           transfers in that exchange shall be rolled back — compensation is
           the saga's forward path in reverse);
           revolution supersedes (If a revolution is declared per
           req~dom.dalmuti4.revolution~1, then taxation shall be cancelled
           before any transfer is applied).

### req~dom.dalmuti4.role-assignment~1  [priority: must]

When a round completes, the system shall map the finish order to the next
round's roles per the variant digest — first to finish takes the highest role,
last takes the lowest, and intermediate players take the middle roles — and
shall seat players in role order for the next round.
Acceptance: table tests over each supported player count asserting the exact
role assignment and seat order the digest specifies.
  [test: tests/test_gate_dom_role_assignment.py::test_finish_order_maps_to_roles_per_player_count]
Obstacles: odd player counts (If the player count leaves unpaired middle
           positions, then those players shall take the digest's neutral
           middle role and exchange no cards);
           player departed mid-round (If a player in the finish order is no
           longer in the game, then role assignment shall compact the
           remaining order rather than assign a role to an absent player).

### req~dom.dalmuti4.lobby~1  [priority: must]

The system shall run a lobby per channel through open, starting, started and
cancelled: any channel member may join or leave while open, the host may start
once the variant's minimum player count is met, and starting seats the players
and begins round one.
Acceptance: transition-table tests including join, leave, duplicate join,
under-minimum start, host cancel and the absent-host takeover path.
  [test: tests/test_gate_dom_lobby.py::test_lobby_transitions_and_rejections]
  [test: tests/test_gate_dom_lobby.py::test_absent_host_cannot_deadlock_the_lobby]
Obstacles: too few players (If start is requested below the variant's minimum,
           then reject naming the minimum and leave the lobby open);
           duplicate join (If a player already seated joins again, then the
           request shall be a no-op with an informational reply, never a
           second seat);
           absent host (If the host takes no action for the configured
           inactivity threshold, then an open lobby shall auto-cancel and a
           started game's host controls shall become claimable by any seated
           player — discharges req~sec.access-control~1's absent-host
           obstacle).

### req~dom.dalmuti4.command-router~1  [priority: must]

When a validated platform command arrives, the system shall resolve it to
exactly one handler, enforce that handler's declared required role before
executing it, and reply with a user-visible reason when no handler matches or
the role check fails.
Acceptance: dispatch tests over every command, and authz tests asserting a
handler declaring no required role is refused dispatch.
  [test: tests/test_gate_dom_command_router.py::test_dispatch_and_role_enforcement]
Obstacles: undeclared authorization (If a handler declares no required role,
           then dispatch shall refuse it — deny-by-default, discharging
           req~sec.access-control~1's authz-drift obstacle);
           unknown command (If no handler matches, then reply with the
           supported command list and change no state).

### req~dom.dalmuti4.rendering~1  [priority: must]

The system shall render game state into platform-neutral view intents — board,
private hand, turn prompt, recap and announcement — such that each rendered intent is
self-sufficient, carries the game version it was rendered from, and contains
hidden card information only in intents targeted at the owning player.
Acceptance: rendering tests over fixture states assert self-sufficiency, and a
leak test asserts no public intent contains another player's card data.
  [test: tests/test_gate_dom_rendering.py::test_public_intents_contain_no_hidden_cards]
Obstacles: hidden-information leak (If an intent's audience is public, then
           its payload shall be built from the public projection of game
           state only — discharges req~q.security~1's disclosure clause);
           stale render (If an intent is rendered from a version older than
           the stored game version, then the adapter shall discard it rather
           than overwrite a newer board — discharges req~ux.presentation~1's
           stale-board obstacle);
           size limit (If a rendered intent exceeds the platform's size limit,
           then it shall degrade rather than truncate — to the compact
           rank-count form, or for a recap to an explicit elision of whole
           oldest trick groups named by a printed count).

### req~dom.dalmuti4.adapter-interface~1  [priority: must]

The system shall define the platform boundary as a typed intent protocol —
post public message, update public message in place, send private message,
prompt with actions — plus an inbound command shape, such that the engine
depends only on this protocol and never on a platform SDK.
Acceptance: import-contract test asserts no engine module imports a platform
SDK; protocol conformance tests run both adapters against the same intent
suite.
  [test: tests/test_gate_dom_adapter_interface.py::test_both_adapters_satisfy_the_protocol]
Obstacles: capability gap (If a platform cannot express an intent natively,
           then its adapter shall render the documented fallback and report
           success or failure explicitly, never silently dropping it —
           discharges req~q.compatibility~1's feature-asymmetry obstacle);
           protocol drift (If an adapter implements an intent set differing
           from the protocol, then the conformance test shall fail).

### req~dom.dalmuti4.adapter-slack~1  [priority: must]

The system shall translate Slack inbound events — slash commands, block
actions — into engine commands after signature verification, and shall realize
outbound intents through the Slack Web API using ephemeral messages for private
delivery and message update for the in-place board.
Acceptance: fixture-driven contract tests replay recorded Slack payloads and
assert the resulting commands and outbound API calls.
  [test: tests/test_gate_dom_adapter_slack.py::test_slack_payloads_map_to_commands_and_intents]
Obstacles: acknowledgement deadline (If processing an interaction would exceed
           Slack's 3-second deadline, then the adapter shall acknowledge
           immediately and deliver the outcome via response_url —
           discharges req~q.performance~1's slow-work obstacle);
           event redelivery (If Slack retries an event already recorded in an
           EventReceipt, then the adapter shall replay the recorded outcome
           rather than re-execute the command);
           private delivery failure (If an ephemeral message cannot be
           delivered, then the adapter shall report failure and shall not
           fall back to a public post — discharges req~q.security~1's
           private-surface obstacle).

### req~dom.dalmuti4.repository~1  [priority: must]

The system shall persist and load the Game aggregate in PostgreSQL, exposing
load-at-version, commit-if-version-unchanged, append-play, and
record-event-receipt operations, where a commit whose stored version has moved
fails without writing.
Acceptance: repository contract tests run against a real PostgreSQL instance
(per D-002), including a concurrent-commit test asserting exactly one winner.
  [test: tests/test_gate_dom_repository.py::test_optimistic_commit_rejects_stale_version]
Obstacles: lost update (If two commits target the same version, then exactly
           one shall succeed and the other shall report a version conflict —
           discharges req~data.persistence~1's concurrency clause);
           duplicate event (If an event id already has a receipt, then its
           recorded outcome shall be returned without re-applying the
           command);
           datastore unavailable (If the connection fails during a commit,
           then the transaction shall abort whole and the caller shall receive
           a transient-failure result).

### req~dom.dalmuti4.notifications~1  [priority: must]

When the turn pointer moves to a seat, the system shall emit exactly one turn
notification to that seat's player, and when a round or game completes shall
emit the corresponding public announcement.
Acceptance: tests assert one notification per pointer move — including that a
replayed duplicate event emits none — and that completion announcements fire
exactly once.
  [test: tests/test_gate_dom_notifications.py::test_one_notification_per_pointer_move]
Obstacles: duplicate notification (If the same pointer move is processed
           twice, then the second shall emit no notification — keyed on game
           version, not on wall-clock time);
           delivery failure (If a notification cannot be delivered, then the
           failure shall be recorded and the turn prompt shall be re-issued
           on the player's next interaction — discharges req~q.reliability~1's
           lost-prompt obstacle).

### req~dom.dalmuti4.variant-registry~1  [priority: should]

The system shall resolve a variant identifier to its rule set — deck builder,
rank ordering, play rules, taxation schedule and role names — from a registry,
such that adding a variant requires no change to engine control flow.
Acceptance: registry tests assert both variants resolve to complete rule sets
and that an unknown identifier is rejected.
Obstacles: unknown variant (If a lobby names an unregistered variant, then
           creation shall be rejected listing the supported variants).

### req~dom.dalmuti4.legal-plays~1  [priority: should]

When a turn prompt is built, the system shall enumerate the distinct legal
plays available to that seat against the current pile, grouped by rank and
count, so the prompt can offer them directly.
Acceptance: tests assert every enumerated play passes validation and that no
legal play is omitted, over fixture hands in both variants.
Obstacles: combinatorial blow-up (If the number of distinct legal plays would
           exceed the prompt's control budget, then the prompt shall present a
           rank-then-count picker rather than truncate the option set —
           discharges req~q.usability~1's oversized-option-set obstacle).

### req~dom.dalmuti4.stall-handling~1  [priority: should]

While a game awaits a player action past its configured stall threshold, the
system shall take the least destructive documented action — passing on that
player's behalf during a trick unless the table has `manual_pass` enabled,
declining an unanswered revolution declaration on their behalf — announce any
auto-action publicly, and never play cards of the player's choosing for them,
and never take a rules-optional action for them. A `manual_pass` table keeps a
stalled mid-trick pass human-owned: the final reminder is delivered and no
scheduler action advances the turn.
The announce clause covers the STALL handler's time-based actions. The
no-legal-play auto-pass (D-022) is a different act — instant, deterministic,
and not a response to anyone's lateness — and D-022 ratifies it as publicly
silent: "has not acted in time" would be false, a per-skip announcement would
make a fast trick noisier than the manual one it replaced, and a skipped seat
still meets its own skip in its own summary. Every OTHER seat reads that skip
as an ordinary pass, in the summary as in the channel: the cascade fires only
where a seat holds no legal reply, so naming it would report that seat's cards
to everyone prompted afterwards — the same fact the public silence withholds.
The digest's default taxation selection is also a stall-safe default, with two
agents by game shape (D-016 (c) as amended by D-023): in a game without
`taxation-choice` the exchange runs headlessly inside the round's own commit —
no committed state awaits a choice, so the stall handler never acts — and
req~dom.dalmuti4.taxation~1's own await-returns step applies it; in an opted-in
game the committed state DOES await the high roles' picks, and an unanswered
window past the stall threshold is settled on the default by the scheduler,
announced, with the resumed round's deadline written in the same commit. That
threshold is the window's own (`TAXATION_STALL_THRESHOLD_HOURS`, D-029), not the
turn's: the window blocks every seat over a choice worth seconds, so it settles
sooner than a turn does.
Acceptance: tests assert auto-pass fires only past the threshold and only when
`manual_pass` is disabled, that a manual-pass stall consumes its final reminder
without advancing or looping, that no auto-action plays a card during a trick,
that an unanswered declaration window is declined rather than declared, that a
paused exchange defaults at the window's threshold rather than the turn's, and
that each auto-action is announced.
  [test: tests/test_gate_dom_stall_handling.py::test_a_window_defaults_at_its_own_threshold_not_the_turn_one]
Obstacles: irreversible auto-action (auto-action is limited to passing, to
           declining a revolution, and to taxation defaults, all recoverable in
           the next round — a decline costs the player only a revolution they
           never asked for, and the next deal is unaffected, which is why
           GD-023's "may, but is not required to" makes declining the rule's own
           default rather than an action taken on their behalf; If an
           auto-action would be a discretionary card play, or would TAKE a
           rules-optional action such as declaring a revolution, then the system
           shall not take it and shall escalate to the host or decline instead).

### req~dom.dalmuti4.reminders~1  [priority: should]

While a game awaits a player action, the system shall issue at most one
reminder per player per configured reminder interval, escalating from a private
nudge to a public mention only after the second interval.
The interval is a property of the KIND of wait, not of the game: a round paused
on its taxation exchange is re-prompted on the window's own faster interval
(`TAXATION_REMINDER_INTERVAL_HOURS`, D-029), because until the last owed card
arrives no seat at the table can act at all, while an ordinary turn — which
blocks only the seat after it — keeps the turn interval. A deadline row stores
both marks as absolute instants, so the kind of wait is decided once, when the
row is written, by the same read the later classification branches on.
Acceptance: tests assert reminder counts per interval, that no reminder is
issued once the awaited action has been taken, and that a paused window's
reminder and its bump both use the window interval while a turn keeps the turn
interval.
  [test: tests/test_gate_dom_reminders.py::test_a_taxation_window_paces_on_its_own_faster_pair]
  [test: tests/test_gate_dom_reminders.py::test_a_window_reminder_bumps_by_the_window_interval]
  [test: tests/test_gate_dom_reminders.py::test_the_window_pacing_leaves_the_turn_and_lobby_clocks_alone]
Obstacles: reminder spam (If reminders would exceed one per player per
           interval, then the additional reminders shall be suppressed);
           a bump that outruns its own threshold (If a paused window's reminder
           advanced by the turn interval, then the next nudge would land at or
           past the window's own stall threshold, where the settlement
           supersedes it — one nudge however long the window sat — so the bump
           reads the same interval the row was written with).

### req~dom.dalmuti4.scheduler~1  [priority: should]

The system shall run an in-process periodic tick that scans games for due
reminders and stall thresholds, where each tick is idempotent and a missed tick
is recovered by the next one evaluating absolute deadlines rather than elapsed
ticks.
Acceptance: tests assert that skipping ticks does not skip due actions and
that two overlapping ticks produce one action.
Obstacles: missed ticks across restart (If the process was down when an action
           came due, then the next tick shall still take it, because due-ness
           is computed from stored deadlines, not from tick counts).

### req~dom.dalmuti4.adapter-mattermost~1  [priority: must]

The system shall translate Mattermost inbound requests — slash commands and
interactive message actions — into engine commands after authenticating each
by the rule that shape admits: a slash command by its shared token, and an
interactive action by the signature the adapter embedded in the button's
`context`, because Mattermost sends no token at all on an interactive-action
callback. The system shall realize outbound intents through the Mattermost REST
API using ephemeral posts for private delivery and post update for the in-place
board.
Acceptance: fixture-driven contract tests replay recorded Mattermost payloads
and assert the resulting commands and outbound API calls.
  [test: tests/test_gate_dom_adapter_mattermost.py::test_mattermost_payloads_map_to_commands_and_intents]
Obstacles: capability differences (If a Mattermost interactive element cannot
           express an intent as Slack does, then the adapter shall use the
           documented fallback rendering and report it, never dropping the
           intent);
           acknowledgement deadline (If processing a slash command or an
           interactive action would outlast Mattermost's own wait for the
           webhook response, then the adapter shall acknowledge immediately
           and deliver the outcome as a separate post, so outbound REST
           latency never delays the acknowledgement — discharges
           req~q.performance~1's slow-work obstacle);
           event redelivery (If a redelivered interaction derives an event id
           already recorded in an EventReceipt, then the recorded outcome
           shall be replayed rather than the command re-executed — Mattermost
           carries no event id of its own, so the id is derived from the post
           and action ids and is identical across deliveries of one click);
           private delivery failure (If an ephemeral post cannot be delivered,
           then the adapter shall report failure and shall not fall back to a
           public post — discharges req~q.security~1's private-surface
           obstacle);
           unauthenticated callback (If an interactive callback arrives — as
           every one does — carrying no token and no Authorization header,
           then the adapter shall authenticate it from the signature it wrote
           into the button's own `context`, and shall refuse a callback whose
           context is unsigned or edited, rather than either trusting the
           callback or refusing every button press).

### req~dom.dalmuti4.rules-digest~1  [priority: should]

The system shall load the vendored rules digests as a clause registry keyed by
clause id, expose the digest in force to players on request, and make each
clause citable by conformance tests.
Acceptance: tests assert every clause id in each digest is loadable and that
the rules command returns the digest for the game's variant.
Obstacles: uncited clause (If a digest clause is cited by no conformance test,
           then the clause-coverage check shall fail — discharges
           req~q.rules-fidelity~1's acceptance).

### req~dom.dalmuti4.revolution~1  [priority: could]

Where the variant's digest defines a revolution, the system shall detect the
declaring condition in a dealt hand (GD-023: holding both Jesters, Great
Dalmuti only per D-008) and open a declaration window naming the qualifying
seat, immediately after the deal and before taxation begins (GD-025a). The
named seat may decline — taxation then runs exactly as it would have for a
non-qualifying deal, and declining is final for that deal — or declare,
which cancels the exchange outright and, only when the declarer is the
Greater Peon, reverses the entire hierarchy so every player swaps places
with their opposite and the former Greater Peon leads (GD-024, GD-026); any
other qualifying declarer cancels taxation with the hierarchy and the
leader unchanged. The outcome is announced to the table before play begins;
the pending window itself is never announced PUBLICLY, since a channel-wide
post would broadcast which player holds both Jesters. That guarantee is
scoped to public, log, and error surfaces (req~q.security~1's own scope);
see the Obstacles entry below for what it does not cover.
Acceptance: tests assert detection on qualifying hands and non-detection
otherwise, that a Greater Peon's declaration reverses the hierarchy and
installs the former Greater Peon as leader, that any other qualifying
declarer cancels taxation without moving the hierarchy or the leader, and
that declining defers to taxation and is final for the deal.
  [test: tests/test_gate_dom_revolution.py::test_detection_on_qualifying_hands_only]
  [test: tests/test_dispatch_revolution.py::test_a_greater_peons_declaration_makes_the_former_greater_peon_lead]
  [test: tests/test_dispatch_revolution.py::test_an_ordinary_declaration_cancels_taxation_without_moving_the_lead]
  [test: tests/test_dispatch_revolution.py::test_declining_is_final_for_the_deal]
Obstacles: non-Greater-Peon declarer (If the declaring seat holds both
           Jesters but is not the Greater Peon, then taxation is cancelled
           and the window closes but the hierarchy and the leader are
           unchanged — GD-024's reversal names one specific seat);
           round one has no hierarchy (If no prior round exists, then no
           window is opened and the verb is refused — there is no exchange
           to cancel and no order to reverse, so offering the choice would
           only stall the table on a no-op);
           window closed (If taxation has begun or a declaration or decline
           has already been recorded for this deal, then a further
           declare_revolution or decline_revolution from the same holder is
           refused — GD-025a rules out declaring after seeing tax cards, so
           this is enforced by construction rather than merely discouraged);
           President variant (If the active variant is President, then detection
           never succeeds and no window is ever opened — revolution is a
           Great-Dalmuti-only mechanic per D-008, and President's own
           four-of-a-kind rank inversion, PR-019, is a distinct, unadopted
           mechanic);
           per-player refusal is a known, accepted one-bit side channel (If a
           seated player who does not hold the open window's seat attempts
           declare_revolution, then the refusal text distinguishes "a window
           is open, and it is not yours" (GD-023) from "no window is open"
           (GD-025a) — privately, to the querying player alone, telling them
           whether some seat currently holds both Jesters. This narrows, but
           does not violate, the "never announced PUBLICLY" guarantee above,
           and the reason is this project's enforcement split, not that a
           private reply is self-evidently exempt: req~q.security~1's
           disclosure clause is enforced against PUBLIC intents specifically
           — its own leak gate (tests/test_gate_q_security.py) checks only
           Audience.PUBLIC, and req~dom.dalmuti4.rendering~1's Obstacles ties
           the same clause to "an intent's audience is public" — while log
           and error surfaces are covered separately, by
           req~sec.errors-logging~1's unconditional structured-payload scrub
           (telemetry.scrub(), keyed on field names, with no public/private
           axis at all). A targeted refusal reply is neither: it reaches the
           player as `Dispatch.denial`, returned directly as the HTTP ack
           (http_api.py:268) without ever passing through
           `ViewIntent`/`render_view`, and it is not a structured payload
           dict for the scrub to key on either — a third category neither
           gate reaches, recorded here as a known coverage boundary rather
           than closed. Accepted rather than closed because a low-role
           player can already infer a paused deal from their own untaxed
           hand, so the incremental leak is small, and because closing it
           would mean withholding from a player the true reason their own
           command was refused).

### req~dom.dalmuti4.standings~1  [priority: could]

The system shall accumulate per-player standings across rounds of a game —
finish positions and derived points — and present them at round end.
Acceptance: tests assert standings accumulate across rounds and are stable
under replay of the same finish orders.

### req~dom.dalmuti4.game-codes~1  [priority: should]

When a game is created, the system shall mint it a short sayable code — a
curated word of two or three letters followed by exactly three digits, drawn
with the same injected random source the deal uses — unique among LIVE games
only, and shall accept that code wherever a game token is read, resolving it to
the game's hex id before any authorization, engine, delivery or audit step runs.
The code is an IDENTIFIER and never a capability: naming a game grants nothing
that holding a seat does not already grant, which is what makes a short
guessable token safe here. Every surface that asks a player to retype a game
token — the board headline, the create acknowledgement, the turn prompt's and
the taxation picker's hints — shall print the code where the game has one and
fall back to the hex id where it does not.
Every game-scoped PRIVATE message shall further NAME its game on its first
line, whatever the message carries — a hand, a turn prompt, a taxation picker,
a revolution prompt, a rules answer, a badge notice — because a player may hold
seats in several live games at once and a private message arrives with no
channel around it to say which of them sent it. The naming belongs to the one
delivery seam that renders a private view rather than to each renderer, and the
gameless badge browse page carries no name, having no game to name.
Acceptance: property tests over the word list and the minted shape; resolution
tests asserting a code reaches its game from a channel holding none, however it
was capitalized, that an ended game's code names nothing, that the hex id keeps
working, and that a route normalizes a named game to its id before anything
downstream reads it; an authorization test asserting a stranger who knows a
code is still denied; a sweep over every shape a private message takes,
asserting each names its game on its first line and falls back to the hex id
for a game with no code; failure-mode tests asserting an exhausted namespace
creates the game without a code and an unanswerable store yields an unchecked
one; a migration test holding the backfill's inlined word list against the
module's own.
  [test: tests/test_game_codes.py::test_a_minted_code_is_a_word_and_three_digits]
  [test: tests/test_game_codes.py::test_a_code_names_its_game_from_a_channel_that_holds_none]
  [test: tests/test_game_codes.py::test_a_code_resolves_however_it_was_capitalized]
  [test: tests/test_game_codes.py::test_a_dead_games_code_names_nothing]
  [test: tests/test_game_codes.py::test_the_hex_id_still_works_forever]
  [test: tests/test_game_codes.py::test_a_named_game_is_normalized_to_its_id_before_anything_uses_it]
  [test: tests/test_game_codes.py::test_a_code_is_not_a_capability]
  [test: tests/test_game_codes.py::test_every_private_message_names_its_game]
  [test: tests/test_game_codes.py::test_a_private_message_falls_back_to_the_hex_id]
  [test: tests/test_game_codes.py::test_minting_gives_up_rather_than_failing_a_game]
  [test: tests/test_game_codes.py::test_minting_survives_a_repository_that_cannot_answer]
  [test: tests/test_game_codes.py::test_the_migration_adds_the_column_the_index_and_a_backfill]
Obstacles: namespace exhaustion (If no candidate is free within the bounded
           attempt count, then the game shall be created with no code and its
           hex id shall keep working on every surface — a vanity name may never
           be able to fail a game's creation);
           concurrent mint of one code (the pre-insert check cannot see a
           creation still in flight; If two creations choose one code, then the
           partial unique index over live games shall fail the loser for its
           retry loop to absorb, rather than two live games silently sharing a
           name);
           a code naming no live game (uniqueness holds among live games only,
           so an ended game releases its code back to the namespace; If a token
           names no live game, then the command shall be refused as unknown
           rather than resolved against finished games);
           guessability (a code is guessable by construction, so it shall
           unlock nothing — `authorize` is unchanged by it, and a stranger
           naming a code is denied exactly as a stranger naming the hex id is);
           an unanswerable uniqueness read (the pre-insert check is a courtesy,
           not the guarantee; If the store cannot answer it, then minting shall
           yield an UNCHECKED code rather than block a creation, because the
           partial unique index — never the read — is what actually refuses a
           duplicate).

### req~dom.dalmuti4.recovery~1  [priority: should]

While a game is live, the system shall answer a seated player's status request
with the table in the board's own words — the same headline, turn and pile
lines and the same roster — followed by that player's own hand, and shall
re-deliver whatever is pending on their seat as a fresh prompt carrying live
controls: a turn prompt, a taxation picker, or an open revolution window. The
answer shall be read-only: no version moves, no event receipt is consumed, no
pacing deadline is touched, and no seat but the caller's is prompted. Where
nothing is pending on the caller's seat, no prompt shall be issued at all.
Where a taxation pick is refused as stale, the refusal's own delivery shall
re-issue that seat's picker, so a correctly refused press does not leave the
seat holding a dead one.
Acceptance: tests assert the roster is character-identical to the board's, that
each of the three pending shapes — a held turn, an owed taxation return, an open
revolution window — comes back with live controls to its own seat and to no
other, that a stale-refused pick gets its picker back, and that a status commits
nothing.
  [test: tests/test_status_command.py::test_the_status_roster_is_character_identical_to_the_boards]
  [test: tests/test_status_command.py::test_your_turn_re_sends_your_prompt_with_live_buttons]
  [test: tests/test_status_command.py::test_an_owed_taxation_return_re_sends_exactly_one_picker]
  [test: tests/test_status_command.py::test_an_open_revolution_window_re_sends_its_holders_prompt]
  [test: tests/test_status_command.py::test_a_status_commits_nothing]
  [test: tests/test_status_command.py::test_a_status_never_re_prompts_another_seat]
  [test: tests/test_stale_pick_reissue.py::test_a_stale_refused_pick_gets_its_picker_back]
  [test: tests/test_stale_pick_reissue.py::test_the_re_issue_commits_nothing]
Obstacles: recovery that changes the game (a player reaches for this verb
           precisely when they are unsure what state they are in; If answering
           would require a write, then the verb shall not offer it — the
           dispatch returns before `apply_command` and the commit, so the
           read-only guarantee is structural rather than reviewed);
           re-prompting the table (If nothing is pending on the caller's seat,
           then no view shall be produced — one player's lost message must not
           become every player's interrupted one, which is the cadence rule the
           taxation window's own re-prompt follows. On an open revolution
           window the same rule also carries the secrecy: a declaration prompt
           handed to a seat that does not hold the window would tell that
           player some seat holds both Jesters, which is what
           req~dom.dalmuti4.revolution~1's never-announced-publicly guarantee
           withholds);
           an answer nobody looks for (the re-issued prompt lands in a private
           surface; If a prompt is re-sent, then the summary shall say so, or
           the player has been sent a message they never go and read);
           disclosure through the summary (the summary is built from the
           engine's public projection plus the CALLER's own hand and nothing
           else, so it cannot name another seat's cards — discharges
           req~q.security~1's disclosure clause for this surface);
           a summary that drifts from the board (the table lines are rendered
           by the board's own renderers rather than restated, so a player
           reading this and a player reading the channel are told the same
           thing in the same words).

### req~dom.dalmuti4.achievements~1  [priority: could]

While the achievements feature is deployed, when the command router commits an
accepted turn, the system shall fold that turn's badge-relevant facts into the
lifetime statistics of every player the turn affected — keyed by installation
and player — and shall persist every newly earned badge claim in the same
transaction as the turn. The system shall announce a claim it has just inserted
to that badge's earner privately and to nobody else, and shall announce nothing
for a badge the player already holds, however many later turns re-clear its
bar. When a player asks for their achievements, the system shall answer them
privately with every catalog badge shown as earned, as in progress against a
stated measure, or — where the badge is secret and unearned — as locked behind
its hint alone. Counting begins when the feature is deployed: no badge is
awarded from play that predates it, and no badge alters a deal, a legal play,
an exchange or a score.
Acceptance: tests assert the catalog and the fold share one counter vocabulary,
with no badge reading a counter the fold cannot write; that a claim shares the
turn's own transaction, so a claim can never outlive or precede its turn and a
lost version race never reaches the fold at all, while a fault in the fold itself
costs every badge in that fold and never the move that earned them; that exactly
one of two concurrent transactions claims a badge; that a badge already held is
claimed and announced no second time; that the fold takes its per-player row
locks in one order; that no counter credits a player for a turn the scheduler took
on their behalf; that both commit paths persist the same turn; that a newly
inserted claim reaches its earner as a private, action-less notice and reaches
nobody else; that a notice a commit inside the auto-pass cascade earns is carried
out of that cascade rather than dropped with the messages it suppresses — a guard
on the plumbing, asserted against a substituted fold, because no badge in the
present catalog can be earned on a forced pass at all; that a redelivered event
announces nothing; that a repository with no
fold awards nothing; that no badge's notice matches any check the live harness
runs; that erasing a player deletes their statistics and their claims; that the
browse answers privately in a channel holding no game and loads none to do it,
within one message, in each of the three row states; that a locked secret's row
carries its hint and no other prose, so no page can print the way in, and that
earning it names it in full; that an unrecognized category answers with the index
rather than a refusal; and that a workspace with no record answers with the empty
page while a read that failed says so instead.
  [test: tests/test_gate_dom_achievements.py::test_every_badge_reads_only_counters_the_fold_can_produce]
  [test: tests/test_gate_dom_achievements.py::test_a_commit_folds_every_delta_and_returns_only_the_new_claims]
  [test: tests/test_gate_dom_achievements.py::test_a_fold_fault_costs_every_badge_in_it_and_never_the_turn]
  [test: tests/test_gate_dom_achievements.py::test_a_database_fault_inside_the_fold_still_takes_the_turn_back]
  [test: tests/test_gate_dom_achievements.py::test_a_lost_commit_never_reaches_the_fold]
  [test: tests/test_gate_dom_achievements.py::test_two_concurrent_commits_produce_exactly_one_announcer]
  [test: tests/test_gate_dom_achievements.py::test_a_second_qualifying_commit_announces_nothing_again]
  [test: tests/test_gate_dom_achievements.py::test_the_fold_takes_its_row_locks_in_player_order]
  [test: tests/test_gate_dom_achievements.py::test_a_scheduler_auto_pass_is_not_a_turn_the_player_took]
  [test: tests/test_gate_dom_achievements.py::test_both_commit_paths_persist_the_same_turn]
  [test: tests/test_achievement_unlocks.py::test_a_new_claim_is_told_to_its_earner_alone]
  [test: tests/test_achievement_unlocks.py::test_the_notice_renders_private_verbatim_and_unpressable]
  [test: tests/test_achievement_unlocks.py::test_an_unlock_earned_by_a_cascaded_pass_survives_the_view_discard]
  [test: tests/test_achievement_unlocks.py::test_a_redelivered_turn_announces_nothing_again]
  [test: tests/test_achievement_unlocks.py::test_a_repository_without_the_stats_commit_awards_nothing]
  [test: tests/test_achievement_unlocks.py::test_a_fold_that_raises_leaves_the_turn_committed_and_unannounced]
  [test: tests/test_achievement_unlocks.py::test_no_badge_notice_trips_a_check_the_live_harness_runs]
  [test: tests/test_gate_dom_achievements.py::test_erasing_a_player_deletes_their_stats_and_claims]
  [test: tests/test_gate_dom_achievements.py::test_a_locked_secrets_row_carries_the_hint_and_nothing_else]
  [test: tests/test_gate_dom_achievements.py::test_an_earned_secret_is_named_in_full]
  [test: tests/test_achievements_browse.py::test_the_verb_answers_where_there_is_no_game_to_load]
  [test: tests/test_achievements_browse.py::test_a_signed_slash_command_answers_with_the_page_over_http]
  [test: tests/test_achievements_browse.py::test_a_bare_call_answers_with_the_summary]
  [test: tests/test_achievements_browse.py::test_a_named_category_lists_its_own_badges_in_catalog_order]
  [test: tests/test_achievements_browse.py::test_a_blank_or_unknown_category_answers_with_the_summary]
  [test: tests/test_achievements_browse.py::test_no_page_prints_a_locked_secrets_name_or_description]
  [test: tests/test_achievements_browse.py::test_every_real_page_fits_one_message]
  [test: tests/test_achievements_browse.py::test_a_read_that_fails_says_so_instead_of_claiming_no_badges]
  [test: tests/test_achievements_browse.py::test_no_browse_page_trips_a_check_the_live_harness_runs]
Obstacles: a badge nobody can earn (the catalog and the fold are two halves of
           one counter vocabulary, and a badge reading a name the fold never
           writes fails silently forever — no error, no log, just a bar nothing
           approaches; If a badge names a counter, then the fold shall be the
           source of the set it is checked against, so the gate derives the
           writable names from the fold itself rather than restating them);
           the same badge awarded twice (two turns can cross one bar at the
           same instant; If two transactions both qualify a badge, then the
           claim table's primary key shall refuse the second insert and only
           the transaction that actually inserted shall announce);
           a notice that outlives its award, or vice versa (a claim written
           after the commit can be lost to a crash and never retried, because a
           redelivery replays through the receipt short-circuit, and one written
           before it can survive a rollback and celebrate a turn that never
           happened; If a claim is persisted, then it shall ride the same
           transaction as the turn's own receipt);
           a notice thrown away with the messages around it (the auto-pass
           cascade discards a forced commit's views deliberately, because a
           per-skip post would make a fast trick noisier than the manual one it
           replaced — but that argument is about prompts and announcements, and a
           badge notice is private, names a lifetime fact, and is mentioned
           nowhere else; If a commit inside the cascade earns a claim, then its
           notice shall be carried out of the cascade rather than dropped with
           them. No badge in the present catalog can be earned on a forced pass —
           the cascade only passes seats holding no legal reply, and only a play
           can end a round — so this is a guard on the plumbing against a later
           catalog, not a behaviour a player can reach today);
           an adornment that can refuse a move (a counter meeting a state shape
           nobody anticipated raises on the same state and the same command every
           time, so a fold whose fault reached the player would refuse that
           player's every retry and brick a live game for a badge; If the
           achievements layer faults, then the fold shall lose every badge in it —
           all of it, so no player is credited for a turn the rest of the table
           was not — and the turn shall commit regardless, while a datastore fault
           or a lost version race shall still take everything back);
           a lost unlock message (every notice in this system — turn prompts,
           boards, round announcements — is best-effort post-commit, so a
           durable unlock notice would be the most reliable message in the
           product while the turn prompt beside it stayed lossy; If a notice is
           lost, then the browse answer shall still show the badge earned,
           which is the self-heal, and no outbox shall be introduced to make
           one message more reliable than the game);
           a private record read out in public (a lifetime tally is one
           player's own history and several badges are records of failure; If a
           claim is announced, then it shall be delivered privately to its
           earner alone, carrying no action to press);
           a badge that changes the game (the vendored digests govern play and
           say nothing about meta-features; If a badge would need a rule, a
           deal, an exchange or a score to behave differently, then the badge
           shall not exist);
           counters read from a state that has moved on (a round-ending commit
           deals the next round into the same write, so the committed hands are
           already fresh ones; If a counter needs the hand or the pile a play
           acted on, then it shall read the pre-command state and the play row,
           never the committed state);
           a badge for something the system did (the scheduler commits an
           auto-pass with the AWAITED player as its actor, so a counter that
           reads such a commit without asking whether the player actually acted
           credits them for being absent — and the same commit is already
           recording that absence; If a fact was produced on a player's behalf,
           then only a counter ABOUT that absence may read it);
           facts the router never sees (the scheduler settles a defaulted
           exchange, expires a lobby and escalates a stalled host by committing
           directly, outside the router's fold; If a badge would count one of
           those facts, then the badge shall not exist rather than the fold
           grow a second call site nothing else needs);
           a record that outlives every game (these are the first rows in the
           schema not owned by a game, so nothing already erases them; If a
           player is erased, then their statistics and claims shall be deleted
           outright rather than anonymized, and an uninstall shall cascade
           through both tables).
