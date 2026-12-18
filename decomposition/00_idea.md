# 00 — Idea

## Intent

An async, turn-based card game bot that lets a team play The Great Dalmuti or
President entirely inside their chat workspace (Slack or Mattermost),
with one shared game engine behind a platform-adapter layer, hosted as a single
Railway.app service. A game lives in a channel: players join a lobby, the deck
is dealt, turns are taken via interactive messages/slash commands at each
player's own pace (hours or days apart), hands stay private, plays are
rule-validated, and finishing orders assign the social hierarchy
(Dalmuti → Peon / President → Scum) that carries into the next round.

## Success criteria

- A team can create a game in a channel, pick a variant, and play a complete
  round asynchronously over multiple days without the game stalling or losing
  state across service restarts.
- Hidden information stays hidden: a player's hand is visible only to them;
  all validation happens server-side.
- Both variants' rules are implemented faithfully and selected at lobby
  creation.
- The same deployed service works for a Slack workspace and a Mattermost
  server; platform differences live only in the adapter layer.
- One Railway service (plus its datastore) is the whole operational footprint.

## Stakeholders

- **Players** — workspace members; want quick turns, private hands, fair rules,
  and clear "it's your turn" signals.
- **Game creator/host** — the player who opens a lobby; wants variant/options
  control and the ability to manage a stalled game.
- **Workspace admin** — installs and authorizes the bot; wants scoped
  permissions and no data surprises (low sensitivity: game state + platform
  user IDs only).
- **Operator** — deploys and runs the service on Railway; wants one service,
  health checks, config via environment, cheap idle footprint.

## Goals

- g.play-anywhere: a team plays a full game without leaving their chat
  workspace, on either supported platform.
- g.async-friendly: a game survives hours-to-days between turns — durable
  state, turn notifications, and stall handling instead of real-time pressure.
- g.fair-rules: plays are validated server-side against the selected variant's
  rules and hidden hands remain hidden.
- g.easy-host: a single Railway deployment (service + datastore) serves both
  platforms with environment-based configuration.

## Headline features

- feat.lobby (g.play-anywhere): create a game in a channel, choose variant and
  options, players join/leave, host starts the game.
- feat.play (g.fair-rules, g.async-friendly): async turn-taking — private hand
  view, play/pass via interactive messages, server-side rule validation,
  trick/pile resolution.
- feat.variants (g.fair-rules): two selectable rule engines — Great Dalmuti
  (80-card deck, jesters, taxation) and President (52-card deck,
  presidents ruleset) — behind one table/turn framework.
- feat.rounds (g.play-anywhere): round completion → role assignment
  (Dalmuti→Peon / President→Scum), seat order, taxation/card exchange at
  round start, cumulative standings.
- feat.pacing (g.async-friendly): turn notifications, reminder nudges, and
  stall handling (skip/timeout/boot) so async games finish.
- feat.recovery (g.async-friendly): a short sayable code names a game from
  anywhere it is typed, and a status verb answers with the table plus whatever
  is pending on the caller's own seat, so a lost or superseded prompt is
  recoverable without changing the game.
- feat.achievements (g.play-anywhere): a career accrues across games in the
  workspace the games are played in — lifetime counters folded from each
  committed turn, a catalog of badges earned from them, private unlock notices,
  and a command that shows a player what they hold and what is still out of
  reach.
