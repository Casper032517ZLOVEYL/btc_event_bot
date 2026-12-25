"""Forward-only shadow tracker for the frozen Gate ``market_twap`` challenger.

Research-only: reads Gate quotes read-only, trains the two stage models once on
labels settled by ``FREEZE_AT`` and records probabilities for rounds starting
after the freeze.  Refreshes only fill official outcomes; probabilities are
never rewritten.  No network, credentials, orders or wallet writes are used.

Progress model: checkpoints count *resolved shadow rounds per stage*,
``REVIEW_MILESTONES = (100, 300)`` (initial 100-round window, then 300).  They
are research review points, not launch thresholds: the fixed per-direction
>=40 fills / 60% lower-bound gates still apply.  ``report()`` exposes
``review_target`` (initial 100, for existing callers), ``next_target`` /
``next_review_at`` (next unreached checkpoint, None once all reached),
``evaluated_at`` (highest checkpoint reached by all stages), ``milestones``
and ``data_through`` (latest settlement time).  All are sample counts.

``entry_evaluation`` replays the *current fixed* entry rules (per-direction
``cutoff`` / ``price_cap`` from the Gate DB report row) on shadow quote
snapshots via ``gate_twap.evaluate()`` for market_twap / market / original
over the same resolved rounds; it never edits rules or data and degrades
gracefully when the report row or quotes are unavailable.
"""

from __future__ import annotations

import argparse
import json
import math
import sqlite3
import time
from contextlib import closing
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from pathlib import Path
from statistics import stdev

from .gate_model import fit_model, model_probability
from .gate_twap import (MIN_EDGE, MODEL_VERSION, QUOTE_ROWS, Quote, evaluate,
                        stage_examples, stage_samples, stored)
from .signals import DIRECTIONS, MIN_SAMPLES, TARGET
from .storage import DEFAULT_GATE_DB

VERSION = "twap-market-shadow-v1"
# The independent review snapshot; only rounds starting strictly after this are
# eligible.  This value is frozen before any forward result is inspected.
FREEZE_AT = 1798086300  # 2026-12-24 12:25:00 +08:00
# Review checkpoints in resolved rounds per stage.  They are NOT launch
# thresholds; the existing per-direction >=40 fills / 60% lower-bound gates
# still apply.  The initial 100-round window has passed; 300 is next.
REVIEW_ROUNDS = 100
REVIEW_MILESTONES = (100, 300)
MILESTONE_LABELS = {100: "初始观察窗", 300: "第二检查点"}
ENTRY_MODELS = ("market_twap", "market", "original")
Z_95 = 1.96
LOCAL = timezone(timedelta(hours=8))
STAGES = ("open", "middle")

TRAIN_SQL = QUOTE_ROWS + """
 WHERE (rounds.official_outcome IS NOT NULL OR rounds.settlement IS NOT NULL)
   AND rounds.settled_at IS NOT NULL AND rounds.settled_at <= ?
 ORDER BY quotes.start, quotes.at
"""
NEW_SQL = QUOTE_ROWS + " WHERE quotes.start > ? ORDER BY quotes.start, quotes.at"

SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (
    id INTEGER PRIMARY KEY CHECK (id=1),
    version TEXT NOT NULL,
    freeze INTEGER NOT NULL,
    payload TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS shadow (
    version TEXT NOT NULL,
    stage TEXT NOT NULL CHECK (stage IN ('open','middle')),
    start INTEGER NOT NULL,
    at INTEGER NOT NULL,
    market REAL NOT NULL,
    original REAL NOT NULL,
    market_twap REAL NOT NULL,
    actual TEXT,
    settled_at INTEGER,
    recorded_at INTEGER NOT NULL,
    updated_at INTEGER NOT NULL,
    target TEXT,
    twap TEXT,
    cost TEXT,
    up_payout TEXT,
    down_payout TEXT,
    up_available INTEGER,
    down_available INTEGER,
    PRIMARY KEY (version, stage, start)
);
"""

QUOTE_COLUMNS = ("target", "twap", "cost", "up_payout", "down_payout", "up_available", "down_available")


def _dt(ts):
    return datetime.fromtimestamp(ts, LOCAL).isoformat() if ts is not None else None


def gate_readonly(path):
    path = Path(path).expanduser().resolve()
    db = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=10)
    db.row_factory = sqlite3.Row
    db.execute("PRAGMA query_only=ON")
    return db


def shadow_path_for(gate_db=None):
    path = Path(gate_db or DEFAULT_GATE_DB).expanduser()
    return path.with_name(path.stem + ".mt-shadow.sqlite3")


def _brier(probabilities, outcomes):
    return sum((p - y) ** 2 for p, y in zip(probabilities, outcomes)) / len(probabilities)


def _log_loss(probabilities, outcomes):
    return -sum(y * math.log(max(p, 1e-9)) + (1 - y) * math.log(max(1 - p, 1e-9))
                for p, y in zip(probabilities, outcomes)) / len(probabilities)


def _fit_stage_models(gate_path, freeze):
    """Fit market_twap and the original baseline using only labels known at the freeze."""
    with closing(gate_readonly(gate_path)) as db:
        rows = db.execute(TRAIN_SQL, (freeze,)).fetchall()
    samples = stage_samples(rows)
    result = {}
    for stage in STAGES:
        examples = stage_examples(samples[stage])
        if len(examples) < 2 or len({e.outcome for e in examples}) < 2:
            raise ValueError(f"{stage} 阶段冻结前没有足够的双向已结算样本")
        result[stage] = {
            "market_twap": list(fit_model("market_twap", examples)),
            "original": list(fit_model("original", examples)),
            "training_samples": len(examples),
            "training_last_settled": max(s.settled_at for s in samples[stage]),
        }
    return result


def _connect_shadow(path):
    path = Path(path).expanduser()
    path.parent.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(path, timeout=10)
    db.row_factory = sqlite3.Row
    db.executescript(SCHEMA)
    columns = {row[1] for row in db.execute("PRAGMA table_info(shadow)")}
    for name in QUOTE_COLUMNS:
        if name not in columns:
            db.execute(f"ALTER TABLE shadow ADD COLUMN {name} {'INTEGER' if name.endswith('_available') else 'TEXT'}")
    db.commit()
    return db


def _quote_values(quote):
    return {
        "target": stored(quote.target), "twap": stored(quote.twap), "cost": stored(quote.cost),
        "up_payout": stored(quote.up_payout), "down_payout": stored(quote.down_payout),
        "up_available": int(quote.up_available), "down_available": int(quote.down_available),
    }


def _shadow_quote(row):
    """Rebuild a gate_twap.Quote from a shadow row's saved quote snapshot."""
    fields = ("target", "twap", "cost", "up_payout", "down_payout")
    if any(row.get(name) in (None, "") for name in fields):
        return None
    if row.get("up_available") is None or row.get("down_available") is None:
        return None
    try:
        values = [Decimal(str(row[name])) for name in fields]
        if any(not value.is_finite() or value <= 0 for value in values):
            return None
        return Quote(int(row["start"]), int(row["at"]), *values, "shadow",
                     bool(row["up_available"]), bool(row["down_available"]))
    except (InvalidOperation, ValueError, TypeError):
        return None


def _milestone_progress(resolved_counts, settled_times):
    """Return ``(milestones, evaluated_at, next_review_at)`` from resolved counts.

    A checkpoint is reached only when every stage has reached it.  The values
    are per-stage resolved-round counts, not wall-clock timestamps.
    """
    milestones = []
    evaluated_at, next_review_at = 0, None
    for rounds in REVIEW_MILESTONES:
        remaining, reached_times, reached = {}, [], True
        for stage in STAGES:
            count = int(resolved_counts.get(stage, 0))
            remaining[stage] = max(0, rounds - count)
            if count < rounds:
                reached = False
            times = sorted(t for t in (settled_times.get(stage) or []) if t is not None)
            if len(times) >= rounds:
                reached_times.append(times[rounds - 1])
        milestones.append({
            "rounds": rounds, "label": MILESTONE_LABELS.get(rounds, f"{rounds} 轮检查点"),
            "reached": reached, "reached_at": max(reached_times) if reached and reached_times else None,
            "resolved": {stage: int(resolved_counts.get(stage, 0)) for stage in STAGES},
            "remaining": remaining,
        })
        if reached:
            evaluated_at = rounds
        elif next_review_at is None:
            next_review_at = rounds
    return milestones, evaluated_at, next_review_at


def _saved_gate_report(gate_db):
    """Return ``(payload, error)`` from the Gate DB's saved validation report (read-only)."""
    path = Path(gate_db).expanduser() if gate_db is not None else None
    if path is None or not path.is_file():
        return None, "Gate 数据库不可用，无法读当前入场规则"
    try:
        with closing(gate_readonly(path)) as db:
            row = db.execute("SELECT payload FROM report WHERE id=1").fetchone()
    except sqlite3.Error:
        return None, "Gate report 表不可读（尚未生成验证报告）"
    if row is None:
        return None, "Gate report 表为空（尚未生成验证报告）"
    try:
        payload = json.loads(row["payload"])
    except (TypeError, ValueError):
        return None, "Gate report 内容无法解析"
    if not isinstance(payload, dict) or payload.get("version") != MODEL_VERSION:
        version = payload.get("version") if isinstance(payload, dict) else None
        return None, f"Gate report 版本不匹配（{version} ≠ {MODEL_VERSION}）"
    return payload, None


def _entry_unavailable(reason):
    return {
        "available": False, "reason": reason,
        "gates": {"min_direction_samples": MIN_SAMPLES, "min_lower": TARGET, "min_edge": MIN_EDGE},
        "gate_report": None, "stages": {}, "unavailable_stages": {},
        "qualified_directions": [], "result": "not_evaluable", "verdict": f"不可评估：{reason}",
        "note": "含费入场使用影子账本保存的每轮首条报价与深度标记，按 Gate report 表当前每方向 cutoff/price_cap "
                "调用 gate_twap.evaluate()；只读，不改规则。",
    }


def _entry_evaluation(gate_db, resolved):
    """Replay current fixed Gate entry rules on shadow quote snapshots (read-only).

    All three models use the same aligned resolved rounds and the same per-side
    cutoff/price_cap taken from the Gate DB report row via ``gate_twap.evaluate()``.
    """
    payload, reason = _saved_gate_report(gate_db)
    if payload is None:
        return _entry_unavailable(reason)
    out = {"available": False, "reason": None,
           "gates": {"min_direction_samples": MIN_SAMPLES, "min_lower": TARGET, "min_edge": MIN_EDGE},
           "gate_report": {"version": payload.get("version"), "rounds": payload.get("rounds")},
           "stages": {}, "unavailable_stages": {}, "qualified_directions": [],
           "result": "not_evaluable", "verdict": "不可评估",
           "note": "含费入场使用影子账本保存的每轮首条报价与深度标记，按 Gate report 表当前每方向 "
                   "cutoff/price_cap 调用 gate_twap.evaluate()；只读，不改规则。"}
    stage_reports = payload.get("stages") if isinstance(payload.get("stages"), dict) else {}
    for stage in STAGES:
        report = stage_reports.get(stage)
        if not isinstance(report, dict) or not report.get("ready"):
            out["unavailable_stages"][stage] = "Gate report 中该阶段尚未就绪"
            continue
        directions = report.get("directions") if isinstance(report.get("directions"), dict) else {}
        rules = {}
        for side in DIRECTIONS:
            rule = directions.get(side) if isinstance(directions.get(side), dict) else {}
            cutoff, cap = rule.get("cutoff"), rule.get("price_cap")
            if any(isinstance(v, bool) or not isinstance(v, (int, float)) for v in (cutoff, cap)):
                rules = None
                break
            rules[side] = {"cutoff": float(cutoff), "price_cap": float(cap)}
        if rules is None:
            out["unavailable_stages"][stage] = "Gate report 缺少该阶段每方向 cutoff/price_cap"
            continue
        aligned = []
        for row in resolved.get(stage, []):
            quote = _shadow_quote(row)
            probabilities = [row.get(model) for model in ENTRY_MODELS]
            if quote is None or any(isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(v)
                                    for v in probabilities):
                continue
            aligned.append((row, quote))
        if not aligned:
            out["unavailable_stages"][stage] = "影子账本没有可重建报价的已结算样本"
            continue
        entry = {"samples": len(aligned), "rules": rules, "models": {}}
        for model in ENTRY_MODELS:
            scores = [(quote, float(row[model]), row["actual"]) for row, quote in aligned]
            models = {}
            for side in DIRECTIONS:
                stats = evaluate(scores, side, rules[side]["cutoff"], rules[side]["price_cap"])
                models[side] = {"samples": int(stats["samples"]), "hits": int(stats["hits"]),
                                "accuracy": None if stats["accuracy"] is None else round(stats["accuracy"], 6),
                                "lower": None if stats["lower"] is None else round(stats["lower"], 6),
                                "net_usdt": round(float(stats["net_usdt"]), 6),
                                "qualified": bool(stats["qualified"]),
                                "cutoff": rules[side]["cutoff"], "price_cap": rules[side]["price_cap"]}
                # Only the shadow challenger itself can advance the verdict;
                # baseline models are shown for comparison, not as a substitute.
                if model == "market_twap" and stats["qualified"]:
                    out["qualified_directions"].append(f"{stage}/{side}")
            samples = sum(item["samples"] for item in models.values())
            hits = sum(item["hits"] for item in models.values())
            entry["models"][model] = {**models, "total": {
                "samples": samples, "hits": hits,
                "accuracy": None if not samples else round(hits / samples, 6),
                "net_usdt": round(sum(item["net_usdt"] for item in models.values()), 6),
                "qualified": any(item["qualified"] for item in models.values())}}
        out["stages"][stage] = entry
    if not out["stages"]:
        detail = "；".join(out["unavailable_stages"].values()) or "没有可评估的阶段"
        out.update(reason=detail, verdict=f"不可评估：{detail}")
        return out
    out["available"] = True
    out["result"] = "passed" if out["qualified_directions"] else "not_passed"
    if out["qualified_directions"]:
        out["verdict"] = "固定入场门槛通过：" + "、".join(out["qualified_directions"])
    else:
        out["verdict"] = "不通过：所有方向的含费入场均未达到固定门槛"
    if out["unavailable_stages"]:
        out["verdict"] += "（部分阶段不可评估）"
    return out


def _resolve_gate_db(gate_db, payload):
    return gate_db if gate_db is not None else (payload or {}).get("gate_db") or DEFAULT_GATE_DB


def _empty_report(freeze, reason):
    milestones, evaluated_at, next_review_at = _milestone_progress({}, {})
    return {"version": VERSION, "freeze": int(freeze), "freeze_local": _dt(int(freeze)),
            "review_target": REVIEW_ROUNDS, "next_target": next_review_at,
            "evaluated_at": evaluated_at, "next_review_at": next_review_at,
            "checkpoint_reached": False, "milestone_basis": "resolved_rounds_per_stage",
            "milestones": milestones, "recorded_total": 0, "samples": 0, "resolved_total": 0,
            "data_through": None, "data_through_local": None,
            "trained_through": {}, "training_samples": {}, "stages": {},
            "entry_evaluation": _entry_unavailable(reason), "result": "not_evaluable",
            "verdict": f"不可评估：{reason}",
            "note": "shadow-only; no wallet, no orders, probabilities unchanged after first record; "
                    "checkpoints count resolved rounds per stage"}


def load_or_create_meta(shadow_db, gate_db, freeze=FREEZE_AT):
    """Return the frozen model bundle, creating it once from pre-freeze labels."""
    with closing(_connect_shadow(shadow_db)) as db:
        row = db.execute("SELECT version, freeze, payload FROM meta WHERE id=1").fetchone()
        if row is not None:
            if row["version"] != VERSION or int(row["freeze"]) != int(freeze):
                raise ValueError("影子账本的冻结版本/时间与本次不一致，拒绝混用")
            return json.loads(row["payload"])
        # Do the expensive fit outside any shadow write transaction.
        bundle = {
            "version": VERSION, "freeze": int(freeze),
            "created_at": int(time.time()),
            "gate_db": str(Path(gate_db).expanduser().resolve()),
            "stages": _fit_stage_models(gate_db, freeze),
        }
    with closing(_connect_shadow(shadow_db)) as db, db:
        db.execute("BEGIN IMMEDIATE")
        row = db.execute("SELECT payload FROM meta WHERE id=1").fetchone()
        if row is None:
            db.execute("INSERT INTO meta(id, version, freeze, payload) VALUES(1,?,?,?)",
                       (VERSION, int(freeze), json.dumps(bundle, ensure_ascii=False)))
            db.commit()
            return bundle
        db.rollback()
        return json.loads(row["payload"])


def _prediction(stage, sample, frozen):
    model = frozen["stages"][stage]
    values = sample.features
    return {
        "market": sample.quote.market_up,
        "original": model_probability("original", model["original"], values),
        "market_twap": model_probability("market_twap", model["market_twap"], values),
    }


def record(shadow_db, gate_db, freeze=FREEZE_AT, now=None, frozen=None):
    """Record first-quote predictions for rounds that start after the freeze.

    Existing rows get only their outcome fields refreshed.  If a round is still
    pending, the row is created with ``actual=NULL`` and completed later.
    """
    now = int(time.time() if now is None else now)
    frozen = frozen or load_or_create_meta(shadow_db, gate_db, freeze)
    with closing(gate_readonly(gate_db)) as db:
        rows = db.execute(NEW_SQL, (int(freeze),)).fetchall()
    samples = stage_samples(rows)
    inserted = updated = 0
    with closing(_connect_shadow(shadow_db)) as db:
        db.execute("BEGIN IMMEDIATE")
        try:
            for stage in STAGES:
                for sample in samples[stage]:
                    if sample.quote.start <= int(freeze):
                        continue
                    p = _prediction(stage, sample, frozen)
                    actual = sample.actual if sample.actual in ("up", "down") else None
                    q = _quote_values(sample.quote)
                    prev = db.execute("SELECT * FROM shadow WHERE version=? AND stage=? AND start=?",
                                      (VERSION, stage, sample.quote.start)).fetchone()
                    if prev is None:
                        db.execute(
                            """INSERT INTO shadow(version,stage,start,at,market,original,market_twap,
                                                  actual,settled_at,recorded_at,updated_at,
                                                  target,twap,cost,up_payout,down_payout,up_available,down_available)
                               VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                            (VERSION, stage, sample.quote.start, sample.quote.at, p["market"],
                             p["original"], p["market_twap"], actual, sample.settled_at, now, now,
                             q["target"], q["twap"], q["cost"], q["up_payout"], q["down_payout"],
                             q["up_available"], q["down_available"]),
                        )
                        inserted += 1
                    elif (prev["actual"] != actual or prev["settled_at"] != sample.settled_at
                          or any(prev[name] != q[name] for name in QUOTE_COLUMNS)):
                        db.execute("""UPDATE shadow SET actual=?, settled_at=?, updated_at=?,
                                      target=?,twap=?,cost=?,up_payout=?,down_payout=?,up_available=?,down_available=?
                                      WHERE version=? AND stage=? AND start=?""",
                                   (actual, sample.settled_at, now, q["target"], q["twap"], q["cost"],
                                    q["up_payout"], q["down_payout"], q["up_available"], q["down_available"],
                                    VERSION, stage, sample.quote.start))
                        updated += 1
            db.commit()
        except BaseException:
            db.rollback()
            raise
    return {"inserted": inserted, "updated": updated, "new_rows": len(rows), "now": now}


def report(shadow_db, gate_db=None, freeze=FREEZE_AT):
    """Read-only summary of the shadow records (probabilities are never changed here)."""
    shadow_db = Path(shadow_db).expanduser()
    if not shadow_db.is_file():
        return _empty_report(int(freeze), "影子账本尚未建立")
    try:
        with closing(sqlite3.connect(f"file:{shadow_db.resolve()}?mode=ro", uri=True)) as db:
            db.row_factory = sqlite3.Row
            meta = db.execute("SELECT freeze, payload FROM meta WHERE id=1").fetchone()
            if meta is not None:
                freeze = int(meta["freeze"])
            rows = [dict(r) for r in db.execute(
                "SELECT * FROM shadow WHERE version=? ORDER BY stage,start", (VERSION,))]
    except sqlite3.Error as exc:
        return _empty_report(int(freeze), f"影子账本暂不可读：{exc}")
    try:
        payload = json.loads(meta["payload"]) if meta is not None else {}
    except (TypeError, ValueError):
        payload = {}
    stages, resolved_rows, settled_times = {}, {}, {}
    for stage in STAGES:
        group = [row for row in rows if row["stage"] == stage]
        resolved = [row for row in group if row.get("actual") in ("up", "down")]
        resolved_rows[stage] = resolved
        settled_times[stage] = [row.get("settled_at") for row in resolved if row.get("settled_at") is not None]
        outcomes = [float(row["actual"] == "up") for row in resolved]
        entry = {"recorded": len(group), "resolved": len(resolved), "pending": len(group) - len(resolved),
                 "settled_through": max((row.get("settled_at") for row in resolved), default=None),
                 "quote_snapshots": sum(row.get("target") is not None and row.get("up_payout") is not None
                                        for row in group)}
        if resolved:
            entry.update({
                "market_brier": round(_brier([row["market"] for row in resolved], outcomes), 6),
                "original_brier": round(_brier([row["original"] for row in resolved], outcomes), 6),
                "market_twap_brier": round(_brier([row["market_twap"] for row in resolved], outcomes), 6),
                "market_logloss": round(_log_loss([row["market"] for row in resolved], outcomes), 6),
                "market_twap_logloss": round(_log_loss([row["market_twap"] for row in resolved], outcomes), 6),
                "market_hits": sum((row["market"] > 0.5) == (row["actual"] == "up") for row in resolved),
                "market_twap_hits": sum((row["market_twap"] > 0.5) == (row["actual"] == "up") for row in resolved),
            })
            entry["delta_brier_vs_market"] = round(entry["market_twap_brier"] - entry["market_brier"], 6)
            diffs = [(row["market_twap"] - y) ** 2 - (row["market"] - y) ** 2
                     for row, y in zip(resolved, outcomes)]
            z = None
            if len(diffs) > 1:
                spread = stdev(diffs) / math.sqrt(len(diffs))
                z = sum(diffs) / len(diffs) / spread if spread > 0 else None
            entry["paired_z_vs_market"] = None if z is None else round(z, 2)
            entry["brier_significant"] = bool(z is not None and abs(z) >= Z_95)
            entry["brier_better"] = entry["delta_brier_vs_market"] < 0
        stages[stage] = entry
    milestones, evaluated_at, next_review_at = _milestone_progress(
        {stage: len(resolved_rows[stage]) for stage in STAGES}, settled_times)
    data_through = max((row.get("settled_at") for stage in STAGES for row in resolved_rows[stage]
                        if row.get("settled_at") is not None), default=None)
    entry_evaluation = _entry_evaluation(_resolve_gate_db(gate_db, payload), resolved_rows)
    checkpoint_reached = next_review_at is None
    significant_better = [stage for stage in STAGES
                          if stages[stage].get("brier_significant") and stages[stage].get("brier_better")]
    if not entry_evaluation["available"]:
        result = "not_evaluable"
        verdict = "不可评估：" + (entry_evaluation.get("reason") or "含费入场无法评估")
    else:
        result = entry_evaluation["result"]
        suffix = ("；已到达 %d 检查点（自动评估，等待人工复核）" if checkpoint_reached else "；未到 %d 检查点，非最终复核") % max(REVIEW_MILESTONES)
        if result == "passed":
            verdict = "固定入场门槛通过：" + "、".join(entry_evaluation["qualified_directions"])
            verdict += "" if significant_better else "；但 Brier 未显著优于盘口"
            verdict += suffix
        else:
            verdict = "不显著/不通过：固定入场门槛未满足"
            verdict += "" if significant_better else "；Brier 未显著优于盘口"
            verdict += suffix
    training = payload.get("stages") if isinstance(payload.get("stages"), dict) else {}
    return {
        "version": VERSION, "freeze": int(freeze), "freeze_local": _dt(int(freeze)),
        "review_target": REVIEW_ROUNDS, "next_target": next_review_at,
        "evaluated_at": evaluated_at, "next_review_at": next_review_at,
        "checkpoint_reached": checkpoint_reached, "milestone_basis": "resolved_rounds_per_stage",
        "milestones": milestones,
        "recorded_total": len(rows), "samples": len(rows),
        "resolved_total": sum(len(resolved_rows[stage]) for stage in STAGES),
        "data_through": data_through, "data_through_local": _dt(data_through),
        "trained_through": {k: v.get("training_last_settled") for k, v in training.items()},
        "training_samples": {k: v.get("training_samples") for k, v in training.items()},
        "stages": stages, "entry_evaluation": entry_evaluation,
        "result": result, "verdict": verdict,
        "note": "shadow-only; no wallet, no orders, probabilities unchanged after first record; "
                "checkpoints count resolved rounds per stage",
    }


def render_text(result):
    lines = ["Gate market_twap 影子（只记录，不交易）",
             f"冻结于 {result.get('freeze_local')}；已记录 {result.get('samples', 0)} 条"]
    initial, next_target = result.get("review_target") or REVIEW_ROUNDS, result.get("next_target")
    if next_target is not None:
        state = "已过" if (result.get("evaluated_at") or 0) >= initial else "尚未完成"
        lines.append(f"初始 {initial} 观察窗{state}；下一检查点 {next_target}（按阶段已结算轮次）")
    else:
        lines.append(f"初始 {initial} 观察窗已过；已到达 {max(REVIEW_MILESTONES)} 检查点，"
                     "等待人工复核（不自动判定通过）")
    for stage in STAGES:
        s = (result.get("stages") or {}).get(stage) or {}
        if not s.get("recorded"):
            lines.append(f"  {stage}: 尚无冻结后的新轮次（新轮 start 必须晚于冻结时刻）")
            continue
        part = (f"  {stage}: 已记录 {s['recorded']}，已结算 {s['resolved']}，待结算 {s['pending']}"
                f"，报价快照 {s.get('quote_snapshots', 0)}")
        if s.get("resolved"):
            part += (f" | Brier market {s['market_brier']} / market_twap {s['market_twap_brier']}"
                     f" (Δ {s['delta_brier_vs_market']:+.6f})")
            if s.get("paired_z_vs_market") is not None:
                part += f"，paired z {s['paired_z_vs_market']:+.2f}（{'显著' if s.get('brier_significant') else '不显著'}）"
        lines.append(part)
    entry = result.get("entry_evaluation") or {}
    if entry.get("available"):
        for model in ENTRY_MODELS:
            parts = []
            for stage in STAGES:
                stats = (((entry.get("stages") or {}).get(stage) or {}).get("models") or {}).get(model)
                if stats:
                    qualified = sum(1 for side in DIRECTIONS if stats[side]["qualified"])
                    parts.append(f"{stage} 成交 {stats['total']['samples']}，净 {stats['total']['net_usdt']:+.2f}，"
                                 f"合格方向 {qualified}")
            lines.append(f"  含费入场 {model}: " + "；".join(parts))
        lines.append(f"  含费入场结果: {entry.get('result')}（{entry.get('verdict')}）；"
                     f"合格方向 {'、'.join(entry.get('qualified_directions') or []) or '无'}")
    else:
        lines.append(f"  含费入场: 不可评估（{entry.get('reason')}）")
    lines.append(f"当前结论: {result.get('result')}（{result.get('verdict')}）")
    return "\n".join(lines)


def main(argv=None):
    parser = argparse.ArgumentParser(description="Gate market_twap 冻结影子前瞻记录（只读 Gate、写独立影子账本，不交易）")
    parser.add_argument("--gate-db", type=Path, default=DEFAULT_GATE_DB)
    parser.add_argument("--shadow-db", type=Path, default=None)
    parser.add_argument("--freeze", type=int, default=FREEZE_AT)
    parser.add_argument("--watch", action="store_true", help="按间隔持续记录，供 launchd 使用")
    parser.add_argument("--interval", type=int, default=60)
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)
    shadow_db = args.shadow_db or shadow_path_for(args.gate_db)
    if not args.watch:
        out = record(shadow_db, args.gate_db, args.freeze)
        result = report(shadow_db, args.gate_db, args.freeze)
        if args.json:
            print(json.dumps({"record": out, "report": result}, ensure_ascii=False, indent=2))
        else:
            print(render_text(result))
        return 0
    frozen = load_or_create_meta(shadow_db, args.gate_db, args.freeze)
    while True:
        try:
            out = record(shadow_db, args.gate_db, args.freeze, frozen=frozen)
            if out["inserted"] or out["updated"]:
                print(f"[{_dt(int(time.time()))}] shadow {out['inserted']} new, {out['updated']} updated", flush=True)
        except (sqlite3.Error, OSError, ValueError) as exc:
            print(f"[{_dt(int(time.time()))}] shadow retry: {exc}", flush=True)
        time.sleep(max(10, args.interval))


if __name__ == "__main__":
    raise SystemExit(main())
