import unittest

from score import one_hour_window_premium


class ChargingWindowScoreTest(unittest.TestCase):
    def test_selected_hour_cost_vs_actual_cheapest(self):
        quarters = range(0, 7200, 900)
        estimate = dict(zip(quarters, [.2] * 4 + [.4] * 4))
        actual = dict(zip(quarters, [.35] * 4 + [.19] * 4))
        self.assertAlmostEqual(one_hour_window_premium(estimate, actual), .16)
        self.assertAlmostEqual(one_hour_window_premium(actual, actual), 0)

    def test_incomplete_or_interrupted_quarters_are_not_scored(self):
        actual = {0: .2, 900: .1, 1800: .2, 3600: .4}
        self.assertIsNone(one_hour_window_premium(actual, actual))
        estimate = {0: .1, 900: .2, 1800: .3}
        self.assertIsNone(one_hour_window_premium(estimate, actual))
