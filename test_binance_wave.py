"""Deterministic public-feed and pre-boundary research tests, no real orders."""

from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from . import binance_wave as wave
from .binance_contracts import BinanceContracts
from .gate_macro import fetch_feed

S = 1800000000


def rows(count=100):
    return [(S + i * 60, 100 + i, 102 + i, 99 + i, 101 + i, 2, 100, 75) for i in range(count)]


def context(t):
    return dict(sources=[dict(checked_at=t - 10)], events=[])


class WaveTests(unittest.TestCase):
    def test_candle_and_continuity(self):
        with self.assertRaises(ValueError):
            wave.candle(S * 1000, 1, 1, 2, 3, 2, 5, 4)
        with self.assertRaises(ValueError):
            wave.indicators(rows()[:40] + rows()[41:])
        features = wave.indicators(rows())
        self.assertEqual(features["rsi14"], 100)
        self.assertEqual(features["cvd"], 500)
        self.assertEqual(features["ewo"], 15)
        self.assertEqual(features["asof"], S + 6000)
        self.assertEqual(wave.chart(rows(), 5)[0][:6], [S, 100, 106, 99, 105, 10])
        with self.assertRaises(ValueError):
            wave.chart(rows(), 6)

    def test_no_forming_bar_in_indicators_or_stale_book(self):
        spot = wave.Spot()
        spot.rows = rows()
        t = S + 6000

        def kline(now, close):
            spot.update(
                dict(
                    stream="btcusdt@kline_1m",
                    data=dict(
                        E=now * 1000,
                        s="BTCUSDT",
                        k=dict(t=t * 1000, o=199, h=500, l=100, c=close, v=1, q=50, Q=1, x=False),
                    ),
                ),
                now,
            )

        packet = dict(
            bids=[[200 - i, 1] for i in range(20)],
            asks=[[201 + i, 1] for i in range(20)],
            lastUpdateId=5,
        )
        spot.update(dict(stream="btcusdt@depth20@1000ms", data=packet), t)
        kline(t + 1, 400)
        f = spot.snapshot(t + 1, context(t), 0)
        self.assertEqual(f["cvd"], 500)
        self.assertEqual(f["price"], 400)
        kline(t + 3, 120)
        self.assertEqual(f["wave"], spot.snapshot(t + 3, context(t), 0)["wave"])
        self.assertFalse(spot.snapshot(t + 6, context(t), 0)["fresh"])
        with self.assertRaises(ValueError):
            wave.book(dict(packet, asks=packet["bids"]))

    def test_mirrored_fourth_and_overlap(self):
        for d in (-1, 1):
            seq = [(i, 200 + d * x) for i, x in enumerate([0, 10, 6, 22])]
            f = wave.structure(seq, 200 + d * 15)
            self.assertEqual((f["stage"], f["trend"], f["failure"]), ("4", d, False))
            self.assertTrue(wave.structure(seq, 200 + d * 10)["failure"])
            self.assertEqual(f["targets"], sorted(f["targets"]))

    def test_voting_and_filters(self):
        f = dict(
            wave=dict(stage="4", trend=1, failure=False),
            ema=-1,
            ewo=-2,
            rsi6=25,
            rsi14=45,
            macd=-1,
            cvd=-50,
            bar=-10,
            expansion=1,
            loc=0.9,
        )
        depth = dict(buy=0.3)
        self.assertEqual(wave.decide(f, depth, S, context(S), 0)["side"], "down")
        self.assertEqual(wave.decide(dict(f, rsi6=70), depth, S, context(S), 0)["reason"], "mixed")
        self.assertEqual(wave.decide(f, depth, S, {}, 0)["reason"], "news_unknown")
        self.assertEqual(wave.decide(f, depth, S, context(S), 3)["reason"], "cooldown")
        self.assertEqual(wave.decide(dict(f, loc=0.5), depth, S, context(S), 0)["reason"], "location")
        self.assertIsNone(wave.decide(dict(f, loc=0.5), depth, S, context(S), 0)["side"])
        self.assertEqual(wave.decide(dict(f, loc=0.5), depth, S, context(S), 0)["bias"], 0)
        self.assertEqual(wave.decide(dict(f, loc=0.85), depth, S, context(S), 0)["reason"], "location")
        macro = context(S)
        macro["events"] = [dict(eligible=True, published_at=S - 10, first_seen_at=S + 1)]
        self.assertIsNone(wave.caution(S, macro))
        self.assertEqual(wave.caution(S + 1, macro), "news")
        for month, hour in [(1, 14), (7, 13)]:
            at = datetime(2026, month, 5 if month == 1 else 6, hour, 30, tzinfo=timezone.utc).timestamp()
            self.assertEqual(wave.caution(at, context(at)), "us_open")

    def test_feed_retry(self):
        with patch("btc_event_bot.gate_macro._read_feed", side_effect=[TimeoutError(), [1]]) as get:
            self.assertEqual(fetch_feed("un"), [1])
            self.assertEqual(get.call_count, 2)


class ResearchTests(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "temp.sqlite3"
        self.c = BinanceContracts(self.path, now=S - 10)

    def capture(self, t, side="down"):
        snap = dict(
            fresh=True, at=t - 2, book_at=t - 1, side=side, count=7, wave={"stage": "4"}, reason=None
        )
        with patch.object(self.c.spot, "snapshot", return_value=snap):
            self.c.capture(t - 0.3)

    def test_frozen_on_restart_and_tie(self):
        self.capture(S)
        self.c.observe(S, 100)
        c = BinanceContracts(self.path, now=S + 50)
        self.assertEqual(c.current["wave_side"], "down")
        c.observe(S + 600, 90)
        self.assertEqual(c.state(S + 602)["wave_review"]["hits"], 1)
        self.assertIsNone(c.current["wave_side"])
        self.c = c
        self.capture(S + 1200)
        c.observe(S + 1200, 80)
        c.observe(S + 1800, 80)
        self.assertEqual(c.state(S + 1801)["wave_review"]["samples"], 1)

    def test_future_spot_and_late_tick_not_substituted(self):
        snap = dict(fresh=True, at=S, book_at=S - 0.5)
        with patch.object(self.c.spot, "snapshot", return_value=snap):
            self.c.capture(S - 0.1)
        self.c.observe(S, 101)
        self.assertIsNone(self.c.current["wave_side"])
        self.c.observe(S + 602, 106)
        self.assertNotIn(S + 600, self.c.minute_prices)
        self.assertIsNone(self.c.current["entry"])
        stats = self.c.state(S + 603)["review"]
        self.assertEqual(stats["missing"], 1)
        self.assertEqual(stats["resolved"], 0)
        self.assertIsNone(stats["rows"][0]["settle"])

    def test_legacy_late_tick_excluded_and_retained(self):
        with closing(self.c.connect()) as db, db:
            db.execute(
                "INSERT INTO rounds VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                (S, S + 600, 100, S, 110, S + 608, "up", 0.75, "up", 1, "live", S + 608),
            )
        data = self.c.state(S + 700)["review"]
        self.assertEqual((data["scored"], data["missing"]), (0, 1))
        with closing(self.c.connect()) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM rounds").fetchone()[0], 1)

    def test_three_losses_pause_thirty_minutes(self):
        for n in range(7):
            t = S + 600 * n
            self.capture(t)
            self.c.observe(t, 100 + n)
            if 3 <= n < 6:
                self.assertEqual(self.c.current["wave_reason"], "cooldown")
            else:
                self.assertEqual(self.c.current["wave_side"], "down")
        self.assertEqual(self.c.state(t + 1)["wave_review"]["samples"], 3)
