"""Known-bad suite for the pytest_budget canary.

Planted defect 1: a test whose assertion is false, so the suite cannot pass.
Planted defect 2: a gate parked behind an unconditional skip, so it never
runs in any environment - the exact shape the skip budget exists to catch.
"""

import unittest


def test_deal_size_matches_player_count() -> None:
    assert 80 // 4 == 21


class TaxationGate(unittest.TestCase):
    @unittest.skip("parked: this gate never runs in any environment")
    def test_taxation_round_trip(self) -> None:
        self.fail("never reached")
