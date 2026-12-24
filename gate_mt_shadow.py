"""Forward-only shadow tracker for the frozen Gate ``market_twap`` challenger.

This is research infrastructure, not a trading strategy and not part of the
Gate wallet.  It reads the Gate quote database read-only, trains the two stage
models once on labels settled no later than ``FREEZE_AT``, and records
probabilities for every round that *starts* after the freeze.  Later refreshes
only fill in official outcomes; recorded probabilities are never rewritten.

No network, exchange credentials, order functions or wallet writes are used.
"""

from __future__ import annotations

import argparse
import json
import math
import sqlite3
import time
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path

from .gate_model import fit_model, model_probability
from .gate_twap import QUOTE_ROWS, stage_examples, stage_samples, stored
from .storage import DEFAULT_GATE_DB

VERSION = "twap-market-shadow-v1"
# The independent review snapshot; only rounds starting strictly after this are
# eligible.  This value is frozen before any forward result is inspected.
FREEZE_AT = 1798086300  # 2026-12-24 12:25:00 +08:00
# First-look observation window per stage.  This is not a launch threshold; the
# existing per-direction >=40 fills / 60% lower-bound gates still apply.
REVIEW_ROUNDS = 100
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
        return {"version": VERSION, "freeze": int(freeze), "freeze_local": _dt(int(freeze)),
                "review_target": REVIEW_ROUNDS, "samples": 0, "stages": {}}
    with closing(sqlite3.connect(f"file:{shadow_db.resolve()}?mode=ro", uri=True)) as db:
        db.row_factory = sqlite3.Row
        meta = db.execute("SELECT freeze, payload FROM meta WHERE id=1").fetchone()
        if meta is not None:
            freeze = int(meta["freeze"])
        rows = [dict(r) for r in db.execute("SELECT * FROM shadow WHERE version=? ORDER BY stage,start", (VERSION,))]
    stages = {}
    for stage in STAGES:
        group = [r for r in rows if r["stage"] == stage]
        resolved = [r for r in group if r["actual"] in ("up", "down")]
        outcomes = [float(r["actual"] == "up") for r in resolved]
        entry = {"recorded": len(group), "resolved": len(resolved), "pending": len(group) - len(resolved),
                 "settled_through": max((r["settled_at"] for r in resolved), default=None),
                 "quote_snapshots": sum(r.get("target") is not None and r.get("up_payout") is not None for r in group)}
        if resolved:
            entry.update({
                "market_brier": round(_brier([r["market"] for r in resolved], outcomes), 6),
                "original_brier": round(_brier([r["original"] for r in resolved], outcomes), 6),
                "market_twap_brier": round(_brier([r["market_twap"] for r in resolved], outcomes), 6),
                "market_logloss": round(_log_loss([r["market"] for r in resolved], outcomes), 6),
                "market_twap_logloss": round(_log_loss([r["market_twap"] for r in resolved], outcomes), 6),
                "market_hits": sum((r["market"] > 0.5) == (r["actual"] == "up") for r in resolved),
                "market_twap_hits": sum((r["market_twap"] > 0.5) == (r["actual"] == "up") for r in resolved),
            })
            entry["delta_brier_vs_market"] = round(entry["market_twap_brier"] - entry["market_brier"], 6)
        stages[stage] = entry
    with closing(sqlite3.connect(f"file:{shadow_db.resolve()}?mode=ro", uri=True)) as db:
        db.row_factory = sqlite3.Row
        meta = db.execute("SELECT freeze, payload FROM meta WHERE id=1").fetchone()
        payload = json.loads(meta["payload"]) if meta is not None else {}
        total = db.execute("SELECT count(*) FROM shadow WHERE version=?", (VERSION,)).fetchone()[0]
    return {
        "version": VERSION, "freeze": int(freeze), "freeze_local": _dt(int(freeze)),
        "review_target": REVIEW_ROUNDS,
        "recorded_total": total, "samples": total,
        "trained_through": {k: v.get("training_last_settled") for k, v in (payload.get("stages") or {}).items()},
        "training_samples": {k: v.get("training_samples") for k, v in (payload.get("stages") or {}).items()},
        "stages": stages,
        "note": "shadow-only; no wallet, no orders, probabilities unchanged after first record",
    }


def render_text(result):
    lines = ["Gate market_twap 影子（只记录，不交易）",
             f"冻结于 {result.get('freeze_local')}；已记录 {result.get('samples', 0)} 条"]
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
        lines.append(part)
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
