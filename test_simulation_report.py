"""Tests for the read-only 72h paper-ledger audit report (temporary ledgers only)."""
import hashlib
import json
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from btc_event_bot import simulation_report as sr

ROOT = Path(__file__).resolve().parent.parent
T0, END = 1797512805, 1797512805 + 72 * 3600
SCHEMA = """
CREATE TABLE trial (id INTEGER PRIMARY KEY CHECK(id=1), start INTEGER NOT NULL, peak REAL NOT NULL,
 max_dd REAL DEFAULT 0, halted INTEGER DEFAULT 0, heartbeat INTEGER, gaps INTEGER DEFAULT 0);
CREATE TABLE trades (id INTEGER PRIMARY KEY, symbol TEXT, period INTEGER, side INTEGER, opened REAL,
 qty REAL, leverage INTEGER, entry REAL, margin REAL, stop REAL, take REAL, mmr REAL,
 funding_at REAL, closed REAL, exit REAL, reason TEXT, net REAL, fees REAL, funding REAL DEFAULT 0,
 UNIQUE(symbol,period));
CREATE TABLE skips(symbol TEXT, period INTEGER, reason TEXT, PRIMARY KEY(symbol,period));
CREATE TABLE curve(t INTEGER PRIMARY KEY, equity REAL);
"""


def make_db(folder, trades=(), curve=None, trial=None, extra=False, name="ledger.sqlite3"):
    path = Path(folder) / name
    schema = SCHEMA.replace("gaps INTEGER DEFAULT 0);", "gaps INTEGER DEFAULT 0, spec TEXT, version INTEGER);") if extra else SCHEMA
    con = sqlite3.connect(path)
    con.executescript(schema)
    t = dict(start=T0, peak=1000.0, max_dd=0.0, halted=0, heartbeat=None, gaps=0)
    t.update(trial or {})
    keys = ["id", "start", "peak", "max_dd", "halted", "heartbeat", "gaps"]
    vals = [1, t["start"], t["peak"], t["max_dd"], t["halted"], t["heartbeat"], t["gaps"]]
    if extra:
        keys += ["spec", "version"]; vals += [t.get("spec"), t.get("version")]
    con.execute("INSERT INTO trial(" + ",".join(keys) + ") VALUES(" + ",".join("?" * len(vals)) + ")", vals)
    for i, tr in enumerate(trades):
        d = dict(id=i + 1, symbol="BTC", side=1, opened=T0 + 10, closed=T0 + 20, net=0.0, fees=0.0,
                 reason="止盈", funding=0.0, funding_at=T0 + 50000, margin=0.0)
        d.update(tr)
        con.execute("INSERT INTO trades(id,symbol,period,side,opened,qty,leverage,entry,margin,stop,take,mmr,"
                    "funding_at,closed,exit,reason,net,fees,funding) VALUES(?,?,?,?,?,1,5,100,?,0,0,0,?,?,0,?,?,?,?)",
                    (d["id"], d["symbol"], d["id"], d["side"], d["opened"], d["margin"], d["funding_at"],
                     d["closed"], d["reason"], d["net"], d["fees"], d["funding"]))
    for ts, equity in (curve if curve is not None else [(T0, 1000.0)]):
        con.execute("INSERT INTO curve VALUES(?,?)", (ts, equity))
    con.commit()
    con.close()
    return path


def metrics_db(folder):
    special = {T0 + 3600: 1004.0, T0 + 7200: 980.0, T0 + 7800: 990.0}
    curve = [(t, special.get(t, 996.0 if t > T0 + 7800 else 1000.0)) for t in range(T0, END + 1, 600)]
    trades = [
        dict(symbol="BTC", side=1, opened=T0 + 60, closed=T0 + 120, net=10.0, fees=1.0, reason="止盈"),
        dict(symbol="ETH", side=-1, opened=T0 + 100, closed=T0 + 200, net=-5.0, fees=1.0, reason="止损"),
        dict(symbol="BTC", side=1, opened=T0 + 300, closed=T0 + 600, net=0.0, fees=0.5, reason="持仓超时"),
        dict(symbol="SOL", side=-1, opened=T0 + 400, closed=T0 + 1000, net=2.0, fees=0.5, reason="持仓超时"),
        dict(symbol="ETH", side=1, opened=T0 + 500, closed=T0 + 1100, net=-14.0, fees=1.0,
             reason="跨资金费时点 · 费用待核", funding_at=T0 + 800),
        dict(symbol="DOGE", side=1, opened=T0 + 9000, closed=T0 + 10394, net=-3.0, fees=0.5, reason="模拟强平"),
        dict(symbol="NVDA", side=1, opened=T0 + 10400, closed=T0 + 10680, net=6.0, fees=0.5, reason="止盈"),
    ]
    return make_db(folder, trades, curve, dict(peak=1010.0, max_dd=0.035, heartbeat=END + 30, gaps=175))


def gap_db(folder):
    curve = [(T0, 1000.0), (T0 + 600, 1010.0), (T0 + 1200, 990.0), (T0 + 8400, 996.0), (T0 + 9000, 996.0)]
    trades = [
        dict(symbol="MU", side=-1, opened=T0 + 590, closed=T0 + 8400.5, net=-14.0, fees=0.2, reason="模拟强平"),
        dict(symbol="SNDK", side=-1, opened=T0 + 1200.3, closed=T0 + 8400.5, net=-8.0, fees=0.2,
             reason="跨资金费时点 · 费用待核", funding_at=T0 + 3600),
        dict(symbol="NVDA", side=1, opened=T0 + 900, closed=T0 + 1000, net=10.0, fees=0.2, reason="止盈"),
        dict(symbol="LINK", side=1, opened=T0 + 8500, closed=T0 + 8900, net=8.0, fees=0.2, reason="持仓超时"),
    ]
    return make_db(folder, trades, curve, dict(peak=1010.0, max_dd=0.02, heartbeat=END + 10, gaps=175))


class ReportTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)

    def test_metrics_breakdowns_and_interpretation(self):
        r = sr.build_report(metrics_db(self.dir), generated_at="2026-12-24T12:00:00+08:00")
        t, m = r["trial"], r["metrics"]
        self.assertEqual((t["start"], t["end"], t["status"], t["ended"]), (T0, END, "ended", True))
        self.assertEqual(t["start_bjt"], "2026-12-17T21:06:45+08:00")
        self.assertEqual(t["end_bjt"], "2026-12-20T21:06:45+08:00")
        self.assertEqual(t["spec"], "legacy-2026-12")
        self.assertAlmostEqual(t["heartbeat_lag_seconds"], 30.0)
        self.assertAlmostEqual(m["net"], -4.0); self.assertAlmostEqual(m["net_before_fees"], 1.0)
        self.assertAlmostEqual(m["fees"], 5.0); self.assertAlmostEqual(m["funding"], 0.0)
        self.assertEqual((m["trades"], m["priced"], m["missing_net"], m["open"]), (7, 7, 0, 0))
        self.assertEqual((m["wins"], m["losses"], m["flats"]), (3, 3, 1))
        self.assertAlmostEqual(m["win_rate_pct"], 300 / 7); self.assertAlmostEqual(m["gross_profit"], 18.0)
        self.assertAlmostEqual(m["gross_loss"], -22.0); self.assertAlmostEqual(m["profit_factor"], 18 / 22)
        self.assertAlmostEqual(m["avg_win"], 6.0); self.assertAlmostEqual(m["avg_loss"], -22 / 3)
        self.assertAlmostEqual(m["payoff_ratio"], 18 / 22)
        self.assertAlmostEqual(m["balance"], 996.0); self.assertAlmostEqual(m["equity"], 996.0)
        self.assertAlmostEqual(m["return_pct"], -0.4); self.assertAlmostEqual(m["max_drawdown_pct"], 3.5)
        self.assertAlmostEqual(m["curve_max_drawdown_pct"], (1 - 980 / 1004) * 100)
        self.assertAlmostEqual(m["median_hold_seconds"], 300.0); self.assertAlmostEqual(m["max_hold_seconds"], 1394.0)
        self.assertEqual((m["unverified_count"], m["unverified_net"], m["crossed_funding_count"], m["funding_nonzero_count"]), (1, -14.0, 1, 0))
        self.assertEqual((m["max_concurrent"], m["max_concurrent"]), (3, 3))
        long = next(x for x in r["directions"] if x["label"] == "做多"); short = next(x for x in r["directions"] if x["label"] == "做空")
        self.assertEqual((long["count"], long["wins"]), (5, 2)); self.assertAlmostEqual(long["net"], -1.0)
        self.assertEqual((short["count"], short["wins"]), (2, 1)); self.assertAlmostEqual(short["net"], -3.0)
        self.assertEqual([x["symbol"] for x in r["symbols"]], ["ETH", "DOGE", "SOL", "NVDA", "BTC"])
        eth = next(x for x in r["symbols"] if x["symbol"] == "ETH")
        self.assertEqual((eth["count"], eth["wins"]), (2, 0)); self.assertAlmostEqual(eth["net"], -19.0)
        reasons = {x["reason"]: x for x in r["reasons"]}
        self.assertEqual(reasons["止盈"]["count"], 2); self.assertAlmostEqual(reasons["止盈"]["net"], 16.0)
        self.assertEqual(reasons["跨资金费时点 · 费用待核"]["count"], 1)
        self.assertEqual([(d["date"], d["count"], round(d["net"], 2), d["longs"], d["shorts"]) for d in r["days"]],
                         [("2026-12-17", 6, -10.0, 4, 2), ("2026-12-18", 1, 6.0, 1, 0)])
        sens = {x["key"]: x["net"] for x in r["sensitivity"]}
        self.assertAlmostEqual(sens["all"], -4.0); self.assertAlmostEqual(sens["exclude_top3_losing_symbols"], 18.0)
        self.assertAlmostEqual(sens["exclude_liquidations"], -1.0); self.assertAlmostEqual(sens["best_day"], 6.0)
        self.assertEqual(sens, {"all": -4.0, "exclude_top3_losing_symbols": 18.0, "exclude_liquidations": -1.0, "best_day": 6.0})

    def test_longest_gap_spanning_trades_and_required_report_limits(self):
        r = sr.build_report(gap_db(self.dir), generated_at="2026-12-24T12:00:00+08:00")
        g = r["gaps"]; lg = g["longest"]
        self.assertEqual(g["heartbeat_gap_count"], 175)
        self.assertEqual([x["seconds"] for x in g["large_gaps"]], [7200.0])
        self.assertEqual((lg["seconds"], lg["hours"]), (7200.0, 2.0))
        self.assertEqual([x["id"] for x in lg["trades"]], [1, 2]); self.assertEqual(lg["strict_ids"], [1])
        self.assertAlmostEqual(lg["net"], -22.0); self.assertEqual(lg["liquidations"], [1])
        self.assertEqual(g["liquidations_at_large_gap_end"], [1]); self.assertAlmostEqual(lg["liquidations_net"], -14.0)
        md = sr.render_markdown(r)
        for needle in ("轮次与账本状态", "轮次起止（UTC / 北京时间）", "2026-12-17 13:06:45 → 2026-12-20 13:06:45 UTC",
                       "2026-12-17 21:06:45 → 2026-12-20 21:06:45 UTC+8", "MU", "SNDK", "7,200",
                       "无法还原断档期间的真实价格路径", "单轮 72h、后验、非前瞻", "不能证明策略长期有效",
                       "不能用一轮结果直接证明策略有效或无效", "手续费", "滑点", "强平说明",
                       "资金费未完整计提，模拟结果存在不确定性", "事后", "不能据此调参", "只读、离线、纯模拟"):
            self.assertIn(needle, md)
        self.assertNotIn("建议加杠杆", md); self.assertNotIn("建议追加杠杆", md)
        self.assertIn("强平说明", md); self.assertIn("最长断档（2.00h）", md)

    def test_zero_trades_paused_and_win_rate_boundaries(self):
        r = sr.build_report(make_db(self.dir, [], name="empty.sqlite3"))
        m = r["metrics"]
        self.assertEqual((r["trial"]["status"], m["priced"], m["net"]), ("running", 0, 0.0))
        for key in ("win_rate", "win_rate_pct", "profit_factor", "avg_win", "avg_loss", "payoff_ratio"):
            self.assertIsNone(m[key], key)
        self.assertEqual((m["balance"], m["equity"]), (1000.0, 1000.0))
        md = sr.render_markdown(r)
        self.assertIn("尚无交易记录", md); self.assertIn("—", md)
        paused = sr.build_report(make_db(self.dir, [], trial=dict(halted=1), name="paused.sqlite3"))
        self.assertEqual((paused["trial"]["status"], paused["trial"]["status_label"]), ("paused", "已暂停"))
        wins = sr.build_report(make_db(self.dir, [dict(net=1.0, fees=0.5), dict(net=2.0, fees=0.5)],
                                       [(T0, 1000.0), (END, 1003.0)], dict(heartbeat=END), name="wins.sqlite3"))["metrics"]
        self.assertEqual((wins["win_rate_pct"], wins["wins"], wins["losses"], wins["gross_loss"]), (100.0, 2, 0, 0.0))
        self.assertIsNone(wins["profit_factor"]); self.assertAlmostEqual(wins["avg_win"], 1.5)
        self.assertIsNone(wins["avg_loss"]); self.assertIsNone(wins["payoff_ratio"])
        losses = sr.build_report(make_db(self.dir, [dict(net=-1.0, fees=0.5), dict(net=-2.0, fees=0.5)],
                                         [(T0, 1000.0), (END, 997.0)], dict(heartbeat=END), name="losses.sqlite3"))["metrics"]
        self.assertEqual((losses["win_rate_pct"], losses["wins"], losses["losses"], losses["gross_profit"], losses["gross_loss"]), (0.0, 0, 2, 0.0, -3.0))
        self.assertEqual(losses["profit_factor"], 0.0); self.assertIsNone(losses["avg_win"])
        self.assertAlmostEqual(losses["avg_loss"], -1.5); self.assertIsNone(losses["payoff_ratio"])

    def test_missing_net_and_open_position_are_robust(self):
        path = make_db(self.dir, [
            dict(opened=T0 + 100, closed=T0 + 200, net=10.0, fees=1.0, reason="止盈"),
            dict(opened=T0 + 200, closed=T0 + 300, net=None, fees=0.5, reason="止损"),
            dict(opened=T0 + 300, closed=T0 + 400, net="bad", fees=0.5, reason="止损"),
            dict(opened=T0 + 150, closed=None, net=None, fees=0.2, margin=50.0, reason="止盈"),
        ], [(T0, 1000.0), (T0 + 500, 1014.5)], dict(peak=1015.0, max_dd=0.012), name="missing.sqlite3")
        r = sr.build_report(path); m = r["metrics"]
        self.assertEqual((m["trades"], m["closed"], m["priced"], m["missing_net"], m["open"]), (4, 3, 1, 2, 1))
        self.assertEqual(m["missing_net_ids"], [2, 3])
        self.assertAlmostEqual(m["net"], 10.0); self.assertAlmostEqual(m["fees"], 1.0)
        self.assertAlmostEqual(m["balance"], 1010.0); self.assertAlmostEqual(m["equity"], 1014.5)
        self.assertIn("curve", m["equity_source"]); self.assertAlmostEqual(m["return_pct"], 1.0)
        self.assertEqual((m["wins"], m["losses"]), (1, 0)); self.assertEqual(m["win_rate_pct"], 100.0)
        self.assertAlmostEqual(m["max_drawdown_pct"], 1.2); self.assertEqual(m["max_concurrent"], 2)
        self.assertEqual(r["trial"]["status"], "running")
        self.assertTrue(any("缺少有效 net" in w for w in r["warnings"]))
        self.assertTrue(any("未平仓" in w for w in r["warnings"]))
        md = sr.render_markdown(r)
        self.assertIn("缺失净值 2", md); self.assertIn("未平仓 1", md); self.assertIn("本轮账本告警", md)

    def test_missing_tables_empty_ledger_and_friendly_errors(self):
        missing = self.dir / "nope.sqlite3"
        with self.assertRaises(sr.ReportError) as cm:
            sr.build_report(missing)
        self.assertIn("不存在", str(cm.exception))
        only = self.dir / "only.sqlite3"
        con = sqlite3.connect(only); con.execute("CREATE TABLE other(x)"); con.commit(); con.close()
        with self.assertRaises(sr.ReportError) as cm:
            sr.build_report(only)
        self.assertIn("缺少数据表", str(cm.exception)); self.assertIn("trades", str(cm.exception))
        empty = make_db(self.dir, [], name="no_trial.sqlite3")
        con = sqlite3.connect(empty); con.execute("DELETE FROM trial"); con.commit(); con.close()
        with self.assertRaises(sr.ReportError) as cm:
            sr.build_report(empty)
        self.assertIn("账本为空", str(cm.exception))
        no_curve = make_db(self.dir, [], curve=[], name="no_curve.sqlite3")
        with self.assertRaises(sr.ReportError) as cm:
            sr.build_report(no_curve)
        self.assertIn("curve", str(cm.exception))
        proc = subprocess.run([sys.executable, "-m", "btc_event_bot.simulation_report", "--db", str(missing)],
                              cwd=str(ROOT), capture_output=True, text=True)
        self.assertEqual(proc.returncode, 2); self.assertIn("报告生成失败", proc.stderr)
        self.assertNotIn("Traceback", proc.stderr)

    def test_cli_json_markdown_output_and_stdout(self):
        db = metrics_db(self.dir)
        jout = self.dir / "out" / "report.json"
        proc = subprocess.run([sys.executable, "-m", "btc_event_bot.simulation_report", "--db", str(db), "--json", "--output", str(jout)],
                              cwd=str(ROOT), capture_output=True, text=True)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        data = json.loads(jout.read_text(encoding="utf-8"))
        self.assertAlmostEqual(data["metrics"]["net"], -4.0); self.assertEqual(data["trial"]["status"], "ended")
        self.assertEqual(data["gaps"]["heartbeat_gap_count"], 175); self.assertIn("已生成JSON", proc.stdout)
        mout = self.dir / "out" / "report.md"
        proc = subprocess.run([sys.executable, "-m", "btc_event_bot.simulation_report", "--db", str(db), "--output", str(mout)],
                              cwd=str(ROOT), capture_output=True, text=True)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        md = mout.read_text(encoding="utf-8")
        self.assertTrue(md.startswith("# OKX 72h 模拟账本审计报告"))
        self.assertIn("轮次起止（UTC / 北京时间）", md); self.assertIn("单轮 72h、后验、非前瞻", md)
        proc = subprocess.run([sys.executable, "-m", "btc_event_bot.simulation_report", "--db", str(db), "--json"],
                              cwd=str(ROOT), capture_output=True, text=True)
        self.assertEqual(proc.returncode, 0, proc.stderr); self.assertAlmostEqual(json.loads(proc.stdout)["metrics"]["fees"], 5.0)

    def test_source_ledger_is_not_modified_and_is_read_only(self):
        path = metrics_db(self.dir)
        before_hash = hashlib.sha256(path.read_bytes()).hexdigest()
        before_mtime = path.stat().st_mtime_ns
        report = sr.build_report(path); sr.render_markdown(report)
        self.assertEqual(sr.main(["--db", str(path), "--output", str(self.dir / "report.md")]), 0)
        self.assertEqual(hashlib.sha256(path.read_bytes()).hexdigest(), before_hash)
        self.assertEqual(path.stat().st_mtime_ns, before_mtime)
        self.assertEqual(report["ledger"]["sha256"], before_hash)
        self.assertEqual([p.name for p in path.parent.iterdir() if p.name.startswith(path.name + "-")], [])
        con = sr.open_readonly(path)
        try:
            with self.assertRaises(sqlite3.OperationalError):
                con.execute("INSERT INTO skips VALUES('X', 1, 'x')")
        finally:
            con.close()
        self.assertEqual(hashlib.sha256(path.read_bytes()).hexdigest(), before_hash)

    def test_default_path_falls_back_to_local_and_reads_spec_metadata(self):
        root = self.dir / "checkout"; live = self.dir / "live"
        live.mkdir(); (live / "btc-index.okx72.sqlite3").write_bytes(b"x")
        primary = root / "data" / "btc-index.sqlite3"
        with mock.patch.object(sr, "DEFAULT_INDEX_DB", primary), mock.patch.object(sr, "LOCAL", live):
            self.assertEqual(sr.default_db_path(), live / "btc-index.okx72.sqlite3")
            derived = primary.with_suffix(".okx72.sqlite3"); derived.parent.mkdir(parents=True); derived.write_bytes(b"y")
            self.assertEqual(sr.default_db_path(), derived)
        new = make_db(self.dir, extra=True, name="new.sqlite3",
                      trial=dict(spec="okx-conservative-2026-12-24", version=2, heartbeat=END))
        r = sr.build_report(new)
        self.assertEqual((r["trial"]["spec"], r["trial"]["version"]), ("okx-conservative-2026-12-24", 2))
        self.assertIn("okx-conservative-2026-12-24", sr.render_markdown(r))


if __name__ == "__main__":
    unittest.main()
