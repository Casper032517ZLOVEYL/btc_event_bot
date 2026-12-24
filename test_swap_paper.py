import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from .swap_paper import Paper, DURATION, candidate, TIERS, CAPITAL

T=1800000000


def tick(t=T,s="ETH",d=1,px=100):
    return dict(symbol=s,at=t,expires_at=t+5,until=T+300,status="ready",side=d,
                ask=px+.01,bid=px-.01,mark=px,tick=.01,minimum=.1,lot=.01,contract=.01,
                bid_size=200,ask_size=200,entry=[99.9,100.1],funding_at=T+3600,
                stop=[99.85,99.9] if d>0 else [100.1,100.15],
                take=[100.5,100.6] if d>0 else [99.4,99.5])


class TrialTest(unittest.TestCase):
    def setUp(self):
        tmp=TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path=Path(tmp.name)/"trial.db"
        self.p=Paper(self.path,T)
        self.db=self.p.connect()
        self.addCleanup(self.db.close)

    def step(self,rows,t):
        self.p.step(self.db,rows,t)
        return self.p.state()

    def enter(self,s="LTC",d=1):
        for t in (T,T+1):
            v=self.step([tick(t,s,d,100 - d*.01 if t==T else 100)],t)
        self.assertEqual(len(v["positions"]),1)
        return v["positions"][0]

    def test_execution_and_restart(self):
        a=self.enter()
        self.assertEqual(a["entry"],100.03)
        self.p=Paper(self.path,T+2)
        self.assertEqual(self.p.start,T)
        v=self.step([tick(T+2,"LTC",px=101)],T+2)
        self.assertEqual(v["count"],1)
        self.assertEqual(v["win_rate"],1)
        self.assertAlmostEqual(v["net"],a["qty"]*(100.97-100.03)-v["fees"])
        self.assertEqual(v["history"][0]["reason"],"止盈")
        for t in (T+3,T+4):
            self.assertFalse(self.step([tick(t,"LTC")],t)["positions"])

    def test_short_and_stop(self):
        self.enter("SOXL",-1)
        v=self.step([tick(T+2,"SOXL",-1,100.12)],T+2)
        self.assertEqual(v["loss_rate"],1)
        self.assertEqual(v["history"][0]["reason"],"止损")
        self.assertLess(v["equity"],CAPITAL)
        self.assertGreater(v["drawdown"],0)

    def test_liquidation_before_stop(self):
        a=self.enter()
        v=self.step([tick(T+2,"LTC",px=97)],T+2)
        self.assertEqual(v["history"][0]["reason"],"模拟强平")
        self.assertAlmostEqual(v["net"],-a["margin"]-a["qty"]*a["entry"]*.0005)

    def test_stale_and_deadline(self):
        self.enter("AAPL")
        self.assertIsNone(self.step([tick(T,"AAPL")],T+DURATION)["equity"])
        v=self.step([tick(T+DURATION+1,"AAPL")],T+DURATION+1)
        self.assertEqual((v["status"],v["count"]),("已结束",1))
        self.assertFalse(v["positions"])

    def test_leverage_safety(self):
        self.assertEqual(TIERS["BTC"][0],150)
        self.assertEqual(TIERS["SOXL"][0],50)
        self.assertIsInstance(candidate(dict(tick(),stop=[90,91]),200,200,T),str)
        self.assertIsInstance(candidate(dict(tick(),mark=None),200,200,T),str)
        self.assertIsInstance(candidate(dict(tick(),ask_size=.001),200,200,T),str)
        self.assertIsInstance(candidate(dict(tick(),funding_at=T+90),200,200,T),str)
        self.assertIsInstance(candidate(tick(),200,0,T),str)

    def test_simultaneous_limit(self):
        for t in (T,T+1):
            rows = [tick(t, s, px=99.99 if t==T else 100)
                    for s in ["LTC","SOXL","INTC","GOOGL","XRP","BNB"]]
            v = self.step(rows, t)
        self.assertEqual(len(v["positions"]), 5)
        self.assertEqual(v["max_positions"], 5)
        self.assertEqual(v["reasons"]["BNB"], "同时持仓已满")
        self.assertLessEqual(v["margin"], CAPITAL)
        self.assertIsNone(v["win_rate"])

    def test_tiers_match_public_brackets(self):
        import json
        from .swap_paper import COINS
        data=json.loads(Path(__file__).with_name("okx72_tiers.json").read_text())["tiers"]
        for s in COINS:
            self.assertEqual(TIERS[s],(data[s]["maxOpenPosLeverage"],data[s]["bracketMaintenanceMarginRate"]))

    def test_stress_and_two_quotes(self):
        self.assertIsInstance(candidate(dict(tick(s="LTC"),take=[100.05,100.06]),200,200,T),str)
        for t in (T,T+1):
            self.assertFalse(self.step([tick(T,"LTC")],t)["positions"])
        self.assertEqual(len(self.step([tick(T+2,"LTC",px=100.01)],T+2)["positions"]),1)

    def test_time_exit_and_funding_avoidance(self):
        self.enter("INTC")
        v=self.step([tick(T+1801,"INTC")],T+1801)
        self.assertEqual(v["history"][0]["reason"],"持仓超时")
        self.assertEqual(v["history"][0]["net"],self.p.ledger()["trades"][0]["net"])

    def test_no_funding_cross(self):
        for i in (0,1,62):
            v=self.step([dict(tick(T+i,"INTC",px=99.99 if not i else 100),funding_at=T+122)],T+i)
        self.assertEqual(v["history"][0]["reason"],"资金费前退出")
        self.assertEqual(v["unverified"],0)

    def test_fresh_ledger_and_restart(self):
        v = self.step([], T)
        self.assertEqual((v["balance"], v["equity"], v["peak"]), (1000, 1000, 1000))
        self.assertEqual(self.p.ledger()["curve"], [[T, 1000]])
        self.enter()
        self.p = Paper(self.path, T+2)
        v = self.step([tick(T+2, "LTC")], T+2)
        self.assertEqual(len(v["positions"]), 1)
        self.assertEqual((v["principal"], v["start"]), (1000, T))

    def test_wait_for_price_recovery(self):
        for i, price in enumerate((100, 100, 99.99, 99.98)):
            self.assertFalse(self.step([tick(T+i, "SOL", px=price)], T+i)["positions"])
        self.assertFalse(self.step([tick(T+10, "SOL", px=100)], T+10)["positions"])
        self.assertFalse(self.step([dict(tick(T+11, "SOL"),ask=100.02)], T+11)["positions"])
        self.assertEqual(len(self.step([tick(T+12, "SOL", px=100.03)], T+12)["positions"]), 1)
