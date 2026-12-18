# dalmuti4

Async **Great Dalmuti** and **President** played inside Slack or
Mattermost, hosted as one Railway service. A game lives in a channel: players
join a lobby, hands stay private, turns are taken at each player's own pace over
hours or days, and every play is validated server-side against a vendored,
clause-numbered rules digest.

> **Status: the composition root boots for real, and every verb in the command
> table below is wired end to end.** A clean clone builds and boots from
> committed artifacts alone (`test_clean_clone_builds_and_boots`), and every verb
> is dispatched by `commands.route()` — those that touch a game doing so against
> a real PostgreSQL-backed `Repository`, while `help` answers before a repository
> is even required. Every `must`- and `should`-priority gate is filled and passing;
> two `could`-priority gates are intentionally unfilled — `data.privacy` and
> `ux.accessibility`. `## Verification` holds the gate counts, the lane counts,
> and the commands that reproduce them. 

<!-- Ends the callout above: a bare blank line between two blockquotes reads as
one blockquote with a hole in it. -->

> **Mattermost is the primary deployment target** (`mattermost.example.com`,
> hosted on Railway), which is why `req~dom.dalmuti4.adapter-mattermost~1` is
> a `must` and why an unset `ENABLED_PLATFORMS` resolves to `mattermost`.
> Slack remains fully supported and equally tested.

## Quick start

```bash
uv sync
uv run pytest -q                     # pure lane: see `## Verification` for current counts

# Mattermost — the default platform, so ENABLED_PLATFORMS can be omitted
DATABASE_URL=postgresql://localhost/dalmuti4_dev \
  MATTERMOST_TOKEN=... MATTERMOST_BOT_TOKEN=... \
  MATTERMOST_URL=https://mattermost.example.com \
  PUBLIC_BASE_URL=https://dalmuti.example.com \
  uv run python -m dalmuti4          # boots and serves /healthz

# Slack — must be named, since it is no longer the default. SLACK_BOT_TOKEN is
# optional: a deployment with the OAuth pair serves every workspace that
# installs itself at /slack/install.
DATABASE_URL=postgresql://localhost/dalmuti4_dev ENABLED_PLATFORMS=slack \
  SLACK_SIGNING_SECRET=... SLACK_CLIENT_ID=... SLACK_CLIENT_SECRET=... \
  PUBLIC_BASE_URL=https://dalmuti.example.com \
  uv run python -m dalmuti4
```

## Configuration

All configuration comes from the environment; nothing is read from a file and
no value has a silent fallback. A missing or unusable value aborts startup
naming the variable.

| Variable | Required | Default | Meaning |
| --- | --- | --- | --- |
| `DATABASE_URL` | yes | — | PostgreSQL connection URL |
| `PORT` | no | `8000` | HTTP listen port |
| `ENABLED_PLATFORMS` | no | `mattermost` | Comma-separated: `slack`, `mattermost` |
| `SLACK_SIGNING_SECRET` | if slack enabled | — | Verifies inbound Slack requests |
| `SLACK_CLIENT_ID` | no | — | OAuth client ID. Without it (or the secret) `/slack/install` answers 503 and already-installed workspaces keep working. Set as an environment variable string — YAML reads an unquoted id as a **float** and silently truncates it |
| `SLACK_CLIENT_SECRET` | no | — | Token exchange credential, paired with the id above |
| `SLACK_BOT_TOKEN` | no | — | **Fallback only.** Serves the config token's own workspace, for a single-workspace deployment that has not installed through OAuth. Workspaces install per-workspace tokens at `/slack/install`; see [Slack setup](#slack-setup) |
| `MATTERMOST_TOKEN` | if mattermost enabled | — | The **slash command's** token. Verifies inbound Mattermost requests **and signs every rendered button** — see below |
| `MATTERMOST_BOT_TOKEN` | if mattermost enabled | — | A **bot account's** access token. Authorizes outbound REST calls (`Authorization: Bearer`). A different credential from the one above; neither falls back to the other |
| `MATTERMOST_URL` | if mattermost enabled | — | The **Mattermost server** — where this app posts to |
| `PUBLIC_BASE_URL` | if mattermost enabled | — | **This service's** own public URL — where a button click comes back to. A different host from `MATTERMOST_URL`; see Platform setup |
| `REMINDER_INTERVAL_HOURS` | no | `24` | First reminder for a turn (D-003) |
| `STALL_THRESHOLD_HOURS` | no | `48` | Auto-pass threshold for a turn (D-003) |
| `TAXATION_REMINDER_INTERVAL_HOURS` | no | `4` | First reminder for a paused taxation exchange (D-029) |
| `TAXATION_STALL_THRESHOLD_HOURS` | no | `24` | The exchange settles on the rules' default (D-029) |
| `LOBBY_EXPIRY_DAYS` | no | `7` | Idle open lobby auto-cancels (D-003) |
| `SCHEDULER_TICK_SECONDS` | no | `300` | Pacing tick interval (D-003) |

When a game stalls past `STALL_THRESHOLD_HOURS`, a seat mid-trick is
auto-passed and a stalled *lead* — which cannot be auto-played, since choosing
cards is discretionary — escalates instead: the host controls become claimable
by any seated player via `claim_host`. There is no second, longer clock and no
separate host-inactivity threshold (D-024): the table's own stall is what
proves a human hand is needed.

A `taxation-choice` round paused on its exchange runs on the faster pair
instead. It is a different kind of wait: a turn waits on one player deciding
which cards to spend, while the exchange waits on several who each owe a card
they already hold — and until the last of them presses, nobody at the table
can act at all. So the still-owing seats are re-prompted after
`TAXATION_REMINDER_INTERVAL_HOURS`, and at `TAXATION_STALL_THRESHOLD_HOURS`
the exchange settles on the digest's own default (each seat's worst cards)
and play opens (D-029).

`DALMUTI_DETERMINISTIC_SEED` is accepted **only** with `DALMUTI_TEST_MODE=1`; a
fixed shuffle seed in production is a cheating vector and aborts startup.

**Rotating `MATTERMOST_TOKEN` invalidates every button already rendered.**
Mattermost sends no token on an interactive-action callback — only the
`context` it echoes back from the button — so the adapter signs that context
with an HMAC keyed on `MATTERMOST_TOKEN` and re-checks it on the way in. A
rotation changes the key, so buttons posted under the old one no longer
verify and are refused with 401. That is the correct failure (it fails closed,
and it is what stops a scraped context being replayed after a rotation), and
mostly it costs nothing — buttons on finished games dying is harmless. What it
does cost is live prompts in games in progress: they stop responding until the
next committed turn re-renders them under the new key. A player can always
take their turn as a slash command instead, which is what produces that fresh
render. Rotate between rounds rather than mid-trick.

Rotating `MATTERMOST_BOT_TOKEN` is harmless by comparison: it is only ever
sent on outbound calls and signs nothing, so no already-posted button depends
on it. Update it and restart.

## Platform setup

**Mattermost** (primary target) — create a bot account, then:

- Slash command `/dalmuti` → `https://<host>/mattermost/commands`, method POST
- Copy the **slash command's token** into `MATTERMOST_TOKEN` and the **bot
  account's access token** into `MATTERMOST_BOT_TOKEN`. These are two different
  credentials issued in two different places; swapping them 401s every request
  in one direction or the other.
- Set `PUBLIC_BASE_URL` to this deployment's own public URL.

There is **nothing to configure for buttons.** Mattermost has no server-wide
interactive-actions setting — unlike Slack's single Interactivity request URL,
each rendered button carries its own `integration.url`, which this app builds
from `PUBLIC_BASE_URL` plus `/mattermost/actions`. If `PUBLIC_BASE_URL` does
not match the deployed domain, every button 404s while slash commands keep
working; that mismatch is the first thing to check if clicks do nothing.

**Slack** — create an app, then:

- Slash commands: `/dalmuti` pointing at `https://<host>/slack/commands`
- Interactivity: request URL `https://<host>/slack/interactions`
- OAuth redirect URL: `https://<host>/slack/oauth_redirect`
- Bot scopes: `commands`, `chat:write`, `chat:write.public` — mentions use Slack's own `<@id>` syntax, so no `users.*` scope is needed
- Copy the signing secret, the client ID, and the client secret into the
  environment, and set `PUBLIC_BASE_URL` to this deployment's own public URL
  (the OAuth redirect URI is built from it).

The service serves exactly seven paths — `GET /healthz`, the two Slack install
routes below, and the four webhooks — and nothing else. There is no
`/slack/events` route: the Events API was never implemented, so it is not
declared, and a POST to it 404s.

### Slack setup

Dalmuti is a publicly distributed app: it serves many workspaces from one
deployment, and each workspace gets its **own** bot token through Slack's OAuth
flow. No console copy, no per-workspace environment variable, no second deploy.

1. **Activate public distribution** in the app's settings. Until it is on, the
   "Add to Slack" button only reaches your own workspace — the shareable URL
   does nothing for anybody else. This is the one step that cannot be automated.
2. Publish **`https://<host>/slack/install`** as the install URL. Not the
   console's shareable link: that one carries no OAuth state, so this app
   answers it `400`. That is correct behaviour — the shareable URL is Slack's
   flow, and this app runs its own.
3. A workspace admin opens `/slack/install` → Allow. Slack redirects to
   `/slack/oauth_redirect`, the app exchanges the code, stores that workspace's
   token, and confirms the install by name. `/dalmuti create` works in that
   workspace immediately.

How the two routes behave:

| Condition | `/slack/install` | `/slack/oauth_redirect` |
| --- | --- | --- |
| No `SLACK_CLIENT_ID`/`SLACK_CLIENT_SECRET` | `503` | `503` |
| Over the per-IP limit (10/min) | `429` + `Retry-After` | `429` + `Retry-After` |
| Unknown or expired state, or a state minted in another browser | — | `400` |
| Slack refused (bad code, revoked install) | — | `400`, Slack's error logged |
| Exchange unreachable / timed out (5s) | — | `502`, "restart at /slack/install" |
| Enterprise (Grid) install | — | `400` — one workspace at a time |

The install is a **double bind**: a server-side one-shot state row *and* an
HttpOnly cookie. The cookie is what makes it CSRF-safe — a state minted in
somebody else's browser cannot be completed in yours — and the row is what makes
it single-use. States expire ten minutes after issue, judged by the database
clock, and the table is swept by the next install so it cannot grow without
bound.

**A reinstall replaces the stored token.** That is the recovery path for
everything: a rotated token, a workspace that uninstalled the app, a wrong
scopes edit. Just run `/slack/install` again.

**Tokens are stored in plaintext** in the same PostgreSQL as the game data, in
`installations.bot_token`. That is a deliberate, recorded decision (see
`store.py`'s `Installation` docstring): the database is not internet-reachable
and is already in the backup set, and `pgcrypto` can be layered on later without
a schema change. A dump now yields live per-workspace credentials, which is a
genuinely new exposure class — treat this database accordingly.

**Scheduled reminders resolve the token at post time**, from the game's own
workspace, so a workspace that installs after a game starts is served from the
next reminder onward. When Slack reports a token dead (`invalid_auth`,
`account_inactive`, `token_revoked`), the installation is tombstoned and the
scheduler stops retrying into that workspace; its games stay readable and are
skipped until somebody reinstalls. Uninstalls via the Events API
(`app_uninstalled`) are out of scope — the error-driven tombstone covers the
scheduler without it.

## Commands

All commands are `/dalmuti <verb>` in a channel.

| Verb | Who | Effect |
| --- | --- | --- |
| `create [variant]` | any member | Open a game (`great-dalmuti` or `president`) |
| `join` / `leave` | member / seated | Take or give up a seat before start |
| `start` / `cancel` | host | Start / cancel the game |
| `play <rank> <count> [wilds] [game]` / `pass` | current seat | Take your turn — `wilds` is how many Jesters fill out the set |
| `tax <rank> [rank] [game]` | seated player | Send the card(s) you owe down the order — the typed form of the taxation picker |
| `declare_revolution` / `decline_revolution` | seated player | Answer this deal's declaration window (you were dealt both Jesters) |
| `claim_host` | seated player | Take the host controls of a game whose host has left |
| `rules [full]` | any member | Privately show how to play. `rules full` gives the clause-by-clause digest instead — the decision record `play` refusals cite by id |
| `hand` | seated player | Privately show your own hand |
| `help` | any member | List every command, its arguments, and who may use it |
| `status [game] [all]` | seated player | Show the table (with its settings line), and re-send your pending prompt to your DM. `all` broadcasts the table to the channel as one public post |
| `config [help \| rounds <n> \| manual-pass on\|off \| taxation-choice on\|off \| lesser-roles on\|off]` | seated player / host | Show the table's settings; the host may change rounds, manual-pass, taxation-choice and lesser-roles until the game starts (`config help` explains each). The variant is fixed at `create` |
| `achievements [category]` | any member | Privately show your badges: how many you hold, and what each category still has locked |

`play` takes rank and count as two space-separated words — `/dalmuti play 3 2`.
The colon form (`3:2`) is real but is the value carried *inside* a rendered
button, never typed: both adapters split slash text on whitespace, so
`play 3:2` parses as a `play` with no rank and no count at all.

The optional trailing `game` token names the game to act on instead of
resolving the channel the command was typed in. That is what makes it work in
the bot's DM, where your turn prompt lives and no game of its own exists — every
turn prompt prints the whole command with the token filled in, ready to type.

A typed `play`, `pass` or `tax` leaves the same durable record in your DM a
button press does: the spent prompt is rewritten in place with what you played
and its buttons removed, and the outcome line is delivered to your DM as its
own message — so the record survives a client reload even though the slash
acknowledgement itself is ephemeral. One exception: in a multi-seat taxation
window, a seat typing its pick after another seat's intervening pick keeps its
old picker — its buttons refuse stale, and the outcome line still lands. On
Mattermost, whose prompts are persistent DMs (D-020); Slack's private surfaces
are ephemeral messages that vanish on reload, so there the outcome line is
shown once and in-place prompt rewrite is deferred with the rest of the Slack
integration work (D-026).

`status` is the recovery command: if your turn prompt was superseded or has
scrolled out of sight, it answers with the table plus your hand, and re-sends
your pending prompt — the turn prompt, or the taxation picker — as a fresh DM
with live buttons. It changes nothing about the game, and it never prompts
anybody but you. If nothing is waiting on you it says whose turn it is and
sends no DM.

The `[game]` token on `play`, `tax` and `status` is your game's short **code**:
a word and three digits, like `ace351`, case-insensitive. Codes are unique among games currently being
played, so one is released for reuse when its game ends. A game's 32-character
hex id also works and always will, which keeps the commands in older DM history
valid. Neither form can be confused with a bare count or a single-letter rank,
which is what leaves positional room for the wild count before it. Omitted,
`play` means this channel's game, which is what you type at the table.

Every message the bot sends you privately — turn prompt, hand, taxation
picker, revolution prompt, rules answer, badge notice — leads with the game it
came from, as ``🃏 Game `ace351` ``. A DM has no channel around it to say which
game sent it, so without that line a player seated in two games at once cannot
tell one stream of prompts from the other. A game with no code names itself by
its hex id.

`achievements` needs neither a game nor a seat: it answers privately in any
channel and in the bot's DM with how many of the fifty-nine badges you hold and how
many sit in each category, and `achievements <category>` — `milestones`,
`shedding`, `climbing`, `court`, `table`, `wall` — lists that category's badges
with the measure still to go on the ones you have not earned. Twelve badges are
secret and show a lock and a hint until you earn them. A badge you earn arrives
as a DM the moment it lands, so this page is where to look if you missed one.
Counting starts when the feature is deployed: play from before it does not
count towards a badge.

`cancel` has one carve-out: once the host has left (no seat holds `host_seat`
any more), any seated player may cancel — not only during an open lobby, so an
abandoned active game is never permanently stuck.

The table above is every verb a player types. Two more exist and neither is
typed: `auto_pass` is the pacing scheduler acting against a stalled seat, and
`pick` arrives only from a rendered button — the first step of the two-step
picker a hand with too many legal plays to show as buttons falls back to. Both
are left off the suggestion list an unknown verb receives, since suggesting
either would be advice nobody can act on.

## Deploy (Railway)

Deploys are driven from the CLI, not by a repo push: Railway does not build
off pushes here, so a push changes nothing in production until someone runs
`railway up` (optionally `-m "<release message>"`) from the linked working
tree. The link is `dalmuti` / production / service `dalmuti4`;
`railway status` confirms it, `railway up` uploads and builds the tree as
committed.

Provision a PostgreSQL plugin and set `DATABASE_URL` from it. `railway.toml`
declares the build and start commands; migrations run as an explicit release
step before the new process serves traffic, never lazily on first request.

All four of `MATTERMOST_TOKEN`, `MATTERMOST_BOT_TOKEN`, `MATTERMOST_URL` and
`PUBLIC_BASE_URL` must exist in the Railway environment before the adapter can
start — the boot refuses naming the ones that are missing, so a missing secret
is a failed deploy rather than a service that answers 401 on every request.
Note that the `preDeployCommand` runs the same `load_config()`, so migrations
abort on a missing variable too, even ones migrations do not use: set every
variable before the first deploy.

The deployment path IS exercised — `railway up` deploys this tree and the
service answers `GET /healthz` with `ready: true` from both adapters. What
remains unexercised is the platform-API round-trip itself: TLS, real response
shapes, proxy behaviour. The tests drive the production socket, handler and
wire serialization, and the outbound transports' deadline, happy-path and
error shapes run against a real local socket server — closing the last gap
means one full game played by hand against your Mattermost server.

## Rules

The two vendored digests under `src/dalmuti4/rules/` are the **oracle**. They
are immutable: changing one is a recorded decision in
`decomposition/decisions.md`, never a re-fetch. Every clause id is cited by at
least one conformance test.

Two rules worth knowing because they are commonly implemented wrong:

- **Passing does not eliminate you from a trick.** Both rulebooks say a player
  who passes may play again when the turn comes round (GD-037, PR-030). The
  familiar "you're out for the trick" rule is a regional variant.
- **Rank power runs in opposite directions.** In Great Dalmuti rank 1 is the
  strongest card; in President the 2 is. Direction is variant data, never a
  hardcoded comparison.

## Verification

```bash
uv run pytest -q
uv run python decomposition/scripts/chain_check.py --project .
uv run python decomposition/scripts/trace_check.py \
  --manifest decomposition/manifest.json --src src --tests tests
```

`chain_check` cross-checks the decomposition's middle layers (spec,
components, logic, features, exclusions, glossary) against
`decomposition/manifest.json`; `trace_check` confirms every node requiring a
trace is tagged `# oft: impl -> req~<id>~1` / `# oft: test -> req~<id>~1` in
both `src` and `tests`. Both scripts live under `decomposition/scripts/` (the
only two of the decomposer skill's verify scripts vendored into this repo —
`iface_check.py`, `boot_check.py`, and `pytest_budget.py` are not present
here) and exit `0` clean, `1` on findings, `2` on a usage/input error. CI
(`.github/workflows/ci.yml`) runs both with `--out` to also persist a report
under `decomposition/`.

The boot-probe behavior (spawn the real `python -m dalmuti4` entrypoint,
poll `/healthz` over loopback, assert a clean SIGTERM exit) is not a
standalone script here — it lives in `tests/support/boot_check.py` and runs
as part of the pytest suite (`test_gate_rt_build_release_run.py`,
`test_gate_rt_disposability.py`), so the `uv run pytest -q` above already
covers it.

All 30 `must`- and 22 `should`-priority node gates are filled and passing on
both lanes below. The split is `decomposition/manifest.json`'s own — 30 `must`,
22 `should`, 8 `could` across its `retained` and `domain_nodes` sections — and
`tests/test_priority_consistency.py` holds the spec and the manifest to it.

Of the eight `could`-priority gates, **two** are still unfilled stubs, each
skipped by a module-level `pytest.mark.skip`:

| Gate | State |
| --- | --- |
| `data.privacy` | stub — 2 tests, both skipped |
| `ux.accessibility` | stub — 1 parametrized test, 5 ids, all skipped |
| `ops.cost` | filled — 1 test, no skip mark |
| `ops.reliability-backups` | filled — 1 test, no skip mark |
| `rt.logs-as-streams` | filled — 3 tests, no skip marks |
| `dom.dalmuti4.revolution` | filled |
| `dom.dalmuti4.standings` | filled |
| `dom.dalmuti4.achievements` | filled — its database half skips on the pure lane |

Current lanes: `make test` runs 1240 passed, 178 skipped; `make test-db` runs
1379 passed, 39 skipped. Neither skip count is a backlog of unwritten gates.
The DB lane's 39 are 7 stub ids (the two gates above), 30 rules-digest clauses
exempted by recorded decision, and 2 assertions covered by a named sibling test.
The pure lane's 178 are those same 39 plus 139 tests that need a database.

### Database test lane (D-002, required)

The repository/migration/e2e/deployment gates run against real PostgreSQL:

```bash
make db-up          # start BOTH postgres instances (docker compose)
make test-db        # run the full suite against both — DATABASE_URL and
                    # DATABASE_URL_2 are set by the Makefile, so the
                    # rt.backing-services gate (D-002, two real instances)
                    # runs rather than skipping
make db-down        # tear them down
```

The gate fails loudly if the two URLs point at the same instance — a
duplicated second URL is a configuration error, not a green pass.

Without `DATABASE_URL` these tests skip; `make test` runs the pure lane only.
CI (`.github/workflows/ci.yml`) always runs the DB lane — it is required, not
optional.

## Layout

```text
decomposition/   the spec, logic models, flows, decisions, and rules digests
src/dalmuti4/    engine (pure) | adapters | store | app (composition root)
tests/           one gate file per node, tagged req~<node>~1
```
