import unittest
from decimal import Decimal

from .okx_swaps import SwapMonitor, closed_bars, setup, evaluate, parse_quote, instruments, PERIOD

T = 1797391200


def candles(sign):
    rows = []
    for i in range(151):
        p = 500 + sign * i
        rows.append([str((T + (i - 150) * PERIOD) * 1000), p, p + 2, p - 2, p, 0, 0, 0, str(int(i < 150))])
    return rows


def plan(sign):
    return setup(closed_bars(candles(sign), T), 0.1)


def quote(price):
    return dict(at=T+1, bid=price-0.05, ask=price+0.05, last=price)


class SwapTest(unittest.TestCase):
    def test_confirmed_contiguous_bars(self):
        rows = candles(1)
        rows[-1][4] = 99999
        bars = closed_bars(rows[::-1], T)
        self.assertEqual(len(bars), 150)
        self.assertEqual(bars[-1][4], 649)
        self.assertEqual(plan(1)["until"], T+300)
        with self.assertRaises(KeyError):
            closed_bars(rows[1:], T)
        rows[4][8] = "0"
        with self.assertRaises(KeyError):
            closed_bars(rows, T)

    def test_both_directions_bands_and_execution_side(self):
        for sign in (1, -1):
            p = plan(sign)
            self.assertEqual(p["side"], sign)
            low, high = p["entry"]
            self.assertGreaterEqual(p["ratio"], 1.5)
            for name in ("take", "stop", "entry"):
                for v in p[name]:
                    self.assertEqual(Decimal(str(v)) % Decimal("0.1"), 0)
            if sign > 0:
                self.assertTrue(p["stop"][1] < low < high < p["take"][0])
            else:
                self.assertTrue(p["take"][1] < low < high < p["stop"][0])
            q = quote((low+high)/2)
            self.assertEqual(evaluate(p,q,T+2)["status"],"ready")
            self.assertEqual(evaluate(p,quote(high if sign>0 else low),T+1)["status"],"watch")
            self.assertEqual(evaluate(p,quote(p["take"][0 if sign>0 else 1]+sign),T+2)["status"],"invalid")

    def test_freshness_spread_and_expiry(self):
        p = plan(1)
        for q, now, status in [(quote(645), T+6, "stale"), (dict(quote(645), at=T+300), T+300, "sync"),
                               (dict(quote(645), ask=646),T+1,"wide"), (None,T,"stale")]:
            r = evaluate(p,q,now)
            self.assertEqual(r["status"],status)
            self.assertNotIn("entry",r)
        self.assertNotIn("side",plan(0))

    def test_live_symbol_filter(self):
        spec = dict(instType="SWAP",instId="GOOGL-USDT-SWAP",state="live",ctType="linear",settleCcy="USDT",tickSz="0.01")
        self.assertEqual(instruments([spec,dict(spec,instId="OTHER"),dict(spec,instId="MU-USDT-SWAP",state="suspend")]),
                         {"GOOGL-USDT-SWAP":0.01})
        with self.assertRaises(ValueError):
            parse_quote(dict(instType="SPOT",instId="BTC-USDT"))

    def test_latched_invalidation_and_older_tick(self):
        m = SwapMonitor()
        i = "BTC-USDT-SWAP"
        m.checked=T
        m.ticks[i]=0.1
        m.plans[i]=plan(1)
        for t,px in [(1,645),(0,630),(2,630),(3,645)]:
            m.observe(dict(instId=i,instType="SWAP",bidPx=px,askPx=px+0.1,bidSz=1,askSz=1,
                           open24h=600,last=px,ts=(T+t)*1000),T+t)
            self.assertEqual(m.state(T+max(t,1))[0]["status"], "ready" if t<2 else "invalid")
