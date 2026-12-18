# Restore runbook — dalmuti4

Reviewed: 2026-07-27

## Targets
- **RPO: 24 hours.** We rely on the managed PostgreSQL provider's automated
  daily backups (req~ops.reliability-backups~1). Up to 24h of games may be lost.
- **RTO: best effort.** No standby is provisioned. Recovery is a manual restore.

## What is stored
All durable state is PostgreSQL: `games`, `installations`, `plays`,
`event_receipts`, `deadlines`, `audit_log`, `board_messages`. The service is
stateless (`req~rt.processes-stateless~1`); no local disk needs restoring.

## Restore procedure
1. Identify the target snapshot in the provider console; note its timestamp.
2. Provision a new database instance from that snapshot.
3. Set `DATABASE_URL` on the service to the restored instance.
4. Redeploy. Startup applies migrations before serving
   (`req~ops.deployment~1`), so a snapshot older than the current schema is
   brought forward automatically.
5. Verify `GET /healthz` reports `"ready": true` with `dependencies.repository`
   true.
6. Spot-check one active game: its channel board and turn prompt should
   re-render on the next command.

## After a restore
- In-flight platform interactions from the lost window are not replayed.
  `event_receipts` rows are gone, so a redelivered platform event will be
  processed rather than deduplicated — acceptable at RPO 24h.
- `board_messages` may name messages that still exist in the channel; the next
  board updates them in place, which is the intended behavior.

## Review cadence
Re-read and re-date this file whenever the datastore or provider changes
(currently ratified by D-002).
