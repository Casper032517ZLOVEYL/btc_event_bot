import sqlite3
import unittest
from contextlib import closing
from decimal import Decimal

from .gate_regime import audit_regimes, classify_regime, regime_review
from .gate_twap import PERIOD, Quote, Sample
from .test_gate_twap import START


def sample(start, price):
    quote = Quote(start, start + 90, Decimal(50000), Decimal(price),
                  Decimal(5), Decimal(9), Decimal(9), "gate-preview")
    return Sample(quote, quote.features(), None, None)


class GateRegimeTest(unittest.TestCase):
    def test_missing_or_flat_prices_do_not_become_oscillation(self):
        quote = sample(START, 50000).quote
        at = quote.at
        self.assertEqual(classify_regime(quote, {at - 2 * PERIOD: 50000, at - PERIOD: 50100}.get),
                         ("unknown", None))
        self.assertEqual(classify_regime(quote, lambda _: 50000), ("mixed", None))
        self.assertEqual(classify_regime(quote, {at - 3 * PERIOD: 50000, at - 2 * PERIOD: 50100,
                                                 at - PERIOD: 49900}.get), ("range", None))

    def test_results_use_past_quotes_and_only_count_official_winners(self):
        settled = sample(START, 50300)
        pending = sample(START + PERIOD, 50400)
        predictions = [
            {"start": pending.quote.start, "method": "model", "prediction": "up", "actual": None, "hit": None},
            {"start": settled.quote.start, "method": "model", "prediction": "down", "actual": "down", "hit": True},
        ]
        at = settled.quote.at
        with closing(sqlite3.connect(":memory:")) as db:
            db.execute("CREATE TABLE gate_public_quotes(at INTEGER, twap TEXT)")
            for step, price in [(3, 50000), (2, 50100), (1, 50200), (0, 50300)]:
                t = at - step * PERIOD
                db.executemany("INSERT INTO gate_public_quotes VALUES (?, ?)", [(t - 1, price), (t + 1, 49900)])
            result = audit_regimes(db, [settled, pending], predictions, {settled.quote.start})
            self.assertEqual(result["latest"], {"at": pending.quote.at, "regime": "trend", "direction": "up"})
            self.assertEqual(result["counts"]["trend"], {"samples": 1, "hits": 1})
            self.assertEqual(result["trend"]["opposed"], {"samples": 1, "hits": 1})
            self.assertEqual(result["trend"]["follow"], {"samples": 1, "hits": 0})
            db.execute("DELETE FROM gate_public_quotes WHERE at = ?", (at - 3 * PERIOD - 1,))
            result = audit_regimes(db, [settled], predictions[1:], {settled.quote.start})
            self.assertEqual(result["counts"]["unknown"], {"samples": 1, "hits": 1})

        unconfirmed = regime_review([settled], predictions[1:], set(), lambda _: 50000)
        self.assertTrue(all(group["samples"] == 0 for group in unconfirmed["counts"].values()))
