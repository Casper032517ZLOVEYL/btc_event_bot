"""Tests for the V17 strategy lab (read-only cache; no network; no real orders)."""
import hashlib
import json
import math
import os
import random
import subprocess
import sys
import unittest
from datetime import datetime, timezone
from pathlib import Path

from . import v17_strategy as v17
from .swap_paper import CAPITAL, FEE, SLIP


def _bar(t, o, h, l, c, v=1.0):
    return (t, o, h, l, c, v)


def _synthetic_4h_market(n=90):
    """Two synthetic 4h symbols that force both breakout and mean-reversion trades."""
    syms = ["SPIKE", "TREND"]
    bars4h = {}
    for sym in syms:
        rows = []
        price = 100.0
        for i in range(n):
            t = v17.DATA_START + i * 14400
            if sym == "SPIKE":
                phase = i % 20
                if phase == 10:
                    price *= 1.08
                elif phase > 10:
                    price *= 0.995
                else:
                    price *= 1.0005
            else:
                drift = 0.006 if (i // 30) % 2 == 0 else -0.006
                price *= (1.0 + drift)
            o = price if i == 0 else rows[-1][4]
            h = max(o, price) * 1.002
            l = min(o, price) * 0.998
            rows.append(_bar(t, o, h, l, price))
        bars4h[sym] = rows
    return dict(
        symbols=syms, bars4h=bars4h, funding={s: ((), ()) for s in syms},
        start=v17.DATA_START, end=v17.DATA_START + n * 14400,
    )


def _synthetic_5m_market(n=900, seed=7):
    rng = random.Random(seed)
    price = 100.0
    rows = []
    for i in range(n):
        t = v17.DATA_START + i * 300
        drift = 0.0012 * math.sin(i / 28.0)
        price *= 1.0 + drift + rng.uniform(-0.0002, 0.0002)
        o = price if i == 0 else rows[-1][4]
        h = max(o, price) * 1.0005
        l = min(o, price) * 0.9995
        rows.append(_bar(t, o, h, l, price))
    end = v17.DATA_START + n * 300
    times = tuple(range(v17.DATA_START + 8 * 3600, end + 9 * 3600, 8 * 3600))
    return dict(
        symbols=["BTC"], bars={"BTC": rows}, ticks={"BTC": 0.01},
        funding={"BTC": (times, (0.0,) * len(times))}, start=v17.DATA_START,
        end=end, n=n, bars1h={}, bars4h={},
        funding_points={"BTC": len(times)}, cache_dir="synthetic",
    )


def _synthetic_1h_market(n_hours=24 * 20):
    syms = [f"S{i}" for i in range(6)]
    bars1h = {}
    for k, sym in enumerate(syms):
        rows = []
        price = 100.0
        for i in range(n_hours):
            t = v17.DATA_START + i * 3600
            # persistent but rotating drift so cross-sectional ranking changes
            drift = 0.0008 * math.sin((i + 24 * k) / 36.0)
            price *= 1.0 + drift
            o = price if i == 0 else rows[-1][4]
            rows.append(_bar(t, o, max(o, price) * 1.0005, min(o, price) * 0.9995, price))
        bars1h[sym] = rows
    return dict(
        symbols=syms, bars1h=bars1h, funding={s: ((), ()) for s in syms},
        start=v17.DATA_START, end=v17.DATA_START + n_hours * 3600,
    )


def _trade(i, symbol, side, opened, closed, net, fees=0.0):
    return dict(id=i, symbol=symbol, side=side, opened=opened, closed=closed,
                net=net, fees=fees, funding=0.0, reason="test")


class FundingSignTests(unittest.TestCase):
    def test_positive_funding_rate_is_a_cost_for_longs_and_income_for_shorts(self):
        times = [100, 200, 300]
        rates = [0.01, 0.02, 0.03]
        # opened at 50, closed at 250 -> only the 100 and 200 points apply.
        self.assertAlmostEqual(v17._funding_cost(times, rates, 50, 250, 1000, 1), 30.0)
        self.assertAlmostEqual(v17._funding_cost(times, rates, 50, 250, 1000, -1), -30.0)
        # Open exactly on a funding timestamp is excluded; close on it is included.
        self.assertAlmostEqual(v17._funding_cost(times, rates, 100, 300, 1000, 1), 50.0)


class CoverageTests(unittest.TestCase):
    def test_coverage_formula_and_gate(self):
        # 96.30 / 35 days = 2.751/day; budget 1.0 => coverage 2.75x >= 2.0
        c = v17.coverage_metrics(96.30, 35.0, token_budget=1.0, runtime_cost=0.0,
                                 safety_multiple=2.0, tax_reserve_rate=0.0)
        self.assertAlmostEqual(c["daily_net"], 96.30 / 35.0)
        self.assertAlmostEqual(c["coverage_multiple"], (96.30 / 35.0) / 1.0)
        self.assertAlmostEqual(c["required_daily_net"], 2.0)
        self.assertTrue(c["coverage_pass"])
        self.assertAlmostEqual(c["affordable_daily_cost"], (96.30 / 35.0) / 2.0)

    def test_coverage_below_floor_and_runtime_cost(self):
        c = v17.coverage_metrics(30.0, 35.0, token_budget=1.0, runtime_cost=1.0,
                                 safety_multiple=2.0)
        self.assertAlmostEqual(c["daily_cost"], 2.0)
        self.assertLess(c["coverage_multiple"], 1.5)
        self.assertFalse(c["coverage_pass"])
        floor = v17.coverage_metrics(60.0, 35.0, token_budget=1.0, safety_multiple=1.5)
        self.assertTrue(floor["coverage_pass"])
        weak_floor = v17.coverage_metrics(1000.0, 35.0, token_budget=1.0, safety_multiple=1.0)
        self.assertFalse(weak_floor["coverage_pass"])  # hard floor 1.5

    def test_tax_reserve_lowers_net_and_coverage(self):
        c0 = v17.coverage_metrics(100.0, 35.0, token_budget=1.0, tax_reserve_rate=0.0)
        c20 = v17.coverage_metrics(100.0, 35.0, token_budget=1.0, tax_reserve_rate=0.20)
        self.assertAlmostEqual(c20["tax_reserve"], 20.0)
        self.assertAlmostEqual(c20["net_after_tax_reserve"], 80.0)
        self.assertLess(c20["coverage_multiple"], c0["coverage_multiple"])
        neg = v17.coverage_metrics(-50.0, 35.0, tax_reserve_rate=0.20)
        self.assertEqual(neg["tax_reserve"], 0.0)
        self.assertFalse(neg["coverage_pass"])

    def test_coverage_zero_budget(self):
        c = v17.coverage_metrics(10.0, 35.0, token_budget=0.0, runtime_cost=0.0)
        self.assertIsNone(c["coverage_multiple"])
        self.assertFalse(c["coverage_pass"])
        self.assertEqual(c["affordable_daily_cost"], 10.0 / 35.0 / 2.0)


class UncertaintyTests(unittest.TestCase):
    def test_block_bootstrap_deterministic_and_sign(self):
        daily = [1.0] * 35
        a = v17.block_bootstrap(daily, block=5, reps=500, seed=17)
        b = v17.block_bootstrap(daily, block=5, reps=500, seed=17)
        self.assertEqual(a, b)
        self.assertAlmostEqual(a["p05"], 35.0)
        self.assertAlmostEqual(a["p95"], 35.0)
        self.assertEqual(a["p_le_zero"], 0.0)
        neg = v17.block_bootstrap([-1.0] * 35, block=5, reps=500, seed=17)
        self.assertEqual(neg["p_le_zero"], 1.0)

    def test_block_bootstrap_variance(self):
        daily = [2.0, -3.0, 1.0, 0.0, 4.0, -1.0, 0.5] * 5
        res = v17.block_bootstrap(daily, block=5, reps=2000, seed=17)
        self.assertLessEqual(res["p05"], res["p50"])
        self.assertLessEqual(res["p50"], res["p95"])
        self.assertTrue(0.0 <= res["p_le_zero"] <= 1.0)

    def test_daily_pnl_buckets(self):
        s, e = v17.SPLITS["val"]
        trades = [
            dict(closed=s + 10, net=1.5),
            dict(closed=s + 86400 + 20, net=-0.5),
            dict(closed=e - 1, net=2.0),
        ]
        daily = v17.daily_pnl(trades, s, e)
        self.assertEqual(len(daily), 35)
        self.assertAlmostEqual(daily[0], 1.5)
        self.assertAlmostEqual(daily[1], -0.5)
        self.assertAlmostEqual(daily[-1], 2.0)
        self.assertAlmostEqual(sum(daily), 3.0)


class LegacyOverlayTests(unittest.TestCase):
    def test_risk_rules_synthetic(self):
        T0 = v17.utc_timestamp("2026-12-17 02:00")  # 10:00 UTC+8, same day boundary
        # same-side cap: four overlapping longs, different symbols
        trades = [_trade(i + 1, s, 1, T0 + i * 10, T0 + 300 + i * 10, 1.0)
                  for i, s in enumerate(["A", "B", "C", "D"])]
        caps = next(x for x in v17.replay_legacy_overlays(trades) if x["key"] == "caps")
        self.assertEqual(caps["trades"], 2)
        self.assertEqual(caps["rejected_detail"].get("same_side_cap"), 2)
        self.assertAlmostEqual(caps["net"], 2.0)

        # cooldown: same symbol reopened 400s after close (under 900s)
        trades = [_trade(1, "BTC", 1, T0, T0 + 100, 1.0),
                  _trade(2, "BTC", 1, T0 + 400, T0 + 500, 1.0)]
        caps = next(x for x in v17.replay_legacy_overlays(trades) if x["key"] == "caps")
        self.assertEqual(caps["trades"], 1)
        self.assertEqual(caps["rejected_detail"].get("cooldown"), 1)

        # 2% daily loss pause; reset next UTC+8 day (16:00 UTC boundary)
        trades = [_trade(1, "BTC", 1, T0, T0 + 100, -25.0),
                  _trade(2, "ETH", 1, T0 + 200, T0 + 300, 5.0),
                  _trade(3, "SOL", 1, T0 + 14 * 3600 + 100, T0 + 14 * 3600 + 200, 2.0)]
        day = next(x for x in v17.replay_legacy_overlays(trades) if x["key"] == "day_only")
        self.assertEqual(day["rejected_detail"].get("day_paused"), 1)
        self.assertEqual(day["trades"], 2)
        self.assertAlmostEqual(day["net"], -23.0)

        # 8% drawdown halt is permanent; later opens rejected as halted
        trades = [_trade(1, "BTC", 1, T0, T0 + 100, -90.0),
                  _trade(2, "ETH", 1, T0 + 200, T0 + 300, 10.0),
                  _trade(3, "SOL", 1, T0 + 2 * 86400, T0 + 2 * 86400 + 100, 10.0)]
        dd = next(x for x in v17.replay_legacy_overlays(trades) if x["key"] == "dd_only")
        self.assertTrue(dd["halted"])
        self.assertEqual(dd["trades"], 1)
        self.assertEqual(dd["rejected_detail"].get("halted"), 2)
        self.assertAlmostEqual(dd["net"], -90.0)

    def test_risk_half_and_baseline(self):
        T0 = v17.utc_timestamp("2026-12-17 02:00")
        trades = [_trade(1, "BTC", 1, T0, T0 + 100, -10.0, 1.0),
                  _trade(2, "ETH", -1, T0 + 200, T0 + 300, 4.0, 0.5)]
        res = {x["key"]: x for x in v17.replay_legacy_overlays(trades)}
        self.assertAlmostEqual(res["baseline"]["net"], -6.0)
        self.assertAlmostEqual(res["baseline"]["fees"], 1.5)
        self.assertAlmostEqual(res["risk_half_only"]["net"], -3.0)
        self.assertAlmostEqual(res["risk_half_only"]["fees"], 0.75)
        self.assertEqual(res["baseline"]["trades"], 2)

    def test_live_legacy_db_readonly_and_baseline(self):
        path = v17.DEFAULT_LEGACY_DB
        if not path.is_file():
            self.skipTest("legacy okx72 ledger not present on this machine")
        before = hashlib.sha256(path.read_bytes()).hexdigest()
        before_stat = path.stat().st_mtime_ns
        legacy = v17.load_legacy_trades(path)
        self.assertTrue(legacy["available"])
        self.assertEqual(len(legacy["trades"]), 299)
        res = {x["key"]: x for x in v17.replay_legacy_overlays(legacy["trades"])}
        self.assertAlmostEqual(res["baseline"]["net"], -175.9005526783337, places=6)
        self.assertEqual(res["baseline"]["trades"], 299)
        self.assertEqual(res["baseline"]["rejected"], 0)
        self.assertLess(res["v4_full"]["net"], 0.0)
        self.assertLess(res["v4_full"]["trades"], res["baseline"]["trades"])
        self.assertGreater(res["v4_full"]["net"], res["baseline"]["net"])  # less negative
        after = hashlib.sha256(path.read_bytes()).hexdigest()
        self.assertEqual(before, after)
        self.assertEqual(before_stat, path.stat().st_mtime_ns)


class AggregationAndEngineTests(unittest.TestCase):
    def test_resample_ohlcv(self):
        t0 = v17.DATA_START
        bars = []
        for i in range(48):
            p = 100 + i
            bars.append(_bar(t0 + i * 300, p, p + 2, p - 1, p + 0.5, i + 1))
        agg = v17.resample(bars, 14400)
        self.assertEqual(len(agg), 1)
        self.assertEqual(agg[0][0], t0)
        self.assertEqual(agg[0][1], 100)
        self.assertEqual(agg[0][2], max(b[2] for b in bars))
        self.assertEqual(agg[0][3], min(b[3] for b in bars))
        self.assertEqual(agg[0][4], bars[-1][4])
        self.assertAlmostEqual(agg[0][5], sum(b[5] for b in bars))
        self.assertEqual(len(v17.resample(bars, 3600)), 4)

    def test_ema_band_entry_conservative(self):
        plan = dict(entry=(99.0, 100.0), side=1)
        # open inside band -> fill at open plus slippage
        e = v17._ema_band_entry(_bar(0, 99.5, 99.9, 99.1, 99.6), plan, 1, 1.0)
        self.assertAlmostEqual(e, 99.5 * (1 + SLIP))
        # gap above band then low touches band -> fill at band top plus slippage
        e = v17._ema_band_entry(_bar(0, 101.0, 101.2, 99.5, 100.1), plan, 1, 1.0)
        self.assertAlmostEqual(e, 100.0 * (1 + SLIP))
        # open below band -> no chase
        self.assertIsNone(v17._ema_band_entry(_bar(0, 98.0, 98.5, 97.5, 98.2), plan, 1, 1.0))
        self.assertIsNone(v17._ema_band_entry(_bar(0, 100.5, 100.8, 100.2, 100.6), plan, 1, 1.0))
        # short symmetric
        sp = dict(entry=(99.0, 100.0), side=-1)
        e = v17._ema_band_entry(_bar(0, 99.5, 99.9, 99.1, 99.6), sp, -1, 1.0)
        self.assertAlmostEqual(e, 99.5 * (1 - SLIP))
        self.assertIsNone(v17._ema_band_entry(_bar(0, 101.0, 101.2, 99.5, 100.1), sp, -1, 1.0))

    def test_ema_backtest_invariants(self):
        market = _synthetic_5m_market()
        start, end = market["start"], market["end"]
        signals = v17.precompute_ema_signals(market)
        r = v17.run_ema_backtest(market, signals, start, end, overlay=False, cost_mult=1.0)
        m = r["metrics"]
        self.assertGreater(m["trades"], 0, "synthetic random walk should produce EMA watches/fills")
        self.assertLessEqual(m["max_concurrent"], 5)
        self.assertAlmostEqual(m["ending_equity"], CAPITAL + m["net"], places=6)
        self.assertAlmostEqual(m["net"], m["gross"] - m["fees"] - m["funding"], places=6)
        self.assertGreater(m["fees"], 0)
        self.assertTrue(all(tr["closed"] <= end for tr in r["trades"]))
        self.assertTrue(all(tr["entry"] > 0 and tr["exit"] > 0 for tr in r["trades"]))
        self.assertTrue(0.0 <= m["max_dd"] <= 1.0)
        # deterministic
        r2 = v17.run_ema_backtest(market, signals, start, end, overlay=False, cost_mult=1.0)
        self.assertEqual(m["net"], r2["metrics"]["net"])
        # overlay must only reduce risk limits; with no open positions at entry and
        # no halt thresholds crossed, the plan set is still a subset of baseline.
        ro = v17.run_ema_backtest(market, signals, start, end, overlay=True, cost_mult=1.0)
        self.assertLessEqual(ro["metrics"]["trades"], m["trades"])
        # empty signals -> no trades, capital unchanged
        r0 = v17.run_ema_backtest(market, {}, start, end, overlay=False, cost_mult=1.0)
        self.assertEqual(r0["metrics"]["trades"], 0)
        self.assertAlmostEqual(r0["metrics"]["net"], 0.0)

    def test_4h_candidates_invariants_and_cost_stress(self):
        market = _synthetic_4h_market()
        start, end = market["start"], market["end"]
        for kind in ("breakout", "meanrev"):
            base = v17.run_4h_candidate(market, start, end, kind, cost_mult=1.0)
            stress = v17.run_4h_candidate(market, start, end, kind, cost_mult=2.0)
            mb, ms = base["metrics"], stress["metrics"]
            self.assertGreater(mb["trades"], 0, f"{kind} must trade on synthetic data")
            self.assertLessEqual(mb["max_concurrent"], 6)
            self.assertAlmostEqual(mb["ending_equity"], CAPITAL + mb["net"], places=6)
            self.assertAlmostEqual(mb["net"], mb["gross"] - mb["fees"] - mb["funding"], places=6)
            self.assertTrue(0.0 <= mb["max_dd"] <= 1.0)
            self.assertTrue(all(t["notional"] <= CAPITAL + 1e-9 for t in base["trades"]))
            self.assertGreater(ms["fees"], mb["fees"])
            self.assertLessEqual(ms["net"], mb["net"])
            self.assertLessEqual(ms["trades"], mb["trades"])
            self.assertTrue(all(t["closed"] <= end for t in base["trades"]))
            again = v17.run_4h_candidate(market, start, end, kind, cost_mult=1.0)
            self.assertEqual(mb["net"], again["metrics"]["net"])

    def test_xs_momentum_invariants(self):
        market = _synthetic_1h_market()
        start, end = market["start"], market["end"]
        r = v17.run_xs_momentum(market, start, end, cost_mult=1.0)
        m = r["metrics"]
        self.assertGreater(m["rebalances"], 0)
        self.assertEqual(m["trades"], m["rebalances"] * 6)
        self.assertEqual(m["independent_batches"], m["rebalances"])
        self.assertAlmostEqual(m["ending_equity"], CAPITAL + m["net"], places=6)
        self.assertAlmostEqual(m["net"], m["gross"] - m["fees"] - m["funding"], places=6)
        self.assertTrue(all(len(rb["longs"]) == 3 and len(rb["shorts"]) == 3 for rb in r["rebalances"]))
        self.assertTrue(all(not (set(rb["longs"]) & set(rb["shorts"])) for rb in r["rebalances"]))
        self.assertEqual(len(r["episode_returns"]), m["rebalances"])
        r2 = v17.run_xs_momentum(market, start, end, cost_mult=2.0)
        self.assertGreater(r2["metrics"]["fees"], m["fees"])
        self.assertLessEqual(r2["metrics"]["net"], m["net"])


class DataQualityAndGateTests(unittest.TestCase):
    def test_split_like_and_zero_volume_detection(self):
        sym = "TEST"
        t0 = v17.DATA_START
        rows = []
        for i in range(10):
            rows.append((t0 + i * 300, 800.0, 800.0, 800.0, 800.0, 0.0))
        rows.append((t0 + 10 * 300, 100.0, 100.0, 100.0, 100.0, 0.0))
        for i in range(11, 15):
            rows.append((t0 + i * 300, 100.0, 100.0, 100.0, 100.0, 0.0))
        market = dict(symbols=[sym], bars={sym: rows})
        dq = v17.data_quality_report(market)
        self.assertEqual(len(dq["split_like"]), 1)
        s = dq["split_like"][0]
        self.assertEqual(s["symbol"], sym)
        self.assertEqual(s["estimated_split_ratio"], 8)
        self.assertAlmostEqual(s["ratio"], 8.0)
        self.assertGreater(s["zero_volume_bars_before"], 0)
        self.assertIn(sym, dq["zero_volume_symbols"])

    def test_live_cache_quality_and_market_shape(self):
        if not v17.DEFAULT_CACHE_DIR.is_dir():
            self.skipTest("okx-v3 cache not present on this machine")
        mkt = v17.load_market()
        self.assertEqual(len(mkt["symbols"]), 22)
        self.assertEqual(mkt["n"], 27360)
        self.assertEqual(len(mkt["bars1h"][mkt["symbols"][0]]), 2280)
        self.assertEqual(len(mkt["bars4h"][mkt["symbols"][0]]), 570)
        dq = v17.data_quality_report(mkt)
        self.assertEqual(len(dq["split_like"]), 1)
        self.assertEqual(dq["split_like"][0]["symbol"], "SNDK")
        self.assertEqual(dq["split_like"][0]["estimated_split_ratio"], 8)

    def test_gate_logic(self):
        good = dict(net=10.0, trades=30, independent_batches=12,
                    coverage=dict(coverage_pass=True),
                    bootstrap=dict(p05=0.5))
        bad = dict(net=-1.0, trades=5, independent_batches=2,
                   coverage=dict(coverage_pass=False),
                   bootstrap=dict(p05=-9.0))
        self.assertTrue(v17.evaluate_gates(good, good)["passed"])
        d = v17.evaluate_gates(bad, bad)
        self.assertFalse(d["passed"])
        self.assertIn("val_2x_bootstrap_p05_positive", d["failed"])
        self.assertIn("val_independent_batches_ge_10", d["failed"])
        # coverage failure alone must block launch
        cov_bad = dict(good, coverage=dict(coverage_pass=False))
        d2 = v17.evaluate_gates(good, cov_bad)
        self.assertFalse(d2["passed"])
        self.assertEqual(d2["failed"], ["val_2x_coverage_ge_safety"])

    def test_run_research_rejects_unsafe_budget_parameters(self):
        with self.assertRaises(ValueError):
            v17.run_research(token_budget=1.0, safety_multiple=1.0)
        with self.assertRaises(ValueError):
            v17.run_research(token_budget=-1.0)


class ReportAndCLITests(unittest.TestCase):
    def test_report_required_disclosures(self):
        report = Path(__file__).with_name("output") / "OKX-STRATEGY-REVIEW.md"
        self.assertTrue(report.is_file(), "report must exist at btc_event_bot/output/OKX-STRATEGY-REVIEW.md")
        text = report.read_text()
        for needle in ("未找到", "预注册", "事后", "2×", "Token", "1.5", "2.0",
                       "SNDK", "8:1", "bootstrap", "不能", "税"):
            self.assertIn(needle, text, f"missing disclosure: {needle}")
        # no fabricated real bill: the example budget must be labelled as an assumption
        self.assertIn("示例", text)
        self.assertNotIn("你的 Token 账单是", text)

    def test_cli_help(self):
        root = Path(__file__).resolve().parent.parent
        p = subprocess.run([sys.executable, "-m", "btc_event_bot.v17_strategy", "--help"],
                           cwd=str(root), capture_output=True, text=True, timeout=60)
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertIn("--token-budget", p.stdout)
        self.assertIn("ASSUMPTION", p.stdout)
        self.assertIn("--safety-multiple", p.stdout)

    def test_module_readonly_and_no_exchange_orders(self):
        src = Path(__file__).with_name("v17_strategy.py").read_text()
        self.assertIn("mode=ro", src)
        for forbidden in ("requests.", "urllib.request", "websocket", "place_order", "cancel_order",
                          "api/v5/trade", "api/v5/account"):
            self.assertNotIn(forbidden, src)


if __name__ == "__main__":
    unittest.main()
