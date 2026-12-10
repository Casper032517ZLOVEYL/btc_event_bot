import tempfile
import unittest
import json
import ssl
from dataclasses import replace
from io import BytesIO
from pathlib import Path
from unittest.mock import patch
from urllib.error import URLError

from .indicators import chart_bars
from .index_history import IndexHistory
from .journal import Journal, replay
from .live_index import LiveIndex, Tick, index_ticks
from .market import okx_rows, parse_index_candles, parse_resolution, window
from .signals import HORIZON, TARGET, chronological_splits, decision, examples, measure
from .strategy import Book, D, Settings, Snapshot, micros, signal, simulate_fill


def observation(start: int, observed: float | None = None) -> Snapshot:
    slug, start, end = window(5, start)
    now = observed or start + 90
    return Snapshot(
        slug, slug, start, end, now, 60_000, 60_000, 60_300, now - 1, 0.001, 0.05,
        {"Up": Book(now - 1, 0.39, [[0.40, 100]], 5, 0.001),
         "Down": Book(now - 1, 0.59, [[0.60, 100]], 5, 0.001)},
    )


class ExecutionTest(unittest.TestCase):
    def test_fill_accounts_for_cost_fee_and_multiple_levels(self):
        book = Book(0, 0.38, [[0.4, 5], [0.42, 100]], 5, 0.001)
        fill = simulate_fill(book, "Up", 0.8, 0.05, micros(D(5)), Settings())
        self.assertIsNotNone(fill)
        self.assertEqual(fill.shares, 11)
        self.assertEqual(fill.premium, micros(D("4.575")))
        self.assertEqual(fill.fee, micros(D("0.13355")))
        self.assertLess(fill.cost, micros(D(5)))

    def test_stale_market_cannot_fill(self):
        snap = observation(1_767_225_600)
        for stale in (
            replace(snap, spot_time=snap.observed - 11),
            replace(snap, books={side: replace(book, timestamp=snap.observed - 9)
                                 for side, book in snap.books.items()}),
        ):
            self.assertIsNone(signal(stale, micros(D(20)), Settings())[0])


class MarketDataTest(unittest.TestCase):
    def test_candles_must_be_confirmed_and_in_the_past(self):
        cutoff = 1_767_225_600
        samples = [[str((cutoff + offset) * 1000), "60000", "61000", "59000", "60500", flag]
                   for offset, flag in [(-120, "1"), (-60, "0"), (0, "1")]]
        self.assertEqual(parse_index_candles(samples, cutoff), {
            cutoff - 120: (60_000, 61_000, 59_000, 60_500),
        })

    def test_closed_market_needs_an_explicit_winner(self):
        response = {
            "condition_id": "match", "closed": True, "accepting_orders": False,
            "tokens": [{"outcome": "Up", "winner": False}, {"outcome": "Down", "winner": False}]
        }
        self.assertIsNone(parse_resolution(response, "match"))
        response["tokens"][1]["winner"] = True
        self.assertEqual(parse_resolution(response, "match"), "Down")
        response["closed"] = False
        self.assertIsNone(parse_resolution(response, "match"))


class JournalTest(unittest.TestCase):
    def test_restart_does_not_repeat_trade_and_settlement_is_idempotent(self):
        snap = observation(1_767_225_600)
        settings = Settings()
        with tempfile.TemporaryDirectory() as folder:
            db_path = Path(folder) / "paper.sqlite3"
            with Journal(db_path, settings) as journal:
                fill, _ = journal.observe(snap, settings)
                self.assertIsNotNone(fill)
                self.assertFalse(journal.settle(snap.slug, "Up", snap.end - 1))
            with Journal(db_path, settings) as journal:
                later = replace(snap, observed=snap.observed + 1)
                self.assertIsNone(journal.observe(later, settings)[0])
                self.assertTrue(journal.settle(snap.slug, "Up", snap.end + 2))
                self.assertFalse(journal.settle(snap.slug, "Down", snap.end + 5))
                self.assertEqual(journal.summary()["pnl"], fill.shares * 1_000_000 - fill.cost)

    def test_replay_holds_cash_until_result_is_observed(self):
        settings = Settings(max_open=1)
        first = observation(1_767_225_600)
        second = observation(first.end)
        third = observation(second.end)
        with Journal(":memory:", settings) as source, Journal(":memory:", settings) as output:
            for snap in (first, second, third):
                source.observe(snap, settings, trade=False)
            source.settle(first.slug, "Up", second.observed + 10)
            self.assertEqual(replay(source, output, settings), 3)
            self.assertEqual([row["slug"] for row in output.rows()], [first.slug, third.slug])
            self.assertEqual(output.summary()["resolved"], 1)


class TenMinuteSignalTest(unittest.TestCase):
    def test_split_never_uses_next_segments_settlement_price(self):
        rows = [(1_767_225_600 + 60 * i, 60_000 + i, 60_001 + i, 59_999 + i, 60_000 + i)
                for i in range(850)]
        train, calibrate, test = chronological_splits(list(examples(rows)))
        self.assertLess(train[-1].at + HORIZON, calibrate[0].at)
        self.assertLess(calibrate[-1].at + HORIZON, test[0].at)
        self.assertEqual(test[-1].at + HORIZON, rows[-1][0] + 60)

    def test_gate_counts_only_non_overlapping_windows(self):
        scores = [(60 * i, 0.7, 1.0) for i in range(400)]
        result = measure(scores, "up", 0.6)
        self.assertEqual(result.samples, 40)
        self.assertTrue(result.qualified)
        weak = [(HORIZON * i, 0.7, float(i < 25)) for i in range(40)]
        self.assertEqual(measure(weak, "up", 0.6).accuracy, 0.625)
        self.assertFalse(measure(weak, "up", 0.6).qualified)

    def test_signal_requires_recent_quote_and_a_qualified_direction(self):
        rows = [(1_767_225_600 + 60 * i, 60_000, 60_001, 59_999, 60_000) for i in range(31)]
        at = rows[-1][0] + 60
        report = {"target": TARGET, "horizon": HORIZON,
                  "directions": {"up": {"qualified": False, "cutoff": 0.6},
                                 "down": {"qualified": False, "cutoff": 0.6}},
                  "weights": [2, 0, 0, 0, 0, 0, 0, 0], "validation_end": at - 60}
        self.assertEqual(decision(report, rows, (60_000, at), at + 1)["status"], "observe")
        report["directions"]["up"]["qualified"] = True
        self.assertEqual(decision(report, rows, (60_000, at - 30), at + 1)["status"], "observe")
        self.assertEqual(decision(report, rows, (60_000, at + 30), at + 31)["status"], "observe")
        signal = decision(report, rows, (60_000, at), at + 1)
        self.assertEqual(signal["direction"], "up")
        self.assertEqual(signal["end"] - signal["at"], 600)
        self.assertEqual(signal["min_entry_usdt"], 5)
        self.assertEqual(decision(report, rows, (60_000, at), at + 1, 300)["status"], "observe")
        report["horizon"] = 300
        signal = decision(report, rows, (60_000, at), at + 1, 300)
        self.assertEqual(signal["end"] - signal["at"], 300)

    def test_same_minute_alerts_are_deduplicated_by_event_horizon(self):
        with tempfile.TemporaryDirectory() as folder:
            history = IndexHistory(Path(folder) / "index.sqlite3")
            self.assertTrue(history.record_alert(900, "up", 0.7, 300))
            self.assertTrue(history.record_alert(900, "down", 0.7, 600))
            self.assertFalse(history.record_alert(900, "up", 0.7, 300))


class ChartIndicatorsTest(unittest.TestCase):
    def test_boll_macd_and_open_bar_in_native_five_minute_feed(self):
        start = 1_767_225_600
        raw = [[str((start + i * 300) * 1000), "47000", "47001", "46999", "47000", "1"]
               for i in range(36)]
        raw[34][5] = "0"
        bars = chart_bars(reversed(raw), 5, start + 34 * 300 + 8)
        self.assertEqual(len(bars), 35)
        self.assertFalse(bars[-1]["confirmed"])
        self.assertNotIn("boll", bars[18])
        self.assertEqual(bars[19]["boll"], {"upper": 47000, "middle": 47000, "lower": 47000})
        self.assertNotIn("histogram", bars[32])
        self.assertEqual((bars[-1]["dif"], bars[-1]["dea"], bars[-1]["histogram"]), (0, 0, 0))


class LiveIndexTest(unittest.TestCase):
    def test_okx_rest_retries_public_market_data_on_tls_disconnect(self):
        response = {"code": "0", "data": [["confirmed candle"]]}
        with patch("btc_event_bot.market.urlopen", side_effect=[
            URLError(ssl.SSLEOFError("TLS connection closed")),
            BytesIO(json.dumps(response).encode()),
        ]) as request:
            self.assertEqual(okx_rows("index-candles", bar="1m"), response["data"])
        hosts = [call.args[0].host for call in request.call_args_list]
        self.assertEqual(hosts, ["openapi.okx.com", "www.okx.com"])

    def test_decode_btc_usd_tick_with_exchange_and_receipt_times(self):
        packet = {"arg": {"channel": "index-tickers", "instId": "BTC-USD"}, "data": [
            {"instId": "BTC-USD", "idxPx": "47625.2", "ts": "1796659200100"},
            {"instId": "BTC-USDT", "idxPx": "47620", "ts": "1796659200200"},
        ]}
        receipt = 1796659200.285
        self.assertEqual(list(index_ticks(json.dumps(packet), receipt)), [
            Tick(47625.2, 1796659200.1, receipt, "websocket")
        ])

    def test_push_ordering_and_rest_fallback(self):
        feed = LiveIndex()
        feed.publish(Tick(100, 10, 10.2, "websocket"))
        feed.publish(Tick(90, 9, 10.3, "websocket"))
        feed.publish(Tick(101, 11, 11.1, "rest"))
        with patch("btc_event_bot.live_index.time.time", return_value=11.5):
            _, state = feed.wait_next(-1)
            self.assertEqual(state["quote"], [100, 10])
            self.assertEqual(state["quote_source"], "websocket")
            self.assertTrue(state["quote_is_live"])
            feed._failed("disconnected")
            self.assertFalse(feed.snapshot()["quote_is_live"])
            feed.publish(Tick(102, 11.4, 11.5, "websocket"))
            self.assertTrue(feed.snapshot()["quote_is_live"])
        feed.publish(Tick(103, 15, 15.1, "rest"))
        with patch("btc_event_bot.live_index.time.time", return_value=15.5):
            state = feed.snapshot()
            self.assertEqual(state["quote"], [103, 15])
            self.assertEqual(state["quote_source"], "rest")
            self.assertFalse(state["quote_is_live"])

    def test_live_candles_keep_ohlc_and_separate_period_boundaries(self):
        feed = LiveIndex()
        for price, at in [(100, 1195), (104, 1197), (96, 1199), (101, 1201)]:
            feed.publish(Tick(price, at, at + 0.1, "websocket"))
        feed.publish(Tick(110, 1202, 1202.1, "rest"))
        with patch("btc_event_bot.live_index.time.time", return_value=1202):
            _, state = feed.wait_next(-1)
        bars = state["live_bars"]
        self.assertEqual([bar["start"] for bar in bars["1"]], [1140, 1200])
        self.assertEqual([bar["start"] for bar in bars["5"]], [900, 1200])
        self.assertEqual(bars["1"][0], {"start": 1140, "open": 100, "high": 104, "low": 96, "close": 96})
        self.assertEqual(bars["5"][-1]["close"], 101)
        self.assertEqual(bars["15"], [{"start": 900, "open": 100, "high": 104, "low": 96, "close": 101}])


if __name__ == "__main__":
    unittest.main()
