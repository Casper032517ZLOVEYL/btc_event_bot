import unittest
from contextlib import closing
from dataclasses import replace
from decimal import Decimal
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from .gate_price_model import MIN_HISTORY, PriceModel, fit_price_model, predict_quote, training_examples
from .gate_samples import GateSamples
from .gate_shadow import Shadow, Forecast, price_report
from .gate_twap import GateHistory
from .test_gate_shadow import book
from .test_gate_walk_forward import sample


class PriceTest(unittest.TestCase):
    def test_strict_past_and_missing_path(self):
        m = PriceModel(50, .001, (0, 1, 1, 1))
        path = [(t, 100) for t in range(0, 60, 10)]
        self.assertEqual(m.predict(0, 60, 100, 100, path + [(60, 999), (65, 900)]), .5)
        self.assertIsNone(m.predict(0, 60, 100, 100, path[:1] + path[4:]))
        self.assertIsNone(m.predict(0, 60, 100, 100, [(0, 0)] + path[1:]))
        self.assertIsNone(replace(m, through=60).predict(0, 60, 100, 100, path))
        self.assertIsNone(m.predict(0, 240, 100, 100, [(t+180, p) for t, p in path]))

    def test_training_requires_distinct_resolved_rounds(self):
        rows, paths = [], {}
        for i in range(MIN_HISTORY + 13):
            start = i * 300
            price = 101 if i % 2 else 99
            rows.append(dict(start=start, event_id=i, target=100, settlement=price,
                             settled_at=start+305, official_outcome="Up" if i % 2 else "Down"))
            paths[i] = [(start+t, price) for t in range(0, 200, 10)]
        examples = list(training_examples(rows, paths))
        cutoff = rows[-1]["settled_at"]
        self.assertIsNone(fit_price_model(rows, examples, cutoff-300))
        model = fit_price_model(rows, examples, cutoff)
        self.assertEqual(model.through, cutoff-300)
        self.assertGreater(model.weights[1], 0)
        self.assertEqual(model.weights[0], 0)
        self.assertEqual(model, fit_price_model(rows[:-1], examples[:-1], cutoff))

    def test_price_forecast_is_book_independent_and_scored_once(self):
        q = sample(0).quote
        with TemporaryDirectory() as folder:
            history = GateHistory(Path(folder) / "gate.db")
            GateSamples(history)
            shadow = Shadow(history)
            shadow.model = Forecast(q.start, (1,))
            shadow.price_model = PriceModel(q.start, .001, (0, .4, 0, 0))
            with closing(history.connect()) as db, db:
                db.execute("""INSERT INTO gate_public_rounds (event_id,start,market_id,target)
                             VALUES ('1',?,'1','50000')""", (q.start,))
                db.executemany("""INSERT INTO gate_public_quotes(event_id,at,stage,twap,up_ask,down_ask)
                                  VALUES('1',?,'middle','50400','.5','.5')""",
                               [(t,) for t in range(q.at-60, q.at, 5)])
                up = predict_quote(db, shadow.price_model, "1", q)
                changed = replace(q, up_payout=Decimal(80), down_payout=Decimal(6))
                self.assertNotEqual(q.market_up, changed.market_up)
                self.assertEqual(up, predict_quote(db, shadow.price_model, "1", changed))
                for t in (q.at, q.at+5):
                    db.execute("INSERT INTO gate_public_previews VALUES ('1',?,?)", (t, book(t)))
                    for baseline in (.35, .8):
                        shadow.record(db, "1", replace(q, at=t), book(t), baseline)
                self.assertEqual(db.execute("SELECT count(*) FROM gate_price_forecasts").fetchone()[0], 2)
                db.execute("UPDATE gate_public_rounds SET official_outcome='Up', settled_at=?", (q.start+305,))
                self.assertEqual(price_report(db, q.start+306)["rounds"], 0)
                db.execute("UPDATE gate_public_rounds SET final_price_verified=1,settlement='50500'")
                self.assertEqual(price_report(db, q.start+304)["rounds"], 0)
                stats = price_report(db, q.start+306)
                self.assertEqual(stats["rounds"], 1)
                self.assertEqual(stats["price"]["hits"], 1)
                self.assertEqual(stats["price"]["execution"][0]["net"], 5)
                self.assertEqual(stats["incumbent"]["execution"][0]["trades"], 0)
                self.assertFalse(stats["passed"])
                with patch("btc_event_bot.gate_shadow.gate_price_model.predict_quote", side_effect=ValueError()):
                    shadow.record(db, "1", replace(q, at=q.at+10), book(q.at+10), .62)
                self.assertEqual(db.execute("SELECT count(*) FROM gate_shadow").fetchone()[0], 3)
