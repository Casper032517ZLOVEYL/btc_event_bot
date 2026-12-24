"""Chronological Gate entry comparison using the same checks as the paper wallet."""

import argparse
import json
import sqlite3
import time
from contextlib import closing
from itertools import groupby
from pathlib import Path

from . import gate_entry as entry, gate_price_calibration as cal, gate_price_model as price, gate_shadow as s
from .gate_congestion import congestion_reader
from .gate_regime import entry_trend
from .storage import DEFAULT_GATE_DB


def rebuild(db, before, seed):
    rounds = list(db.execute(price.TRAINING, (before,)))[::-1]
    if not rounds:
        return
    paths = price.paths_since(db, rounds[0]["start"], before)
    examples = list(price.training_examples(rounds, paths))
    history = cal.training_history(db, seed, s.VERSION, before)
    saved = {
        (r["start"], r["at"]): r
        for r in db.execute(
            """
        SELECT a.start,a.at,p.up,a.confidence,a.entry_side
        FROM gate_price_adjusted a JOIN gate_price_forecasts p USING(event_id,start,at)
        WHERE a.version=? AND p.version=? AND a.calibrated_through<a.at AND p.trained_through<p.at
          AND a.at<?""",
            (cal.VERSION, price.VERSION, before),
        )
    }
    books = {start: list(g) for start, g in groupby(db.execute(s.BOOKS, (before,)), lambda r: r["start"])}
    congestion = congestion_reader(db)
    for r in rounds:
        start, eid = r["start"], r["event_id"]
        if start not in books:
            continue
        model = price.fit_price_model(rounds, examples, start + 60)
        if model is None:
            continue
        old = cal.fit_calibration(history, start + 60)
        ticks = []
        for row in books[start]:
            at, payload = row["at"], row["payload"]
            if row["event_id"] != eid or not s.valid_book(at, payload):
                continue
            q = s.unpack(row)
            if q is None:
                continue
            archived = saved.get((start, at))
            raw = (
                archived["up"]
                if archived
                else model.predict(start, at, float(q.target), float(q.twap), paths.get(eid, ()))
            )
            if raw is None:
                continue
            cg, trend = congestion(q), entry_trend(db, q, eid)
            side = s.eligible(raw, payload, cg, trend)
            conf, arm = None, None
            if archived:
                conf, arm = archived["confidence"], archived["entry_side"]
            elif old:
                conf, arm = s.calibrated_entry(old, raw, q.market_up, side, payload, cg, trend)
            ticks.append(
                dict(at=at, up=raw, market=q.market_up, cg=cg, trend=trend, raw_side=side, conf=conf, arm=arm)
            )
        if ticks:
            yield dict(
                start=start,
                eid=eid,
                settled=r["settled_at"],
                actual=r["official_outcome"] == "Up",
                ticks=ticks,
                books=[(b["at"], b["payload"]) for b in books[start]],
            )


def observed(r):
    return entry.observation(
        r["start"],
        r["settled"],
        r["actual"],
        ((t["at"], t["up"], t["market"], t["raw_side"]) for t in r["ticks"]),
    )


def trial(r, model):
    old, new = [], []
    books = r["books"]
    by_at = dict(books)
    errors = None
    for t in r["ticks"]:
        at, raw, market = t["at"], t["up"], t["market"]
        if t["conf"] is not None:
            old.append(dict(at=at, entry_side=t["arm"], confidence=t["conf"]))
        stage = model.at(r["start"], at)

        def accepts(p, side):
            return s.eligible(p, by_at[at], t["cg"], t["trend"]) == side

        conf, side = entry.candidate(stage, raw, market, t["raw_side"], accepts)
        if conf is None:
            continue
        if errors is None and t["conf"] is not None:
            hit = r["actual"] == (raw > 0.5)
            errors = (hit, t["conf"], conf)
        new.append(dict(at=at, entry_side=side, confidence=conf))
    return (entry.confirm(old, books, s.execution, 1)[0], entry.confirm(new, books, s.execution)[0], errors)


def summary(rows):
    origin = rows[0][0]["start"]
    stats = dict(rounds=len(rows), first=origin, last=rows[-1][0]["start"])
    errors = [e for _, _, _, e in rows if e is not None]
    stats["paired"] = len(errors)
    for index, key in enumerate(("current", "proposed"), 1):
        metrics = {}
        if errors:
            metrics.update(
                predicted=sum(e[index] for e in errors) / len(errors),
                observed=sum(e[0] for e in errors) / len(errors),
                brier=sum((e[index] - e[0]) ** 2 for e in errors) / len(errors),
            )
        for delay in (0, 1, 10):
            trades = []
            for record in rows:
                r, trigger = record[0], record[index]
                if trigger is None:
                    continue
                at, side = trigger["at"], trigger["entry_side"]
                fill = s.execution((at, dict(r["books"])[at]), r["books"], side, trigger["confidence"], delay)
                if fill:
                    hit = r["actual"] == (side == "up")
                    trades.append((fill[0], hit, fill[1] * hit - s.BASE_STAKE))
            metrics[delay] = s.summarize(trades, origin)
        stats[key] = metrics
    return stats


def checks(result):
    old, new = result["current"], result["proposed"]
    a, b = old[0], new[0]
    return dict(
        more=b["trades"] > a["trades"],
        profitable=b["net"] > max(0, a["net"]),
        no_extra_loss=b["loss"] <= a["loss"],
        drawdown=b["drawdown"] <= a["drawdown"],
        calibration=result["paired"] >= s.MIN_SAMPLES and new["brier"] < old["brier"],
        probability_bias=result["paired"] >= s.MIN_SAMPLES
        and abs(new["predicted"] - new["observed"]) <= abs(old["predicted"] - old["observed"]),
        sample=b["trades"] >= s.MIN_SAMPLES,
        robust=bool(b["without_best"] and b["without_best"] > 0),
        delayed=all(
            new[d]["net"] > 0
            and new[d]["loss"] <= old[d]["loss"]
            and new[d]["drawdown"] <= old[d]["drawdown"]
            for d in (1, 10)
        ),
    )


def evaluate(data, split):
    history, development, holdout = [], [], []
    for r in data:
        m = entry.fit(history, r["start"] + 60)
        if m is not None and any(t["conf"] is not None for t in r["ticks"]):
            bucket = development if r["start"] < split else holdout
            bucket.append((r, *trial(r, m)))
        history.append(observed(r))
    result = {"version": entry.VERSION, "split": split, "available": len(data), "passed": False}
    for key, part in (("development", development), ("holdout", holdout)):
        if part:
            result[key] = summary(part)
    if holdout and development:
        result["checks"] = checks(result["holdout"])
        result["passed"] = all(result["checks"].values())
    return result


def write_seed(path, data):
    tmp = path.with_suffix(".tmp")
    rows = [(r["start"], r["eid"], observed(r)[3]) for r in data]
    tmp.write_text(
        json.dumps(dict(version=entry.VERSION, created=int(time.time()), rows=rows), allow_nan=False)
    )
    tmp.replace(path)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="按开盘时间走步评估新旧入场校准策略")
    parser.add_argument("--db", type=Path, default=DEFAULT_GATE_DB)
    parser.add_argument("--split", type=int, default=1797036600)
    parser.add_argument("--before", type=int, default=int(time.time()))
    parser.add_argument("--seed", action="store_true", help="保存候选校准的历史价格输入，供后续实时训练")
    args = parser.parse_args()
    path = args.db.resolve()
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as db:
        db.row_factory = sqlite3.Row
        db.execute("BEGIN")
        data = list(rebuild(db, args.before, path.with_suffix(".price-seed.json")))
    if args.seed and len(data) >= price.MIN_HISTORY:
        write_seed(path.with_suffix(".stage-seed.json"), data)
    print(json.dumps(evaluate(data, args.split), indent=2, allow_nan=False))
