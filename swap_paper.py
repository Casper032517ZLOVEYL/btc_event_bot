"""Single 72-hour forward trial, isolated paper margin, no private exchange access."""
from contextlib import closing
from decimal import Decimal
from math import floor
import sqlite3
import threading
import time

from .okx_swaps import COINS, SYMBOLS

# Binance USDT-M tier 1, verified against okx72_tiers.json on 2026-12-16.
# These are synthetic terms on OKX prices, not executable OKX leverage limits.
TIERS = {
    "BTC": (150,.004), "ETH": (150,.004), "SOL": (100,.005), "XRP": (100,.005),
    "DOGE": (75,.0065), "TRX": (75,.0065), "SUI": (75,.01),
    **{s: (75,.005) for s in ("BNB","ADA","LINK","AVAX","LTC")},
    "SOXL": (50,.0065)
}
CAPITAL = 1000
MAX_POSITIONS = 5
DURATION = 72 * 3600
FEE, SLIP = .0005, .0001
HOLD = 1800
SCHEMA = """
CREATE TABLE IF NOT EXISTS trial (
 id INTEGER PRIMARY KEY CHECK(id=1), start INTEGER NOT NULL, peak REAL NOT NULL,
 max_dd REAL DEFAULT 0, halted INTEGER DEFAULT 0, heartbeat INTEGER, gaps INTEGER DEFAULT 0);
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


def candidate(r, balance, free, now):
    s, d = r["symbol"], r["side"]
    lev, mmr = TIERS.get(s, (5,.03))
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
    budget = min(balance*.005/risk, balance*.50, free/(1/lev+FEE))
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
        self.lock = threading.Lock()
        self.view = None
        self.pending = {}
        self.now = int(time.time() if now is None else now)
        with closing(self.connect()) as db, db:
            db.executescript(SCHEMA)
            db.execute("INSERT OR IGNORE INTO trial(id,start,peak) VALUES(1,?,?)", (self.now, CAPITAL))
            self.start = db.execute("SELECT start FROM trial").fetchone()[0]
            self.end = self.start + DURATION
            db.execute("INSERT OR IGNORE INTO curve VALUES (?,?)", (self.start, CAPITAL))
            # The opening balance belongs to this ledger, including legacy trials.
            self.principal = db.execute("SELECT equity FROM curve WHERE t=?", (self.start,)).fetchone()[0]

    def connect(self):
        db=sqlite3.connect(self.path,timeout=3)
        db.row_factory=sqlite3.Row
        return db

    def state(self):
        with self.lock:
            return self.view

    def ledger(self):
        with closing(self.connect()) as db:
            trades = [dict(r) for r in db.execute("SELECT * FROM trades ORDER BY id DESC")]
            curve = [list(r) for r in db.execute("SELECT * FROM curve ORDER BY t")]
            skips = [dict(r) for r in db.execute("SELECT * FROM skips ORDER BY period DESC")]
            return dict(trades=trades,curve=curve,skips=skips,start=self.start,end=self.end,principal=self.principal,max_positions=MAX_POSITIONS)

    def step(self,db,rows,now):
        market={r["symbol"]:r for r in rows if r.get("expires_at",0)>now and r.get("at",0)<=now+1}
        with db:
            db.execute("BEGIN IMMEDIATE")
            cfg=db.execute("SELECT * FROM trial").fetchone()
            active=[dict(p) for p in db.execute("SELECT * FROM trades WHERE closed IS NULL")]
            ended=now>=self.end
            if ended and not active and (cfg["heartbeat"] or 0)>=self.end:
                now=cfg["heartbeat"]
            gap=bool(cfg["heartbeat"] and now-cfg["heartbeat"]>15)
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
            halted=bool(cfg["halted"])
            stale=any("floating" not in p for p in opened)
            equity=balance+sum(p.get("floating",0) for p in opened)
            halted=halted or (not stale and equity<=self.principal*.8)
            reasons={}
            waiting={}
            for s,r in market.items():
                if ended or halted or stale or r.get("status")!="ready" or now>=r["until"]:
                    continue
                if any(p["symbol"]==s for p in opened):
                    continue
                if db.execute("SELECT 1 FROM trades WHERE symbol=? AND period=?",(s,r["until"])).fetchone():
                    continue
                free=min(balance,equity)-sum(p["margin"]+p["entry"]*p["qty"]*FEE for p in opened)
                if len(opened) >= MAX_POSITIONS:
                    result="同时持仓已满"
                else:
                    result=candidate(r,min(balance,equity),free,now)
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
            peak=max(cfg["peak"],equity) if not stale else cfg["peak"]
            dd=max(cfg["max_dd"],1-equity/peak) if not stale else cfg["max_dd"]
            if not stale and (ended or {p["id"] for p in active}!={p["id"] for p in opened} or int(now)//60!=int(cfg["heartbeat"] or 0)//60):
                db.execute("INSERT OR REPLACE INTO curve VALUES(?,?)",(int(now),equity))
            gaps=cfg["gaps"]+int(gap)
            db.execute("UPDATE trial SET peak=?,max_dd=?,halted=?,heartbeat=?,gaps=?",(peak,dd,halted,now,gaps))
            by_symbol=[]
            for s in SYMBOLS.values():
                group=[p for p in done if p["symbol"]==s]
                by_symbol.append(dict(symbol=s,leverage=TIERS.get(s,(5,))[0],**stats(group)))
            regimes = [dict(symbol=name,**stats([p for p in done if p["side"]==direction]))
                       for name,direction in (("做多",1),("做空",-1))]
            pending_fees = sum("费用待核" in p["reason"] for p in done)
            view=dict(directions=regimes,unverified=pending_fees,start=self.start,end=self.end,as_of=now,principal=self.principal,max_positions=MAX_POSITIONS,balance=balance,
                      equity=None if stale else equity,peak=peak,drawdown=dd,halted=halted,gaps=gaps,
                      fees=sum(p["fees"] for p in done),margin=sum(p["margin"] for p in opened),
                      positions=opened,history=done[:30],groups=by_symbol,reasons=reasons,
                      status="待报价" if stale else "已结束" if ended else "风控暂停" if halted else "行情同步中" if not market else "运行中",
                      **totals)
        self.pending=waiting
        with self.lock:
            self.view=view
        return ended and not opened

    def run(self,monitor,stop):
        with closing(self.connect()) as db:
            while not stop.is_set():
                try:
                    if self.step(db,monitor.state(),time.time()):
                        break
                except (sqlite3.Error,KeyError,ValueError,ArithmeticError,TypeError) as exc:
                    print(f"OKX 模拟账本暂停 {exc}",flush=True)
                    stop.wait(2)
                stop.wait(1)
