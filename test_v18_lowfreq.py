"""Tests for V18 pre-registered low-frequency read-only replay.

Run from the workspace root::

    python3 -m unittest btc_event_bot.test_v18_lowfreq

Tests build self-contained synthetic markets for every behavioural assertion;
the optional integration test reads the local okx-v3 cache read-only and is
skipped when that cache is absent.  Nothing here touches the network, API keys
or a live/paper database.
"""
from __future__ import annotations

import ast
import copy
import json
import math
import random
import tempfile
import unittest
from pathlib import Path

from btc_event_bot import v18_lowfreq as v

T0 = v.DATA_START
HOUR = v.HOUR
DAY = v.DAY


# ---------------------------------------------------------------------------
# Synthetic market helpers
# ---------------------------------------------------------------------------
def _flat(n, base=100.0, start=T0, half=0.5, vol=10.0):
    return [(start + i * HOUR, base, base + half, base - half, base, vol) for i in range(n)]


def _market(bars_by_sym, start=T0, funding_rate=0.0001):
    syms = list(bars_by_sym)
    n = len(bars_by_sym[syms[0]])
    end = start + n * HOUR
    times = tuple(range(start + 28800, end + 1, 28800))
    return dict(
        symbols=syms, bars1h=bars_by_sym,
        bars3h={s: v.resample(bars_by_sym[s], 3 * HOUR) for s in syms},
        funding={s: (times, tuple(funding_rate for _ in times)) for s in syms},
        start=start, end=end, data_quality={}, cache_dir=None)


def _breakout_hard_stop():
    """Flat 100 -> close breakout 110 at bar 60 -> bar 61 low 95 hits the stop."""
    bars = _flat(60)
    bars.append((T0 + 60 * HOUR, 100.0, 111.0, 100.0, 110.0, 10.0))  # ATR60=24/14
    bars.append((T0 + 61 * HOUR, 110.0, 110.0, 95.0, 96.0, 10.0))    # entry bar; stop 106.57
    bars.append((T0 + 62 * HOUR, 96.0, 97.0, 94.0, 95.0, 10.0))      # exit at open 96
    bars += _flat(27, base=95.0, start=T0 + 63 * HOUR)
    return bars


def _breakout_trailing():
    """Breakout entry at 110, steady rise activates/raises trailing, bar 67 hits it."""
    bars = _flat(60)
    bars.append((T0 + 60 * HOUR, 100.0, 111.0, 100.0, 110.0, 10.0))
    o = 110.0
    for i in range(61, 67):
        c = o + 1.5
        bars.append((T0 + i * HOUR, o, c + 1.0, o - 1.0, c, 10.0))
        o = c
    bars.append((T0 + 67 * HOUR, 119.0, 119.2, 112.0, 113.0, 10.0))  # low < trailing stop
    bars.append((T0 + 68 * HOUR, 113.0, 114.0, 111.0, 112.0, 10.0))  # exit at open 113
    bars += _flat(21, base=112.0, start=T0 + 69 * HOUR)
    return bars


def _cap_bars(k):
    base = 100.0 + k
    bars = _flat(60, base=base)
    bars.append((T0 + 60 * HOUR, base, base + 11.0, base, base + 10.0, 10.0))
    o = base + 10.0
    for i in range(61, 81):
        c = o + 0.4
        bars.append((T0 + i * HOUR, o, c + 0.4, o - 0.4, c, 10.0))
        o = c
    return bars


def _trend_market(n=367, seed=7):
    rng = random.Random(seed)
    bars = {}
    for k, sym in enumerate(v.SYMBOLS):
        o = 100.0 + 3.0 * k
        seq = []
        for i in range(n):
            if i < 55:
                drift = 0.0
            elif i < 140:
                drift = 0.006
            elif i < 215:
                drift = -0.008
            elif i < 295:
                drift = 0.005
            else:
                drift = -0.007
            ret = drift + 0.0015 * math.sin((i + 5 * k) / 4.0) + rng.uniform(-0.001, 0.001)
            c = o * (1 + ret)
            hi = max(o, c) * (1.0025 + abs(rng.uniform(0, 0.001)))
            lo = min(o, c) * (1 - (0.0025 + abs(rng.uniform(0, 0.001))))
            seq.append((T0 + i * HOUR, o, hi, lo, c, 100.0))
            o = c
        bars[sym] = seq
    return _market(bars, funding_rate=0.0001)


def _mutate_after(market, cutoff, seed=99):
    rng = random.Random(seed)
    out = dict(market)
    out["bars1h"], out["bars3h"] = {}, {}
    for sym in market["symbols"]:
        seq = []
        for i, b in enumerate(market["bars1h"][sym]):
            if i >= cutoff:
                f = 0.55 + 1.2 * rng.random()
                seq.append((b[0], b[1] * f, b[2] * f, b[3] * f, b[4] * f, b[5]))
            else:
                seq.append(b)
        out["bars1h"][sym] = seq
        out["bars3h"][sym] = v.resample(seq, 3 * HOUR)
    return out


def _write_cache(root, syms=None, n5=108, missing=None, funding_skip=None, conflict=False):
    syms = list(syms or v.SYMBOLS)
    d = root / f"bars-{T0}-2"
    d.mkdir(parents=True, exist_ok=True)
    for k, sym in enumerate(syms):
        rows = []
        for i in range(n5):
            o = 100.0 + k + i * 0.01
            c = o + 0.02
            if missing == (sym, i):
                continue
            rows.append([T0 + i * 300, o, c + 0.05, o - 0.05, c, 10.0])
        (d / f"{sym}.json").write_text(json.dumps(rows))
    funding = {s: {str(T0 + 28800): 0.0001} for s in syms if s != funding_skip}
    (d / "funding.json").write_text(json.dumps(funding))
    if conflict:
        d2 = root / f"bars-{T0}-1"
        d2.mkdir(parents=True, exist_ok=True)
        row = json.loads((d / "BTC.json").read_text())[-1]
        row[4] += 1.0
        (d2 / "BTC.json").write_text(json.dumps([row]))
    return root


# ---------------------------------------------------------------------------
# Loading / aggregation / data quality
# ---------------------------------------------------------------------------
class TestLoader(unittest.TestCase):
    def test_resample_1h_and_3h_ohlcv(self):
        bars = [(T0 + i * 300, 100.0 + i, 101.0 + i, 99.0 + i, 100.5 + i, 2.0) for i in range(36)]
        h = v.resample(bars, HOUR)
        self.assertEqual(len(h), 3)
        self.assertEqual(h[0], (T0, 100.0, 112.0, 99.0, 111.5, 24.0))
        b3 = v.resample(bars, 3 * HOUR)
        self.assertEqual(len(b3), 1)
        self.assertEqual(b3[0], (T0, 100.0, 136.0, 99.0, 135.5, 72.0))

    def test_load_market_temp_cache_and_readonly(self):
        with tempfile.TemporaryDirectory() as td:
            root = _write_cache(Path(td))
            before = {str(p): p.read_bytes() for p in root.rglob("*") if p.is_file()}
            m = v.load_market(root)
            after = {str(p): p.read_bytes() for p in root.rglob("*") if p.is_file()}
            self.assertEqual(before, after)  # read-only
            self.assertEqual(list(root.rglob("*.sqlite3")), [])
            self.assertEqual(m["symbols"], list(v.SYMBOLS))
            self.assertEqual(m["start"], T0)
            self.assertEqual(m["end"], T0 + 9 * HOUR)
            self.assertEqual(len(m["bars1h"]["BTC"]), 9)
            self.assertEqual(len(m["bars3h"]["BTC"]), 3)
            dq = m["data_quality"]
            self.assertEqual(dq["bars_5m_per_symbol"], 108)
            self.assertEqual(dq["duplicate_rows_merged"], 0)
            self.assertEqual(dq["conflicting_duplicates"], 0)
            self.assertEqual(dq["funding_points_in_period"]["BTC"], 1)
            # First 1h bar: open 100, high 100.18 (bar 11 high), low 99.95, close 100.13, vol 120
            self.assertAlmostEqual(m["bars1h"]["BTC"][0][1], 100.0)
            self.assertAlmostEqual(m["bars1h"]["BTC"][0][2], 100.18)
            self.assertAlmostEqual(m["bars1h"]["BTC"][0][3], 99.95)
            self.assertAlmostEqual(m["bars1h"]["BTC"][0][4], 100.13)
            self.assertAlmostEqual(m["bars1h"]["BTC"][0][5], 120.0)
            self.assertEqual(v.scan_excluded_stocks(root)["symbols"], [])

    def test_missing_5m_bar_raises_not_filled(self):
        with tempfile.TemporaryDirectory() as td:
            root = _write_cache(Path(td), missing=("ETH", 50))
            with self.assertRaises(ValueError):
                v.load_market(root)

    def test_missing_funding_raises_not_zero_filled(self):
        with tempfile.TemporaryDirectory() as td:
            root = _write_cache(Path(td), funding_skip="ETH")
            with self.assertRaises(ValueError):
                v.load_market(root)

    def test_overlapping_chunk_conflict_raises(self):
        with tempfile.TemporaryDirectory() as td:
            root = _write_cache(Path(td), conflict=True)
            with self.assertRaises(ValueError):
                v.load_market(root)

    @unittest.skipUnless(v.DEFAULT_CACHE_DIR.is_dir(), "local okx-v3 cache not available")
    def test_real_cache_shape_and_stock_exclusion(self):
        m = v.load_market()
        self.assertEqual(m["start"], v.DATA_START)
        self.assertEqual(m["end"], v.VAL_END)
        self.assertEqual(len(m["bars1h"]["BTC"]), 2280)
        self.assertEqual(len(m["bars3h"]["BTC"]), 760)
        dq = m["data_quality"]
        self.assertEqual(dq["bars_5m_per_symbol"], 27360)
        self.assertEqual(dq["conflicting_duplicates"], 0)
        self.assertEqual(dq["zero_volume_5m"], {"TRX": 2})
        self.assertTrue(all(n == 285 for n in dq["funding_points_in_period"].values()))
        stocks = v.scan_excluded_stocks()
        self.assertEqual(stocks["symbols"], list(v.STOCK_SYMBOLS))
        self.assertEqual(stocks["zero_volume_5m"]["SNDK"], 34)
        self.assertEqual(stocks["zero_volume_streaks"]["SNDK"]["length"], 34)
        self.assertEqual(len(stocks["split_like"]), 1)
        sndk = stocks["split_like"][0]
        self.assertEqual(sndk["symbol"], "SNDK")
        self.assertAlmostEqual(sndk["ratio"], 0.125, places=3)


# ---------------------------------------------------------------------------
# Indicators / causal no-lookahead
# ---------------------------------------------------------------------------
class TestCausality(unittest.TestCase):
    def test_indicators_are_causal(self):
        m = _trend_market()
        cutoff = 150
        mm = _mutate_after(m, cutoff)
        sym = "BTC"
        h = [b[2] for b in m["bars1h"][sym]]
        l = [b[3] for b in m["bars1h"][sym]]
        c = [b[4] for b in m["bars1h"][sym]]
        h2 = [b[2] for b in mm["bars1h"][sym]]
        l2 = [b[3] for b in mm["bars1h"][sym]]
        c2 = [b[4] for b in mm["bars1h"][sym]]
        self.assertEqual(v.wilder_atr(h, l, c)[:cutoff], v.wilder_atr(h2, l2, c2)[:cutoff])
        self.assertEqual(v.adx_wilder(h, l, c)[:cutoff], v.adx_wilder(h2, l2, c2)[:cutoff])
        self.assertEqual(v.supertrend_direction(h, l, c)[:cutoff],
                         v.supertrend_direction(h2, l2, c2)[:cutoff])

    def test_signals_and_trades_have_no_lookahead(self):
        m = _trend_market()
        cutoff = 150
        mm = _mutate_after(m, cutoff)
        start, end = T0 + 60 * HOUR, T0 + 340 * HOUR
        for cand in v.CANDIDATES:
            s1, s2 = v.precompute_signals(m, cand), v.precompute_signals(mm, cand)
            for field in ("entry", "exit_long_reason", "exit_short_reason",
                          "reverse_long", "reverse_short"):
                for sym in v.SYMBOLS:
                    self.assertEqual(s1[field][sym][:cutoff], s2[field][sym][:cutoff],
                                     (cand, field, sym))
            r1 = v.run_backtest(m, start, end, cand, s1, cost_mult=1.0)
            r2 = v.run_backtest(mm, start, end, cand, s2, cost_mult=1.0)
            before = [t for t in r1["trades"] if t["exit_bar"] < cutoff]
            after = [t for t in r2["trades"] if t["exit_bar"] < cutoff]
            self.assertEqual(before, after, cand)
            self.assertGreater(len(before), 0, cand)  # the test data must exercise trades

    def test_prior_high_low_excludes_current_bar(self):
        # Breakout only happens when close exceeds the HIGH of the prior 55 bars;
        # at bar 55 the prior window is bars 0..54 (not including bar 55).
        base = _flat(55, base=100.0)
        base.append((T0 + 55 * HOUR, 100.0, 100.6, 99.5, 100.6, 10.0))  # marginal new high
        m = _market({"BTC": base + _flat(10, base=100.6, start=T0 + 56 * HOUR)})
        sig = v.precompute_signals(m, v.TURTLE)
        self.assertEqual(sig["entry"]["BTC"][55], 1)
        self.assertEqual(sig["entry"]["BTC"][54], 0)
        # No earlier signal can exist before 55 completed prior bars.
        self.assertTrue(all(x == 0 for x in sig["entry"]["BTC"][:55]))


# ---------------------------------------------------------------------------
# Costs, funding, stops, trailing and portfolio accounting
# ---------------------------------------------------------------------------
class TestExecutionAccounting(unittest.TestCase):
    def test_hard_stop_enters_next_open_exits_next_open_and_costs(self):
        m = _market({"BTC": _breakout_hard_stop()}, funding_rate=0.0001)
        sig = v.precompute_signals(m, v.TURTLE)
        raw = v.run_backtest(m, T0 + 60 * HOUR, T0 + 90 * HOUR, v.TURTLE, sig, cost_mult=1.0)
        self.assertEqual(len(raw["trades"]), 1)
        t = raw["trades"][0]
        atr60 = (13 * 1.0 + 11.0) / 14.0
        self.assertEqual(t["entry_bar"], 61)
        self.assertEqual(t["exit_bar"], 62)       # stop observed on bar 61, exit at bar 62 open
        self.assertEqual(t["entry"], 110.0)
        self.assertEqual(t["exit"], 96.0)
        self.assertEqual(t["reason"], "止损")
        self.assertAlmostEqual(t["atr"], atr60, places=12)
        self.assertAlmostEqual(t["stop_initial"], 110.0 - 2 * atr60, places=12)
        self.assertFalse(t["trail_active"])
        self.assertEqual(t["funding"], 0.0)       # 61h -> 62h spans no 8h timestamp
        self.assertAlmostEqual(t["notional"], 1000.0 / 6, places=9)
        self.assertAlmostEqual(t["qty"], t["notional"] / 110.0, places=12)
        self.assertAlmostEqual(t["gross"], (96.0 - 110.0) * t["qty"], places=12)
        self.assertAlmostEqual(t["fees"], 0.0005 * t["qty"] * (110.0 + 96.0), places=12)
        self.assertAlmostEqual(t["slippage"], 0.0001 * t["qty"] * (110.0 + 96.0), places=12)
        self.assertAlmostEqual(t["net"], t["gross"] - t["fees"] - t["slippage"] - t["funding"], places=12)
        self.assertAlmostEqual(raw["ending_equity"], 1000.0 + t["net"], places=9)

        raw2 = v.run_backtest(m, T0 + 60 * HOUR, T0 + 90 * HOUR, v.TURTLE, sig, cost_mult=2.0)
        t2 = raw2["trades"][0]
        self.assertAlmostEqual(t2["gross"], t["gross"], places=9)
        self.assertAlmostEqual(t2["funding"], t["funding"], places=9)
        self.assertAlmostEqual(t2["fees"], 2 * t["fees"], places=9)
        self.assertAlmostEqual(t2["slippage"], 2 * t["slippage"], places=9)
        self.assertAlmostEqual(t2["net"], t2["gross"] - t2["fees"] - t2["slippage"] - t2["funding"], places=9)

    def test_trailing_stop_activation_and_funding_sign(self):
        m = _market({"BTC": _breakout_trailing()}, funding_rate=0.0002)
        sig = v.precompute_signals(m, v.TURTLE)
        raw = v.run_backtest(m, T0 + 60 * HOUR, T0 + 90 * HOUR, v.TURTLE, sig, cost_mult=1.0)
        self.assertEqual(len(raw["trades"]), 1)
        t = raw["trades"][0]
        self.assertEqual(t["entry_bar"], 61)
        self.assertEqual(t["exit_bar"], 68)
        self.assertEqual(t["exit"], 113.0)
        self.assertEqual(t["reason"], "移动止损")
        self.assertTrue(t["trail_active"])
        self.assertGreater(t["stop_final"], t["stop_initial"])
        # Long pays a positive funding rate at the single 8h timestamp 64h (16:00 UTC).
        self.assertAlmostEqual(t["funding"], 0.0002 * t["notional"], places=12)
        self.assertGreater(t["funding"], 0.0)
        self.assertAlmostEqual(t["net"], t["gross"] - t["fees"] - t["slippage"] - t["funding"], places=12)
        # Short side receives the same positive rate: cost sign is side-dependent.
        times = (T0 + 64 * HOUR,)
        self.assertAlmostEqual(v._funding_cost(times, (0.0002,), T0 + 61 * HOUR, T0 + 68 * HOUR, 100.0, 1), 0.02)
        self.assertAlmostEqual(v._funding_cost(times, (0.0002,), T0 + 61 * HOUR, T0 + 68 * HOUR, 100.0, -1), -0.02)
        # Strict boundary: a position opened exactly at a funding timestamp is not charged it.
        self.assertEqual(v._funding_cost(times, (0.0002,), T0 + 64 * HOUR, T0 + 68 * HOUR, 100.0, 1), 0.0)
        # A position closed exactly at the funding timestamp is charged it.
        self.assertAlmostEqual(v._funding_cost(times, (0.0002,), T0 + 61 * HOUR, T0 + 64 * HOUR, 100.0, 1), 0.02)

    def test_short_side_trailing_helper_mirrors_long(self):
        p = dict(side=-1, entry=110.0, atr=1.0, hard_stop=112.0, stop=112.0,
                 stop_kind="止损", trail_active=False, run_low=110.0)
        v._update_trailing(p, high=115.0, low=108.5)  # +1 ATR favourable -> active
        self.assertTrue(p["trail_active"])
        self.assertAlmostEqual(p["stop"], 110.5)       # run_low 108.5 + 2*ATR
        self.assertEqual(p["stop_kind"], "移动止损")

    def test_position_cap_sizing_and_one_position_per_symbol(self):
        syms = list(v.SYMBOLS[:8])
        m = _market({s: _cap_bars(k) for k, s in enumerate(syms)})
        sig = v.precompute_signals(m, v.TURTLE)
        raw = v.run_backtest(m, T0 + 60 * HOUR, T0 + 81 * HOUR, v.TURTLE, sig, cost_mult=1.0)
        trades = raw["trades"]
        self.assertEqual(raw["max_concurrent"], 6)
        self.assertEqual(len(trades), 6)
        self.assertEqual(len({t["symbol"] for t in trades}), 6)
        # Deterministic tie-break: pre-registered symbol order.
        self.assertEqual({t["symbol"] for t in trades}, set(v.SYMBOLS[:6]))
        self.assertEqual({t["opened"] for t in trades}, {T0 + 61 * HOUR})
        self.assertEqual({t["reason"] for t in trades}, {"区间结束"})
        self.assertAlmostEqual(max(t["notional"] for t in trades), 1000.0 / 6, places=9)
        self.assertLessEqual(sum(t["notional"] for t in trades), 1000.0 + 1e-9)
        self.assertTrue(all(t["notional"] <= 1000.0 / 6 + 1e-9 for t in trades))

    def test_no_pyramiding_or_overlap_and_max_six_at_all_times(self):
        m = _trend_market()
        start, end = T0 + 55 * HOUR, T0 + 367 * HOUR
        for cand in v.CANDIDATES:
            sig = v.precompute_signals(m, cand)
            raw = v.run_backtest(m, start, end, cand, sig, cost_mult=2.0)
            self.assertLessEqual(raw["max_concurrent"], 6)
            by_sym = {}
            for t in raw["trades"]:
                by_sym.setdefault(t["symbol"], []).append(t)
            for sym, ts in by_sym.items():
                ts.sort(key=lambda x: (x["opened"], x["closed"]))
                for a, b in zip(ts, ts[1:]):
                    self.assertGreaterEqual(b["opened"], a["closed"], (cand, sym))
            batches = {}
            for t in raw["trades"]:
                batches[t["opened"]] = batches.get(t["opened"], 0) + 1
            self.assertLessEqual(max(batches.values()), 6, cand)
            # Every exit is at a next-bar open (or the final close for "区间结束").
            for t in raw["trades"]:
                if t["reason"] == "区间结束":
                    self.assertEqual(t["exit_bar"], (end - T0) // HOUR - 1)
                else:
                    self.assertEqual(t["exit"], m["bars1h"][t["symbol"]][t["exit_bar"]][1])


# ---------------------------------------------------------------------------
# Metrics, robustness, gates
# ---------------------------------------------------------------------------
class TestMetricsAndGates(unittest.TestCase):
    def test_daily_blocks_drawdown_and_bootstrap(self):
        start, end = 0, 35 * DAY
        trades = [
            dict(closed=start, net=2.0), dict(closed=start + 2 * DAY, net=5.0),
            dict(closed=end, net=7.0),  # terminal close at exact end -> last day
        ]
        daily = v.daily_pnl(trades, start, end)
        self.assertEqual(len(daily), 35)
        self.assertEqual(daily[0], 2.0)
        self.assertEqual(daily[2], 5.0)
        self.assertEqual(daily[-1], 7.0)
        self.assertAlmostEqual(sum(daily), 14.0)
        blocks = v.time_block_nets(trades, start, end)
        self.assertEqual(len(blocks), 5)
        self.assertAlmostEqual(sum(blocks), 14.0)
        curve = [(0, 1000.0), (1, 1100.0), (2, 880.0), (3, 1000.0), (4, 1200.0), (5, 960.0)]
        self.assertAlmostEqual(v.max_drawdown(curve, 1000.0), 0.20, places=12)
        d = [1.0, -2.0, 3.0, 0.5, -1.0, 2.0, 0.0, 1.5]
        b1 = v.block_bootstrap(d, block=3, reps=500, seed=18)
        b2 = v.block_bootstrap(d, block=3, reps=500, seed=18)
        b3 = v.block_bootstrap(d, block=3, reps=500, seed=19)
        self.assertEqual(b1, b2)
        self.assertNotEqual(b1, b3)
        self.assertLessEqual(b1["p05"], b1["p50"])
        self.assertLessEqual(b1["p50"], b1["p95"])

    def test_deflated_sharpe(self):
        positive = [1.0, 2.0, 1.5, 0.5, 1.2, 2.5, 0.8, 1.1, 1.7, 0.9] * 3 + [1.3, 0.7, 1.0, 1.6, 0.6]
        negative = [-x for x in positive]
        dp = v.deflated_sharpe(positive)
        dn = v.deflated_sharpe(negative)
        self.assertEqual(dp["n_days"], 35)
        self.assertEqual(dp["n_trials"], 3)
        self.assertGreater(dp["dsr"], 0.9)
        self.assertLess(dn["dsr"], 0.1)
        self.assertGreater(dp["expected_max_sr"], 0.0)
        self.assertIsNone(v.deflated_sharpe([1.0] * 35))  # zero variance
        self.assertIsNone(v.deflated_sharpe([1.0, 2.0]))

    def test_summarize_run_metrics_and_best_exclusions(self):
        start, end = 0, 35 * DAY
        trades = [
            dict(symbol="BTC", side=1, net=10.0, gross=11.0, fees=0.5, slippage=0.1, funding=0.4,
                 opened=0.0, closed=2 * HOUR, reason="通道离场"),
            dict(symbol="ETH", side=1, net=20.0, gross=21.0, fees=0.5, slippage=0.1, funding=0.4,
                 opened=2 * HOUR, closed=3 * DAY, reason="移动止损"),
            dict(symbol="ETH", side=-1, net=-2.0, gross=-1.5, fees=0.3, slippage=0.1, funding=0.1,
                 opened=3 * DAY, closed=7 * DAY, reason="止损"),
            dict(symbol="BTC", side=-1, net=-5.0, gross=-4.0, fees=0.6, slippage=0.2, funding=0.2,
                 opened=7 * DAY, closed=10 * DAY, reason="止损"),
        ]
        curve = [(0, 1000.0), (1, 1050.0), (2, 1020.0), (3, 1000.0), (end, 1023.0)]
        raw = dict(trades=trades, curve=curve, ending_equity=1023.0, max_concurrent=2)
        m = v.summarize_run(raw, start, end, v.TURTLE, 2.0, 1000.0)
        self.assertEqual(m["trades"], 4)
        self.assertEqual((m["wins"], m["losses"], m["flats"]), (2, 2, 0))
        self.assertEqual(m["win_rate"], 0.5)
        self.assertAlmostEqual(m["net"], 23.0)
        self.assertAlmostEqual(m["gross"], 26.5)
        self.assertAlmostEqual(m["fees"], 1.9)
        self.assertAlmostEqual(m["slippage"], 0.5)
        self.assertAlmostEqual(m["funding"], 1.1)
        self.assertAlmostEqual(m["gross"] - m["fees"] - m["slippage"] - m["funding"], m["net"])
        self.assertAlmostEqual(m["profit_factor"], 30.0 / 7.0)
        self.assertAlmostEqual(m["payoff"], 15.0 / 3.5)
        self.assertAlmostEqual(m["max_dd"], 1 - 1000.0 / 1050.0)
        self.assertEqual(m["best_day"]["date"], "1970-01-04")
        self.assertAlmostEqual(m["best_day"]["net"], 20.0)
        self.assertEqual(m["worst_day"]["date"], "1970-01-11")
        self.assertAlmostEqual(m["worst_day"]["net"], -5.0)
        self.assertEqual(m["best_symbol"]["symbol"], "ETH")
        self.assertAlmostEqual(m["best_symbol"]["share"], 18.0 / 23.0)
        self.assertAlmostEqual(m["net_ex_best_day"], 3.0)
        self.assertAlmostEqual(m["net_ex_best_symbol"], 5.0)
        self.assertAlmostEqual(m["net_ex_best_day_and_symbol"], 5.0)
        self.assertEqual(m["by_direction"]["long"]["trades"], 2)
        self.assertEqual(m["by_direction"]["long"]["entry_batches"], 2)
        self.assertAlmostEqual(m["by_direction"]["long"]["net"], 30.0)
        self.assertEqual(m["by_direction"]["short"]["trades"], 2)
        self.assertEqual(m["independent_batches"], {"long": 2, "short": 2, "total": 4})
        self.assertEqual([b["net"] for b in m["time_blocks"]], [30.0, -7.0, 0.0, 0.0, 0.0])
        self.assertEqual(m["positive_blocks"], 1)
        self.assertEqual(m["exit_reasons"], {"通道离场": 1, "移动止损": 1, "止损": 2})
        self.assertAlmostEqual(sum(m["daily_net"]), 23.0)
        self.assertIsNotNone(m["bootstrap"])
        self.assertIsNotNone(m["dsr"])

    def test_gates_all_items_and_failures(self):
        good = dict(net=100.0, trades=350, independent_batches={"long": 50, "short": 50},
                    best_symbol={"symbol": "X", "net": 30.0, "share": 0.30},
                    net_ex_best_day=50.0, net_ex_best_symbol=60.0, positive_blocks=3,
                    max_dd=0.10, bootstrap={"p05": 1.0}, dsr={"dsr": 0.99})
        g = v.evaluate_gates(good, good, good, good)
        self.assertTrue(g["passed"])
        self.assertEqual(g["failed"], [])
        self.assertEqual(len(g["items"]), 15)
        mutations = [
            ({"net": -1.0}, "G1 val 2× net > 0"),
            ({"trades": 299}, "G2 val fills ≥ 300 (entry fills, conservative)"),
            ({"independent_batches": {"long": 39, "short": 50}}, "G2 val long entry batches ≥ 40"),
            ({"independent_batches": {"long": 50, "short": 39}}, "G2 val short entry batches ≥ 40"),
            ({"best_symbol": {"symbol": "X", "net": 60.0, "share": 0.41}}, "G2 no symbol > 40% of val net"),
            ({"net_ex_best_day": -0.1}, "G3 val net ex best day > 0"),
            ({"net_ex_best_symbol": -0.1}, "G3 val net ex best symbol > 0"),
            ({"positive_blocks": 1}, "G3 ≥ 2/5 val time blocks positive"),
            ({"max_dd": 0.16}, "G4 val max drawdown ≤ 15%"),
            ({"bootstrap": {"p05": 0.0}}, "G4 val bootstrap p05 > 0"),
            ({"dsr": {"dsr": 0.94}}, "G5 val DSR (N=3) > 0.95"),
        ]
        for patch, expected in mutations:
            m = copy.deepcopy(good)
            m.update(patch)
            out = v.evaluate_gates(m, m, m, m)
            self.assertFalse(out["passed"], patch)
            self.assertIn(expected, out["failed"], patch)


# ---------------------------------------------------------------------------
# End-to-end two-period research, report and environment constraints
# ---------------------------------------------------------------------------
class TestResearch(unittest.TestCase):
    def test_two_period_research_outputs(self):
        m = _trend_market()
        splits = {"dev": (T0 + 55 * HOUR, T0 + 175 * HOUR),
                  "val": (T0 + 175 * HOUR, T0 + 367 * HOUR)}
        res = v.run_research(m, splits=splits, bootstrap_reps=200, include_stock_scan=False)
        self.assertEqual(set(res["runs"]), {"dev", "val"})
        self.assertEqual(res["meta"]["network_used"], False)
        self.assertEqual(res["meta"]["live_trading"], False)
        self.assertEqual(res["meta"]["bootstrap"]["reps"], 200)
        self.assertEqual(set(res["gates"]), set(v.CANDIDATES))
        for period in ("dev", "val"):
            self.assertEqual(set(res["runs"][period]), set(v.CANDIDATES))
            for cand in v.CANDIDATES:
                self.assertEqual(set(res["runs"][period][cand]), {"1.0", "2.0"})
                for tag in ("1.0", "2.0"):
                    r = res["runs"][period][cand][tag]
                    self.assertEqual(r["period"], period)
                    self.assertEqual(r["candidate"], cand)
                    self.assertEqual(r["cost_mult"], float(tag))
                    self.assertEqual(len(r["time_blocks"]), 5)
                    self.assertEqual(len(r["daily_net"]), int(round((splits[period][1] - splits[period][0]) / DAY)))
                    self.assertAlmostEqual(sum(r["daily_net"]), r["net"], places=6)
                    self.assertAlmostEqual(r["ending_equity"], v.PRINCIPAL + r["net"], places=6)
                    rc = r["candidate"]
                    self.assertIn(rc, v.CANDIDATES)
        # At least one candidate trades in each period on this trending synthetic data.
        for period in ("dev", "val"):
            self.assertGreater(sum(res["runs"][period][c]["2.0"]["trades"] for c in v.CANDIDATES), 0)
        self.assertIn("verdict", res)
        self.assertIn("any_pass", res["verdict"])
        text = v.format_summary(res)
        for token in ("DEV", "VAL", "GATES", v.TURTLE, v.VOL, v.SUPERTREND):
            self.assertIn(token, text)
        json.dumps(res, ensure_ascii=False, allow_nan=False)  # JSON-serialisable, finite

    def test_module_has_no_network_or_database_imports(self):
        src = Path(v.__file__).read_text()
        tree = ast.parse(src)
        imports = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                imports.update(a.name.split(".")[0] for a in node.names)
            elif isinstance(node, ast.ImportFrom) and node.module:
                imports.add(node.module.split(".")[0])
        allowed = {"__future__", "argparse", "json", "math", "os", "random", "statistics",
                   "collections", "datetime", "pathlib"}
        self.assertTrue(imports <= allowed, imports - allowed)
        for banned in ("urllib", "requests", "socket", "http.client", "sqlite3", "subprocess",
                       "exchange_check", "swap_paper", "okx_swaps", "OKX_API", "GATE_API"):
            self.assertNotIn(banned, src)
        self.assertNotIn("sqlite", src.lower())

    @unittest.skipUnless(v.DEFAULT_CACHE_DIR.is_dir(), "local okx-v3 cache not available")
    def test_real_research_reproducible_and_report_consistent(self):
        res = v.run_research(v.load_market())
        self.assertFalse(res["verdict"]["any_pass"])
        for cand in v.CANDIDATES:
            self.assertFalse(res["gates"][cand]["passed"], cand)
        # Fixed-cache key results (2x primary) that the committed report quotes.
        got = {c: (res["runs"]["val"][c]["2.0"]["trades"], round(res["runs"]["val"][c]["2.0"]["net"], 2))
               for c in v.CANDIDATES}
        self.assertEqual(got, {v.TURTLE: (155, 58.63), v.VOL: (45, -38.42),
                               v.SUPERTREND: (443, -202.57)})
        report = Path(__file__).with_name("output") / "OKX-V18-report.md"
        if report.exists():
            text = report.read_text()
            lines = text.splitlines()
            self.assertLessEqual(len(lines), 200)
            self.assertIn("无候选通过", text)
            self.assertIn("V18-Turtle-1h", text)
            self.assertIn("V18-Vol-1h", text)
            self.assertIn("V18-Supertrend-ADX-1h", text)
            for c in v.CANDIDATES:
                self.assertIn(f"{res['runs']['val'][c]['2.0']['net']:+.2f}", text, c)
                self.assertIn(f"{res['runs']['dev'][c]['2.0']['net']:+.2f}", text, c)


if __name__ == "__main__":
    unittest.main()
