"""One pre-registered, time-ordered paper comparison. No exchange credentials or orders."""

import argparse
import json
import sqlite3
import time
from contextlib import closing
from itertools import groupby
from pathlib import Path

from . import gate_entry as entry, gate_price_calibration as cal, gate_price_model as price
from . import gate_entry_replay as replay, gate_shadow as shadow
from .gate_paper import GatePaper
from .gate_twap import PERIOD
from .signals import MIN_SAMPLES
from .storage import DEFAULT_GATE_DB

MIN_ROUNDS = 400


def enroll(db, now):
    if GatePaper.paused_at(db) is not None:
        raise ValueError("模拟已停止")
    if not db.execute(
        "SELECT 1 FROM gate_paper_run WHERE id=1 AND entry_policy=?", (cal.VERSION,)
    ).fetchone():
        raise ValueError("当前钱包未在运行原始校准版")
    since = (int(now) // PERIOD + 1) * PERIOD
    db.execute(
        """INSERT INTO gate_stage_validation(version,since,enrolled,baseline,rounds,min_trades)
        VALUES(?,?,?,?,?,?) ON CONFLICT(version) DO NOTHING""",
        (entry.VERSION, since, int(now), cal.VERSION, MIN_ROUNDS, MIN_SAMPLES),
    )


def ledger(db, since, now):
    """Include the entire earlier strategy sequence. An incomplete round cannot authorize promotion."""
    rows = db.execute(
        """SELECT a.start,a.event_id,a.at,a.confidence AS old,a.entry_side AS old_side,
        v.confidence,v.entry_side,p.up,g.official_outcome,g.final_price_verified,g.settlement,g.settled_at,
        v.at AS matched
        FROM gate_price_adjusted a
        JOIN gate_public_rounds g USING(event_id,start)
        LEFT JOIN gate_stage_forecasts v ON v.event_id=a.event_id AND v.start=a.start AND v.at=a.at
            AND v.version=? AND v.through<a.at AND v.samples>=?
        LEFT JOIN gate_price_forecasts p ON p.event_id=a.event_id AND p.start=a.start AND p.at=a.at
            AND p.version=? AND p.trained_through<a.at
        WHERE a.version=? AND a.start>=? AND a.start+300<=? AND a.calibrated_through<a.at
        ORDER BY a.start,a.at""",
        (entry.VERSION, entry.MIN_STAGE, price.VERSION, cal.VERSION, since, now),
    )
    for start, group in groupby(rows, key=lambda x: x["start"]):
        rows_for_round = list(group)
        first = rows_for_round[0]
        if (
            not first["final_price_verified"]
            or first["settlement"] is None
            or first["official_outcome"] not in ("Up", "Down")
            or not first["settled_at"]
            or not start + PERIOD <= first["settled_at"] <= now
        ):
            break
        books = list(
            db.execute(
                """SELECT at,payload FROM gate_public_previews WHERE event_id=?
            AND at BETWEEN ? AND ? ORDER BY at""",
                (first["event_id"], start + 60, start + 239),
            )
        )
        times = {b[0] for b in books}
        complete = all(r["matched"] and r["up"] is not None and r["at"] in times for r in rows_for_round)
        actual = first["official_outcome"] == "Up"
        record = dict(books=books, start=start, actual=actual, complete=complete)
        paired = next((r for r in rows_for_round if r["confidence"] is not None), None)
        errors = (actual == (paired["up"] > 0.5), paired["old"], paired["confidence"]) if paired else None
        old = [dict(at=r["at"], confidence=r["old"], entry_side=r["old_side"]) for r in rows_for_round]
        yield (
            record,
            entry.confirm(old, books, shadow.execution, 1)[0],
            entry.confirm(rows_for_round, books, shadow.execution)[0],
            errors,
        )


def assess(db, run, now):
    results = []
    count = 0
    for row in ledger(db, run["since"], now):
        results.append(row)
        count += row[2] is not None
        if len(results) >= run["rounds"] and count >= run["min_trades"]:
            break
    ready = len(results) >= run["rounds"] and count >= run["min_trades"]
    stats = replay.summary(results) if results else {"rounds": 0}
    stats["incomplete"] = sum(not row[0]["complete"] for row in results)
    gates = replay.checks(stats) if results else {}
    gates["complete"] = not stats["incomplete"]
    return dict(
        since=run["since"],
        version=run["version"],
        ready=ready,
        results=stats,
        checks=gates,
        passed=ready and all(gates.values()),
    )


def process(history, now):
    """Evaluate once, after the fixed sample target. Never retry a failed test on a shifted window."""
    with closing(history.connect()) as db:
        db.execute("BEGIN")
        if GatePaper.paused_at(db) is not None:
            return
        run = db.execute(
            """SELECT * FROM gate_stage_validation WHERE version=? AND baseline=?
                AND finished IS NULL""",
            (entry.VERSION, cal.VERSION),
        ).fetchone()
        if not run or now < run["since"] + run["rounds"] * PERIOD:
            return
        # A cheap upper bound avoids replaying the full history at every settlement.
        eligible = db.execute(
            """SELECT count(DISTINCT start) FROM gate_stage_forecasts
            WHERE version=? AND start>=? AND start+300<=? AND entry_side IS NOT NULL""",
            (entry.VERSION, run["since"], now),
        ).fetchone()[0]
        if eligible < run["min_trades"]:
            return
        report = assess(db, run, now)
    if not report["ready"]:
        return
    with closing(history.connect()) as db, db:
        db.execute("BEGIN IMMEDIATE")
        if GatePaper.paused_at(db) is not None:
            return
        if not db.execute(
            "SELECT 1 FROM gate_paper_run WHERE id=1 AND entry_policy=?", (cal.VERSION,)
        ).fetchone():
            return
        saved = db.execute(
            """UPDATE gate_stage_validation SET finished=?,passed=?,report=?
            WHERE version=? AND since=? AND finished IS NULL""",
            (
                int(now),
                int(report["passed"]),
                json.dumps(report, allow_nan=False),
                entry.VERSION,
                run["since"],
            ),
        )
        if saved.rowcount and report["passed"]:
            changed = int(time.time())
            db.execute(
                "INSERT INTO gate_paper_policy_changes(changed_at,previous,policy) VALUES (?,?,?)",
                (changed, cal.VERSION, entry.VERSION),
            )
            db.execute("UPDATE gate_paper_run SET entry_policy=? WHERE id=1", (entry.VERSION,))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="查看分时校准前瞻验证")
    parser.add_argument("--db", type=Path, default=DEFAULT_GATE_DB)
    parser.add_argument(
        "--enroll", action="store_true", help="从下一轮开始一次前瞻验证，通过后仅切换模拟钱包"
    )
    args = parser.parse_args()
    mode = "rw" if args.enroll else "ro"
    with closing(sqlite3.connect(args.db.resolve().as_uri() + "?mode=" + mode, uri=True, timeout=10)) as db:
        db.row_factory = sqlite3.Row
        if args.enroll:
            db.executescript(entry.SCHEMA)
            with db:
                db.execute("BEGIN IMMEDIATE")
                enroll(db, time.time())
        db.execute("BEGIN")
        run = db.execute("SELECT * FROM gate_stage_validation WHERE version=?", (entry.VERSION,)).fetchone()
        if not run:
            raise SystemExit("还未启动分时校准验证")
        report = json.loads(run["report"]) if run["report"] else assess(db, run, time.time())
        print(json.dumps(report, indent=2, allow_nan=False))
