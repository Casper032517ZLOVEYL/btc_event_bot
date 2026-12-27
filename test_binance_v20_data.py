"""Tests for V20 cache, loaders, grid alignment and causal feature snapshots."""

import csv
import io
import math
import random
import tempfile
import unittest
import zipfile
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

from . import binance_v20_data as v20


def ts(text):
    return int(datetime.fromisoformat(text).replace(tzinfo=timezone.utc).timestamp())


def write_zip(path, text):
    path.parent.mkdir(parents=True, exist_ok=True)
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr(path.stem + ".csv", text)
    path.write_bytes(buffer.getvalue())


def synthetic_data(begin="2026-09-29 00:00", end="2026-10-05 00:00"):
    """Small deterministic MarketData with every series on its real cadence."""
    start, stop = ts(begin), ts(end)
    rng = random.Random(20261227)
    prices, spot, premium, eth = {}, {}, {}, {}
    price, eth_price = 100.0, 2000.0
    for minute in range(start, stop, 60):
        price *= math.exp(rng.gauss(0.0, 1e-4))
        prices[minute] = round(price, 4)
        base = round(90.0 + 5.0 * math.sin(minute / 3000) + rng.gauss(0, 0.05), 4)
        open_ = base
        close = round(base + 0.2, 4)
        high = round(max(open_, close) + 0.5, 4)
        low = round(min(open_, close) - 0.5, 4)
        spot[minute] = (minute, open_, high, low, close, 10.0, 1000.0, 400.0)
        premium[minute] = round(-0.0004 + 0.0001 * math.sin(minute / 1800) + rng.gauss(0, 2e-5), 8)
        eth_price *= math.exp(rng.gauss(0.0, 1.2e-4))
        eth[minute] = round(eth_price, 4)
    metrics = []
    for stamp in range(start, stop, 300):
        oi = 100000.0 * (1 + 0.0005 * math.sin(stamp / 3600) + rng.gauss(0, 0.0001))
        metrics.append((stamp, (oi, oi * prices[stamp], 1.8 + 0.05 * math.sin(stamp / 7200),
                                1.9 + 0.05 * math.cos(stamp / 7200), 1.5 + 0.02 * math.sin(stamp / 5400),
                                1.0 + 0.1 * math.sin(stamp / 1800))))
    funding = [(stamp, 0.0001) for stamp in range(start + 28800, stop, 28800)]
    first = date(2026, 8, 1)
    days = [(first + timedelta(days=offset)).isoformat() for offset in range(67)]
    macro = {
        "SP500": [(day, 7000.0 + 2.0 * index) for index, day in enumerate(days)],
        "VIXCLS": [(day, 15.0 + 0.1 * index) for index, day in enumerate(days)],
        "DTWEXBGS": [(day, 125.0 + 0.05 * index + 0.01 * (index % 3)) for index, day in enumerate(days)],
    }
    return v20.MarketData(prices=prices, spot=spot, premium=premium, funding=funding,
                          metrics=metrics, eth=eth, macro=macro)


def mutate_after(data, t):
    """Copy of ``data`` with every observation strictly after decision time t changed."""
    day = datetime.fromtimestamp(t + 60, timezone.utc).date().isoformat()
    prices = {minute: (value * 1.6 if minute > t else value) for minute, value in data.prices.items()}
    spot = {minute: (value if minute <= t else (value[0], value[1] * 1.6, value[2] * 1.6, value[3] * 1.6,
                                               value[4] * 1.6, value[5], value[6], value[7]))
            for minute, value in data.spot.items()}
    premium = {minute: (value if minute <= t - 60 else value + 0.0007) for minute, value in data.premium.items()}
    eth = {minute: (value if minute <= t - 60 else value * 1.6) for minute, value in data.eth.items()}
    def scale(stamp, value):
        return value * 2.5 if stamp > t else value

    metrics = [(stamp, tuple(scale(stamp, value) for value in values)) for stamp, values in data.metrics]
    funding = [(stamp, rate + 0.001) for stamp, rate in data.funding]
    macro = {ident: [(stamp, value * 2.0 if stamp >= day else value) for stamp, value in rows]
             for ident, rows in data.macro.items()}
    return v20.MarketData(prices=prices, spot=spot, premium=premium, funding=funding,
                          metrics=metrics, eth=eth, macro=macro)


class PlanTests(unittest.TestCase):
    def test_plan_counts_and_no_december_funding(self):
        plan = v20.download_plan()
        groups = {}
        for item in plan:
            groups[item["group"]] = groups.get(item["group"], 0) + 1
        self.assertEqual(groups, {"premium": 28, "funding": 3, "metrics": 116, "eth": 28, "macro": 3})
        self.assertEqual(len(plan), 178)
        self.assertFalse(any("fundingRate-2026-12" in item["url"] for item in plan))
        self.assertTrue(any(item["rel"] == "metrics/BTCUSDT-metrics-2026-09-01.zip" for item in plan))
        self.assertTrue(any(item["rel"] == "premium/BTCUSDT-1m-2026-12-25.zip" for item in plan))
        self.assertTrue(any(item["rel"] == "macro/DTWEXBGS.csv" for item in plan))

    def test_offline_ensure_cache_does_not_download(self):
        with tempfile.TemporaryDirectory() as folder:
            summary = v20.ensure_cache(folder, download=False)
            self.assertEqual(summary["fetched"], 0)
            self.assertEqual(summary["missing"], 178)
            self.assertEqual(summary["files"], 0)
            self.assertFalse((Path(folder) / "manifest.json").exists())


class LoaderTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.addCleanup(self.tmp.cleanup)

    def test_premium_roundtrip_and_alignment(self):
        opened = ts("2026-12-01 00:00") * 1000
        rows = ["open_time,open,high,low,close,volume,close_time,quote_volume,count,taker_buy_volume,taker_buy_quote_volume,ignore"]
        for i in range(3):
            rows.append(f"{opened + i * 60000},0.1,0.2,0.0,{0.001 * (i + 1)},{0},{opened + i * 60000 + 59999},0,12,0,0,0")
        write_zip(self.root / "premium" / "BTCUSDT-1m-2026-12-01.zip", "\n".join(rows) + "\n")
        loaded = v20.load_premium(self.root)
        self.assertEqual(len(loaded), 3)
        self.assertAlmostEqual(loaded[ts("2026-12-01 00:02")], 0.003)
        write_zip(self.root / "premium" / "bad.zip",
                  rows[0] + "\n" + f"{opened},0.1,0.2,0.0,0.001,0,{opened + 60000},0,12,0,0,0\n")
        with self.assertRaises(ValueError):
            v20.load_premium(self.root)

    def test_metrics_are_sorted_and_validated(self):
        header = "create_time,symbol," + ",".join(v20.METRIC_COLUMNS)
        lines = [header]
        for minute, oi in ((10, 110.0), (0, 100.0), (5, 105.0)):
            stamp = f"2026-12-01 00:{minute:02d}:00"
            lines.append(f"{stamp},BTCUSDT,{oi},{oi * 10},1.5,1.6,1.7,1.8")
        write_zip(self.root / "metrics" / "BTCUSDT-metrics-2026-12-01.zip", "\n".join(lines) + "\n")
        rows = v20.load_metrics(self.root)
        self.assertEqual([row[0] for row in rows],
                         [ts("2026-12-01 00:00"), ts("2026-12-01 00:05"), ts("2026-12-01 00:10")])
        self.assertEqual(rows[1][1][0], 105.0)
        bad = "create_time,symbol," + ",".join(v20.METRIC_COLUMNS) + "\n2026-12-01 00:10:00,ETHUSDT,1,1,1,1,1,1\n"
        write_zip(self.root / "metrics" / "bad.zip", bad)
        with self.assertRaises(ValueError):
            v20.load_metrics(self.root)

    def test_eth_headerless_spot_klines(self):
        opened = ts("2026-12-01 00:00") * 1_000_000
        rows = []
        for i in range(2):
            opened_at = opened + i * 60_000_000
            rows.append(f"{opened_at},2000,2001,1999,{2000.5 + i},10,{opened_at + 59_999_999},20000,5,4,8000,0")
        write_zip(self.root / "eth" / "ETHUSDT-1m-2026-12-01.zip", "\n".join(rows) + "\n")
        loaded = v20.load_eth(self.root)
        self.assertEqual(loaded[ts("2026-12-01 00:00")], 2000.5)
        self.assertEqual(loaded[ts("2026-12-01 00:01")], 2001.5)

    def test_funding_and_macro_parsing(self):
        write_zip(self.root / "funding" / "BTCUSDT-fundingRate-2026-09.zip",
                  "calc_time,funding_interval_hours,last_funding_rate\n"
                  f"{ts('2026-09-02 00:00') * 1000},8,0.0001\n{ts('2026-09-01 00:00') * 1000},8,0.0002\n")
        self.assertEqual(v20.load_funding(self.root),
                         [(ts("2026-09-01 00:00"), 0.0002), (ts("2026-09-02 00:00"), 0.0001)])
        (self.root / "macro").mkdir(parents=True, exist_ok=True)
        for ident, text in (("SP500", "observation_date,SP500\n2026-12-01,7000.0\n2026-12-02,.\n2026-12-03,7100.0\n"),
                            ("VIXCLS", "observation_date,VIXCLS\n2026-12-01,15.0\n"),
                            ("DTWEXBGS", "observation_date,DTWEXBGS\n2026-12-01,125.0\n")):
            (self.root / "macro" / f"{ident}.csv").write_text(text)
        macro = v20.load_macro(self.root)
        self.assertEqual(macro["SP500"], [("2026-12-01", 7000.0), ("2026-12-03", 7100.0)])


class GridAndSplitTests(unittest.TestCase):
    def test_grid_starts_only_use_exact_minute_boundaries(self):
        begin, end = ts("2026-12-01 00:00"), ts("2026-12-01 01:00")
        entry = v20.grid_starts(v20.GRID_ENTRY, begin, end)
        self.assertEqual(entry, [begin + 900 * i for i in range(4)])
        predict = v20.grid_starts(v20.GRID_PREDICT, begin, end)
        self.assertEqual([value - begin for value in predict],
                         [0, 420, 600, 1020, 1200, 1620, 1800, 2220, 2400, 2820, 3000, 3420])
        self.assertTrue(all(value % 60 == 0 for value in entry + predict))
        self.assertTrue(all(value % 900 == 0 for value in entry))
        self.assertTrue(all(value % 600 in (0, 420) for value in predict))
        self.assertFalse(any(value % 600 == 210 for value in predict))
        with self.assertRaises(ValueError):
            v20.grid_starts("other", begin, end)

    def test_split_bounds_are_ordered_and_exact(self):
        bounds = v20.split_bounds()
        self.assertEqual(bounds["train"], (ts("2026-09-28 00:00"), ts("2026-12-01 00:00")))
        self.assertEqual(bounds["dev"], (ts("2026-12-01 00:00"), ts("2026-12-13 00:00")))
        self.assertEqual(bounds["holdout"], (ts("2026-12-13 00:00"), ts("2026-12-25 00:00")))
        self.assertEqual(bounds["train"][1], bounds["dev"][0])
        self.assertEqual(bounds["dev"][1], bounds["holdout"][0])

    def test_extreme_tail_matches_location_definition(self):
        def row(loc):
            return (0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, loc)

        self.assertTrue(v20.is_extreme(row(-0.8)))
        self.assertTrue(v20.is_extreme(row(0.8)))
        self.assertFalse(v20.is_extreme(row(-0.79)))
        self.assertFalse(v20.is_extreme(row(0.79)))
        self.assertFalse(v20.is_extreme(None))


class FeatureTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.data = synthetic_data()
        cls.t = ts("2026-10-02 00:00")

    def test_feature_values_follow_definitions_at_t(self):
        data, t = self.data, self.t
        f = v20.feature_snapshot(t, data)
        self.assertEqual(len(f), len(v20.NEW_FEATURES))
        for name, value in f.items():
            self.assertTrue(math.isfinite(value), f"{name} not finite: {value}")
        self.assertAlmostEqual(f["basis_bps"], data.premium[t - 60] * 1e4, places=12)
        mean15 = sum(data.premium[t - 60 * i] for i in range(1, 16)) / 15
        self.assertAlmostEqual(f["basis_mean_15m_bps"], mean15 * 1e4, places=10)
        self.assertAlmostEqual(f["basis_chg_5m_bps"], (data.premium[t - 60] - data.premium[t - 360]) * 1e4, places=10)
        rows = {stamp: values for stamp, values in data.metrics}
        newest = max(stamp for stamp in rows if stamp <= t)
        self.assertEqual(newest, t)
        self.assertAlmostEqual(f["oi_chg_5m"], rows[t][0] / rows[t - 300][0] - 1, places=12)
        self.assertAlmostEqual(f["oi_chg_60m"], rows[t][0] / rows[t - 3600][0] - 1, places=12)
        self.assertAlmostEqual(f["taker_ratio"], rows[t][5], places=12)
        self.assertAlmostEqual(f["taker_ratio_15m"], (rows[t][5] + rows[t - 300][5] + rows[t - 600][5]) / 3, places=12)
        self.assertAlmostEqual(f["eth_ret_5m"], data.eth[t - 60] / data.eth[t - 360] - 1, places=12)
        self.assertAlmostEqual(f["eth_btc_ret_5m"],
                               (data.eth[t - 60] / data.eth[t - 360] - 1) - (data.spot[t - 60][4] / data.spot[t - 360][4] - 1),
                               places=12)
        # t is 00:00 UTC, so the newest 8h funding boundary is t itself and the
        # proxy comes from the 8h premium mean ending at t.
        self.assertAlmostEqual(f["funding_last_bps"],
                               v20.funding_rate_from_premium(data.premium, t) * 1e4, places=12)
        self.assertEqual(f["since_funding_min"], 0.0)

    def test_macro_uses_previous_trading_day_and_dxy_publication_lag(self):
        data, t = self.data, self.t
        start_day = date(2026, 10, 2)
        f = v20.feature_snapshot(t, data)
        sp500 = {stamp: value for stamp, value in data.macro["SP500"]}
        vix = {stamp: value for stamp, value in data.macro["VIXCLS"]}
        dxy = {stamp: value for stamp, value in data.macro["DTWEXBGS"]}
        self.assertAlmostEqual(f["spx_ret_1d"],
                               math.log(sp500["2026-10-01"] / sp500["2026-09-30"]), places=12)
        self.assertAlmostEqual(f["vix_level"], vix["2026-10-01"], places=12)
        self.assertAlmostEqual(f["vix_chg_1d"], vix["2026-10-01"] - vix["2026-09-30"], places=12)
        cutoff = (start_day - timedelta(days=v20.DTWEXBGS_LAG_DAYS)).isoformat()
        self.assertEqual(cutoff, "2026-09-24")
        self.assertAlmostEqual(f["dxy_ret_1d"], math.log(dxy["2026-09-24"] / dxy["2026-09-23"]), places=12)

    def test_no_lookahead_after_decision_time(self):
        data, t = self.data, self.t
        mutated = mutate_after(data, t)
        self.assertEqual(v20.new_features(t, data), v20.new_features(t, mutated))
        self.assertEqual(v20.price_snapshot(t, data), v20.price_snapshot(t, mutated))
        # The mutation is real: features one minute later do see the changed bars.
        self.assertNotEqual(v20.new_features(t + 60, data), v20.new_features(t + 60, mutated))

    def test_label_construction_ties_missing_and_boundaries(self):
        data = synthetic_data()
        begin, end = ts("2026-10-02 00:00"), ts("2026-10-02 01:00")
        rows = v20.build_samples(data, v20.GRID_ENTRY, begin, end)
        self.assertEqual([row["start"] - begin for row in rows], [0, 900, 1800, 2700])
        for row in rows:
            start = row["start"]
            self.assertEqual(row["t"], start - 60)
            self.assertEqual(row["label"], int(data.prices[start + 600] > data.prices[start]))
            self.assertIsNotNone(row["price"])
            self.assertIsNotNone(row["index"])
            self.assertTrue(all(math.isfinite(value) for value in row["new"]))
        # Tie at start + 600 -> skipped.
        start0 = begin
        prices = dict(data.prices)
        prices[start0 + 600] = prices[start0]
        tied = v20.MarketData(prices=prices, spot=data.spot, premium=data.premium, funding=data.funding,
                              metrics=data.metrics, eth=data.eth, macro=data.macro)
        self.assertNotIn(start0, [row["start"] for row in v20.build_samples(tied, v20.GRID_ENTRY, begin, end)])
        # Missing intermediate index minute -> skipped.
        prices = dict(data.prices)
        del prices[begin + 900 + 300]
        missing = v20.MarketData(prices=prices, spot=data.spot, premium=data.premium, funding=data.funding,
                                 metrics=data.metrics, eth=data.eth, macro=data.macro)
        self.assertNotIn(begin + 900, [row["start"] for row in v20.build_samples(missing, v20.GRID_ENTRY, begin, end)])
        # A label ending exactly at the split end is excluded.
        self.assertEqual(v20.build_samples(data, v20.GRID_ENTRY, begin, begin + 600), [])
        # A label is taken from the index open 600s later, not the entry price.
        prices = dict(data.prices)
        prices[begin + 1800 + 600] = prices[begin + 1800] * 1.1
        bumped = v20.MarketData(prices=prices, spot=data.spot, premium=data.premium, funding=data.funding,
                                metrics=data.metrics, eth=data.eth, macro=data.macro)
        row = next(r for r in v20.build_samples(bumped, v20.GRID_ENTRY, begin, end) if r["start"] == begin + 1800)
        self.assertEqual(row["label"], 1)

    def test_missing_inputs_become_nan(self):
        data, t = self.data, self.t
        stale = v20.MarketData(
            prices=data.prices, spot=data.spot, premium=data.premium, funding=data.funding,
            metrics=[row for row in data.metrics if row[0] <= t - 1200], eth=data.eth, macro=data.macro)
        snapshot = v20.feature_snapshot(t, stale)
        self.assertFalse(math.isfinite(snapshot["oi_chg_5m"]))
        self.assertFalse(math.isfinite(snapshot["taker_ratio"]))

        eth = dict(data.eth)
        eth.pop(t - 60)
        broken = v20.MarketData(prices=data.prices, spot=data.spot, premium=data.premium, funding=data.funding,
                                metrics=data.metrics, eth=eth, macro=data.macro)
        self.assertFalse(math.isfinite(v20.feature_snapshot(t, broken)["eth_ret_1m"]))

        premium = {minute: value for minute, value in data.premium.items() if minute <= t - 60 * 30}
        sparse = v20.MarketData(prices=data.prices, spot=data.spot, premium=premium, funding=data.funding,
                                metrics=data.metrics, eth=data.eth, macro=data.macro)
        snapshot = v20.feature_snapshot(t, sparse)
        self.assertFalse(math.isfinite(snapshot["basis_bps"]))
        self.assertFalse(math.isfinite(snapshot["funding_last_bps"]))

    def test_funding_proxy_matches_actual_when_available(self):
        data = self.data
        report = v20.funding_proxy_report(data.premium, data.funding)
        self.assertGreater(report["samples"], 5)
        # Synthetic actual funding is flat 0.0001; proxy error stays tiny and finite.
        self.assertLess(report["mean_abs_error"], 5e-4)

    def test_funding_formula_clamps_and_requires_history(self):
        def premium(value):
            base = ts("2026-09-01 00:00")
            return {base + 60 * i: value for i in range(480)}

        self.assertAlmostEqual(v20.funding_rate_from_premium(premium(0.0002), ts("2026-09-01 08:00")), 0.0001, places=12)
        self.assertAlmostEqual(v20.funding_rate_from_premium(premium(-0.001), ts("2026-09-01 08:00")), -0.0005, places=12)
        self.assertAlmostEqual(v20.funding_rate_from_premium(premium(-0.02), ts("2026-09-01 08:00")), -0.0075, places=12)
        self.assertIsNone(v20.funding_rate_from_premium(premium(0.0002), ts("2026-09-01 06:00")))
        schedule = v20.funding_proxy({**premium(0.0001), ts("2026-09-01 08:00"): 0.0001})
        self.assertEqual(schedule, [(ts("2026-09-01 08:00"), 0.0001)])


class RealCacheTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        if not (Path(v20.DEFAULT_CACHE) / "macro" / "SP500.csv").is_file():
            raise unittest.SkipTest("V20 cache not present")
        cls.data = v20.build_data()

    def test_cache_is_dense_and_aligned(self):
        data = self.data
        self.assertGreater(len(data.premium), 160000)
        self.assertGreater(len(data.eth), 160000)
        self.assertEqual(len(data.metrics) % 1, 0)
        self.assertTrue(all(stamp % 300 == 0 for stamp, _ in data.metrics))
        self.assertTrue(all(stamp % 60 == 0 for stamp in data.premium))
        self.assertTrue(all(stamp % 60 == 0 for stamp in data.eth))
        self.assertEqual(len(data.funding), 273)
        self.assertEqual(data.funding[0][0], ts("2026-09-01 00:00"))
        self.assertEqual(data.macro["SP500"][-1][0], "2026-12-23")
        self.assertEqual(data.macro["DTWEXBGS"][-1][0], "2026-12-18")

    def test_real_samples_are_complete_and_inside_split(self):
        bounds = v20.split_bounds()
        for kind in (v20.GRID_ENTRY, v20.GRID_PREDICT):
            for split in ("train", "dev", "holdout"):
                begin, end = bounds[split]
                rows = v20.build_samples(self.data, kind, begin, end)
                self.assertGreater(len(rows), 1000)
                for row in rows:
                    self.assertTrue(begin <= row["start"] < end)
                    self.assertLess(row["start"] + 600, end)
                self.assertTrue(all(row["start"] % 60 == 0 for row in rows))
                self.assertTrue(all(all(math.isfinite(value) for value in row["new"]) for row in rows))
        train = v20.build_samples(self.data, v20.GRID_PREDICT, *bounds["train"])
        dev = v20.build_samples(self.data, v20.GRID_PREDICT, *bounds["dev"])
        holdout = v20.build_samples(self.data, v20.GRID_PREDICT, *bounds["holdout"])
        self.assertEqual((len(train), len(dev), len(holdout)), (18406, 3446, 3446))
        self.assertLess(max(row["start"] for row in train), bounds["dev"][0])
        self.assertLess(max(row["start"] for row in dev), bounds["holdout"][0])


if __name__ == "__main__":
    unittest.main()
