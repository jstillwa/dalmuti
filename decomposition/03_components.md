# 03 — Components

Thirteen components across three seams (engine / adapters / infrastructure).
The seams are the ones req~q.maintainability~1 declares inviolate: `engine_rules`
and `engine_game` import no storage and no platform SDK; adapters reach the
engine only through `platform` intents and `commands`; construction happens
only in `app`.

## Components

- app             (nodes: rt.build-release-run, rt.config, rt.disposability, rt.dependencies, rt.dev-prod-parity, ops.deployment, ops.cost, ops.reliability-backups, q.maintainability)
- http            (nodes: sec.api, sec.authn, q.performance, if.api-contract)
- adapter_slack   (nodes: dom.dalmuti4.adapter-slack)
- adapter_mattermost (nodes: dom.dalmuti4.adapter-mattermost)
- platform        (nodes: dom.dalmuti4.adapter-interface, q.compatibility)
- commands        (nodes: dom.dalmuti4.command-router, dom.dalmuti4.game-codes, dom.dalmuti4.recovery, sec.input-validation, sec.access-control)
- engine_game     (nodes: dom.dalmuti4.trick-cycle, dom.dalmuti4.round-lifecycle, dom.dalmuti4.taxation, dom.dalmuti4.role-assignment, dom.dalmuti4.lobby, dom.dalmuti4.deal, dom.dalmuti4.standings, dom.dalmuti4.revolution, q.functional-suitability, q.rules-fidelity)
- engine_rules    (nodes: dom.dalmuti4.deck, dom.dalmuti4.rank-ordering, dom.dalmuti4.hand, dom.dalmuti4.play-validation, dom.dalmuti4.legal-plays, dom.dalmuti4.variant-registry, dom.dalmuti4.rules-digest)
- presentation    (nodes: dom.dalmuti4.rendering, ux.presentation, ux.accessibility, q.usability, q.security)
- store           (nodes: dom.dalmuti4.repository, data.model, data.persistence, data.migration, data.privacy, rt.backing-services, rt.processes-stateless)
- pacing          (nodes: dom.dalmuti4.notifications, dom.dalmuti4.reminders, dom.dalmuti4.stall-handling, dom.dalmuti4.scheduler, q.reliability)
- telemetry       (nodes: ops.observability, sec.errors-logging, rt.logs-as-streams)
- achievements    (nodes: dom.dalmuti4.achievements)

## Edge kinds

An edge is one of two kinds, and the distinction matters when reading the list
against the code. Most are import edges: the source module imports the target,
so the dependency is visible to a static sweep of `src/dalmuti4`. Three are
data-flow edges, where the source hands the target a contract through a port it
does not import — `http -> adapter_slack` and `http -> adapter_mattermost`
(`app` injects the adapter, and `http` holds only the `platform` protocol) and
`presentation -> platform` (`presentation` returns a `ViewIntent` for the
adapters to deliver, and imports nothing from `adapters/`). Every other declared
edge resolves to a real import.

An edge names exactly one contract, so a pair that carries two is declared
twice — once per contract. `commands -> store` is the one such pair: it commits
the game record and, in the same atomic unit, the pacing deadline that turn
falls due on.

The two sections below carry the edges themselves, one per line and nothing
else, which is what lets a check read them.

## Dependencies (acyclic)

app -> http : ct.app-config
app -> store : ct.app-config
app -> adapter_slack : ct.app-config
app -> adapter_mattermost : ct.app-config
app -> pacing : ct.app-config
app -> telemetry : ct.app-config
app -> commands : ct.app-config
app -> engine_game : ct.game-record
http -> adapter_slack : ct.inbound-request
http -> adapter_mattermost : ct.inbound-request
http -> platform : ct.inbound-request
http -> commands : ct.game-command
http -> presentation : ct.game-view
http -> engine_game : ct.game-record
http -> engine_rules : ct.play-proposal
http -> store : ct.board-message
http -> telemetry : ct.audit-event
adapter_slack -> commands : ct.game-command
adapter_mattermost -> commands : ct.game-command
adapter_slack -> platform : ct.view-intent
adapter_mattermost -> platform : ct.view-intent
adapter_slack -> presentation : ct.view-intent
adapter_mattermost -> presentation : ct.view-intent
commands -> engine_game : ct.game-command
commands -> engine_rules : ct.play-proposal
commands -> store : ct.game-record
commands -> store : ct.deadline
commands -> presentation : ct.game-view
commands -> telemetry : ct.audit-event
commands -> pacing : ct.game-command
engine_game -> engine_rules : ct.play-proposal
presentation -> engine_rules : ct.play-proposal
presentation -> platform : ct.view-intent
pacing -> store : ct.game-record
pacing -> engine_game : ct.game-command
pacing -> presentation : ct.game-view
pacing -> telemetry : ct.audit-event
store -> telemetry : ct.audit-event
commands -> achievements : ct.player-stats-delta
store -> achievements : ct.player-stats-delta
http -> achievements : ct.achievement-row
achievements -> engine_rules : ct.play-proposal

## Deferred edges

One dependency runs the other way down a declared pair. It is real, and it is
reached from inside a function body rather than at module scope, so it carries
no import-time order and cannot make the graph above cyclic — chain_check
name-checks it and keeps it out of its Kahn pass.

pacing -> commands : ct.game-command

The list holds one entry because a second mutual pair is a seam decision rather
than a bookkeeping one. A deferred edge is not a way to declare a loop and move
on: chain_check requires each one to mirror a declared forward edge AND to be
the only way back, counting the other deferred edges as ways back, so nothing
larger can hide here.

## Contracts

- ct.app-config: database_url: str, port: int, enabled_platforms: tuple[str, ...], reminder_interval_hours: int, stall_threshold_hours: int
- ct.inbound-request: platform: str, headers: dict[str, str], body: bytes, received_at: str
- ct.game-command: game_id: str, channel_id: str, actor_id: str, verb: str, args: dict[str, str], event_id: str
- ct.game-record: game_id: str, version: int, variant: str, status: str, state: dict[str, object]
- ct.game-view: game_id: str, game_version: int, audience_id: str, surface: str
- ct.view-intent: kind: str, audience: str, channel_id: str, text: str, actions: tuple[str, ...], game_version: int
- ct.play-proposal: variant: str, seat_index: int, rank: int, count: int, wilds: int
- ct.board-message: game_id: str, channel_id: str, message_ref: str, game_version: int
- ct.deadline: game_id: str, game_version: int, awaiting_seat: int | None, reminder_due_at: str, stall_due_at: str, reminders_sent: int
- ct.audit-event: event: str, game_id: str, actor_id: str, outcome: str
- ct.player-stats-delta: player_id: str, adds: dict[str, int], maxes: dict[str, int], events: dict[str, int]
- ct.achievement-row: key: str, name: str, emoji: str, description: str, category: str, secret: bool, hint: str, earned: bool, current: float, goal: float, progress_label: str

Each of these is a frozen dataclass in `contracts.py`, which is what lets a
shape cross a seam without either side importing the other. The one exception
is `ct.board-message`: the board slot is a stored row, and `store.BoardMessage`
sits with the SQL that maintains it.

## Cycle check

Declare: none. `app` is the only source with no inbound edges; `platform`,
`engine_rules` and `telemetry` are the only sinks. Verified by chain_check's
Kahn pass, which reports the edge count it ordered — a graph it failed to read
is a zero there rather than a clean result.

`pacing -> commands` is the build's only mutual pair, and it is directional by
construction rather than by convention: `commands` imports `pacing` at module
scope, while `pacing` reaches `commands.route` from inside its dispatch. Making
that lazy leg eager is a circular import at boot, which is why every one of
those import sites carries a comment saying so.

`store` and `pacing` are one-directional. The deadline shape they both handle is
`contracts.Deadline`, so `store` reads and writes deadlines without knowing
`pacing` exists — which is what a contract is for, and why the pair needs no
lazy import in either direction.

The deferred edge is also held to being the only way back: chain_check reports
`DEFERRED_CLOSES_CYCLE` when the target reaches the source any other way, by the
eager graph or by another deferred edge. So a multi-node loop cannot hide behind
a legitimate-looking direct reverse edge, and a second deferred edge cannot be
the far side of one either.

`achievements` cannot close a loop: its only outbound edge reaches
`engine_rules`, which is a sink with no outbound edge of its own, so no path
leads back. Its three inbound edges come from `commands`, `store` and `http`,
and it holds an edge to none of them.

## Seam notes

- `engine_game` never reaches `store`: persistence is driven by `commands`,
  which loads the aggregate, calls the engine, and commits. This is what keeps
  the engine pure and req~q.maintainability~1's first seam intact. It never
  reaches `telemetry` either: no engine module imports it, and every
  `ct.audit-event` is built in `commands` or `pacing`, which audit on the
  engine's behalf.
- `dalmuti4.migrate` belongs to `app`, not to `store`. It is the release-step
  entrypoint Railway's pre-deploy hook runs, and it loads configuration through
  `app` before applying anything, so it sits with construction. The
  `data.migration` node it discharges is a `store` node, and the schema work
  itself — `apply_migrations`, `schema_version` — lives there; the entrypoint
  adds no edge of its own beyond the `app -> store` already declared.
- `pacing` reaches `engine_game` through `commands.route`, with the same command
  shape a player would produce, so an auto-pass takes exactly the path a human
  pass takes — including the validation, the commit and the audit line.
- `http` holds the widest fan-out. It answers a verb on the ack rather than
  handing every surface to a view: `platform` verifies the request and
  translates it, `commands` routes it, and then `http` renders the reply
  through `presentation`, reading the table from `engine_game` and the legal
  plays from `engine_rules`. Its one `store` edge is the board-message row it
  owns; every game read goes through the repository `commands` is bound to,
  which is what keeps one repository per process.
- `achievements` imports its own contracts and the engine's rank constants and
  legal-play solver, and nothing else — never `store`, never `commands`, never a
  platform SDK. The purity is load-bearing rather than tidy: `store` calls its
  merge and its evaluation INSIDE the claim transaction, under a player row's
  lock, so anything reachable from here that could block would block while
  holding that lock. `commands` calls its fold, which is why the edge runs that
  way and why the stall-pass predicate is restated in `achievements` rather than
  imported from `commands` — an edge back would close the loop. `http` calls its
  evaluation too, for the browse verb's page, which is answered on the ack and so
  never becomes a view; `presentation` deliberately does NOT call it — it is
  handed the evaluated rows and the category order, so the renderer stays a
  renderer and needs no knowledge of what a badge is.
- `dom.dalmuti4.game-codes` and `dom.dalmuti4.recovery` are `commands` nodes
  rather than components of their own, and neither adds an edge. The code's
  vocabulary and shape test are a leaf module with no dependency but the
  standard library; minting, resolution and normalization-to-hex are command
  work, and `presentation` only prints a token it is handed. The recovery verb
  is a dispatch that returns before the engine and the commit, which is where
  its read-only guarantee lives; its summary is rendered in `presentation` from
  the board's own renderers, and the prompts it re-sends are the surfaces
  `dom.dalmuti4.rendering` already owns.
