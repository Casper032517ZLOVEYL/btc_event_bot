"""Pure wick-feature and side-alignment tests (no market data or network)."""

import unittest

from . import validate_binance_wick as w


def bars(last=None):
    out = []
    for i in range(30):
        t = i * 60
        row = (t, 100.0, 101.0, 99.0, 100.0, 1.0, 100.0, 0.0)
        out.append(row)
    if last:
        t = 29 * 60
        out[-1] = (t, *last)
    return out


class WickFeatures(unittest.TestCase):
    def test_upper_and_lower_wick_ratios(self):
        up = w.wick_features(bars((100, 110, 99, 100, 1, 100, 0)))
        self.assertAlmostEqual(up["u1"], 10 / 11)
        self.assertAlmostEqual(up["l1"], 1 / 11)
        self.assertLess(up["bar_pos"], 0.2)
        down = w.wick_features(bars((100, 101, 90, 100, 1, 100, 0)))
        self.assertAlmostEqual(down["l1"], 10 / 11)
        self.assertAlmostEqual(down["u1"], 1 / 11)
        self.assertGreater(down["bar_pos"], 0.8)

    def test_side_alignment_is_symmetric(self):
        upper = dict(w.wick_features(bars((100, 110, 99, 100, 1, 100, 0))), side="down", atr=1.0)
        lower = dict(w.wick_features(bars((100, 101, 90, 100, 1, 100, 0))), side="up", atr=1.0)
        self.assertTrue(w.signal_wick(upper, "W1_50"))
        self.assertFalse(w.signal_wick(upper, "W1_50") and w.signal_wick(
            dict(upper, side="up"), "W1_50"))
        self.assertTrue(w.signal_wick(lower, "W1_50"))
        self.assertTrue(w.signal_wick(lower, "W1_60"))
        smaller = dict(w.wick_features(bars((100, 103, 98, 100, 1, 100, 0))), side="up", atr=1.0)
        self.assertFalse(w.signal_wick(smaller, "W1_50"))
        self.assertFalse(w.signal_wick(dict(upper, side=None), "W1_50"))

    def test_trend_and_atr_variants(self):
        # Prior bars were lower, so the last 15 minutes are a rise; an upper wick
        # at the top is a trend-reversal candidate.
        prior = [(i * 60, 90.0, 91.0, 89.0, 90.0 + i * 0.1, 1.0, 100.0, 0.0) for i in range(15)]
        rows = prior + [(15 * 60 + i * 60, 100, 101, 99, 100, 1, 100, 0) for i in range(14)] + [
            (29 * 60, 100, 110, 99, 100, 1, 100, 0)
        ]
        f = w.wick_features(rows)
        f.update(side="down", atr=5.0, u_atr=2.0)
        self.assertGreater(f["ret15"], 0)
        self.assertTrue(w.signal_wick(f, "W1_50_trend"))
        # ATR variant uses absolute wick / ATR = 10 / 5 = 2
        self.assertTrue(w.signal_wick(f, "W1_ATR_10"))
        # A long lower wick without trend reversal is rejected by the trend variant.
        lower = dict(w.wick_features(bars((100, 101, 90, 100, 1, 100, 0))), side="up", atr=1.0)
        self.assertFalse(w.signal_wick(lower, "W1_50_trend"))


if __name__ == "__main__":
    unittest.main()
