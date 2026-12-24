from contextlib import closing
import sqlite3
import time
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import mock

from . import swap_paper
from .swap_paper import (Paper, DURATION, candidate, TIERS, PAPER_TIERS, CAPITAL, TRIAL_SPEC,
                         LEGACY_SPEC, TRIAL_VERSION, LEGACY_VERSION)

T=1800000000

LEGACY_SCHEMA = """
CREATE TABLE trial (
 id INTEGER PRIMARY KEY CHECK(id=1), start INTEGER NOT NULL, peak REAL NOT NULL,
 max_dd REAL DEFAULT 0, halted INTEGER DEFAULT 0, heartbeat INTEGER, gaps INTEGER DEFAULT 0);
CREATE TABLE trades (
 id INTEGER PRIMARY KEY, symbol TEXT, period INTEGER, side INTEGER, opened REAL,
 qty REAL, leverage INTEGER, entry REAL, margin REAL, stop REAL, take REAL, mmr REAL,
 funding_at REAL, closed REAL, exit REAL, reason TEXT, net REAL, fees REAL, funding REAL DEFAULT 0,
 UNIQUE(symbol,period));
CREATE UNIQUE INDEX open_symbol ON trades(symbol) WHERE closed IS NULL;
CREATE TABLE skips(symbol TEXT, period INTEGER, reason TEXT, PRIMARY KEY(symbol,period));
CREATE TABLE curve(t INTEGER PRIMARY KEY, equity REAL);
"""


def tick(t=T,s="ETH",d=1,px=100,until=None,funding_at=None):
    return dict(symbol=s,at=t,expires_at=t+5,until=T+300 if until is None else until,status="ready",side=d,
                ask=px+.01,bid=px-.01,mark=px,tick=.01,minimum=.1,lot=.01,contract=.01,
                bid_size=200,ask_size=200,entry=[99.9,100.1],
                funding_at=T+3600 if funding_at is None else funding_at,
                stop=[99.85,99.9] if d>0 else [100.1,100.15],
                take=[100.5,100.6] if d>0 else [99.4,99.5])


def snapshot(path, readonly=False):
    """Read the ledger tables (optionally through a read-only URI)."""
    path = Path(path)
    db = sqlite3.connect(path.as_uri()+"?mode=ro", uri=True) if readonly else sqlite3.connect(path)
    db.row_factory = sqlite3.Row
    try:
        row = db.execute("SELECT * FROM trial WHERE id=1").fetchone()
        return dict(trial=None if row is None else dict(row),
                    trades=[dict(r) for r in db.execute("SELECT * FROM trades ORDER BY id")],
                    skips=[dict(r) for r in db.execute("SELECT * FROM skips ORDER BY symbol,period")],
                    curve=[list(r) for r in db.execute("SELECT * FROM curve ORDER BY t")])
    finally:
        db.close()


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
            rows = [tick(t, s, d, px=100 - d*.01 if t==T else 100)
                    for s,d in [("LTC",1),("SOXL",1),("XRP",-1),("BNB",-1),("INTC",1),("GOOGL",-1)]]
            v = self.step(rows, t)
        self.assertEqual(len(v["positions"]), 4)
        self.assertEqual(v["max_positions"], 5)
        self.assertEqual(v["reasons"]["INTC"], "同向持仓已满")
        self.assertEqual(v["reasons"]["GOOGL"], "同向持仓已满")
        self.assertEqual(sum(p["side"]==1 for p in v["positions"]), 2)
        self.assertEqual(sum(p["side"]==-1 for p in v["positions"]), 2)
        self.assertLessEqual(v["margin"], CAPITAL)
        self.assertIsNone(v["win_rate"])

    def test_cooldown_after_exit(self):
        self.enter("LTC")
        v=self.step([tick(T+2,"LTC",px=101,until=T+700)],T+2)
        self.assertEqual(v["history"][0]["reason"],"止盈")
        for i,px in enumerate((100,100.01)):
            v=self.step([tick(T+3+i,"LTC",px=px,until=T+700)],T+3+i)
        self.assertEqual(v["positions"],[])
        self.assertEqual(v["reasons"].get("LTC"),"同标的冷却中")
        self.assertEqual(v["risk"]["cooldown"],900)

    def test_risk_policy_exposed(self):
        self.step([],T)
        v=self.p.state()
        self.assertEqual(v["risk"],dict(per_trade=.0025,max_side=2,cooldown=900,
                                        max_drawdown=.08,max_day_loss=.02))
        self.assertEqual((v["halted"],v["day_paused"]),(False,False))

    def test_drawdown_halt_at_eight_percent(self):
        self.step([],T)
        self.db.execute("UPDATE trial SET peak=1088 WHERE id=1")
        self.db.commit()
        v=self.step([],T+1)
        self.assertTrue(v["halted"])
        self.assertEqual(v["status"],"风控暂停")

    def test_daily_loss_pause_uses_beijing_day(self):
        day=(T+8*3600)//86400
        self.db.execute("UPDATE trial SET day=?,day_equity=? WHERE id=1",(day,1100))
        self.db.commit()
        v=self.step([],T)
        self.assertTrue(v["day_paused"])
        self.assertFalse(v["halted"])
        self.assertEqual(v["status"],"日内暂停")
        v=self.step([],T+86400)
        self.assertFalse(v["day_paused"])

    def test_observe_mode_blocks_new_entries_and_keeps_exits(self):
        self.step([],T)
        self.assertFalse(self.p.state()["observe_only"])
        self.p.set_observe_only(True)
        for t in (T,T+1):
            v=self.step([tick(t,"LTC",d=1,px=99.99 if t==T else 100)],t)
        self.assertTrue(v["observe_only"])
        self.assertEqual(v["status"],"观察模式")
        self.assertEqual(v["positions"],[])
        self.assertEqual(v["heartbeat"],T+1)
        self.assertFalse(v["halted"])
        self.assertFalse(v["day_paused"])

    def test_observe_mode_does_not_block_existing_position_exit(self):
        self.enter("LTC")
        self.p.set_observe_only(True)
        v=self.step([tick(T+2,"LTC",px=101)],T+2)
        self.assertEqual(v["history"][0]["reason"],"止盈")
        self.assertEqual(v["count"],1)
        self.assertEqual(v["positions"],[])
        self.assertEqual(v["status"],"观察模式")

    def test_tiers_match_public_brackets(self):
        import json
        from .swap_paper import COINS
        data=json.loads(Path(__file__).with_name("okx72_tiers.json").read_text())["tiers"]
        for s in COINS:
            self.assertEqual(TIERS[s],(data[s]["maxOpenPosLeverage"],data[s]["bracketMaintenanceMarginRate"]))

    def test_paper_tiers_are_conservative(self):
        import json
        from .okx_swaps import SYMBOLS
        data=json.loads(Path(__file__).with_name("okx_paper_tiers.json").read_text())["tiers"]
        self.assertEqual(set(data),set(SYMBOLS.values()))
        for s,row in data.items():
            leverage,mmr=PAPER_TIERS[s]
            self.assertEqual(leverage,min(row["prior_leverage"],row["okx_tier1_max_leverage"]))
            self.assertEqual(mmr,max(row["prior_mmr"],row["okx_tier1_mmr"]))
            self.assertLessEqual(leverage,row["okx_tier1_max_leverage"])
            self.assertGreaterEqual(mmr,row["okx_tier1_mmr"])
        self.assertEqual(PAPER_TIERS["BTC"],(100,.004))
        self.assertEqual(PAPER_TIERS["SOXL"],(50,.0065))
        self.assertEqual(PAPER_TIERS["SNDK"],(5,.03))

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


class LifecycleTest(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        self.path = self.tmp / "trial.db"
        self.p = Paper(self.path, T)
        self.db = self.p.connect()
        self.addCleanup(self.db.close)

    def step(self, rows, t):
        self.p.step(self.db, rows, t)
        return self.p.state()

    def enter(self, s="LTC", d=1, base=T, until=None, funding_at=None):
        until = base + 300 if until is None else until
        funding_at = base + 3600 if funding_at is None else funding_at
        for i in range(2):
            t = base + i
            v = self.step([tick(t, s, d, 100 - d * .01 if i == 0 else 100,
                                until=until, funding_at=funding_at)], t)
        self.assertEqual(len(v["positions"]), 1)
        return v["positions"][0]

    def profitable_round(self):
        """One flat, ended round with a winning trade and one skip."""
        self.step([tick(T, "LTC", px=99.99, until=T + 300),
                   tick(T, "ETH", funding_at=T + 30, until=T + 300)], T)
        self.step([tick(T + 1, "LTC", px=100, until=T + 300)], T + 1)
        v = self.step([tick(T + 2, "LTC", px=101, until=T + 300)], T + 2)
        self.assertEqual(v["history"][0]["reason"], "止盈")
        v = self.step([], T + DURATION + 1)
        self.assertTrue(v["ended"])
        self.assertTrue(v["can_restart"])
        return v

    def test_state_exposes_lifecycle_fields_and_rejects_early_restart(self):
        v = self.step([], T)
        self.assertEqual((v["ended"], v["can_restart"], v["heartbeat"]), (False, False, T))
        self.assertEqual((v["spec"], v["version"]), (TRIAL_SPEC, TRIAL_VERSION))
        self.assertIsNone(v["win_rate"])
        self.enter()
        v = self.p.state()
        self.assertEqual((v["ended"], v["can_restart"], v["heartbeat"]), (False, False, T + 1))
        before, view = snapshot(self.path), self.p.state()
        with self.assertRaises(ValueError):
            self.p.restart(now=T + 10)
        self.assertEqual(snapshot(self.path), before)
        self.assertIs(self.p.state(), view)
        self.assertFalse((self.tmp / "paper-archive").exists())

    def test_deadline_stale_position_blocks_restart_until_quote_closes(self):
        self.enter(funding_at=T + DURATION + 7200)
        v = self.step([], T + DURATION + 1)
        self.assertTrue(v["ended"])
        self.assertFalse(v["can_restart"])
        self.assertEqual(v["heartbeat"], T + DURATION + 1)
        self.assertEqual(len(v["positions"]), 1)
        self.assertIsNone(v["equity"])
        self.assertEqual(v["status"], "待报价")
        before, view = snapshot(self.path), self.p.state()
        with self.assertRaises(ValueError):
            self.p.restart(now=T + DURATION + 2)
        self.assertEqual(snapshot(self.path), before)
        self.assertIs(self.p.state(), view)
        self.assertFalse((self.tmp / "paper-archive").exists())
        # A fresh quote after expiry closes the position; only then is restart allowed.
        v = self.step([tick(T + DURATION + 2, "LTC", funding_at=T + DURATION + 7200)], T + DURATION + 2)
        self.assertTrue(v["ended"])
        self.assertTrue(v["can_restart"])
        self.assertEqual(v["positions"], [])
        self.assertEqual(v["history"][0]["reason"], "试验到期")
        v = self.step([], T + DURATION + 3)
        self.assertEqual((v["ended"], v["can_restart"], v["positions"]), (True, True, []))

    def test_restart_allows_halted_round_after_end(self):
        self.profitable_round()
        self.db.execute("UPDATE trial SET halted=1")
        self.db.commit()
        v = self.step([], T + DURATION + 2)
        self.assertTrue(v["ended"])
        self.assertTrue(v["halted"])
        self.assertTrue(v["can_restart"])
        archived = self.p.restart(now=T + DURATION + 3)
        self.assertTrue(archived.exists())
        self.assertEqual(snapshot(archived)["trial"]["halted"], 1)
        new = self.p.state()
        self.assertEqual((new["halted"], new["can_restart"], new["count"]), (False, False, 0))

    def test_restart_preserves_observe_only_mode(self):
        self.profitable_round()
        self.p.set_observe_only(True)
        new_start = T + DURATION + 10
        archive = self.p.restart(now=new_start)
        self.assertEqual(snapshot(archive)["trial"]["observe_only"], 1)
        v = self.p.state()
        self.assertTrue(v["observe_only"])
        self.assertEqual(v["status"], "观察模式")
        for t in (new_start, new_start + 1):
            v = self.step([tick(t,"LTC",px=99.99 if t==new_start else 100)], t)
        self.assertEqual(v["positions"], [])
        self.assertEqual(v["status"], "观察模式")

    def test_archive_snapshots_and_never_overwrites(self):
        self.profitable_round()
        before = snapshot(self.path)
        archive_dir = self.tmp / "paper-archive"
        first = self.p.archive()
        self.assertEqual(first, archive_dir / f"trial-{T}.sqlite3")
        self.assertEqual(snapshot(first, readonly=True), before)
        self.assertEqual(snapshot(self.path), before)  # archiving does not mutate the ledger
        first_bytes = first.read_bytes()
        second = self.p.archive()
        self.assertEqual(second, archive_dir / f"trial-{T}-1.sqlite3")
        self.assertEqual(first.read_bytes(), first_bytes)
        self.assertEqual(snapshot(first, readonly=True), before)
        self.assertEqual(snapshot(second, readonly=True), before)
        # A pre-existing file at the predictable name is never overwritten either.
        custom = self.tmp / "custom"
        custom.mkdir()
        sentinel = custom / f"trial-{T}.sqlite3"
        sentinel.write_bytes(b"keep me")
        third = self.p.archive(custom)
        self.assertEqual(third, custom / f"trial-{T}-1.sqlite3")
        self.assertEqual(sentinel.read_bytes(), b"keep me")
        self.assertEqual(snapshot(third, readonly=True), before)

    def test_archive_failure_leaves_ledger_untouched(self):
        self.enter()
        before = snapshot(self.path)
        blocked = self.tmp / "not-a-directory"
        blocked.write_text("x")
        with self.assertRaises(OSError):
            self.p.archive(blocked)
        self.assertEqual(snapshot(self.path), before)
        self.assertEqual(len(self.p.state()["positions"]), 1)

    def test_restart_archives_resets_and_trades_again(self):
        old = self.profitable_round()
        old_snapshot = snapshot(self.path)
        self.assertEqual(len(old_snapshot["skips"]), 1)
        new_start = T + DURATION + 10
        new_end = new_start + DURATION
        archive = self.p.restart(now=new_start)
        self.assertIsInstance(archive, Path)
        self.assertEqual(archive.parent, self.tmp / "paper-archive")
        self.assertIn(str(T), archive.name)
        self.assertEqual(snapshot(archive, readonly=True), old_snapshot)
        self.assertEqual(snapshot(archive, readonly=True)["trades"][0]["net"], old["history"][0]["net"])
        now_db = snapshot(self.path)
        trial = now_db["trial"]
        self.assertEqual((trial["start"], trial["peak"], trial["max_dd"], trial["halted"],
                          trial["heartbeat"], trial["gaps"], trial["spec"], trial["version"]),
                         (new_start, CAPITAL, 0, 0, None, 0, TRIAL_SPEC, TRIAL_VERSION))
        self.assertEqual((now_db["trades"], now_db["skips"], now_db["curve"]),
                         ([], [], [[new_start, CAPITAL]]))
        self.assertEqual((self.p.start, self.p.end, self.p.principal), (new_start, new_end, CAPITAL))
        self.assertEqual((self.p.spec, self.p.version), (TRIAL_SPEC, TRIAL_VERSION))
        self.assertEqual(self.p.pending, {})
        v = self.p.state()
        self.assertEqual((v["start"], v["end"], v["as_of"], v["principal"]), (new_start, new_end, new_start, CAPITAL))
        self.assertEqual((v["balance"], v["equity"], v["peak"], v["drawdown"]), (CAPITAL, CAPITAL, CAPITAL, 0))
        self.assertEqual((v["ended"], v["can_restart"], v["heartbeat"]), (False, False, None))
        self.assertEqual((v["count"], v["wins"], v["losses"], v["net"], v["gaps"]), (0, 0, 0, 0, 0))
        self.assertEqual((v["positions"], v["history"], v["reasons"]), ([], [], {}))
        self.assertEqual((v["spec"], v["version"]), (TRIAL_SPEC, TRIAL_VERSION))
        self.assertEqual(v["status"], "行情同步中")
        # The new round can still open and close a trade.
        v = self.step([tick(new_start, "SOL", px=99.99, until=new_start + 300,
                            funding_at=new_start + 3600)], new_start)
        self.assertEqual(v["positions"], [])
        self.assertFalse(v["ended"])
        self.assertFalse(v["can_restart"])
        self.assertEqual(v["heartbeat"], new_start)
        self.assertEqual(v["status"], "运行中")
        a = self.enter("SOL", base=new_start + 1, until=new_start + 300, funding_at=new_start + 3600)
        v = self.p.state()
        self.assertEqual((v["count"], v["ended"], v["can_restart"], v["heartbeat"]), (0, False, False, new_start + 2))
        self.assertEqual(v["positions"][0]["symbol"], "SOL")
        v = self.step([tick(new_start + 3, "SOL", px=101, until=new_start + 300,
                            funding_at=new_start + 3600)], new_start + 3)
        self.assertEqual((v["count"], v["win_rate"], v["ended"]), (1, 1, False))
        self.assertEqual(v["history"][0]["reason"], "止盈")
        self.assertAlmostEqual(v["net"], a["qty"] * (100.97 - a["entry"]) - v["fees"])
        # The new round also reaches expiry and can be restarted again.
        self.assertTrue(self.step([], new_end + 1))
        v = self.p.state()
        self.assertEqual((v["ended"], v["can_restart"], v["positions"]), (True, True, []))
        self.assertEqual(v["status"], "已结束")
        before_second = snapshot(self.path)
        second_start = new_end + 10
        second = self.p.restart(now=second_start)
        self.assertNotEqual(second, archive)
        self.assertIn(str(new_start), second.name)
        self.assertEqual(snapshot(second, readonly=True), before_second)
        self.assertEqual(len(snapshot(second, readonly=True)["trades"]), 1)
        self.assertEqual(snapshot(self.path)["curve"], [[second_start, CAPITAL]])
        self.assertEqual((self.p.start, self.p.state()["heartbeat"]), (second_start, None))

    def test_restart_rolls_back_when_reset_write_fails(self):
        self.profitable_round()
        self.db.execute("CREATE TRIGGER block_new_round BEFORE UPDATE OF start ON trial "
                        "WHEN NEW.start <> OLD.start BEGIN SELECT RAISE(ABORT, 'blocked'); END")
        self.db.commit()
        before, view = snapshot(self.path), self.p.state()
        with self.assertRaises(sqlite3.Error):
            self.p.restart(now=T + DURATION + 10)
        self.assertEqual(snapshot(self.path), before)
        self.assertIs(self.p.state(), view)
        self.assertEqual((self.p.start, self.p.end, self.p.principal), (T, T + DURATION, CAPITAL))
        archives = sorted((self.tmp / "paper-archive").glob("*.sqlite3"))
        self.assertEqual(len(archives), 1)
        self.assertEqual(snapshot(archives[0], readonly=True), before)
        self.db.execute("DROP TRIGGER block_new_round")
        self.db.commit()
        archive = self.p.restart(now=T + DURATION + 10)
        self.assertNotEqual(archive, archives[0])
        self.assertEqual(self.p.start, T + DURATION + 10)
        self.assertEqual(snapshot(self.path)["trades"], [])

    def test_restart_archive_failure_leaves_ledger_and_state_intact(self):
        self.profitable_round()
        before, view = snapshot(self.path), self.p.state()
        with mock.patch.object(self.p, "archive", side_effect=OSError("disk full")):
            with self.assertRaises(OSError):
                self.p.restart(now=T + DURATION + 10)
        self.assertEqual(snapshot(self.path), before)
        self.assertIs(self.p.state(), view)
        self.assertEqual((self.p.start, self.p.end, self.p.principal), (T, T + DURATION, CAPITAL))
        self.assertFalse((self.tmp / "paper-archive").exists())

    def test_restart_defaults_to_current_time(self):
        old_start = int(time.time()) - DURATION - 10
        path = self.tmp / "old.db"
        p = Paper(path, old_start)
        now = int(time.time())
        self.assertIsNone(p.state())
        # A finished, flat round can be restarted before the first UI step.
        archive = p.restart()
        self.assertTrue(archive.exists())
        self.assertIn(str(old_start), archive.name)
        self.assertGreaterEqual(p.start, now)
        self.assertLessEqual(p.start, now + 5)
        self.assertEqual(p.state()["heartbeat"], None)
        self.assertFalse(p.state()["ended"])

    def test_legacy_database_migrates_and_restarts(self):
        path = self.tmp / "legacy.db"
        db = sqlite3.connect(path)
        db.executescript(LEGACY_SCHEMA)
        db.execute("INSERT INTO trial(id,start,peak) VALUES(1,?,?)", (T, 1000.0))
        db.execute("INSERT INTO curve VALUES(?,?)", (T, 1000.0))
        db.execute("INSERT INTO curve VALUES(?,?)", (T + 60, 1000.0))
        db.execute("INSERT INTO trades(symbol,period,side,opened,qty,leverage,entry,margin,stop,take,mmr,"
                   "funding_at,closed,exit,reason,net,fees,funding) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                   ("LTC", T + 300, 1, T, 1.0, 10, 100.0, 10.0, 95.0, 105.0, .05, T + 3600,
                    T + 120, 101.0, "止盈", .75, .2, 0))
        db.commit()
        db.close()
        p = Paper(path, T + 130)
        with closing(p.connect()) as db:
            columns = {row[1] for row in db.execute("PRAGMA table_info(trial)")}
            self.assertTrue({"spec", "version"} <= columns)
            row = db.execute("SELECT * FROM trial").fetchone()
        self.assertEqual((row["spec"], row["version"]), (LEGACY_SPEC, LEGACY_VERSION))
        self.assertEqual((p.spec, p.version), (LEGACY_SPEC, LEGACY_VERSION))
        self.assertEqual((p.start, p.end, p.principal), (T, T + DURATION, 1000))
        self.assertEqual(p.ledger()["trades"][0]["net"], .75)
        self.assertEqual(len(p.ledger()["trades"]), 1)
        # Re-opening a migrated legacy row must keep its legacy label.
        p2 = Paper(path, T + 140)
        self.assertEqual((p2.spec, p2.version), (LEGACY_SPEC, LEGACY_VERSION))
        with closing(p2.connect()) as db:
            p2.step(db, [], T + DURATION + 1)
        v = p2.state()
        self.assertEqual((v["ended"], v["can_restart"], v["spec"], v["version"]),
                         (True, True, LEGACY_SPEC, LEGACY_VERSION))
        self.assertEqual(len(v["history"]), 1)
        before = snapshot(path)
        archive = p2.restart(now=T + DURATION + 10)
        self.assertEqual(snapshot(archive, readonly=True), before)
        self.assertEqual(snapshot(archive, readonly=True)["trial"]["spec"], LEGACY_SPEC)
        self.assertEqual(len(snapshot(archive, readonly=True)["trades"]), 1)
        after = snapshot(path)
        self.assertEqual((after["trial"]["spec"], after["trial"]["version"]), (TRIAL_SPEC, TRIAL_VERSION))
        self.assertEqual(after["trades"], [])
        self.assertEqual(after["curve"], [[T + DURATION + 10, CAPITAL]])
        self.assertEqual((p2.start, p2.spec, p2.version), (T + DURATION + 10, TRIAL_SPEC, TRIAL_VERSION))
        self.assertEqual((p2.state()["ended"], p2.state()["heartbeat"]), (False, None))

    def test_legacy_round_keeps_old_risk_thresholds(self):
        path = self.tmp / "legacy-risk.db"
        db = sqlite3.connect(path)
        db.executescript(LEGACY_SCHEMA)
        db.execute("INSERT INTO trial(id,start,peak) VALUES(1,?,?)", (T, 1000.0))
        db.execute("INSERT INTO curve VALUES(?,?)", (T, 1000.0))
        db.execute("INSERT INTO trades(symbol,period,side,opened,qty,leverage,entry,margin,stop,take,mmr,"
                   "funding_at,closed,exit,reason,net,fees,funding) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                   ("LTC", T + 300, 1, T, 1.0, 10, 100.0, 10.0, 95.0, 105.0, .05, T + 3600,
                    T + 120, 75.0, "止损", -250.0, .2, 0))
        db.commit()
        db.close()
        p = Paper(path, T + 130)
        with closing(p.connect()) as db:
            p.step(db, [], T + 130)
        v = p.state()
        # Legacy rows keep the old 20%-of-principal halt (equity 750 < 800),
        # old sizing/leverage, and none of the new per-side/cooldown rules.
        self.assertTrue(v["halted"])
        self.assertEqual(v["status"], "风控暂停")
        self.assertFalse(v["day_paused"])
        self.assertEqual(v["risk"], dict(per_trade=.005, max_side=5, cooldown=0,
                                         max_drawdown=.2, max_day_loss=None))
        self.assertEqual(next(g["leverage"] for g in v["groups"] if g["symbol"] == "BTC"), 150)

    def test_run_stays_alive_across_expiry_and_restart(self):
        clock = [T]
        calls = {"old": 0, "new": 0}
        rounds = {"restart": None, "base": None}

        class FakeStop:
            def __init__(self):
                self.stopped = False
                self.waits = 0

            def is_set(self):
                return self.stopped

            def wait(self, seconds):
                self.waits += 1
                return False

        class FakeTime:
            @staticmethod
            def time():
                return clock[0]

        stop = FakeStop()
        paper = self.p

        class Monitor:
            def state(self):
                clock[0] += 1
                t = clock[0]
                view = paper.state()
                if view and view["ended"] and view["can_restart"]:
                    if rounds["restart"] is None:
                        rounds["restart"] = paper.restart(now=t)
                        rounds["base"] = t
                        return [tick(t, "LTC", px=99.99, until=t + 300, funding_at=t + 3600)]
                    stop.stopped = True
                    return []
                if rounds["restart"] is None:
                    n = calls["old"]
                    calls["old"] += 1
                    if n == 0:
                        return [tick(t, "LTC", px=99.99, until=T + 300)]
                    if n == 1:
                        return [tick(t, "LTC", px=100, until=T + 300)]
                    if n == 2:
                        return [tick(t, "LTC", px=101, until=T + 300)]
                    if t < T + DURATION:
                        clock[0] = T + DURATION
                        t = clock[0]
                    return []
                base = rounds["base"]
                n = calls["new"]
                calls["new"] += 1
                if n == 0:
                    return [tick(t, "LTC", px=100, until=base + 300, funding_at=base + 3600)]
                if n == 1:
                    return [tick(t, "LTC", px=101, until=base + 300, funding_at=base + 3600)]
                if t < base + DURATION:
                    clock[0] = base + DURATION
                    t = clock[0]
                return []

        with mock.patch.object(swap_paper, "time", FakeTime):
            paper.run(Monitor(), stop)
        self.assertTrue(stop.stopped)
        self.assertGreater(stop.waits, 0)
        self.assertIsNotNone(rounds["restart"])
        self.assertTrue(Path(rounds["restart"]).exists())
        self.assertEqual(len(snapshot(rounds["restart"], readonly=True)["trades"]), 1)
        v = paper.state()
        self.assertEqual(v["start"], rounds["base"])
        self.assertEqual((v["ended"], v["can_restart"], v["count"]), (True, True, 1))
        self.assertEqual(v["history"][0]["reason"], "止盈")
        self.assertEqual(calls["new"], 3)
