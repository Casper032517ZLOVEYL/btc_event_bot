"""Reconstruct prior V2 forecasts for calibration without touching live forecast tables."""

import argparse
import json
import sqlite3
import time
from collections import defaultdict
from contextlib import closing
from pathlib import Path

from .storage import DEFAULT_GATE_DB
from . import gate_price_model as price
from .gate_congestion import congestion_reader
from .gate_regime import entry_trend
from .gate_shadow import BOOKS, eligible, unpack, valid_book


def replay(db, before):
    rounds = list(db.execute(price.TRAINING, (before,)))[::-1]
    if not rounds:
        return
    paths = price.paths_since(db, rounds[0]["start"], before)
    examples = list(price.training_examples(rounds, paths))
    books = defaultdict(list)
    for row in db.execute(BOOKS, (before,)):
        books[row["start"]].append(row)
    congestion = congestion_reader(db)
    for r in rounds:
        start, eid = r["start"], r["event_id"]
        if not books[start]:
            continue
        model = price.fit_price_model(rounds, examples, start + 60)
        if model is None:
            continue
        first = entry = None
        for row in books[start]:
            q = unpack(row)
            if not q or not valid_book(q.at, row["payload"]):
                continue
            up = model.predict(start, q.at, float(q.target), float(q.twap), paths.get(eid, ()))
            if up is None:
                continue
            if first is None:
                first = [q.at, up]
            if eligible(up, row["payload"], congestion(q), entry_trend(db, q, eid)):
                entry = [q.at, up, q.market_up]
                break
        if first is not None:
            yield dict(start=start, event_id=eid, through=model.through, first=first, entry=entry)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="重建历史 TWAP 概率供校准使用")
    parser.add_argument("--db", type=Path, default=DEFAULT_GATE_DB)
    parser.add_argument("--before", type=int, default=int(time.time()))
    args = parser.parse_args()
    path = args.db.with_suffix(".price-seed.json")
    with closing(sqlite3.connect(args.db.resolve().as_uri() + "?mode=ro", uri=True)) as db:
        db.row_factory = sqlite3.Row
        db.execute("BEGIN")
        rows = list(replay(db, args.before))
    if len(rows) < price.MIN_HISTORY:
        raise SystemExit("样本不足，保留原文件")
    temp = path.with_suffix(".tmp")
    temp.write_text(json.dumps(dict(version=price.VERSION, rows=rows), allow_nan=False))
    temp.replace(path)
    print(len(rows), path)
