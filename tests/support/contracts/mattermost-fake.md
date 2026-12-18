# FakeMattermost fidelity contract

Each clause cites the platform fact it mirrors. The fake must not offer any
delivery mode the platform does not have.

1. Ephemeral posts are not persisted: they vanish on reload, device switch, or
   logout (Mattermost API: `POST /posts/ephemeral` — "not stored in the
   database"). The fake MUST NOT satisfy a persistence assertion from an
   ephemeral delivery. (Defect evidence: DEF-06.)
2. DM channels persist their posts; a DM post survives reload.
3. `actor_id` on an interactive-button POST is the authenticated session user,
   never a value from the payload body. (Defect evidence: DEF-08.)
