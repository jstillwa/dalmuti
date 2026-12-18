# Fixture-producer parity contract

Every argument a hand-built fixture passes to engine or command entry points
must be producible by a real adapter path (`tests/support/fake_adapter.py` or
`tests/support/game_driver.py`). A fixture argument no adapter can produce is a
test asserting behavior the product cannot reach. (Defect evidence: DEF-02 — a
hand-built e2e fixture passed round-limit arguments no adapter produced.)
`tests/test_fixture_parity.py` enforces this by AST-diffing fixture call sites
against the adapter-producible argument set.
