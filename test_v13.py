import io
import unittest
import zipfile
from types import SimpleNamespace
from . import v13_policy as p, v13_replay as r, v13_funding as funding


def signal(excess=0, **kw):
    f = [0.0] * len(p.FEATURES)
    f[0] = 1
    f[p.EXCESS] = excess
    return SimpleNamespace(**dict(dict(symbol="ETH", side=-1, features=f, at=3600), **kw))


def hourly(prices):
    return [
        (i * 3600, a, max(a, b), min(a, b), b, 10) for i, (a, b) in enumerate(zip(prices, prices[1:]))
    ]


class RegimeTests(unittest.TestCase):
    def test_known_information(self):
        a = 6 * r.DAY
        data = [[t, 100, 101, 99, 100, 1] for t in range(0, a + 7200, 300)]
        self.assertEqual(r.market(data, a, a + 7200)[a], "range")
        data[a // 300 + 11][4] = 101
        states = r.market(data, a, a + 7200)
        self.assertEqual(states[a], "range")
        self.assertEqual(states[a + 3600], "up")
        data.pop(5)
        with self.assertRaises(ValueError):
            r.market(data, a, a + 7200)

    def test_boundary_and_flat(self):
        for path, state in (
            ([100, 113, 106], "up"),
            ([100, 87, 94], "down"),
            ([100, 112, 104], "range"),
            ([100] * 3, "range"),
        ):
            self.assertEqual(p.classify(hourly([100] * 22 + path), r.DAY), state)

    def test_missing_hour_or_future(self):
        rows = hourly([100] * 25)
        for invalid in (rows[1:], rows + [rows[0]], rows[1:] + rows[:1]):
            with self.assertRaises(ValueError):
                p.classify(invalid, r.DAY)
        rows[-1] = (*rows[-1][:4], float("nan"), 1)
        with self.assertRaises(ValueError):
            p.classify(rows, r.DAY)

    def test_signed_excess(self):
        for diff in (-0.01, 0, 0.01):
            self.assertFalse(p.accepts(signal(diff), "up"))
            self.assertTrue(p.accepts(signal(diff), "down"))
            self.assertEqual(p.accepts(signal(diff), "range"), diff > 0)

    def test_malformed_or_not_v11(self):
        for s in (
            signal(side=1),
            signal(symbol="SOXL"),
            signal(at=3601),
            signal(float("nan")),
            signal(features=[1]),
        ):
            self.assertFalse(p.accepts(s, "down"))
        other = signal()
        other.features[0] = 0
        self.assertFalse(p.accepts(other, "down"))
        self.assertFalse(p.accepts(signal(0.1), "unknown"))


class AuditTests(unittest.TestCase):
    def test_plan_and_time(self):
        r.verify()
        self.assertEqual(sum(b - a for a, b in r.PERIODS), 126 * r.DAY)
        for a, b in r.PERIODS:
            self.assertEqual(b - a, 42 * r.DAY)
        with self.assertRaises(ValueError):
            r.issues([])

    def test_funding(self):
        def load(row):
            file = io.BytesIO()
            with zipfile.ZipFile(file, "w") as z:
                z.writestr("f.csv", "instrument_name,funding_rate,funding_time\n" + row)
            return list(funding.rows(file.getvalue(), "ETH"))

        self.assertEqual(load("ETH-USDT-SWAP,0.0001,123000"), [(123, 0.0001)])
        for row in ("BTC-USDT-SWAP,0,123000", "ETH-USDT-SWAP,nan,123000", "ETH-USDT-SWAP,0,123001"):
            with self.assertRaises(ValueError):
                load(row)

    def test_best_day_not_best_trade(self):
        stats = r.summarize(
            [dict(at=t, net=n, gross=n + 0.1) for t, n in ((1, 3), (2, 3), (r.DAY, 4), (2 * r.DAY, -5))]
        )
        self.assertEqual(stats["without_best_day"], -1)
        self.assertEqual(stats["pf"], 2)
        self.assertIsNone(r.summarize([])["rate"])

    def test_no_promotion_from_isolated_profit(self):
        def panel(a, b):
            metrics = dict(
                net=1,
                stress_net=0.25,
                trades=20,
                clusters=15,
                flags={},
                stress_flags={},
                drawdown=0.02,
                stress_dd=0.03,
            )
            return dict(
                start=a,
                end=b,
                audit={},
                base=dict(metrics=dict(metrics, net=0), windows=[]),
                filtered=dict(
                    metrics=metrics,
                    windows=[],
                    records=[dict(at=a, net=1, gross=2)],
                    states={"range": dict(net=1), "down": dict(net=0)},
                ),
            )

        panels = [panel(*x) for x in r.PERIODS]
        gate = r.issues(panels)
        self.assertIn("新增期剔除最佳日后未盈利", gate)
        self.assertIn("下跌行情盈利持续性不足", gate)
        panels[0]["audit"]["disconnected"] = 1
        self.assertIn("数据或风控异常", r.issues(panels))


class AttributionTests(unittest.TestCase):
    def test_pairing(self):
        from .v13_report import matching

        def t(sym, n):
            return dict(signal_time=3600, symbol=sym, net=n)

        def variant(trades):
            return dict(records=trades, metrics=dict(net=sum(x["net"] for x in trades)))

        p = dict(base=variant([t("ETH", 2), t("SOL", -1)]), filtered=variant([t("ETH", 3), t("BTC", 1)]))
        removed, added, count, change = matching(p)
        self.assertEqual((removed[0]["symbol"], added[0]["symbol"], count, change), ("SOL", "BTC", 1, 1))
        p["filtered"]["metrics"]["net"] = 0
        with self.assertRaises(ValueError):
            matching(p)

    def test_keep_empty_weeks(self):
        from .v13_report import uncertainty

        ts = [dict(at=12, net=1)]
        interval, better, worse, n = uncertainty(dict(base=ts, filtered=ts), 0, 126 * r.DAY)
        self.assertEqual((list(interval), better, worse, n), ([0, 0], 0, 0, 18))
