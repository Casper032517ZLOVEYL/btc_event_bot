"""Replay Gate's published Chainlink TWAP minute bars for direction research."""

import argparse
import json
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import datetime
from decimal import Decimal
from pathlib import Path

from .gate_samples import GateSamples, fetch_data, identifier
from .gate_twap import LOCAL_ZONE, PERIOD, GateHistory, decimal, stored
from .market import FeedError
from .signals import Example, accuracy, clamp_unit, features, fit, log_ratio, probability

CHART = "/prediction/poly/quote/proxy/platform/prediction/crypto/ohlcv/candlesticks"
PAGE_SECONDS = 45 * 60
CHECKPOINTS = {"open": 0, "middle": 120}
BOUNDARY_TOLERANCE = Decimal("0.02")


def load_page(window):
    start, end = window
    data = fetch_data(CHART, interval="5m", tag_id=235, start_ts=start, end_ts=end)
    if (data.get("symbol") != "btcusdt" or data.get("interval") != "5m"
            or data.get("source") != "chainlink_twap_60s"):
        raise ValueError("Gate 历史图表的标的、周期或 TWAP 源不匹配")
    rows = []
    for bar in data["history"]:
        at = bar["t"]
        if type(at) is not int or at % 60 or not start <= at < end:
            raise ValueError("Gate 历史图表分钟时间戳与查询范围不匹配")
        op, hi, lo, close = (decimal(bar[col], "TWAP 分钟价") for col in "ohlc")
        if not lo <= min(op, close) <= max(op, close) <= hi:
            raise ValueError("Gate 历史 TWAP 分钟价无效")
        rows.append((at, op, hi, lo, close))
    return rows


def boundaries(rows):
    # Value at a minute boundary from the preceding complete bar, checked against the next opening.
    return {later[0]: earlier[4] for earlier, later in zip(rows, rows[1:])
            if earlier[0] + 60 == later[0] and abs(earlier[4] - later[1]) <= BOUNDARY_TOLERANCE}


def audit_recent(collector):
    with closing(collector.history.connect()) as db:
        anchor = db.execute("SELECT event_id FROM gate_public_rounds ORDER BY start DESC LIMIT 1").fetchone()
    if not anchor:
        return
    current = fetch_data("/event-contract/events/" + identifier(anchor[0]))
    ids = [identifier(item["event_id"]) for item in current["past_events"][:16]
           if item.get("event_slug", "").startswith("btc-updown-5m-") and item.get("winning_outcome") in ("Up", "Down")]
    with ThreadPoolExecutor(max_workers=3) as pool:
        tasks = [pool.submit(fetch_data, "/event-contract/events/" + event_id) for event_id in ids]
        for task in tasks:
            try:
                collector.ingest({"events": [task.result()]})
            except (FeedError, KeyError, TypeError, ValueError) as exc:
                print("跳过未能核对的官方轮次", str(exc), flush=True)


def replay(rows, official):
    levels = boundaries(rows)
    positions = {row[0] + 60: i for i, row in enumerate(rows)}
    prices = [tuple(float(value) if i else value for i, value in enumerate(row)) for row in rows]
    samples = {stage: [] for stage in CHECKPOINTS}
    inferred = {}
    for start in sorted(levels):
        end = start + PERIOD
        if start % PERIOD or any(at not in levels for at in range(start, end + 1, 60)):
            continue
        target, final = levels[start], levels[end]
        if abs(final - target) <= BOUNDARY_TOLERANCE:
            continue
        outcome = float(final > target)
        inferred[start] = (target, outcome)
        for stage, offset in CHECKPOINTS.items():
            at = start + offset
            sampled = features(prices, positions[at])
            if sampled is not None:
                gap = clamp_unit(log_ratio(float(levels[at]), float(target)) * 500)
                samples[stage].append((start, Example(at, (*sampled, gap), outcome)))
    directions = {}
    # Hold out the same time range for all checkpoints and purge labels touching the boundary.
    cutoff = rows[len(rows) * 3 // 4][0]
    for stage, data in samples.items():
        training = [row for start, row in data if start + PERIOD < cutoff]
        held = [row for start, row in data if start >= cutoff]
        if len(training) < 100 or len(held) < 40 or len({row.outcome for row in training}) < 2:
            continue
        weights = fit(training)
        score = accuracy(len(held), sum((probability(weights, row.features) >= .5) == bool(row.outcome)
                                         for row in held))
        directions[stage] = {"training": len(training), "samples": score.samples, "hits": score.hits,
                             "accuracy": score.accuracy, "lower": score.lower}
    audited = [item for item in official if item["start"] in inferred]
    agreements = sum(abs(Decimal(item["target"]) - inferred[item["start"]][0]) <= BOUNDARY_TOLERANCE
                     and (item["official_outcome"] == "Up") == bool(inferred[item["start"]][1]) for item in audited)
    return {"bars": len(rows), "rounds": len(inferred), "start": rows[0][0], "end": rows[-1][0] + 60,
            "held_out_start": cutoff, "directions": directions, "audited": len(audited),
            "agreements": agreements, "updated_at": int(time.time())}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--hours", type=int, default=48)
    parser.add_argument("--db", type=Path, default=Path(__file__).parent / "data/btc-index.gate.sqlite3")
    args = parser.parse_args()
    if not 12 <= args.hours <= 168:
        parser.error("--hours 须在 12 至 168 之间")
    history = GateHistory(args.db)
    collector = GateSamples(history)
    end = int(time.time()) // 60 * 60
    start = end - args.hours * 3600
    pages = [(at, min(at + PAGE_SECONDS, end)) for at in range(start, end, PAGE_SECONDS)]
    complete = []
    failed = 0
    with ThreadPoolExecutor(max_workers=3) as pool:
        for task in [pool.submit(load_page, page) for page in pages]:
            try:
                complete.extend(task.result())
            except (FeedError, KeyError, OSError, TypeError, ValueError) as exc:
                failed += 1
                print(str(exc), flush=True)
    rows = sorted({row[0]: row for row in complete}.values())
    if not rows:
        raise SystemExit("未取得历史 TWAP 分钟线")
    try:
        audit_recent(collector)
    except (FeedError, KeyError, TypeError, ValueError) as exc:
        print("近期官方轮次核对暂不可用", str(exc), flush=True)
    with closing(history.connect()) as db, db:
        official = db.execute("SELECT start,target,official_outcome FROM gate_public_rounds "
                              "WHERE official_outcome IS NOT NULL").fetchall()
        report = {**replay(rows, official), "failed_pages": failed}
        existing = db.execute("SELECT payload FROM gate_replay_report WHERE id=1").fetchone()
        if existing and json.loads(existing[0])["end"] > report["end"]:
            raise SystemExit("面板已有更新的回放报告")
        db.execute("CREATE TABLE IF NOT EXISTS gate_twap_replay_bars "
                   "(at INTEGER PRIMARY KEY, open TEXT, high TEXT, low TEXT, close TEXT)")
        db.executemany("INSERT OR REPLACE INTO gate_twap_replay_bars VALUES (?,?,?,?,?)",
                       [(at, *map(stored, values)) for at, *values in rows])
        db.execute("INSERT OR REPLACE INTO gate_replay_report VALUES (1,?)", (json.dumps(report, allow_nan=False),))
    print("回放范围", datetime.fromtimestamp(report["start"], LOCAL_ZONE).isoformat(timespec="minutes"),
          datetime.fromtimestamp(report["end"], LOCAL_ZONE).isoformat(timespec="minutes"), flush=True)
    print(json.dumps(report, ensure_ascii=False), flush=True)


if __name__ == "__main__":
    main()
