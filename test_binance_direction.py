from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from . import binance_direction as model
from . import binance_intervals as intervals
from .binance_contracts import BinanceContracts
from .test_binance_reversal import confirmed_bar, PRIOR
from . import binance_reversal
from .validate_binance_direction import examples

S = 1800000000


def prices(t):
    return {t - 60 * i: 30000 + i for i in range(11)}


def candles(t):
    return [(t - 60 * i, 30000, 30002, 29999, 30001, 1, 200, 110) for i in range(30, 0, -1)]


class DirectionTests(TestCase):
    def test_closed_minutes_only(self):
        t = S - 60
        bars = candles(t)
        f = model.spot_features(bars)
        data = prices(t)
        p = model.estimate(data, t, f)
        self.assertTrue(0 < p < 1)
        self.assertEqual(p, model.estimate({**data, S: 20000, S + 600: 40000}, t, f))
        self.assertIsNone(model.estimate(data, t, dict(f, asof=t + 60)))
        self.assertIsNone(model.estimate(data, t, dict(f, asof=t - 60)))
        self.assertIsNone(model.spot_features(bars[:2] + bars[3:]))
        del data[t - 120]
        self.assertIsNone(model.estimate(data, t, f))
        self.assertIsNone(model.estimate(prices(t), model.TRAIN_END - 60, f))

    def test_replay_uses_exact_boundaries_and_no_rounding(self):
        spot = {r[0]: r for t in (S - 60, S + 360) for r in candles(t)}
        data = {t: 30000 + t - S for t in range(S - 660, S + 1200, 60)}
        rows = list(examples(data, spot, S, S + 1200))
        self.assertEqual([r[0] for r in rows], [S, S + 420])
        self.assertEqual(rows[0][1], model.features(data, S - 60, model.spot_features(candles(S - 60))))
        del data[S + 600]
        self.assertEqual(list(examples(data, spot, S, S + 1200)), [])

    def setUp(self):
        fixture = patch.object(binance_reversal, "load_calibration", return_value=PRIOR)
        fixture.start()
        self.addCleanup(fixture.stop)
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "db.sqlite3"
        self.c = BinanceContracts(self.path, now=S - 3)

    def prepare(self, t, loc, delay=1, a=0.48, b=0.55):
        now = t - delay
        f = dict(
            **confirmed_bar(1 if loc <= .1 else -1), fresh=True, asof=now//60*60,
            at=now,
            book_at=now,
            loc=loc,
            side=None,
            bias=0,
            raw_bias=-1,
            votes=[1, -1, -1, -1, -1, -1, -1, -1],
            count=7,
            wave={"stage": "2"},
            reason="location",
        )
        with patch.object(self.c.spot, "snapshot", return_value=f), patch.object(
            self.c, "_model_probability", return_value=a
        ), patch.object(model, "estimate", return_value=b):
            self.c.observe(now, 101)

    def test_middle_forecast_never_generates_entry_or_alert(self):
        self.prepare(S, 0.5)
        self.c.observe(S, 100)
        self.c.observe(S + 0.2, 111)
        result = self.c.state(S + 1)["sequence"]
        self.assertIsNone(result["current"])
        self.assertIsNone(result["preview"])
        self.assertEqual((result["filtered"], result["skipped"]), (1, 0))
        row = result["predictions"]["current"]
        self.assertEqual((row["entry"], row["side"], row["method"]), (100, "up", "spot_index"))
        self.assertEqual((row["model_up"], row["candidate_up"]), (0.48, 0.55))
        self.c = BinanceContracts(self.path, now=S + 10)
        self.c.observe(S + 600, 110)
        self.c.observe(S + 600.7, 90)
        r = self.c.state(S + 601, compact=True)["sequence"]["predictions"]
        self.assertEqual((r["samples"], r["hits"], r["skipped"]), (1, 1, 3))
        self.assertEqual(r["paired"]["candidate"]["hits"], 1)
        self.assertEqual(r["paired"]["baseline"]["hits"], 0)
        self.assertAlmostEqual(r["paired"]["candidate"]["brier"], 0.45**2)

    def test_paired_comparison_keeps_half_minute_out_of_opening_results(self):
        for offset in (0, 210, 420):
            self.prepare(S + offset, 0.4)
            self.c.observe(S + offset, 100)
        for offset in (0, 210, 420):
            self.c.observe(S + 600 + offset, 110 if offset else 90)
        pair = self.c.state(S + 1021)["sequence"]["predictions"]["paired"]
        self.assertEqual(pair["samples"], 3)
        self.assertEqual(pair["candidate"]["hits"], 2)
        self.assertEqual(pair["groups"]["0"]["candidate"]["hits"], 0)
        self.assertEqual(pair["groups"]["210"]["candidate"]["hits"], 1)
        self.assertEqual(pair["groups"]["420"]["baseline"]["hits"], 0)
        self.assertAlmostEqual(pair["candidate"]["brier"], (2 * 0.45**2 + 0.55**2) / 3)

    def test_latest_snapshot_revokes_eligibility(self):
        self.prepare(S, 0.9, delay=60)
        self.prepare(S, 0.9, delay=3)
        self.assertEqual(self.c.interval_pending[2], "down")
        self.prepare(S, 0.6)
        self.c.observe(S, 100)
        s = self.c.state(S + 1)["sequence"]
        self.assertEqual(s["rows"], [])
        self.assertEqual(s["predictions"]["current"]["filter_reason"], "location")

    def test_actual_vote_support_and_unpaired_fallback(self):
        self.prepare(S, 0.1, delay=60, a=0.51, b=None)
        self.prepare(S, 0.1, a=0.51, b=None)
        self.c.observe(S, 100)
        s = self.c.state(S + 1)["sequence"]
        self.assertEqual(s["current"]["votes"], 1)
        self.c.observe(S + 600, 90)
        preds = self.c.state(S + 601)["sequence"]["predictions"]
        self.assertEqual(preds["paired"]["samples"], 0)
        self.assertEqual((preds["samples"], preds["hits"]), (1, 0))
        self.assertEqual(preds["rows"][0]["method"], "index")

    def test_subminute_capture_ties_stale_and_missing(self):
        self.prepare(S + 210, 0.5)
        self.c.observe(S + 210.1, 100)
        self.prepare(S + 420, 0.5)
        self.c.observe(S + 420, 90)
        self.c.observe(S + 810.01, 100)
        self.c.observe(S + 1021.1, 100)
        s = self.c.state(S + 1022)["sequence"]["predictions"]
        self.assertEqual((s["samples"], s["ties"], s["missing"]), (0, 1, 1))
        self.assertEqual(s["rows"][1]["settle_at"], S + 810.01)
        self.assertEqual(s["rows"][1]["offset"], 210)
        self.assertEqual(s["paired"]["samples"], 0)

    def test_old_unknown_is_never_a_confirmed_miss(self):
        with closing(self.c.connect()) as db, db:
            db.execute("UPDATE interval_epoch SET first_slot=? WHERE id=1", (S - 600,))
        self.c.observe(S - 1, 101, received=S)
        self.c.observe(S, 100)
        s = self.c.state(S + 2)["sequence"]
        self.assertEqual((s["legacy_unknown"], s["skipped"], s["filtered"]), (3, 1, 0))
        self.assertEqual(s["predictions"]["rows"], [])

    def test_fallback_does_not_guess_after_disconnect(self):
        self.assertEqual(intervals.research({}, None, None, 100, None), (None, None))
        self.assertEqual(intervals.research({"raw_bias": -1}, None, None, 100, None), ("down", "votes"))
        with patch.object(self.c, "_model_probability", return_value=0.6):
            self.c.observe(S - 1, 102)
        self.c.observe(S, 101)
        s = self.c.state(S + 1)["sequence"]
        self.assertEqual((s["skipped"], s["predictions"]["skipped"], s["predictions"]["stale"]), (1, 0, 1))
        self.assertIsNone(s["predictions"].get("preview"))
