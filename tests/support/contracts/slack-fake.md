# FakeSlack fidelity contract

1. `response_url` messages expire: at most 5 replies within 30 minutes of the
   interaction (Slack API: "Handling user interaction"). The fake MUST refuse a
   sixth reply or a reply after expiry.
2. Ephemeral messages (`chat.postEphemeral`) are not persisted and are invisible
   to other channel members; the fake MUST NOT satisfy a broadcast assertion
   from an ephemeral delivery.
3. Block Actions carry the pressing user's id in `user.id`; the fake never
   derives it from the message body. (Defect evidence: DEF-08 class.)
