# Assumptions

## A-001 | confidence: medium | owner: user | validate-by: observe real usage in first month post-launch
Load envelope: <= 50 concurrent active games, <= 1 platform interaction/sec
sustained. Impact if wrong: q.performance Fit target and single-instance
Railway sizing (ops.cost) invalid; revisit rt.processes-stateless for
horizontal scale.

## A-002 | confidence: medium | owner: user | validate-by: first real game with a live group
Async cadence: a turn takes 2-8 hours on average; a 4-6 player round therefore
spans 1-3 days. Reminder interval 24h, stall threshold 48h. Impact if wrong:
if real cadence is minutes, reminders and stall auto-actions are far too slow
and games feel unresponsive; if it is weeks, auto-passes fire on players who
were merely away. Revisit dom.dalmuti4.reminders and
dom.dalmuti4.stall-handling together — they are cross-checked in D-003.

## A-003 | confidence: low | owner: user | validate-by: observe group sizes in the first month
Typical game size is 4-6 players, maximum 8. Impact if wrong: role-assignment
tables and taxation schedules for untested player counts become live paths;
legal-play enumeration and prompt layout were sized for this range. Revisit
dom.dalmuti4.role-assignment and dom.dalmuti4.legal-plays.

## A-004 | confidence: medium | owner: user | validate-by: measure against Slack API limits in staging
Outbound platform API volume stays within Slack's per-workspace tier limits at
the A-001 envelope, so no outbound queue or backoff scheduler is needed in v1.
Impact if wrong: notifications and board updates get rate-limited and silently
dropped; revisit dom.dalmuti4.notifications and dom.dalmuti4.adapter-slack to
add a retry-with-backoff outbound path.
