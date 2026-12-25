import hashlib
import json
import os
import shutil
import sqlite3
import subprocess
import tempfile
import unittest
from contextlib import closing
from decimal import Decimal
from pathlib import Path

from . import gate_mt_shadow as shadow
from .gate_twap import GateHistory, Quote, evaluate

T0 = 1800000000
FREEZE = T0 + 7200
GATE_JS = Path(__file__).with_name("dashboard_ui") / "gate.js"


def add_round(db, start, outcome=None, settled_at=None):
    db.execute("INSERT INTO rounds(start,target) VALUES(?,?)", (start, "100"))
    if outcome is not None:
        db.execute("UPDATE rounds SET official_outcome=?, settled_at=? WHERE start=?",
                   (outcome, settled_at, start))
    for offset, delta in ((5, 0.05), (65, -0.04)):
        twap = 100 + ((start // 300) % 7 - 3) * 0.07 + delta
        db.execute(
            "INSERT INTO quotes(start,at,twap,cost,up_payout,down_payout,source,up_available,down_available) "
            "VALUES(?,?,?,?,?,?,?,?,?)",
            (start, start + offset, str(round(twap, 4)), "5", "7", "12", "gate-preview", 1, 1),
        )


class ShadowTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        self.gate = self.tmp / "btc-index.gate.sqlite3"
        self.shadow = shadow.shadow_path_for(self.gate)
        GateHistory(self.gate)
        with closing(sqlite3.connect(self.gate)) as db:
            for i in range(20):
                start = T0 + i * 300
                outcome = "up" if i % 2 else "down"
                add_round(db, start, outcome, start + 305)
            add_round(db, T0 + 7500)
            add_round(db, T0 + 7800)
            db.commit()
        self.before = hashlib.sha256(self.gate.read_bytes()).hexdigest()
        self.stat = self.gate.stat().st_mtime_ns

    def test_freezes_before_new_rounds_and_fills_outcomes_later(self):
        out = shadow.record(self.shadow, self.gate, freeze=FREEZE, now=1000)
        self.assertEqual(out["inserted"], 4)
        report = shadow.report(self.shadow, self.gate, FREEZE)
        self.assertEqual(report["recorded_total"], 4)
        self.assertEqual(report["review_target"], shadow.REVIEW_ROUNDS)
        self.assertEqual(report["training_samples"], {"open": 20, "middle": 20})
        self.assertEqual(report["trained_through"],
                         {"open": T0 + 19 * 300 + 305, "middle": T0 + 19 * 300 + 305})
        for stage in ("open", "middle"):
            self.assertEqual(report["stages"][stage]["resolved"], 0)
            self.assertEqual(report["stages"][stage]["pending"], 2)
            self.assertEqual(report["stages"][stage]["quote_snapshots"], 2)
        with closing(sqlite3.connect(self.shadow)) as db:
            db.row_factory = sqlite3.Row
            first = db.execute("SELECT * FROM shadow WHERE stage='open' AND start=?",
                               (T0 + 7500,)).fetchone()
        self.assertIsNone(first[7])
        self.assertEqual(first["target"], "100")
        self.assertEqual(first["up_payout"], "7")
        self.assertEqual(first["down_payout"], "12")
        self.assertEqual(first["up_available"], 1)
        # A no-op refresh must not rewrite every existing row.
        noop = shadow.record(self.shadow, self.gate, freeze=FREEZE, now=1500)
        self.assertEqual((noop["inserted"], noop["updated"]), (0, 0))
        # A label arriving later updates outcome only; probabilities remain identical.
        with closing(sqlite3.connect(self.gate)) as db:
            db.execute("UPDATE rounds SET official_outcome='up', settled_at=? WHERE start=?",
                       (T0 + 7805, T0 + 7500))
            db.commit()
        out = shadow.record(self.shadow, self.gate, freeze=FREEZE, now=2000)
        self.assertEqual(out["inserted"], 0)
        report = shadow.report(self.shadow, self.gate, FREEZE)
        self.assertEqual(report["stages"]["open"]["resolved"], 1)
        self.assertEqual(report["stages"]["middle"]["resolved"], 1)
        self.assertEqual(report["stages"]["open"]["pending"], 1)
        with closing(sqlite3.connect(self.shadow)) as db:
            after = db.execute("SELECT * FROM shadow WHERE stage='open' AND start=?",
                               (T0 + 7500,)).fetchone()
            pending = db.execute("SELECT actual FROM shadow WHERE stage='open' AND start=?",
                                 (T0 + 7800,)).fetchone()
        self.assertEqual(after[4:7], first[4:7])
        self.assertEqual(after[7], "up")
        self.assertIsNone(pending[0])
        self.assertAlmostEqual(report["stages"]["open"]["market_twap_brier"],
                               (after[6] - 1) ** 2, places=5)

    def test_old_shadow_rows_get_quote_snapshots_backfilled(self):
        shadow.record(self.shadow, self.gate, freeze=FREEZE, now=1000)
        with closing(sqlite3.connect(self.shadow)) as db:
            db.execute("UPDATE shadow SET twap=NULL, up_payout=NULL, down_payout=NULL, up_available=NULL")
            db.commit()
        out = shadow.record(self.shadow, self.gate, freeze=FREEZE, now=2000)
        self.assertEqual((out["inserted"], out["updated"]), (0, 4))
        report = shadow.report(self.shadow, self.gate, FREEZE)
        self.assertEqual(report["stages"]["open"]["quote_snapshots"], 2)
        with closing(sqlite3.connect(self.shadow)) as db:
            row = db.execute("SELECT twap, up_payout, down_payout, up_available FROM shadow LIMIT 1").fetchone()
        self.assertTrue(all(value is not None for value in row))

    def test_no_future_labels_enter_frozen_training(self):
        result = shadow.load_or_create_meta(self.shadow, self.gate, FREEZE)
        self.assertEqual(result["freeze"], FREEZE)
        self.assertEqual(result["stages"]["open"]["training_samples"], 20)
        self.assertEqual(result["stages"]["middle"]["training_samples"], 20)
        self.assertLessEqual(result["stages"]["open"]["training_last_settled"], FREEZE)
        self.assertLessEqual(result["stages"]["middle"]["training_last_settled"], FREEZE)
        self.assertEqual(result["stages"]["open"]["training_last_settled"], T0 + 19 * 300 + 305)

    def test_freezes_are_not_mixed(self):
        shadow.load_or_create_meta(self.shadow, self.gate, FREEZE)
        with self.assertRaises(ValueError):
            shadow.load_or_create_meta(self.shadow, self.gate, FREEZE + 300)

    def test_gate_db_remains_read_only(self):
        shadow.record(self.shadow, self.gate, freeze=FREEZE, now=1000)
        shadow.report(self.shadow, self.gate, FREEZE)
        self.assertEqual(self.before, hashlib.sha256(self.gate.read_bytes()).hexdigest())
        self.assertEqual(self.stat, self.gate.stat().st_mtime_ns)

    def test_report_text_and_schema(self):
        shadow.record(self.shadow, self.gate, freeze=FREEZE, now=1000)
        text = shadow.render_text(shadow.report(self.shadow, self.gate, FREEZE))
        self.assertIn("只记录，不交易", text)
        self.assertIn("已记录 4 条", text)
        self.assertIn("报价快照", text)
        with closing(sqlite3.connect(self.shadow)) as db:
            cols = {r[1] for r in db.execute("PRAGMA table_info(shadow)")}
        self.assertTrue({"market", "original", "market_twap", "actual",
                         "up_payout", "down_payout", "up_available"} <= cols)


def _write_report(gate, cutoff=0.5, price_cap=0.6):
    """Insert a minimal saved Gate validation report (only cutoff/price_cap are read)."""
    payload = {"version": 6, "rounds": 3000, "stages": {
        stage: {"ready": True, "directions": {
            side: {"cutoff": cutoff, "price_cap": price_cap} for side in ("up", "down")}}
        for stage in ("open", "middle")}}
    with closing(sqlite3.connect(gate)) as db:
        db.execute("CREATE TABLE IF NOT EXISTS report (id INTEGER PRIMARY KEY CHECK (id = 1), payload TEXT NOT NULL)")
        db.execute("INSERT OR REPLACE INTO report VALUES(1,?)", (json.dumps(payload),))
        db.commit()


def _fill_shadow(path, n_open, n_middle, gate_db=None, *, actual_mode="alternate",
                 market=0.55, original=0.5, market_twap=0.6):
    """Create a shadow ledger with synthetic resolved rows (no model fitting needed)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    meta = {"gate_db": str(gate_db)} if gate_db is not None else {}
    with closing(shadow._connect_shadow(path)) as db:
        db.execute("INSERT OR REPLACE INTO meta(id,version,freeze,payload) VALUES(1,?,?,?)",
                   (shadow.VERSION, FREEZE, json.dumps(meta, ensure_ascii=False)))
        for stage, count in (("open", n_open), ("middle", n_middle)):
            for i in range(count):
                start = FREEZE + 300 * (i + 1)
                actual = "up" if actual_mode == "up" or i % 2 == 0 else "down"
                db.execute(
                    """INSERT INTO shadow(version,stage,start,at,market,original,market_twap,actual,
                                          settled_at,recorded_at,updated_at,target,twap,cost,up_payout,
                                          down_payout,up_available,down_available)
                       VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                    (shadow.VERSION, stage, start, start + (5 if stage == "open" else 65),
                     market, original, market_twap, actual, start + 305, 1000, 1000,
                     "100", "100.05", "5", "12", "8", 1, 1))
        db.commit()


def _node_binary():
    candidates = [os.environ.get("NODE_BIN"), shutil.which("node"),
                  "/Applications/DeepSeek Harness.app/Contents/Resources/runtime/primary-runtime/"
                  "dependencies/node/bin/node", "/opt/homebrew/bin/node", "/usr/local/bin/node"]
    for candidate in candidates:
        if candidate and Path(candidate).is_file() and os.access(candidate, os.X_OK):
            return candidate
    return None


JS_HARNESS = r"""
const fs = require("fs");
const vm = require("vm");
const source = fs.readFileSync(process.argv[2], "utf8");

function makeElement() {
  return {textContent: "", hidden: false, value: "", disabled: false, max: 0, className: "", children: [],
          addEventListener() {}, append(...nodes) { this.children.push(...nodes); },
          replaceChildren(...nodes) { this.children = nodes; }};
}

async function run(scenario) {
  const elements = new Map();
  const get = id => { if (!elements.has(id)) elements.set(id, makeElement()); return elements.get(id); };
  get("gate-review-stage").value = "open";
  const document = {getElementById: get, createElement: () => makeElement()};
  const fetch = async url => {
    if (String(url).startsWith("/api/gate/mt-shadow")) return {ok: true, json: async () => scenario.shadow};
    return {ok: true, json: async () => scenario.review};
  };
  const sandbox = {document, fetch, setInterval: () => 0, clearInterval: () => 0,
                   AbortSignal: {timeout: () => undefined}, URLSearchParams, Intl, console, Promise,
                   setTimeout, clearTimeout};
  vm.runInNewContext(source, sandbox, {filename: "gate.js"});
  await new Promise(resolve => setTimeout(resolve, 25));
  const snapshot = {};
  for (const id of ["gate-shadow-status", "gate-shadow-open-count", "gate-shadow-middle-count",
                    "gate-shadow-open-note", "gate-shadow-middle-note", "gate-shadow-open-progress",
                    "gate-shadow-middle-progress", "gate-review-summary"]) {
    const el = get(id);
    snapshot[id] = id.endsWith("progress") ? {max: el.max, value: el.value} : el.textContent;
  }
  return snapshot;
}

(async () => {
  const input = JSON.parse(fs.readFileSync(process.argv[3], "utf8"));
  const out = [];
  for (const scenario of input) out.push(await run(scenario));
  process.stdout.write(JSON.stringify(out));
})().catch(err => { console.error(err); process.exit(1); });
"""


def _shadow_payload(open_resolved, middle_resolved, *, next_target, evaluated_at=100):
    reached = next_target is None
    return {
        "freeze": FREEZE, "review_target": 100, "next_target": next_target,
        "next_review_at": next_target, "evaluated_at": evaluated_at,
        "checkpoint_reached": reached,
        "milestones": [{"rounds": 100, "reached": True},
                       {"rounds": 300, "reached": reached}],
        "stages": {
            "open": {"recorded": max(open_resolved, 300), "resolved": open_resolved,
                     "pending": max(0, 300 - open_resolved),
                     "market_brier": 0.241966, "market_twap_brier": 0.241425,
                     "delta_brier_vs_market": -0.000541, "paired_z_vs_market": -1.39,
                     "brier_significant": False, "brier_better": True},
            "middle": {"recorded": max(middle_resolved, 300), "resolved": middle_resolved,
                       "pending": max(0, 300 - middle_resolved),
                       "market_brier": 0.194535, "market_twap_brier": 0.194962,
                       "delta_brier_vs_market": 0.000427, "paired_z_vs_market": 0.67,
                       "brier_significant": False, "brier_better": False}},
        "entry_evaluation": {"available": True, "qualified_directions": [], "result": "not_passed"},
        "result": "not_passed",
        "verdict": "不显著/不通过：固定入场门槛未满足；Brier 未显著优于盘口；未到 300 检查点，非最终复核",
    }


def _review_payload(*, cached=False):
    return {"stage": "open", "page": 1, "pages": 1, "ready": True, "cached": cached, "rows": [],
            "totals": {"model": {"hits": 8, "samples": 10}, "market": {"hits": 7, "samples": 10}},
            "comparison": {}, "opening": None, "regimes": None, "congestion": None, "error": None}


class ShadowProgressTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        self.gate = self.tmp / "btc-index.gate.sqlite3"
        self.shadow = shadow.shadow_path_for(self.gate)
        GateHistory(self.gate)
        with closing(sqlite3.connect(self.gate)) as db:
            for i in range(20):
                start = T0 + i * 300
                add_round(db, start, "up" if i % 2 else "down", start + 305)
            for i in range(8):
                start = T0 + 7500 + i * 300
                add_round(db, start, "up" if i % 2 == 0 else "down", start + 305)
            db.commit()
        shadow.record(self.shadow, self.gate, freeze=FREEZE, now=1000)

    def test_milestone_progress_boundaries(self):
        times = {"open": [T0 + i for i in range(400)], "middle": [T0 + i for i in range(400)]}
        milestones, evaluated, next_review = shadow._milestone_progress({"open": 99, "middle": 100}, times)
        self.assertEqual((evaluated, next_review), (0, 100))
        self.assertFalse(milestones[0]["reached"])
        self.assertEqual(milestones[0]["remaining"], {"open": 1, "middle": 0})
        milestones, evaluated, next_review = shadow._milestone_progress({"open": 100, "middle": 100}, times)
        self.assertEqual((evaluated, next_review), (100, 300))
        self.assertTrue(milestones[0]["reached"])
        self.assertEqual(milestones[0]["reached_at"], T0 + 99)
        self.assertFalse(milestones[1]["reached"])
        self.assertEqual(milestones[1]["remaining"], {"open": 200, "middle": 200})
        milestones, evaluated, next_review = shadow._milestone_progress({"open": 299, "middle": 300}, times)
        self.assertEqual((evaluated, next_review), (100, 300))
        self.assertEqual(milestones[1]["remaining"], {"open": 1, "middle": 0})
        milestones, evaluated, next_review = shadow._milestone_progress({"open": 300, "middle": 301}, times)
        self.assertEqual((evaluated, next_review), (300, None))
        self.assertTrue(all(item["reached"] for item in milestones))
        self.assertEqual(milestones[1]["reached_at"], T0 + 299)

    def test_report_progress_before_and_at_checkpoint(self):
        before = self.tmp / "before.mt-shadow.sqlite3"
        _fill_shadow(before, 298, 299, gate_db=self.tmp / "no-gate.sqlite3")
        result = shadow.report(before, self.tmp / "no-gate.sqlite3", FREEZE)
        self.assertEqual(result["review_target"], 100)
        self.assertEqual(result["next_target"], 300)
        self.assertEqual(result["next_review_at"], 300)
        self.assertEqual(result["evaluated_at"], 100)
        self.assertFalse(result["checkpoint_reached"])
        self.assertEqual(result["milestones"][0]["reached"], True)
        self.assertEqual(result["milestones"][1]["reached"], False)
        self.assertEqual(result["milestones"][1]["remaining"], {"open": 2, "middle": 1})
        self.assertEqual(result["stages"]["open"]["resolved"], 298)
        self.assertEqual(result["stages"]["middle"]["resolved"], 299)

        at = self.tmp / "at.mt-shadow.sqlite3"
        _fill_shadow(at, 300, 301, gate_db=self.tmp / "no-gate.sqlite3")
        result = shadow.report(at, self.tmp / "no-gate.sqlite3", FREEZE)
        self.assertIsNone(result["next_target"])
        self.assertIsNone(result["next_review_at"])
        self.assertEqual(result["evaluated_at"], 300)
        self.assertTrue(result["checkpoint_reached"])
        self.assertTrue(result["milestones"][1]["reached"])
        self.assertEqual(result["milestones"][1]["remaining"], {"open": 0, "middle": 0})
        self.assertIsNotNone(result["milestones"][1]["reached_at"])
        self.assertEqual(result["data_through"], FREEZE + 300 * 301 + 305)

    def test_shadow_quote_parsing(self):
        with closing(sqlite3.connect(self.shadow)) as db:
            db.row_factory = sqlite3.Row
            row = dict(db.execute("SELECT * FROM shadow WHERE stage='open' ORDER BY start LIMIT 1").fetchone())
        quote = shadow._shadow_quote(row)
        self.assertIsInstance(quote, Quote)
        self.assertEqual((quote.start, quote.at, quote.source), (row["start"], row["at"], "shadow"))
        self.assertEqual(quote.target, Decimal(row["target"]))
        self.assertAlmostEqual(quote.market_up, row["market"], places=9)
        self.assertTrue(quote.up_available and quote.down_available)
        for field in ("target", "twap", "cost", "up_payout", "down_payout", "up_available"):
            broken = dict(row)
            broken[field] = None
            self.assertIsNone(shadow._shadow_quote(broken), field)
        for field, value in (("target", "not-a-number"), ("cost", "0"), ("up_payout", "-1")):
            broken = dict(row)
            broken[field] = value
            self.assertIsNone(shadow._shadow_quote(broken), field)

    def test_entry_evaluation_matches_direct_evaluate_and_has_no_qualified(self):
        _write_report(self.gate)
        result = shadow.report(self.shadow, self.gate, FREEZE)
        entry = result["entry_evaluation"]
        self.assertTrue(entry["available"])
        self.assertEqual(entry["gate_report"], {"version": 6, "rounds": 3000})
        self.assertEqual(set(entry["stages"]), {"open", "middle"})
        self.assertEqual(entry["stages"]["open"]["samples"], 8)
        self.assertEqual(entry["stages"]["middle"]["samples"], 8)
        self.assertEqual(entry["stages"]["open"]["rules"]["up"], {"cutoff": 0.5, "price_cap": 0.6})
        self.assertEqual(set(entry["stages"]["open"]["models"]), set(shadow.ENTRY_MODELS))
        with closing(sqlite3.connect(self.shadow)) as db:
            db.row_factory = sqlite3.Row
            resolved = [dict(r) for r in db.execute(
                "SELECT * FROM shadow WHERE stage='open' AND actual IN ('up','down') ORDER BY start")]
        rules = entry["stages"]["open"]["rules"]
        for model in shadow.ENTRY_MODELS:
            scores = [(shadow._shadow_quote(row), row[model], row["actual"]) for row in resolved]
            for side in ("up", "down"):
                expected = evaluate(scores, side, rules[side]["cutoff"], rules[side]["price_cap"])
                got = entry["stages"]["open"]["models"][model][side]
                self.assertEqual(got["samples"], expected["samples"])
                self.assertEqual(got["hits"], expected["hits"])
                self.assertEqual(got["qualified"], expected["qualified"])
                self.assertAlmostEqual(got["net_usdt"], expected["net_usdt"], places=6)
                if expected["accuracy"] is None:
                    self.assertIsNone(got["accuracy"])
                    self.assertIsNone(got["lower"])
                else:
                    self.assertAlmostEqual(got["accuracy"], expected["accuracy"], places=6)
                    self.assertAlmostEqual(got["lower"], expected["lower"], places=6)
        self.assertEqual(entry["qualified_directions"], [])
        self.assertEqual(entry["result"], "not_passed")
        self.assertIn("不通过", entry["verdict"])
        self.assertEqual(result["result"], "not_passed")
        self.assertIn("不通过", result["verdict"])
        self.assertFalse(result["stages"]["open"]["brier_significant"])
        self.assertFalse(result["stages"]["middle"]["brier_significant"])

    def test_entry_evaluation_default_gate_db_from_meta(self):
        _write_report(self.gate)
        # The dashboard route calls report(path) without a gate_db; meta records it.
        result = shadow.report(self.shadow)
        self.assertTrue(result["entry_evaluation"]["available"])
        self.assertEqual(result["entry_evaluation"]["qualified_directions"], [])
        self.assertEqual(result["result"], "not_passed")

    def test_entry_evaluation_degrades_without_report_or_quotes(self):
        result = shadow.report(self.shadow, self.gate, FREEZE)
        entry = result["entry_evaluation"]
        self.assertFalse(entry["available"])
        self.assertIn("report", entry["reason"])
        self.assertEqual(entry["qualified_directions"], [])
        self.assertEqual(entry["result"], "not_evaluable")
        self.assertEqual(result["result"], "not_evaluable")
        self.assertIn("不可评估", result["verdict"])

        missing = shadow.report(self.shadow, self.tmp / "absent.sqlite3", FREEZE)
        self.assertFalse(missing["entry_evaluation"]["available"])
        self.assertEqual(missing["result"], "not_evaluable")

        _write_report(self.gate)
        with closing(sqlite3.connect(self.shadow)) as db:
            db.execute("UPDATE shadow SET target=NULL, twap=NULL, cost=NULL, up_payout=NULL, down_payout=NULL, "
                       "up_available=NULL, down_available=NULL")
            db.commit()
        cleared = shadow.report(self.shadow, self.gate, FREEZE)
        self.assertFalse(cleared["entry_evaluation"]["available"])
        self.assertIn("报价", cleared["entry_evaluation"]["reason"])
        self.assertEqual(cleared["entry_evaluation"]["qualified_directions"], [])
        self.assertEqual(cleared["result"], "not_evaluable")

    def test_entry_evaluation_respects_fixed_qualification_gate(self):
        gate = self.tmp / "tiny.sqlite3"
        _write_report(gate)
        below = self.tmp / "below.mt-shadow.sqlite3"
        _fill_shadow(below, 39, 39, gate_db=gate, actual_mode="up", market=0.4, original=0.5, market_twap=0.9)
        result = shadow.report(below, gate, FREEZE)
        entry = result["entry_evaluation"]
        self.assertEqual(entry["stages"]["open"]["models"]["market_twap"]["up"]["samples"], 39)
        self.assertEqual(entry["qualified_directions"], [])
        self.assertEqual(entry["result"], "not_passed")
        self.assertEqual(result["result"], "not_passed")

        at = self.tmp / "at-gate.mt-shadow.sqlite3"
        _fill_shadow(at, 45, 45, gate_db=gate, actual_mode="up", market=0.4, original=0.5, market_twap=0.9)
        result = shadow.report(at, gate, FREEZE)
        entry = result["entry_evaluation"]
        self.assertEqual(entry["stages"]["open"]["models"]["market_twap"]["up"]["samples"], 45)
        self.assertEqual(entry["qualified_directions"], ["open/up", "middle/up"])
        self.assertEqual(entry["result"], "passed")
        self.assertEqual(result["result"], "passed")
        # Early gate qualification must not claim a final checkpoint pass.
        self.assertIn("未到 300 检查点", result["verdict"])
        self.assertIn("Brier 未显著优于盘口", result["verdict"])

    def test_baseline_model_qualification_does_not_advance_shadow_verdict(self):
        gate = self.tmp / "baseline-only.sqlite3"
        _write_report(gate)
        path = self.tmp / "baseline-only.mt-shadow.sqlite3"
        _fill_shadow(path, 45, 45, gate_db=gate, actual_mode="up",
                     market=0.4, original=0.9, market_twap=0.4)
        entry = shadow.report(path, gate, FREEZE)["entry_evaluation"]
        self.assertTrue(entry["stages"]["open"]["models"]["original"]["up"]["qualified"])
        self.assertFalse(entry["stages"]["open"]["models"]["market_twap"]["up"]["qualified"])
        self.assertEqual(entry["qualified_directions"], [])
        self.assertEqual(entry["result"], "not_passed")

    def test_report_and_entry_evaluation_are_read_only(self):
        _write_report(self.gate)
        gate_hash = hashlib.sha256(self.gate.read_bytes()).hexdigest()
        gate_stat = self.gate.stat().st_mtime_ns
        shadow_hash = hashlib.sha256(self.shadow.read_bytes()).hexdigest()
        shadow_stat = self.shadow.stat().st_mtime_ns
        first = shadow.report(self.shadow, self.gate, FREEZE)
        second = shadow.report(self.shadow, self.gate, FREEZE)
        self.assertTrue(first["entry_evaluation"]["available"])
        self.assertEqual(first["entry_evaluation"], second["entry_evaluation"])
        self.assertEqual(gate_hash, hashlib.sha256(self.gate.read_bytes()).hexdigest())
        self.assertEqual(gate_stat, self.gate.stat().st_mtime_ns)
        self.assertEqual(shadow_hash, hashlib.sha256(self.shadow.read_bytes()).hexdigest())
        self.assertEqual(shadow_stat, self.shadow.stat().st_mtime_ns)

    def test_text_renders_progress_and_entry_verdict(self):
        _write_report(self.gate)
        passed_initial = self.tmp / "initial.mt-shadow.sqlite3"
        _fill_shadow(passed_initial, 100, 100, gate_db=self.gate)
        text = shadow.render_text(shadow.report(passed_initial, self.gate, FREEZE))
        self.assertIn("初始 100 观察窗已过；下一检查点 300", text)
        self.assertIn("不显著", text)
        self.assertIn("含费入场 market_twap", text)
        self.assertIn("含费入场结果: not_passed", text)
        self.assertIn("不通过", text)

    def test_gate_js_syntax(self):
        node = _node_binary()
        if not node:
            self.skipTest("未找到 node，跳过 gate.js 语法检查")
        checked = subprocess.run([node, "--check", str(GATE_JS)], capture_output=True, text=True, timeout=30)
        self.assertEqual(checked.returncode, 0, checked.stderr)

    def test_gate_js_progress_and_cached_semantics(self):
        node = _node_binary()
        if not node:
            self.skipTest("未找到 node，跳过 gate.js 行为测试")
        scenarios = [
            {"shadow": _shadow_payload(298, 299, next_target=300), "review": _review_payload()},
            {"shadow": _shadow_payload(350, 299, next_target=300), "review": _review_payload()},
            {"shadow": dict(_shadow_payload(300, 301, next_target=None, evaluated_at=300),
                            verdict="不显著/不通过：固定入场门槛未满足；Brier 未显著优于盘口；已到达 300 检查点（自动评估，等待人工复核）"),
             "review": _review_payload(cached=True)},
            {"shadow": _shadow_payload(50, 60, next_target=100, evaluated_at=0), "review": _review_payload()},
        ]
        harness = self.tmp / "js_harness.js"
        data = self.tmp / "js_scenarios.json"
        harness.write_text(JS_HARNESS)
        data.write_text(json.dumps(scenarios, ensure_ascii=False))
        run = subprocess.run([node, str(harness), str(GATE_JS), str(data)],
                             capture_output=True, text=True, timeout=60)
        self.assertEqual(run.returncode, 0, run.stderr)
        snapshots = json.loads(run.stdout)

        before = snapshots[0]
        self.assertEqual(before["gate-shadow-open-progress"], {"max": 300, "value": 298})
        self.assertEqual(before["gate-shadow-middle-progress"], {"max": 300, "value": 299})
        self.assertEqual(before["gate-shadow-open-count"], "298 / 300")
        self.assertEqual(before["gate-shadow-middle-count"], "299 / 300")
        self.assertNotIn("298 / 100", before["gate-shadow-open-count"])
        self.assertIn("初始 100 已过，下一检查点 300", before["gate-shadow-status"])
        self.assertIn("已结算 开盘首分钟 298/300、盘中 299/300", before["gate-shadow-status"])
        self.assertIn("含费入场：0 个方向合格", before["gate-shadow-status"])
        self.assertIn("不通过", before["gate-shadow-status"])
        self.assertNotIn("已通过", before["gate-shadow-status"])
        self.assertIn("z -1.39，不显著", before["gate-shadow-open-note"])
        self.assertIn("z +0.67，不显著", before["gate-shadow-middle-note"])

        over = snapshots[1]
        self.assertEqual(over["gate-shadow-open-progress"], {"max": 300, "value": 300})
        self.assertEqual(over["gate-shadow-middle-progress"], {"max": 300, "value": 299})
        self.assertEqual(over["gate-shadow-open-count"], "300 / 300（已结算 350）")
        self.assertEqual(over["gate-shadow-middle-count"], "299 / 300")
        self.assertNotIn("350/300", over["gate-shadow-status"])
        self.assertNotIn("350 / 300", over["gate-shadow-open-count"])
        self.assertIn("开盘首分钟 300/300、盘中 299/300", over["gate-shadow-status"])

        reached = snapshots[2]
        self.assertEqual(reached["gate-shadow-open-progress"], {"max": 300, "value": 300})
        self.assertEqual(reached["gate-shadow-middle-count"], "300 / 300（已结算 301）")
        self.assertIn("初始 100 已过，已到达 300 检查点", reached["gate-shadow-status"])
        self.assertIn("不自动判定通过", reached["gate-shadow-status"])
        self.assertIn("不通过", reached["gate-shadow-status"])
        self.assertNotIn("下一检查点", reached["gate-shadow-status"])
        self.assertEqual(reached["gate-shadow-open-progress"]["value"], reached["gate-shadow-open-progress"]["max"])
        self.assertIn("显示上次复盘快照，后台刷新中…", reached["gate-review-summary"])

        early = snapshots[3]
        self.assertEqual(early["gate-shadow-open-progress"], {"max": 100, "value": 50})
        self.assertEqual(early["gate-shadow-open-count"], "50 / 100")
        self.assertIn("初始 100 尚未完成，下一检查点 100", early["gate-shadow-status"])
        self.assertNotIn("298 / 100", early["gate-shadow-status"])


if __name__ == "__main__":
    unittest.main()
