"""Tests for the V20 shadow ledger, collectors and 200-sample gate.

No network, no credentials, no orders: every collector is driven with synthetic
packets or injected fetchers.
"""
from __future__ import annotations

import io
import json
import sqlite3
import threading
import time
import unittest
import zipfile
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
from tempfile import TemporaryDirectory

from . import binance_intervals as bi
from . import binance_v20_shadow as v20
from .binance_v20_shadow import (
    AggFlow,
    EthFeed,
    MarketContext,
    V20Shadow,
    parse_agg_trade,
    parse_eth_kline,
    parse_funding_zip,
    parse_metrics_zip,
    parse_premium_zip,
)

S = 1800000000  # divisible by 600, 450 and 60


def agg_packet(at, price, qty, buyer_maker=False):
    return {
        "stream": "btcusdt@aggTrade",
        "data": {
            "e": "aggTrade", "E": int(at * 1000), "s": "BTCUSDT", "a": 1,
            "p": str(price), "q": str(qty), "f": 1, "l": 1, "T": int(at * 1000),
            "m": buyer_maker, "M": True,
        },
    }


def kline_packet(minute, close, event_at=None, closed=False):
    event_at = minute + 1 if event_at is None else event_at
    return {
        "stream": "ethusdt@kline_1m",
        "data": {
            "e": "kline", "E": int(event_at * 1000), "s": "ETHUSDT",
            "k": {"t": int(minute * 1000), "T": int((minute + 60) * 1000 - 1),
                  "s": "ETHUSDT", "i": "1m", "o": "100", "c": str(close),
                  "h": str(close), "l": "99", "v": "1", "x": closed},
        },
    }


def zip_csv(name, header, rows):
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr(name, header + "\n" + "\n".join(rows) + "\n")
    return buffer.getvalue()


def metrics_zip(rows):
    return zip_csv(
        "BTCUSDT-metrics.csv",
        "create_time,symbol,sum_open_interest,sum_open_interest_value,count_long_short_ratio",
        rows,
    )


def premium_zip(rows):
    return zip_csv(
        "BTCUSDT-1m.csv",
        "open_time,open,high,low,close,volume,close_time,quote_volume,count,taker_buy_volume,taker_buy_quote_volume,ignore",
        rows,
    )


def funding_zip(rows):
    return zip_csv(
        "BTCUSDT-fundingRate.csv", "calc_time,funding_interval_hours,last_funding_rate", rows
    )


class ShadowBase(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.tmp = Path(temp.name)
        self.path = self.tmp / "btc-index.sqlite3"
        self.calls = self.path.with_suffix(".binance-contracts.sqlite3")
        with closing(sqlite3.connect(self.calls)) as db, db:
            db.executescript(bi.SCHEMA)

    def add_calls(self, rows):
        """rows: (start, side, entry, settle) or full 10-tuples."""
        full = []
        for row in rows:
            if len(row) == 4:
                start, side, entry, settle = row
                settle_at = start + 600.5 if settle is not None else None
                full.append((start, start - 1.0, side, "wave", 5, None, entry, start + 0.5,
                             settle, settle_at))
            else:
                full.append(tuple(row))
        with closing(sqlite3.connect(self.calls)) as db, db:
            db.executemany(
                """INSERT OR REPLACE INTO interval_calls
                   (start,captured,side,method,votes,caution,entry,entry_at,settle,settle_at)
                   VALUES (?,?,?,?,?,?,?,?,?,?)""",
                full,
            )

    def settle_call(self, start, settle):
        with closing(sqlite3.connect(self.calls)) as db, db:
            db.execute("UPDATE interval_calls SET settle=?, settle_at=? WHERE start=?",
                       (settle, start + 600.5, start))

    def seed_scored(self, start, count, hits):
        rows = []
        for i in range(count):
            at = start + 450 * i
            entry = 100.0
            settle = entry + 1.0 if i < hits else entry - 1.0
            rows.append((at, "up", entry, settle))
        self.add_calls(rows)

    def snapshot(self, now, *, index=101.0, spot=101.2, loc=0.12, depth_buy=0.61,
                 spread=0.01, cvd=12345.0, fast=0.1, slow=0.2, candidate=0.62,
                 model=0.55, pred_start=None, pred_side="up"):
        if pred_start is None:
            pred_start = bi.next_entry(now)
        return {
            "current": {"start": int(now) // 600 * 600, "current": index,
                        "current_at": now - 0.5, "fresh": True},
            "tick": {"at": now - 0.5, "price": index},
            "wave": {
                "fresh": True, "price": spot, "loc": loc, "cvd": cvd,
                "at": now - 0.2, "book_at": now - 0.1, "asof": int(now)//60*60,
                "depth": {"buy": depth_buy, "spread": spread},
                "direction_inputs": {"fast": fast, "slow": slow},
            },
            "target": {
                "start": pred_start, "side": pred_side,
                "candidate_up": candidate, "model_up": model,
                "version": "spot-index-20261201",
            },
        }


class SchemaAndGateTests(ShadowBase):
    def test_schema_and_initial_state_is_starting_zero_of_200(self):
        shadow = V20Shadow(self.path, now=S)
        self.assertTrue(shadow.path.is_file())
        self.assertEqual(shadow.path.name, "btc-index.v20.sqlite3")
        self.assertEqual(shadow.path.parent, self.path.parent)
        with closing(shadow.connect()) as db:
            columns = {row["name"] for row in db.execute("PRAGMA table_info(v20_shadow)")}
            meta = dict(db.execute("SELECT key,value FROM v20_meta"))
        for name in (
            "start", "captured", "entry", "settle", "side", "actual", "hit", "is_entry",
            "loc", "depth_buy", "spread", "cvd", "flow_fast", "flow_slow",
            "eth_ret_1m", "eth_ret_5m", "eth_ret_15m", "spot_index_spread",
            "candidate_up", "model_up", "model_version",
            "funding_rate", "basis", "oi", "funding_source", "basis_source", "oi_source",
            "coverage",
        ):
            self.assertIn(name, columns)
        self.assertEqual(float(meta["started_at"]), float(S))
        state = shadow.state(now=S + 5)
        self.assertEqual(state["status"], "starting")
        self.assertFalse(state["started"])
        self.assertEqual(state["samples"], 0)
        self.assertEqual(state["hits"], 0)
        self.assertIsNone(state["accuracy"])
        self.assertEqual(state["required"], 200)
        self.assertFalse(state["ready"])
        self.assertFalse(state["sample_gate"])
        self.assertTrue(state["shadow_only"])
        self.assertFalse(state["release"])
        self.assertEqual(state["started_at"], float(S))
        for key in ("depth", "agg", "eth", "funding", "basis", "oi"):
            self.assertIn(key, state["coverage"])
        self.assertIn("未达 200", state["note"])
        json.dumps(state, allow_nan=False)

    def test_legacy_entries_are_baseline_only_and_never_count_toward_200(self):
        # 50 pre-existing live entries, 25 hits, like the production ledger.
        self.seed_scored(S - 450 * 50, 50, 25)
        shadow = V20Shadow(self.path, now=S)
        self.addCleanup(shadow.started.set)
        state = shadow.state(now=S)
        self.assertEqual(state["status"], "starting")
        self.assertEqual(state["samples"], 0)
        self.assertEqual(state["hits"], 0)
        self.assertEqual(state["legacy"]["samples"], 50)
        self.assertEqual(state["legacy"]["hits"], 25)
        self.assertAlmostEqual(state["legacy"]["accuracy"], 0.5)
        self.assertEqual(state["legacy"]["entries"], 50)
        self.assertEqual(state["entries"]["total"], 0)
        self.assertEqual(state["coverage"]["rows"]["backfilled"], 50)
        shadow.started.set()
        state = shadow.state(now=S + 1)
        self.assertEqual(state["status"], "shadow")
        self.assertEqual(state["samples"], 0)
        self.assertEqual(state["required"], 200)
        self.assertFalse(state["ready"])
        # Restarting keeps the original started_at and does not duplicate rows.
        again = V20Shadow(self.path, now=S + 100)
        self.assertEqual(again.state(now=S + 100)["started_at"], float(S))
        with closing(again.connect()) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM v20_shadow").fetchone()[0], 50)

    def test_gate_counts_only_judged_non_tie_new_shadow_entries_until_200(self):
        # V20Shadow started at S-100: checks at S, S+450, ... are new shadow entries.
        self.seed_scored(S, 199, 199)
        self.add_calls([
            (S + 450 * 250, "up", 100.0, 100.0),   # tie: excluded
            (S + 450 * 251, "down", 100.0, 100.0),  # tie: excluded
            (S + 450 * 252, "up", 100.0, None),    # pending: excluded
            (S + 450 * 253, "down", 100.0, None),  # pending: excluded
        ])
        shadow = V20Shadow(self.path, now=S - 100)
        self.addCleanup(shadow.started.set)
        # Thread not started yet: gate must show starting / 0 / 200.
        starting = shadow.state(now=S + 1000)
        self.assertEqual(starting["status"], "starting")
        self.assertEqual(starting["samples"], 0)
        self.assertFalse(starting["ready"])
        self.assertEqual(starting["coverage"]["rows"]["backfilled"], 203)
        shadow.started.set()
        state = shadow.state(now=S + 1000)
        self.assertEqual(state["status"], "shadow")
        self.assertEqual(state["samples"], 199)
        self.assertEqual(state["hits"], 199)
        self.assertAlmostEqual(state["accuracy"], 1.0)
        self.assertEqual(state["entries"], {"total": 203, "ties": 2, "pending": 2})
        self.assertFalse(state["sample_gate"])
        self.assertFalse(state["ready"])  # 199 perfect hits still cannot pass
        self.assertTrue(state["shadow_only"])
        self.assertFalse(state["release"])
        self.assertEqual(state["legacy"]["samples"], 0)
        # 200th judged, non-tie new entry.
        self.add_calls([(S + 450 * 400, "up", 100.0, 101.0)])
        shadow.sync(now=S + 1001)
        state = shadow.state(now=S + 1002)
        self.assertEqual(state["samples"], 200)
        self.assertEqual(state["hits"], 200)
        self.assertTrue(state["sample_gate"])
        self.assertTrue(state["accuracy_gate"])
        self.assertTrue(state["ready"])
        # Even at 200 the module only reports; it never releases entries.
        self.assertTrue(state["shadow_only"])
        self.assertFalse(state["release"])
        self.assertEqual(state["status"], "shadow")

    def test_200_samples_with_weak_lower_bound_are_not_ready(self):
        self.seed_scored(S, 200, 100)
        shadow = V20Shadow(self.path, now=S - 100)
        self.addCleanup(shadow.started.set)
        shadow.started.set()
        state = shadow.state(now=S + 1000)
        self.assertEqual(state["samples"], 200)
        self.assertEqual(state["hits"], 100)
        self.assertTrue(state["sample_gate"])
        self.assertLess(state["lower"], v20.MIN_LOWER)
        self.assertFalse(state["accuracy_gate"])
        self.assertFalse(state["ready"])
        self.assertFalse(state["release"])

    def test_tie_and_unsettled_new_entries_never_enter_accuracy(self):
        self.add_calls([
            (S, "up", 100.0, 101.0),
            (S + 450, "up", 100.0, 100.0),   # tie
            (S + 900, "down", 100.0, None),  # not settled yet
        ])
        shadow = V20Shadow(self.path, now=S - 100)
        self.addCleanup(shadow.started.set)
        shadow.started.set()
        state = shadow.state(now=S + 1000)
        self.assertEqual(state["samples"], 1)
        self.assertEqual(state["hits"], 1)
        self.assertEqual(state["entries"], {"total": 3, "ties": 1, "pending": 1})
        self.assertEqual(state["legacy"]["samples"], 0)
        rows = {row["start"]: row for row in shadow.connect().execute("SELECT * FROM v20_shadow")}
        self.assertEqual(rows[S]["actual"], "up")
        self.assertEqual(rows[S]["hit"], 1)
        self.assertEqual(rows[S + 450]["actual"], "tie")
        self.assertIsNone(rows[S + 450]["hit"])
        self.assertIsNone(rows[S + 900]["actual"])
        self.assertIsNone(rows[S + 900]["hit"])


class CaptureTests(ShadowBase):
    def test_live_tick_captures_once_per_slot_with_all_available_features(self):
        shadow = V20Shadow(self.path, now=S - 100)
        self.addCleanup(shadow.started.set)
        shadow.tick(S - 7, self.snapshot(S - 7))          # before capture window
        self.assertEqual(shadow.connect().execute("SELECT count(*) FROM v20_shadow").fetchone()[0], 0)
        shadow.tick(S - 4, self.snapshot(S - 4))
        shadow.tick(S + 7, self.snapshot(S + 7))          # same slot: idempotent
        with closing(shadow.connect()) as db:
            rows = [dict(row) for row in db.execute("SELECT * FROM v20_shadow")]
        self.assertEqual(len(rows), 1)
        row = rows[0]
        self.assertEqual(row["start"], S)
        self.assertEqual(row["captured"], S - 4)
        self.assertEqual(row["capture_source"], "live")
        self.assertEqual(row["is_entry"], 0)
        self.assertEqual(row["index_price"], 101.0)
        self.assertEqual(row["spot_price"], 101.2)
        self.assertAlmostEqual(row["spot_index_spread"], 0.2)
        self.assertAlmostEqual(row["spot_index_spread_bps"], 0.2 / 101.0 * 10_000)
        self.assertEqual(row["loc"], 0.12)
        self.assertEqual(row["depth_buy"], 0.61)
        self.assertEqual(row["spread"], 0.01)
        self.assertEqual(row["depth_levels"], 20)
        self.assertEqual(row["cvd"], 12345.0)
        self.assertEqual(row["flow_fast"], 0.1)
        self.assertEqual(row["flow_slow"], 0.2)
        self.assertEqual(row["pred_side"], "up")
        self.assertEqual(row["pred_start"], S)
        self.assertEqual(row["candidate_up"], 0.62)
        self.assertEqual(row["model_up"], 0.55)
        self.assertEqual(row["model_version"], "spot-index-20261201")
        self.assertIsNone(row["entry"])
        self.assertIsNone(row["entry_at"])
        self.assertLess(row["book_at"], S)
        self.assertIsNone(row["side"])
        self.assertIsNone(row["actual"])
        self.assertIsNone(row["funding_rate"])
        self.assertIsNone(row["basis"])
        self.assertIsNone(row["oi"])
        coverage = json.loads(row["coverage"])
        self.assertEqual(coverage["depth"], "ok")
        self.assertFalse(coverage["agg"] == "ok")
        self.assertFalse(coverage["eth"] == "ok")
        self.assertFalse(coverage["funding"] == "ok")
        json.dumps(shadow.state(now=S + 6), allow_nan=False)

    def test_actual_entry_and_outcome_upgrade_the_captured_row(self):
        shadow = V20Shadow(self.path, now=S - 100)
        self.addCleanup(shadow.started.set)
        shadow.started.set()
        shadow.tick(S - 4, self.snapshot(S - 4))
        # Actual entry appears in the existing interval_calls ledger.
        self.add_calls([(S, "up", 100.5, None)])
        shadow.tick(S + 7, self.snapshot(S + 7))
        row = dict(shadow.connect().execute("SELECT * FROM v20_shadow WHERE start=?", (S,)).fetchone())
        self.assertEqual(row["is_entry"], 1)
        self.assertEqual(row["side"], "up")
        self.assertEqual(row["entry"], 100.5)
        self.assertEqual(row["entry_at"], S + 0.5)
        self.assertEqual(row["capture_source"], "live")
        self.assertEqual(row["depth_buy"], 0.61)  # features from the check are kept
        self.assertIsNone(row["actual"])
        self.assertIsNone(row["hit"])
        state = shadow.state(now=S + 8)
        self.assertEqual(state["samples"], 0)
        self.assertEqual(state["entries"], {"total": 1, "ties": 0, "pending": 1})
        # Settlement arrives 600s after the entry start.
        self.settle_call(S, 101.0)
        shadow.tick(S + 601, self.snapshot(S + 601))
        row = dict(shadow.connect().execute("SELECT * FROM v20_shadow WHERE start=?", (S,)).fetchone())
        self.assertEqual(row["settle"], 101.0)
        self.assertEqual(row["settle_at"], S + 600.5)
        self.assertEqual(row["actual"], "up")
        self.assertEqual(row["hit"], 1)
        state = shadow.state(now=S + 602)
        self.assertEqual(state["samples"], 1)
        self.assertEqual(state["hits"], 1)
        self.assertEqual(state["last_entry"]["start"], S)
        self.assertEqual(state["last_entry"]["actual"], "up")

    def test_missed_check_entry_is_backfilled_without_fake_features(self):
        shadow = V20Shadow(self.path, now=S - 100)
        self.addCleanup(shadow.started.set)
        shadow.started.set()
        self.add_calls([(S + 450, "down", 100.0, 99.0)])
        shadow.tick(S + 1000, None)
        row = dict(shadow.connect().execute("SELECT * FROM v20_shadow WHERE start=?", (S + 450,)).fetchone())
        self.assertEqual(row["is_entry"], 1)
        self.assertEqual(row["capture_source"], "interval_backfill")
        self.assertEqual(row["captured"], S + 450 - 1.0)
        self.assertEqual(row["side"], "down")
        self.assertEqual(row["actual"], "down")
        self.assertEqual(row["hit"], 1)
        self.assertIsNone(row["depth_buy"])
        self.assertIsNone(row["eth_ret_1m"])
        self.assertIsNone(row["agg_net_1m"])
        self.assertIsNone(row["funding_rate"])
        state = shadow.state(now=S + 1001)
        self.assertEqual(state["samples"], 1)
        self.assertEqual(state["hits"], 1)
        self.assertEqual(state["coverage"]["rows"]["backfilled"], 1)
        self.assertEqual(state["coverage"]["depth"]["status"], "pending")

    def test_capture_window_grace_and_no_duplicate_rows_across_instances(self):
        first = V20Shadow(self.path, now=S - 100)
        second = V20Shadow(self.path, now=S - 100)
        self.addCleanup(first.started.set)
        first.tick(S + 25, self.snapshot(S + 25))  # beyond capture window: missed check
        first.tick(S + 443, self.snapshot(S + 443))  # before window
        first.tick(S + 446, self.snapshot(S + 446))
        second.tick(S + 448, self.snapshot(S + 448))  # duplicate live capture
        first.tick(S + 896, self.snapshot(S + 896))
        second.tick(S + 898, self.snapshot(S + 898))  # duplicate slot from another instance
        with closing(first.connect()) as db:
            rows = [dict(row) for row in db.execute("SELECT * FROM v20_shadow ORDER BY start")]
        self.assertEqual([row["start"] for row in rows], [S + 450, S + 900])
        self.assertEqual({row["capture_source"] for row in rows}, {"live"})
        state = first.state(now=S + 930)
        # S was missed (not captured), S+450 and S+900 captured; all three
        # capture windows have elapsed by S+930.
        self.assertEqual(state["coverage"]["checks"]["expected"], 3)
        self.assertEqual(state["coverage"]["checks"]["recorded"], 2)
        self.assertEqual(state["coverage"]["checks"]["missing"], 1)

    def test_snapshot_failures_late_data_and_other_predictions_never_seed_features(self):
        shadow = V20Shadow(self.path, now=S - 100)
        def broken(now):
            raise RuntimeError("binance_contracts.state unavailable")
        self.assertTrue(shadow.pulse(S - 5, broken))
        self.assertIn("binance_contracts.state unavailable", shadow.error)
        self.assertTrue(shadow.pulse(S - 4, lambda now: {"wave":"bad"}))
        self.assertIsNone(shadow.error)
        shadow.tick(S - 3, self.snapshot(S - 3, pred_start=S-30))
        shadow.tick(S - 2, self.snapshot(S - 1))
        shadow.tick(S + 5, self.snapshot(S + 5, pred_start=S))
        with closing(shadow.connect()) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM v20_shadow").fetchone()[0],0)

    def test_missing_or_broken_calls_ledger_does_not_block_live_capture(self):
        missing = self.tmp / "no-calls.sqlite3"
        shadow = V20Shadow(self.path, calls_path=missing, now=S - 100)
        self.addCleanup(shadow.started.set)
        shadow.tick(S - 4, self.snapshot(S - 4))
        self.assertIsNotNone(shadow.calls_error)
        row = shadow.connect().execute("SELECT * FROM v20_shadow WHERE start=?", (S,)).fetchone()
        self.assertEqual(row["capture_source"], "live")
        self.assertEqual(row["depth_buy"], 0.61)
        # A broken (non-schema) calls DB is isolated as well.
        broken = self.tmp / "broken.sqlite3"
        with closing(sqlite3.connect(broken)) as db, db:
            db.execute("CREATE TABLE unrelated(x)")
        shadow.calls_path = broken
        shadow.tick(S + 7, self.snapshot(S + 7))
        self.assertIsNotNone(shadow.calls_error)
        self.assertEqual(shadow.connect().execute("SELECT count(*) FROM v20_shadow").fetchone()[0], 1)

    def test_run_lifecycle_starts_and_stops_and_isolates_snapshot_errors(self):
        shadow = V20Shadow(self.path, now=S - 100)
        shadow._run_agg = lambda stop: stop.wait(5)
        shadow._run_eth = lambda stop: stop.wait(5)
        shadow._run_funding = lambda stop: stop.wait(5)
        stop = threading.Event()

        def broken(now):
            raise RuntimeError("snapshot boom")

        worker = threading.Thread(target=shadow.run, args=(stop, broken), daemon=True)
        worker.start()
        self.assertTrue(shadow.started.wait(2))
        deadline = time.time() + 2
        while shadow.error is None and time.time() < deadline:
            time.sleep(0.02)
        self.assertIn("snapshot boom", shadow.error or "")
        self.assertEqual(shadow.state()["status"], "shadow")
        self.assertEqual(shadow.state()["samples"], 0)
        stop.set()
        worker.join(timeout=3)
        self.assertFalse(worker.is_alive())
        self.assertFalse(shadow.running)
        # Running twice on the same ledger stays safe and idempotent.
        stop2 = threading.Event()
        worker2 = threading.Thread(target=shadow.run, args=(stop2, lambda now: self.snapshot(now)), daemon=True)
        worker2.start()
        self.assertTrue(shadow.started.wait(2))
        stop2.set()
        worker2.join(timeout=3)
        self.assertFalse(worker2.is_alive())

    def test_production_mode_persists_started_at_on_first_run_not_construction(self):
        # dashboard.py constructs V20Shadow(path) without a clock: inspecting
        # state (or running the CLI) before the thread starts must not consume
        # the first-start timestamp.
        shadow = V20Shadow(self.path)
        state = shadow.state()
        self.assertEqual(state["status"], "starting")
        self.assertIsNone(state["started_at"])
        self.assertEqual(state["samples"], 0)
        self.assertEqual(state["required"], 200)
        shadow._run_agg = lambda stop: stop.wait(2)
        shadow._run_eth = lambda stop: stop.wait(2)
        shadow._run_funding = lambda stop: stop.wait(2)
        stop = threading.Event()
        worker = threading.Thread(target=shadow.run, args=(stop, lambda now: None), daemon=True)
        worker.start()
        self.assertTrue(shadow.started.wait(2))
        time.sleep(0.05)
        state = shadow.state()
        self.assertEqual(state["status"], "shadow")
        self.assertIsNotNone(state["started_at"])
        self.assertGreaterEqual(state["started_at"], shadow._now)
        self.assertEqual(state["samples"], 0)
        stop.set()
        worker.join(timeout=3)
        again = V20Shadow(self.path)
        self.assertEqual(again.state()["started_at"], state["started_at"])


class CollectorParsingTests(unittest.TestCase):
    def test_agg_trade_parser_buy_sell_and_rejections(self):
        buy = parse_agg_trade(agg_packet(S, 60000, 2.0, buyer_maker=False))
        self.assertEqual(buy["side"], "buy")
        self.assertEqual(buy["notional"], 120000.0)
        self.assertEqual(buy["signed"], 120000.0)
        self.assertEqual(buy["at"], S)
        sell = parse_agg_trade(agg_packet(S, 60000, 1.0, buyer_maker=True))
        self.assertEqual(sell["side"], "sell")
        self.assertEqual(sell["signed"], -60000.0)
        bad = [
            "not a dict", {},
            {"stream": "ethusdt@aggTrade", "data": {}},
            {"stream": "btcusdt@aggTrade", "data": {"e": "trade", "s": "BTCUSDT"}},
            agg_packet(S, 60000, 1.0) | {"data": {**agg_packet(S, 60000, 1.0)["data"], "s": "ETHUSDT"}},
            agg_packet(S, "x", 1.0),
            agg_packet(S, 60000, 0),
            agg_packet(S, 60000, 1.0) | {"data": {**agg_packet(S, 60000, 1.0)["data"], "m": "false"}},
        ]
        for packet in bad:
            with self.subTest(packet=str(packet)[:80]):
                with self.assertRaises(ValueError):
                    parse_agg_trade(packet)

    def test_agg_flow_rolling_windows_and_large_orders(self):
        flow = AggFlow()
        base = S
        for at, price, qty, maker in (
            (base - 400, 100000, 1.0, False),  # outside 5m
            (base - 280, 10000, 1.0, False),
            (base - 180, 70000, 1.0, True),
            (base - 120, 30000, 1.0, False),
            (base - 40, 20000, 1.0, True),
            (base - 20, 60000, 1.0, False),
        ):
            flow.ingest(agg_packet(at, price, qty, maker), now=base)
        snap = flow.snapshot(base)
        self.assertEqual(snap["buy_1m"], 60000.0)
        self.assertEqual(snap["sell_1m"], 20000.0)
        self.assertEqual(snap["net_1m"], 40000.0)
        self.assertEqual(snap["trades_1m"], 2)
        self.assertEqual(snap["net_5m"], 10000.0)
        self.assertEqual(snap["trades_5m"], 5)
        self.assertEqual(snap["large_net_1m"], 60000.0)
        self.assertEqual(snap["large_net_5m"], -10000.0)
        self.assertAlmostEqual(snap["large_share_5m"], 130000.0 / 190000.0)
        self.assertEqual(snap["asof"], base - 20)
        self.assertEqual(flow.status(base)["status"], "ok")
        self.assertIsNone(flow.snapshot(base + 100))
        self.assertEqual(flow.status(base + 100)["status"], "stale")

    def test_agg_large_threshold_boundary(self):
        flow = AggFlow(large_usdt=50_000)
        base = S
        flow.ingest(agg_packet(base - 5, 49_999.99, 1.0, False), now=base)
        flow.ingest(agg_packet(base - 10, 50_000.0, 1.0, True), now=base)
        snap = flow.snapshot(base)
        self.assertAlmostEqual(snap["net_1m"], 49_999.99 - 50_000.0)
        self.assertAlmostEqual(snap["large_net_1m"], -50_000.0)
        self.assertAlmostEqual(snap["large_share_5m"], 50_000.0 / 99_999.99)

    def test_agg_ignores_malformed_messages_without_corrupting_state(self):
        flow = AggFlow()
        flow.ingest(agg_packet(S - 1, 60000, 1.0), now=S)
        with self.assertRaises(ValueError):
            flow.ingest({"stream": "ethusdt@aggTrade", "data": {}}, now=S)
        self.assertEqual(flow.snapshot(S)["trades_1m"], 1)
        # Ancient packets are not retained as fresh flow.
        flow.ingest(agg_packet(S - 5000, 60000, 1.0), now=S)
        self.assertEqual(flow.snapshot(S)["trades_5m"], 1)

    def test_collectors_accept_raw_json_websocket_frames(self):
        flow = AggFlow()
        flow.ingest(json.dumps(agg_packet(S, 60000, 1.0)).encode(), now=S)
        self.assertEqual(flow.snapshot(S)["buy_1m"], 60000.0)
        feed = EthFeed()
        minutes = [S - 30 * 60 + i * 60 for i in range(31)]
        rows = [[t * 1000, "0", "0", "0", str(100 + i), "0"] for i, t in enumerate(minutes)]
        feed.seed(rows, now=S + 30)
        feed.ingest(json.dumps(kline_packet(S, 131.0, event_at=S + 31)), now=S + 32)
        self.assertEqual(feed.snapshot(S + 32)["price"], 131.0)
        # Non-JSON junk raises ValueError from ingest; run loops count and skip it.
        with self.assertRaises(ValueError):
            flow.ingest(b"not json", now=S)
        with self.assertRaises(ValueError):
            feed.ingest(b"not json", now=S + 32)

    def test_eth_kline_parser_and_rejections(self):
        row = parse_eth_kline(kline_packet(S, 123.45, event_at=S + 1))
        self.assertEqual(row, {"minute": S, "at": S + 1, "price": 123.45, "closed": False})
        for packet in (
            None, {}, {"stream": "btcusdt@kline_1m", "data": {}},
            kline_packet(S, 100) | {"data": {**kline_packet(S, 100)["data"], "s": "BTCUSDT"}},
            kline_packet(S + 7, 100),  # not minute aligned
            kline_packet(S, 0),
            kline_packet(S, "junk"),
        ):
            with self.subTest(packet=str(packet)[:80]):
                with self.assertRaises(ValueError):
                    parse_eth_kline(packet)

    def test_eth_returns_from_seed_and_ws_updates(self):
        feed = EthFeed()
        minutes = [S - 30 * 60 + i * 60 for i in range(31)]
        rows = [[t * 1000, "0", "0", "0", str(100 + i), "0"] for i, t in enumerate(minutes)]
        feed.seed(rows, now=S + 30)
        snap = feed.snapshot(S + 30)
        self.assertEqual(snap["price"], 130.0)
        self.assertAlmostEqual(snap["ret_1m"], 130 / 129 - 1)
        self.assertAlmostEqual(snap["ret_5m"], 130 / 125 - 1)
        self.assertAlmostEqual(snap["ret_15m"], 130 / 115 - 1)
        self.assertEqual(snap["asof"], S + 30)
        # A live kline updates the current minute's close.
        feed.ingest(kline_packet(S, 131.0, event_at=S + 31), now=S + 32)
        snap = feed.snapshot(S + 32)
        self.assertEqual(snap["price"], 131.0)
        self.assertAlmostEqual(snap["ret_1m"], 131 / 129 - 1)
        self.assertEqual(feed.status(S + 32)["status"], "ok")
        self.assertIsNone(feed.snapshot(S + 500))
        self.assertEqual(feed.status(S + 500)["status"], "stale")

    def test_eth_missing_history_yields_null_and_bad_seed_raises(self):
        feed = EthFeed()
        rows = [[(S - 120 + i * 60) * 1000, "0", "0", "0", str(100 + i), "0"] for i in range(3)]
        feed.seed(rows, now=S + 5)
        snap = feed.snapshot(S + 5)
        self.assertIsNotNone(snap["ret_1m"])
        self.assertIsNone(snap["ret_5m"])
        self.assertIsNone(snap["ret_15m"])
        with self.assertRaises(ValueError):
            feed.seed([], now=S)
        with self.assertRaises(ValueError):
            feed.seed([[S * 1000, 0, 0, 0, "junk"]], now=S)
        empty = EthFeed()
        self.assertIsNone(empty.snapshot(S))
        self.assertEqual(empty.status(S)["status"], "unavailable")

    def test_archive_parsers(self):
        metrics = metrics_zip([
            "2027-01-14 23:55:00,BTCUSDT,120000.5,6000000000,1.2",
            "2027-01-14 00:05:00,BTCUSDT,110000.0,5500000000,1.1",
            "2027-01-14 23:50:00,BTCUSDT,bad,0,0",
        ])
        at, value = parse_metrics_zip(metrics)
        self.assertEqual(value, 120000.5)
        self.assertEqual(at, datetime(2027, 1, 14, 23, 55, tzinfo=timezone.utc).timestamp())
        # Rows newer than "now" are ignored.
        early = datetime(2027, 1, 14, 12, 0, tzinfo=timezone.utc).timestamp()
        at2, value2 = parse_metrics_zip(metrics, now=early)
        self.assertEqual(value2, 110000.0)
        premium = premium_zip([
            "1798156800000,-0.0005,-0.0005,-0.0006,-0.0004,0,1798156859999,0,1,0,0,0",
            "1798156860000,-0.0004,-0.0004,-0.0004,-0.0003,0,1798156919999,0,1,0,0,0",
        ])
        at3, value3 = parse_premium_zip(premium)
        self.assertEqual(value3, -0.0003)
        self.assertEqual(at3, 1798156860.0)
        funding = funding_zip([
            "1793491200000,8,0.00010000",
            "1793520000003,8,-0.00020000",
        ])
        at4, value4 = parse_funding_zip(funding)
        self.assertEqual(value4, -0.0002)
        self.assertEqual(at4, 1793520000.003)
        for bad in (b"", b"not a zip", metrics_zip(["garbage"])):
            with self.assertRaises(ValueError):
                parse_metrics_zip(bad)

    def test_market_context_rest_blocked_falls_back_to_archives_with_lag(self):
        now = S + 5
        daily = datetime.fromtimestamp(now - 2 * 86400, tz=timezone.utc).strftime("%Y-%m-%d")
        current = datetime.fromtimestamp(now, tz=timezone.utc)
        year, month = current.year, current.month - 1
        if month <= 0:
            year, month = year - 1, 12
        month_label = f"{year:04d}-{month:02d}"
        oi_url = f"{v20.ARCHIVE_BASE}/daily/metrics/BTCUSDT/BTCUSDT-metrics-{daily}.zip"
        basis_url = (f"{v20.ARCHIVE_BASE}/daily/premiumIndexKlines/BTCUSDT/1m/"
                     f"BTCUSDT-1m-{daily}.zip")
        funding_url = f"{v20.ARCHIVE_BASE}/monthly/fundingRate/BTCUSDT/BTCUSDT-fundingRate-{month_label}.zip"
        day = datetime.strptime(daily, "%Y-%m-%d").replace(tzinfo=timezone.utc)
        oi_at = day.replace(hour=23, minute=55)
        premium_at = day.replace(hour=23, minute=59)
        fund_at = datetime(year, month, 20, 16, 0, tzinfo=timezone.utc)
        assets = {
            oi_url: metrics_zip([
                f"{day.strftime('%Y-%m-%d')} 00:05:00,BTCUSDT,100000.0,1,1",
                f"{oi_at.strftime('%Y-%m-%d %H:%M:%S')},BTCUSDT,114672.5,1,1",
            ]),
            basis_url: premium_zip([
                f"{int(day.timestamp() * 1000)},0,0,0,-0.0005,0,0,0,1,0,0,0",
                f"{int(premium_at.timestamp() * 1000)},0,0,0,-0.0004,0,0,0,1,0,0,0",
            ]),
            funding_url: funding_zip([
                f"{int(fund_at.timestamp() * 1000)},8,0.0001",
            ]),
        }
        seen = []

        def fake_fetch(url, timeout=15):
            seen.append(url)
            if "fapi.binance.com" in url:
                raise OSError("451 restricted location")
            if url in assets:
                return assets[url]
            raise OSError("404 " + url)

        context = MarketContext(fetch=fake_fetch)
        self.assertTrue(context.refresh(now))
        status = context.status(now)
        self.assertTrue(status["funding"]["available"])
        self.assertEqual(status["funding"]["source"], f"archive:{month_label}")
        self.assertEqual(status["funding"]["value"], 0.0001)
        self.assertEqual(status["basis"]["value"], -0.0004)
        self.assertEqual(status["basis"]["source"], f"archive:{daily}")
        self.assertEqual(status["oi"]["value"], 114672.5)
        self.assertEqual(status["oi"]["source"], f"archive:{daily}")
        self.assertEqual(status["funding"]["lag_days"], round((now - fund_at.timestamp()) / 86400, 2))
        self.assertGreater(status["basis"]["lag_days"], 1.0)
        self.assertIn("451", status["rest_error"])
        self.assertTrue(any("fapi.binance.com" in url for url in seen))
        # A second refresh within the archive cache window does not refetch archives.
        count = len(seen)
        context.refresh(now + 60)
        self.assertEqual(len(seen) - count, 2)  # only the two realtime REST probes

    def test_market_context_marks_everything_unavailable_on_total_failure(self):
        def dead(url, timeout=15):
            raise OSError("network down")

        context = MarketContext(fetch=dead)
        self.assertFalse(context.refresh(S))
        status = context.status(S)
        for key in ("funding", "basis", "oi"):
            self.assertFalse(status[key]["available"])
            self.assertIsNone(status[key]["value"])
            self.assertIsNone(status[key]["source"])
            self.assertIn("network down", status[key]["error"])
        self.assertIn("network down", status["rest_error"])


class CoverageAndIntegrationTests(ShadowBase):
    def test_full_coverage_and_state_exposure(self):
        now = S - 4
        shadow = V20Shadow(self.path, now=S - 100)
        self.addCleanup(shadow.started.set)
        shadow.started.set()
        # Aggressive flow: 60k buy + 20k sell inside the last minute.
        shadow.agg.ingest(agg_packet(now - 30, 60000, 1.0, False), now=now)
        shadow.agg.ingest(agg_packet(now - 45, 20000, 1.0, True), now=now)
        # ETH seed ending at the prior minute.
        minutes = [S - 31 * 60 + i * 60 for i in range(31)]
        shadow.eth.seed([[t * 1000, "0", "0", "0", str(100 + i), "0"] for i, t in enumerate(minutes)],
                        now=now)
        # Funding/basis/OI fallback from archives.
        daily = datetime.fromtimestamp(now - 2 * 86400, tz=timezone.utc).strftime("%Y-%m-%d")
        current = datetime.fromtimestamp(now, tz=timezone.utc)
        year, month = current.year, current.month - 1
        if month <= 0:
            year, month = year - 1, 12
        month_label = f"{year:04d}-{month:02d}"
        day = datetime.strptime(daily, "%Y-%m-%d").replace(tzinfo=timezone.utc)
        assets = {
            f"{v20.ARCHIVE_BASE}/daily/metrics/BTCUSDT/BTCUSDT-metrics-{daily}.zip":
                metrics_zip([f"{daily} 23:55:00,BTCUSDT,114672.5,1,1"]),
            f"{v20.ARCHIVE_BASE}/daily/premiumIndexKlines/BTCUSDT/1m/BTCUSDT-1m-{daily}.zip":
                premium_zip([f"{int(day.replace(hour=23, minute=59).timestamp() * 1000)},0,0,0,-0.0004,0,0,0,1,0,0,0"]),
            f"{v20.ARCHIVE_BASE}/monthly/fundingRate/BTCUSDT/BTCUSDT-fundingRate-{month_label}.zip":
                funding_zip([f"{int(day.timestamp() * 1000)},8,0.0001"]),
        }

        def fake_fetch(url, timeout=15):
            if "fapi.binance.com" in url:
                raise OSError("451 restricted")
            if url in assets:
                return assets[url]
            raise OSError("404")

        shadow.funding_feed = MarketContext(fetch=fake_fetch)
        self.assertTrue(shadow.funding_feed.refresh(now))
        shadow.tick(S - 4, self.snapshot(S - 4))
        row = dict(shadow.connect().execute("SELECT * FROM v20_shadow WHERE start=?", (S,)).fetchone())
        self.assertEqual(row["agg_net_1m"], 40000.0)
        self.assertEqual(row["agg_net_5m"], 40000.0)
        self.assertEqual(row["agg_large_net_1m"], 60000.0)
        self.assertEqual(row["agg_trades_1m"], 2)
        self.assertAlmostEqual(row["eth_ret_1m"], 130 / 129 - 1)
        self.assertAlmostEqual(row["eth_ret_5m"], 130 / 125 - 1)
        self.assertAlmostEqual(row["eth_ret_15m"], 130 / 115 - 1)
        self.assertEqual(row["eth_price"], 130.0)
        self.assertEqual(row["funding_rate"], 0.0001)
        self.assertEqual(row["basis"], -0.0004)
        self.assertEqual(row["oi"], 114672.5)
        self.assertTrue(row["funding_source"].startswith("archive:"))
        self.assertTrue(row["basis_source"].startswith("archive:"))
        self.assertTrue(row["oi_source"].startswith("archive:"))
        row_coverage = json.loads(row["coverage"])
        self.assertEqual(row_coverage["agg"], "ok")
        self.assertEqual(row_coverage["eth"], "ok")
        self.assertEqual(row_coverage["funding"], "ok")
        state = shadow.state(now=S + 30)
        for key in ("depth", "agg", "eth", "funding", "basis", "oi"):
            self.assertEqual(state["coverage"][key]["status"], "ok", key)
            self.assertEqual(state["coverage"][key]["covered"], 1, key)
            self.assertEqual(state["coverage"][key]["total"], 1, key)
        self.assertGreater(state["coverage"]["funding"]["lag_days"], 0)
        self.assertTrue(state["coverage"]["funding"]["source"].startswith("archive:"))
        self.assertIn("451", state["collectors"]["funding_rest_error"])
        self.assertEqual(state["coverage"]["checks"],
                         {"expected": 1, "recorded": 1, "missing": 0})
        json.dumps(state, allow_nan=False)

    def test_collectors_unavailable_are_reported_honestly(self):
        shadow = V20Shadow(self.path, now=S - 100)
        self.addCleanup(shadow.started.set)
        shadow.started.set()
        shadow.tick(S - 4, self.snapshot(S - 4))
        state = shadow.state(now=S + 6)
        self.assertEqual(state["coverage"]["depth"]["status"], "ok")
        for key in ("agg", "eth", "funding", "basis", "oi"):
            self.assertEqual(state["coverage"][key]["status"], "unavailable", key)
            self.assertEqual(state["coverage"][key]["covered"], 0, key)
            self.assertEqual(state["coverage"][key]["total"], 1, key)
        self.assertEqual(state["coverage"]["checks"]["missing"], 0)

    def test_dashboard_contracts_state_includes_shadow_without_touching_old_keys(self):
        # The API payload is built in dashboard.py; verify the expected wiring
        # textually so this test does not bind a port or start threads.
        source = (Path(__file__).with_name("dashboard.py")).read_text(encoding="utf-8")
        self.assertIn("from .binance_v20_shadow import V20Shadow", source)
        self.assertIn("v20_shadow = V20Shadow(path)", source)
        self.assertIn("v20_shadow.run", source)
        self.assertIn('"v20_shadow": v20_shadow.state()', source)
        self.assertIn("reminders=reminders.status(),", source)
        self.assertIn("v20_shadow=v20_shadow.state()", source)
        self.assertIn("v20_worker.join(timeout=4)", source)

    def test_ui_card_is_wired_and_js_handles_missing_shadow(self):
        ui = Path(__file__).with_name("dashboard_ui")
        html = (ui / "index.html").read_text(encoding="utf-8")
        script = (ui / "binance-contracts.js").read_text(encoding="utf-8")
        styles = (ui / "styles.css").read_text(encoding="utf-8")
        self.assertIn("V20 新信息影子 · 影子中", html)
        self.assertIn("未达 200 不放行", html)
        for key in ("depth", "agg", "eth", "funding", "basis", "oi"):
            self.assertIn(f'id="v20-cov-{key}"', html)
        self.assertIn("showShadow(data.v20_shadow)", script)
        self.assertIn("showShadow(undefined)", script)
        self.assertIn("coverageText", script)
        self.assertIn('id="v20-shadow-allchecks"', html)
        self.assertIn("all_checks", script)
        self.assertIn("allChecksText", script)
        self.assertIn("#v20-shadow", styles)
        self.assertIn("grid-column: 1 / -1", styles)


class AllChecksResearchTests(ShadowBase):
    def add_rounds(self, rows):
        with closing(sqlite3.connect(self.calls)) as db, db:
            db.execute("CREATE TABLE IF NOT EXISTS rounds(start INTEGER PRIMARY KEY, actual TEXT)")
            db.executemany("INSERT OR REPLACE INTO rounds VALUES (?,?)", rows)

    def add_check(self, shadow, start, **overrides):
        values = dict(
            start=start, captured=start - 4.0, capture_source="live",
            index_price=100.0, spot_price=100.2, spot_index_spread=0.2,
            spot_index_spread_bps=20.0, pred_side="up", pred_start=start,
            candidate_up=0.6, model_up=0.55, model_version="test", loc=0.1,
            depth_buy=0.61, spread=0.01, depth_levels=20, cvd=1000.0,
            flow_fast=0.2, flow_slow=0.1, eth_ret_1m=0.001, eth_ret_5m=0.002,
            agg_net_1m=1000.0, agg_net_5m=2000.0, agg_large_net_1m=800.0,
            agg_large_net_5m=1200.0, agg_large_share_5m=0.3,
            book_at=start - 4.5, spot_at=start - 4.5,
            created_at=start - 4.0, updated_at=start - 4.0,
        )
        values.update(overrides)
        columns = ",".join(values)
        marks = ",".join("?" for _ in values)
        with closing(shadow.connect()) as db, db:
            db.execute(f"INSERT OR REPLACE INTO v20_shadow ({columns}) VALUES ({marks})",
                       tuple(values.values()))

    def test_all_checks_scores_10m_live_rows_without_touching_entry_gate(self):
        shadow = V20Shadow(self.path, now=S - 100)
        self.addCleanup(shadow.started.set)
        shadow.started.set()
        self.add_check(shadow, S, pred_side="up", candidate_up=0.8, model_up=0.6,
                       depth_buy=0.6, agg_net_1m=5.0, agg_large_net_1m=10.0,
                       eth_ret_1m=-0.001, eth_ret_5m=0.0, cvd=10.0)
        self.add_check(shadow, S + 600, pred_side="up", candidate_up=0.2, model_up=0.4,
                       depth_buy=0.4, agg_net_1m=-5.0, agg_large_net_1m=-10.0,
                       eth_ret_1m=0.001, eth_ret_5m=-0.001, cvd=-10.0)
        self.add_check(shadow, S + 1200, pred_side="down")       # tie
        self.add_check(shadow, S + 1800, pred_side="down")       # pending
        self.add_check(shadow, S + 2400, capture_source="legacy_late")  # not live
        self.add_check(shadow, S + 450)                          # not a 10m boundary
        self.add_rounds([
            (S, "up"), (S + 600, "down"), (S + 1200, "tie"),
            (S + 1800, None), (S + 2400, "up"), (S + 450, "up"),
        ])
        state = shadow.state(now=S + 2500)
        checks = state["all_checks"]
        self.assertEqual((checks["grid_seconds"], checks["samples"], checks["pending"],
                          checks["ties"]), (600, 2, 1, 1))
        self.assertEqual((checks["baseline"]["samples"], checks["baseline"]["hits"]), (2, 1))
        self.assertAlmostEqual(checks["baseline"]["accuracy"], 0.5)
        self.assertLess(checks["baseline"]["lower"], checks["baseline"]["accuracy"])
        self.assertAlmostEqual(checks["baseline"]["brier_candidate_up"], 0.04)
        self.assertAlmostEqual(checks["baseline"]["brier_model_up"], 0.16)
        self.assertEqual((checks["features"]["depth_buy"]["samples"],
                          checks["features"]["depth_buy"]["hits"]), (2, 2))
        self.assertLess(checks["features"]["depth_buy"]["lower"], 1.0)
        self.assertEqual((checks["features"]["agg_large_net_1m"]["samples"],
                          checks["features"]["agg_large_net_1m"]["hits"]), (2, 2))
        self.assertEqual((checks["features"]["eth_ret_1m"]["samples"],
                          checks["features"]["eth_ret_1m"]["hits"]), (2, 0))
        # A zero return is neutral and excluded rather than treated as bearish.
        self.assertEqual((checks["features"]["eth_ret_5m"]["samples"],
                          checks["features"]["eth_ret_5m"]["hits"]), (1, 1))
        # The 200-entry gate is untouched: these are research rows, not entries.
        self.assertEqual(state["samples"], 0)
        self.assertFalse(state["ready"])
        json.dumps(state, allow_nan=False)

    def test_all_checks_without_label_ledger_are_pending(self):
        missing = self.tmp / "missing.sqlite3"
        shadow = V20Shadow(self.path, calls_path=missing, now=S - 100)
        self.addCleanup(shadow.started.set)
        shadow.started.set()
        self.add_check(shadow, S)
        state = shadow.state(now=S + 5)
        self.assertEqual((state["all_checks"]["samples"], state["all_checks"]["pending"]), (0, 1))
        self.assertIsNone(state["all_checks"]["baseline"]["accuracy"])
        json.dumps(state, allow_nan=False)


if __name__ == "__main__":
    unittest.main()
