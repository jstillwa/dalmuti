# FakeAdapter fidelity contract

`FakeAdapter` (`tests/support/fake_adapter.py`) captures what `commands.route`'s
`GameView`s render to, so the command layer is drivable end to end without a
live SDK. It is deliberately narrower than a real adapter, and this contract
states exactly how:

1. `deliver` always returns `True`. It never models a delivery failure — a
   platform refusal, an undeliverable private surface, a dropped network call
   — so a test asserting failure-path behavior (a refused ephemeral, a
   withheld private send) must use the real adapters' own recorded-fixture
   gates (`tests/test_gate_dom_adapter_mattermost.py`,
   `tests/test_gate_dom_adapter_slack.py`), not this fake.
2. `deliver` chooses its renderer from `view.surface` alone (`hand` and
   `turn_prompt` render through `render_hand`; every other surface renders
   through `render_announcement`). It never reads `view.audience_id`, so it does
   not model the public/private delivery split — channel post versus
   ephemeral or DM — that a real adapter enforces.
3. Every rendered intent lands in one flat `sent` list. `FakeAdapter` carries
   no persisted-versus-ephemeral distinction at all; a test needing that
   distinction uses `FakeMattermost` or `FakeSlack` instead.
4. `FakeAdapter` implements only the outbound `deliver` half of the adapter
   protocol — it has no `verify`, `to_command`, or `acknowledge` equivalent,
   and models no actor identity at all.
