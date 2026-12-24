"""Single 72-hour forward trial, isolated paper margin, no private exchange access.

Rounds are paper-only. A finished, flat, non-halted round can be archived with
SQLite's online backup API and restarted in the same ledger via ``Paper.restart``.
"""
from contextlib import closing
from decimal import Decimal
import json
from math import floor
from pathlib import Path
import os
import sqlite3
import threading
import time

from .okx_swaps import COINS, SYMBOLS

# Legacy Binance USDT-M tier 1, verified against okx72_tiers.json on 2026-12-16.
# Kept unchanged so archived V3-V16 research remains reproducible. The 72-hour
# trial uses PAPER_TIERS below instead.
TIERS = {
    "BTC": (150,.004), "ETH": (150,.004), "SOL": (100,.005), "XRP": (100,.005),
    "DOGE": (75,.0065), "TRX": (75,.0065), "SUI": (75,.01),
    **{s: (75,.005) for s in ("BNB","ADA","LINK","AVAX","LTC")},
    "SOXL": (50,.0065)
}
# Effective 72-hour trial limits: the more conservative of live OKX first-tier
# leverage/MMR and the prior paper assumptions. See okx_paper_tiers.json.
_PAPER_TIER_FILE = Path(__file__).with_name("okx_paper_tiers.json")
PAPER_TIERS = {
    symbol: (int(row["effective_leverage"]), float(row["effective_mmr"]))
    for symbol, row in json.loads(_PAPER_TIER_FILE.read_text())["tiers"].items()
}
if set(PAPER_TIERS) != set(SYMBOLS.values()):
    raise ValueError("模拟杠杆表与合约列表不一致")
CAPITAL = 1000
MAX_POSITIONS = 5
DURATION = 72 * 3600
FEE, SLIP = .0005, .0001
HOLD = 1800
# Trial risk limits aligned with the V3/V4 research framework. These are
# frozen before the next forward round and are not chosen from its outcome.
RISK = 0.0025
MAX_SIDE = 2
COOLDOWN = 900
MAX_DD = 0.08
MAX_DAY = 0.02
BEIJING_OFFSET = 8 * 3600
# Rule-set label stored on each trial row. Change TRIAL_SPEC when a new round
# uses different tier/rules; legacy rows keep their original label.
TRIAL_SPEC = "okx-conservative-risk-2026-12-24"
LEGACY_SPEC = "legacy-2026-12"
# Ledger/lifecycle revision: 1 = legacy single round, 2 = metadata + restartable.
TRIAL_VERSION = 2
LEGACY_VERSION = 1
ARCHIVE_DIR = "paper-archive"
SCHEMA = """
CREATE TABLE IF NOT EXISTS trial (
 id INTEGER PRIMARY KEY CHECK(id=1), start INTEGER NOT NULL, peak REAL NOT NULL,
 max_dd REAL DEFAULT 0, halted INTEGER DEFAULT 0, heartbeat INTEGER, gaps INTEGER DEFAULT 0,
 day INTEGER, day_equity REAL,
 observe_only INTEGER NOT NULL DEFAULT 0,
 spec TEXT NOT NULL DEFAULT 'legacy-2026-12', version INTEGER NOT NULL DEFAULT 1);
CREATE TABLE IF NOT EXISTS trades (
 id INTEGER PRIMARY KEY, symbol TEXT, period INTEGER, side INTEGER, opened REAL,
 qty REAL, leverage INTEGER, entry REAL, margin REAL, stop REAL, take REAL, mmr REAL,
 funding_at REAL, closed REAL, exit REAL, reason TEXT, net REAL, fees REAL, funding REAL DEFAULT 0,
 UNIQUE(symbol,period));
CREATE UNIQUE INDEX IF NOT EXISTS open_symbol ON trades(symbol) WHERE closed IS NULL;
CREATE TABLE IF NOT EXISTS skips(symbol TEXT, period INTEGER, reason TEXT, PRIMARY KEY(symbol,period));
CREATE TABLE IF NOT EXISTS curve(t INTEGER PRIMARY KEY, equity REAL);
"""


def fill(r, side):
    tick = Decimal(str(r["tick"]))
    px = Decimal(str(r["ask" if side > 0 else "bid"])) * Decimal(str(1 + side * SLIP))
    return float((px/tick).to_integral_value(rounding="ROUND_CEILING" if side>0 else "ROUND_FLOOR") * tick)


def candidate(r, balance, free, now, *, tiers=None, risk_fraction=RISK):
    s, d = r["symbol"], r["side"]
    lev, mmr = (tiers or PAPER_TIERS).get(s, (5,.03))
    entry = fill(r,d)
    if not r["entry"][0] <= entry <= r["entry"][1]:
        return "滑点后超出入场区间"
    if not r.get("mark") or not r.get("funding_at") or r["funding_at"] <= now + 120:
        return "标记价或资金费时点不可用 / 临近结算"
    stop = r["stop"][1 if d>0 else 0]
    take = r["take"][0 if d>0 else 1]
    # Skip plans with the stop outside estimated isolated margin headroom.
    costs = 2*FEE + SLIP + r["tick"]/entry
    risk = (entry-stop)*d/entry + costs
    if risk >= 1/lev-mmr or (entry-r["mark"])*d/entry + costs >= 1/lev-mmr:
        return "止损或标记价太接近模拟强平线"
    # Stress exit with double fees and slippage. Never resize upward for leverage.
    if (take-entry)*d/entry <= 2*costs or risk <= costs:
        return "双倍成本压力测试未通过"
    budget = min(balance*risk_fraction/risk, balance*.50, free/(1/lev+FEE))
    unit = r["contract"]
    step = r["lot"]
    size = floor(min(budget/entry/unit, r["ask_size" if d>0 else "bid_size"])/step)*step
    if size < r["minimum"]:
        return "余额、深度或最小张数限制"
    qty = size*unit
    return (s,r["until"],d,now,qty,lev,entry,qty*entry/lev,stop,take,mmr,r["funding_at"])


def valuation(p, r):
    px = fill(r,-p["side"])
    fees = (p["entry"] + px)*p["qty"]*FEE
    net = (px-p["entry"])*p["qty"]*p["side"] - fees
    return px, fees, net


def stats(rows):
    wins = sum(p["net"]>0 for p in rows)
    losses = sum(p["net"]<0 for p in rows)
    n = len(rows)
    return dict(count=n,wins=wins,losses=losses,flat=n-wins-losses,
                win_rate=wins/n if n else None,loss_rate=losses/n if n else None,
                net=sum(p["net"] for p in rows))


class Paper:
    def __init__(self,path,now=None):
        self.path = path
        self.lock = threading.RLock()
        self.view = None
        self.pending = {}
        self.now = int(time.time() if now is None else now)
        with closing(self.connect()) as db, db:
            db.executescript(SCHEMA)
            self._migrate(db)
            db.execute("INSERT OR IGNORE INTO trial(id,start,peak,spec,version) VALUES(1,?,?,?,?)",
                       (self.now, CAPITAL, TRIAL_SPEC, TRIAL_VERSION))
            row = db.execute("SELECT * FROM trial").fetchone()
            self.start = int(row["start"])
            self.end = self.start + DURATION
            self.spec = row["spec"] or LEGACY_SPEC
            self.version = LEGACY_VERSION if row["version"] is None else int(row["version"])
            self.observe_only = bool(row["observe_only"])
            db.execute("INSERT OR IGNORE INTO curve VALUES (?,?)", (self.start, CAPITAL))
            # The opening balance belongs to this ledger, including legacy trials.
            self.principal = db.execute("SELECT equity FROM curve WHERE t=?", (self.start,)).fetchone()[0]

    @staticmethod
    def _migrate(db):
        """Add metadata columns to a legacy trial table, keeping old rows as legacy."""
        db.execute("BEGIN IMMEDIATE")
        try:
            columns = {row[1] for row in db.execute("PRAGMA table_info(trial)")}
            if "spec" not in columns:
                db.execute("ALTER TABLE trial ADD COLUMN spec TEXT")
            if "version" not in columns:
                db.execute("ALTER TABLE trial ADD COLUMN version INTEGER")
            if "day" not in columns:
                db.execute("ALTER TABLE trial ADD COLUMN day INTEGER")
            if "day_equity" not in columns:
                db.execute("ALTER TABLE trial ADD COLUMN day_equity REAL")
            if "observe_only" not in columns:
                db.execute("ALTER TABLE trial ADD COLUMN observe_only INTEGER NOT NULL DEFAULT 0")
            db.execute("UPDATE trial SET spec=? WHERE spec IS NULL", (LEGACY_SPEC,))
            db.execute("UPDATE trial SET version=? WHERE version IS NULL", (LEGACY_VERSION,))
            db.commit()
        except BaseException:
            db.rollback()
            raise

    def connect(self):
        db=sqlite3.connect(self.path,timeout=3)
        db.row_factory=sqlite3.Row
        return db

    def state(self):
        with self.lock:
            return self.view

    def ledger(self):
        with self.lock:
            with closing(self.connect()) as db:
                trades = [dict(r) for r in db.execute("SELECT * FROM trades ORDER BY id DESC")]
                curve = [list(r) for r in db.execute("SELECT * FROM curve ORDER BY t")]
                skips = [dict(r) for r in db.execute("SELECT * FROM skips ORDER BY period DESC")]
                return dict(trades=trades,curve=curve,skips=skips,start=self.start,end=self.end,
                            principal=self.principal,max_positions=MAX_POSITIONS,
                            spec=self.spec,version=self.version)

    def archive(self, archive_dir=None):
        """Snapshot the ledger with SQLite backup; never overwrite an old archive.

        Files are named ``<ledger-stem>-<round-start>.sqlite3``; a name collision
        appends ``-1``, ``-2``, ... before the extension. Returns the new path.
        """
        with self.lock:
            directory = Path(archive_dir) if archive_dir is not None else Path(self.path).parent / ARCHIVE_DIR
            directory.mkdir(parents=True, exist_ok=True)
            with closing(self.connect()) as source:
                row = source.execute("SELECT start FROM trial WHERE id=1").fetchone()
                if row is None:
                    raise ValueError("模拟账本缺少 trial 记录，无法归档")
                base = f"{Path(self.path).stem}-{int(row['start'])}"
                suffix = 0
                while True:
                    name = f"{base}.sqlite3" if not suffix else f"{base}-{suffix}.sqlite3"
                    target = directory / name
                    try:
                        fd = os.open(target, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
                    except FileExistsError:
                        suffix += 1
                        continue
                    os.close(fd)
                    break
                try:
                    with closing(sqlite3.connect(target)) as dest:
                        source.backup(dest)
                except BaseException:
                    for leftover in (target, *(target.with_name(target.name + ext)
                                                for ext in ("-journal", "-wal", "-shm"))):
                        leftover.unlink(missing_ok=True)
                    raise
                return target

    def _check_restart(self, db, now):
        cfg = db.execute("SELECT * FROM trial WHERE id=1").fetchone()
        if cfg is None:
            raise ValueError("模拟账本缺少 trial 记录")
        end = int(cfg["start"]) + DURATION
        if now < end:
            raise ValueError(f"本轮尚未结束，不能重启（还差 {end-now} 秒）")
        active = db.execute("SELECT COUNT(*) FROM trades WHERE closed IS NULL").fetchone()[0]
        if active:
            raise ValueError(f"仍有 {active} 笔未平仓模拟仓位（待报价时可能暂未平仓），不能重启")
        return cfg

    @staticmethod
    def _opening_view(now, observe_only=False):
        return dict(
            directions=[dict(symbol=name, **stats([])) for name in ("做多", "做空")],
            unverified=0, start=now, end=now + DURATION, as_of=now,
            principal=CAPITAL, spec=TRIAL_SPEC, version=TRIAL_VERSION,
            max_positions=MAX_POSITIONS, balance=CAPITAL, equity=CAPITAL,
            peak=CAPITAL, drawdown=0, halted=False, day_paused=False, day=None, day_equity=None,
            observe_only=bool(observe_only),
            gaps=0, heartbeat=None,
            risk=dict(per_trade=RISK, max_side=MAX_SIDE, cooldown=COOLDOWN,
                      max_drawdown=MAX_DD, max_day_loss=MAX_DAY),
            ended=False, can_restart=False, fees=0, margin=0, positions=[],
            history=[], groups=[dict(symbol=s, leverage=PAPER_TIERS.get(s, (5,))[0], **stats([]))
                                for s in SYMBOLS.values()],
            reasons={}, status="观察模式" if observe_only else "行情同步中", **stats([]))

    def restart(self, now=None):
        """Archive and start a fresh round in the same ledger after one has ended.

        Refuses unless the current round is over and has no open trades. A
        risk-halted round may be restarted only after its scheduled end. The
        archive is written first; the reset is one transaction and leaves the
        ledger and this instance untouched if anything fails. Returns the
        archive path.
        """
        now = int(time.time() if now is None else now)
        with self.lock:
            with closing(self.connect()) as db:
                self._check_restart(db, now)
            archive_path = self.archive()
            observe_only = self.observe_only
            view = self._opening_view(now, observe_only)
            with closing(self.connect()) as db:
                try:
                    db.execute("BEGIN IMMEDIATE")
                    self._check_restart(db, now)
                    db.execute("DELETE FROM trades")
                    db.execute("DELETE FROM skips")
                    db.execute("DELETE FROM curve")
                    db.execute("INSERT INTO curve(t,equity) VALUES(?,?)", (now, CAPITAL))
                    db.execute("UPDATE trial SET start=?,peak=?,max_dd=0,halted=0,heartbeat=NULL,gaps=0,day=NULL,day_equity=NULL,spec=?,version=? WHERE id=1",
                               (now, CAPITAL, TRIAL_SPEC, TRIAL_VERSION))
                    db.commit()
                except BaseException:
                    db.rollback()
                    raise
            self.start, self.end, self.principal = now, now + DURATION, CAPITAL
            self.spec, self.version, self.observe_only = TRIAL_SPEC, TRIAL_VERSION, observe_only
            self.pending = {}
            self.view = view
            return archive_path

    def set_observe_only(self, enabled):
        """Persist observation-only mode. Existing positions still exit normally."""
        with self.lock:
            with closing(self.connect()) as db, db:
                db.execute("BEGIN IMMEDIATE")
                db.execute("UPDATE trial SET observe_only=? WHERE id=1", (int(bool(enabled)),))
                db.commit()
            self.observe_only = bool(enabled)
            if self.view is not None:
                v = dict(self.view)
                v["observe_only"] = self.observe_only
                if self.observe_only and v["status"] not in ("已结束", "风控暂停", "待报价", "日内暂停"):
                    v["status"] = "观察模式"
                self.view = v
        return self.observe_only

    def step(self,db,rows,now):
        with self.lock:
            market={r["symbol"]:r for r in rows if r.get("expires_at",0)>now and r.get("at",0)<=now+1}
            with db:
                db.execute("BEGIN IMMEDIATE")
                cfg=db.execute("SELECT * FROM trial").fetchone()
                active=[dict(p) for p in db.execute("SELECT * FROM trades WHERE closed IS NULL")]
                ended=now>=self.end
                if ended and not active and (cfg["heartbeat"] or 0)>=self.end:
                    now=cfg["heartbeat"]
                gap=bool(cfg["heartbeat"] and now-cfg["heartbeat"]>15)
                observe_only=bool(cfg["observe_only"])
                opened=[]
                for p in active:
                    r=market.get(p["symbol"])
                    reason=None
                    if r and r["at"]>=p["opened"]-1:
                        px,fees,net=valuation(p,r)
                        d=p["side"]
                        quote=r["bid" if d>0 else "ask"]
                        mark=r.get("mark") or quote
                        if p["margin"]+d*(mark-p["entry"])*p["qty"] <= mark*p["qty"]*(p["mmr"]+FEE):
                            reason="模拟强平"
                            # Charge isolated collateral plus entry commission on liquidation.
                            net=-p["margin"]-p["entry"]*p["qty"]*FEE
                        elif ended:
                            reason="试验到期"
                        elif d*(quote-p["stop"])<=0:
                            reason="止损"
                        elif d*(quote-p["take"])>=0:
                            reason="止盈"
                        elif now >= p["funding_at"]-60:
                            reason="资金费前退出"
                        elif now-p["opened"]>=HOLD:
                            reason="持仓超时"
                        elif cfg["halted"]:
                            reason="风险暂停"
                        elif r.get("short")==r.get("long")==-d:
                            reason="趋势反转"
                        if reason:
                            if now>=p["funding_at"]:
                                reason="跨资金费时点 · 费用待核"
                            db.execute("UPDATE trades SET closed=?,exit=?,reason=?,net=?,fees=? WHERE id=?",
                                       (now,px,reason,net,fees,p["id"]))
                        else:
                            p.update(mark=mark,current=px,floating=net)
                    if not reason:
                        opened.append(p)
                done=[dict(p) for p in db.execute("SELECT * FROM trades WHERE closed IS NOT NULL ORDER BY closed DESC,id DESC")]
                totals=stats(done)
                balance=self.principal+totals["net"]
                stale=any("floating" not in p for p in opened)
                equity=balance+sum(p.get("floating",0) for p in opened)
                use_trial_risk=(cfg["spec"] or LEGACY_SPEC)==TRIAL_SPEC
                tiers=PAPER_TIERS if use_trial_risk else TIERS
                cooldown=COOLDOWN if use_trial_risk else 0
                side_cap=MAX_SIDE if use_trial_risk else MAX_POSITIONS
                risk_fraction=RISK if use_trial_risk else .005
                day=(int(now)+BEIJING_OFFSET)//86400
                if cfg["day"] is not None and int(cfg["day"])==day and cfg["day_equity"] is not None:
                    day_equity=float(cfg["day_equity"])
                else:
                    day_equity=equity
                day_paused=bool(use_trial_risk and not stale and equity<=day_equity*(1-MAX_DAY))
                peak=max(cfg["peak"],equity) if not stale else cfg["peak"]
                if use_trial_risk:
                    halted=bool(cfg["halted"]) or (not stale and equity<=peak*(1-MAX_DD))
                else:
                    halted=bool(cfg["halted"]) or (not stale and equity<=self.principal*.8)
                reasons={}
                waiting={}
                last_exit={}
                for previous_trade in done:
                    last_exit.setdefault(previous_trade["symbol"],previous_trade["closed"])
                for s,r in market.items():
                    if ended or halted or day_paused or observe_only or stale or r.get("status")!="ready" or now>=r["until"]:
                        continue
                    if any(p["symbol"]==s for p in opened):
                        continue
                    if db.execute("SELECT 1 FROM trades WHERE symbol=? AND period=?",(s,r["until"])).fetchone():
                        continue
                    if cooldown and last_exit.get(s,-1e18) > now-cooldown:
                        result="同标的冷却中"
                        reasons[s]=result
                        db.execute("INSERT OR IGNORE INTO skips VALUES(?,?,?)",(s,r["until"],result))
                        continue
                    free=min(balance,equity)-sum(p["margin"]+p["entry"]*p["qty"]*FEE for p in opened)
                    if len(opened) >= MAX_POSITIONS:
                        result="同时持仓已满"
                    elif sum(p["side"]==r["side"] for p in opened) >= side_cap:
                        result="同向持仓已满"
                    else:
                        result=candidate(r,min(balance,equity),free,now,
                                         tiers=tiers,risk_fraction=risk_fraction)
                    if isinstance(result,str):
                        reasons[s]=result
                        db.execute("INSERT OR IGNORE INTO skips VALUES(?,?,?)",(s,r["until"],result))
                        continue
                    # In the entry band, require both quotes to recover in the trend direction.
                    key = (s, r["until"], r["side"])
                    previous = self.pending.get(key)
                    if previous and r["at"] <= previous[0]:
                        waiting[key] = previous
                        continue
                    if (not previous or r["at"] - previous[0] > 5
                            or (r["bid"] - previous[1]) * r["side"] <= 0
                            or (r["ask"] - previous[2]) * r["side"] <= 0):
                        waiting[key] = (r["at"], r["bid"], r["ask"])
                        reasons[s] = "等待买卖报价顺势回升" if r["side"] > 0 else "等待买卖报价顺势回落"
                        continue
                    cur=db.execute("""INSERT INTO trades(symbol,period,side,opened,qty,leverage,entry,margin,stop,take,mmr,funding_at)
                                      VALUES (?,?,?,?,?,?,?,?,?,?,?,?)""",result)
                    p=dict(db.execute("SELECT * FROM trades WHERE id=?",(cur.lastrowid,)).fetchone())
                    px,_,net=valuation(p,r)
                    p.update(mark=r["mark"],current=px,floating=net)
                    equity+=net
                    opened.append(p)
                peak=max(peak,equity) if not stale else cfg["peak"]
                if use_trial_risk:
                    halted=halted or (not stale and equity<=peak*(1-MAX_DD))
                else:
                    halted=halted or (not stale and equity<=self.principal*.8)
                dd=max(cfg["max_dd"],1-equity/peak) if not stale else cfg["max_dd"]
                if not stale and (ended or {p["id"] for p in active}!={p["id"] for p in opened} or int(now)//60!=int(cfg["heartbeat"] or 0)//60):
                    db.execute("INSERT OR REPLACE INTO curve VALUES(?,?)",(int(now),equity))
                gaps=cfg["gaps"]+int(gap)
                db.execute("UPDATE trial SET peak=?,max_dd=?,halted=?,heartbeat=?,gaps=?,day=?,day_equity=? WHERE id=1",
                           (peak,dd,halted,now,gaps,day,day_equity))
                by_symbol=[]
                for s in SYMBOLS.values():
                    group=[p for p in done if p["symbol"]==s]
                    by_symbol.append(dict(symbol=s,leverage=tiers.get(s,(5,))[0],**stats(group)))
                regimes = [dict(symbol=name,**stats([p for p in done if p["side"]==direction]))
                           for name,direction in (("做多",1),("做空",-1))]
                pending_fees = sum("费用待核" in p["reason"] for p in done)
                view=dict(directions=regimes,unverified=pending_fees,start=self.start,end=self.end,as_of=now,
                          principal=self.principal,spec=cfg["spec"] or LEGACY_SPEC,
                          version=LEGACY_VERSION if cfg["version"] is None else int(cfg["version"]),
                          max_positions=MAX_POSITIONS,balance=balance,
                          equity=None if stale else equity,peak=peak,drawdown=dd,halted=halted,day_paused=day_paused,
                          observe_only=observe_only,
                          day=int(day),day_equity=day_equity,
                          risk=(dict(per_trade=RISK,max_side=MAX_SIDE,cooldown=COOLDOWN,
                                     max_drawdown=MAX_DD,max_day_loss=MAX_DAY) if use_trial_risk else
                                dict(per_trade=.005,max_side=MAX_POSITIONS,cooldown=0,
                                     max_drawdown=.2,max_day_loss=None)),
                          gaps=gaps,heartbeat=int(now),ended=ended,can_restart=bool(ended and not opened and not stale),
                          fees=sum(p["fees"] for p in done),margin=sum(p["margin"] for p in opened),
                          positions=opened,history=done[:30],groups=by_symbol,reasons=reasons,
                          status="待报价" if stale else "已结束" if ended else "风控暂停" if halted else "观察模式" if observe_only else "日内暂停" if day_paused else "行情同步中" if not market else "运行中",
                          **totals)
            self.pending=waiting
            self.view=view
            return ended and not opened

    def run(self,monitor,stop):
        # Stay alive after expiry so restart() on this instance is picked up by
        # the existing worker; only stop stops the loop.
        with closing(self.connect()) as db:
            while not stop.is_set():
                try:
                    self.step(db,monitor.state(),time.time())
                except (sqlite3.Error,KeyError,ValueError,ArithmeticError,TypeError) as exc:
                    print(f"OKX 模拟账本暂停 {exc}",flush=True)
                    stop.wait(2)
                stop.wait(1)
