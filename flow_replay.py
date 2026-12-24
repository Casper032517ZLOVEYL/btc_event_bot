"""Read-only comparison. Keep reconstructed training data and forward forecasts separate."""

import argparse
import json
import sqlite3
import time
from contextlib import closing
from itertools import groupby
from pathlib import Path

from . import flow_models, gate_price_model as price, gate_shadow as shadow, spot_flow
from .gate_congestion import congestion_reader
from .gate_regime import entry_trend
from .storage import DEFAULT_GATE_DB


def historical_training(db, first_at):
    # Retrospective only. Exchange timestamps cannot recover historical receipt
    # times. Live training instead checks loaded_at via spot_flow.training_rows.
    return list(db.execute("""SELECT h.*,g.official_outcome,g.settled_at AS available_at
        FROM gate_flow_history h JOIN gate_public_rounds g USING(event_id,start)
        JOIN gate_public_previews b USING(event_id,at)
        WHERE h.version=? AND h.price_version=? AND h.price_through<h.at
          AND g.final_price_verified=1 AND g.settlement IS NOT NULL
          AND g.official_outcome IN ('Up','Down') AND g.settled_at>=g.start+300
          AND g.settled_at<? AND h.start+300<=?
          AND h.at*1000-min(h.gate_ms,h.okx_ms)<=? AND abs(h.gate_ms-h.okx_ms)<=?
        ORDER BY h.start DESC LIMIT ?""", (spot_flow.VERSION,price.VERSION,first_at,first_at,
            spot_flow.MAX_AGE_MS,spot_flow.MAX_SKEW_MS,spot_flow.HISTORY_LIMIT)))


def common_rows(db, now, forward):
    extra = ""
    where = ""
    args = [spot_flow.VERSION, price.VERSION, shadow.VERSION, shadow.calibration.VERSION, now]
    if forward:
        fields = ",v.up AS flow,v.eligible_side AS flow_side,m.markov,m.markov_side,m.tree,m.tree_side"
        extra = """JOIN gate_flow_forecasts v USING(event_id,start,at)
                   JOIN gate_flow_challengers m USING(event_id,start,at)"""
        where = "AND m.version=? AND v.version=? AND m.trained_through<f.at AND v.trained_through<f.at"
        args.extend([flow_models.VERSION, spot_flow.VERSION])
    else:
        fields = ""
        where = """AND f.start < coalesce((SELECT min(start) FROM gate_flow_challengers
                                         WHERE version=?), ?)"""
        args.extend([flow_models.VERSION, now])
    return db.execute(f"""SELECT f.*,s.market,s.baseline,s.baseline_side,p.up,p.eligible_side,
        c.direction_up,c.entry_side,c.confidence,g.target,g.settled_at,g.official_outcome,
        b.payload,q.twap {fields}
        FROM gate_spot_flow f JOIN gate_price_forecasts p USING(event_id,start,at)
        JOIN gate_shadow s USING(event_id,start,at) JOIN gate_price_adjusted c USING(event_id,start,at)
        JOIN gate_public_rounds g USING(event_id,start)
        JOIN gate_public_previews b USING(event_id,at)
        LEFT JOIN quotes q ON q.start=g.start AND q.at=f.at AND q.source='gate-preview'
        {extra}
        WHERE f.version=? AND p.version=? AND s.version=? AND c.version=?
          AND g.final_price_verified=1 AND g.settlement IS NOT NULL
          AND g.official_outcome IN ('Up','Down') AND g.settled_at BETWEEN g.start+300 AND ?
          AND f.at-f.start BETWEEN 60 AND 239 AND f.received_ms<=f.at*1000
          AND p.trained_through<f.at AND s.trained_through<f.at AND c.calibrated_through<f.at
          {where} ORDER BY f.start,f.at""", args)


def reconstruct(db, records, linear, models):
    congestion = congestion_reader(db)
    for r in records:
        q = shadow.unpack(r)
        if q is None or not shadow.valid_book(r["at"], r["payload"]):
            continue
        flow = linear.predict(r, r["up"])
        pair = models.predict(r, r["up"], q)
        if flow is None or pair is None:
            continue
        regime, trend = congestion(q), entry_trend(db, q, r["event_id"])
        row = dict(r, flow=flow, markov=pair[0], tree=pair[1])
        for key in ("flow", "markov", "tree"):
            row[key+"_side"] = shadow.eligible(row[key], r["payload"], regime, trend)
        yield row


def wallet_records(db, starts):
    # Preserve the wallet's full native sequence, including triggers without a spot sample.
    rows = db.execute("""SELECT s.*,c.entry_side,c.confidence,c.direction_up,g.official_outcome,g.settled_at
        FROM gate_price_adjusted c JOIN gate_shadow s USING(event_id,start,at)
        JOIN gate_public_rounds g USING(event_id,start)
        WHERE s.version=? AND c.version=? AND s.trained_through<c.at AND c.calibrated_through<c.at
          AND c.start BETWEEN ? AND ? ORDER BY c.start,c.at""",
        (shadow.VERSION, shadow.calibration.VERSION, min(starts),max(starts)))
    for r in rows:
        if r["start"] in starts:
            yield dict(r, candidate=r["confidence"] if r["direction_up"]>.5 else 1-r["confidence"],
                       candidate_side=r["entry_side"])


def compare(db, now, *, forward):
    records = list(common_rows(db, now, forward))
    result = {"mode": "recorded" if forward else "retrospective", "rounds": 0}
    if not records:
        return result
    if not forward:
        training = historical_training(db, records[0]["at"])
        linear, models = spot_flow.fit_rows(training), flow_models.train(db, training)
        result["training"] = len(training)
        if linear is None or models is None:
            return result
        records = list(reconstruct(db, records, linear, models))
    first = [next(group) for _, group in groupby(records, key=lambda r: r["start"])]
    if not first:
        return result
    starts = {r["start"] for r in first}
    result.update(rounds=len(first), snapshots=len(records), first=min(starts), last=max(starts))
    for name, key, side in (("market","market",None), ("calibrated","direction_up","entry_side"),
                            ("price","up","eligible_side"), ("flow","flow","flow_side"),
                            ("markov","markov","markov_side"), ("tree","tree","tree_side")):
        item = dict(hits=sum(r[key]!=.5 and (r[key]>.5)==(r["official_outcome"]=="Up") for r in first),
                    neutral=sum(r[key]==.5 for r in first),
                    brier=sum((r[key] - (r["official_outcome"]=="Up"))**2 for r in first)/len(first))
        if side:
            candidates = (wallet_records(db, starts) if name == "calibrated" else
                          (dict(r, candidate=r[key], candidate_side=r[side]) for r in records))
            item["execution"] = shadow.evaluate(db, candidates, now, independent=True)["candidate"]
        result[name] = item
    return result


def prior_chain(training, cutoff):
    past = [(seq, outcome) for settled, seq, outcome in training if settled < cutoff]
    recent = past[-spot_flow.HISTORY_LIMIT:]
    if len(recent) < spot_flow.MIN_TRAINING or len({up for _, up in recent}) < 2:
        return None
    return flow_models.chain(recent)


def longer_replay(db, now):
    """Walk forward over earlier Gate-only history. No spot reconstruction or tuning."""
    boundary = db.execute("SELECT min(start) FROM gate_spot_flow WHERE version=?",
                          (spot_flow.VERSION,)).fetchone()[0]
    if boundary is None:
        return {"rounds": 0}
    limit = min(boundary, now)
    settled = list(db.execute(price.TRAINING, (limit,)))[::-1]
    if not settled:
        return {"rounds": 0}
    paths = price.paths_since(db, settled[0]["start"], limit)
    examples = list(price.training_examples(settled, paths))
    books = {start:list(group) for start,group in groupby(db.execute(shadow.BOOKS, (limit,)),
                                                          key=lambda r: r["start"])}
    classify = congestion_reader(db)
    prior, records = [], []
    for row in settled:
        start, eid, target = row["start"], row["event_id"], row["target"]
        path = paths.get(eid, ())
        cutoff = start + 60
        seq = list(flow_models.states(start, target, path))
        matrix = prior_chain(prior, cutoff)
        if any(v is not None for v in seq):
            prior.append((row["settled_at"], seq, row["official_outcome"]=="Up"))
        if not matrix or start not in books:
            continue
        model = price.fit_price_model(settled, examples, cutoff)
        if not model:
            continue
        for r in books[start]:
            if r["event_id"] != eid or not shadow.valid_book(r["at"],r["payload"]):
                continue
            q = shadow.unpack(r)
            if q is None:
                continue
            raw = model.predict(start,q.at,float(q.target),float(q.twap),path)
            if raw is None:
                continue
            markov = flow_models.transition_up(matrix, q.at-start, flow_models.gap_bp(q.twap,q.target))
            congestion, trend = classify(q), entry_trend(db,q,eid)
            records.append(dict(start=start,event_id=eid,at=q.at,market=q.market_up,
                                official_outcome=r["official_outcome"],settled_at=r["settled_at"],
                                baseline=raw,baseline_side=None,price=raw,markov=markov,
                                price_side=shadow.eligible(raw,r["payload"],congestion,trend),
                                markov_side=shadow.eligible(markov,r["payload"],congestion,trend)))
    first = [next(group) for _,group in groupby(records, key=lambda r:r["start"])]
    if not first:
        return {"rounds": 0}
    result = dict(mode="historical_walk_forward", rounds=len(first), snapshots=len(records),
                  first=first[0]["start"], last=first[-1]["start"])
    for key in ("market","price","markov"):
        item = dict(hits=sum(r[key]!=.5 and (r[key]>.5)==(r["official_outcome"]=="Up") for r in first),
                    neutral=sum(r[key]==.5 for r in first),
                    brier=sum((r[key] - (r["official_outcome"]=="Up"))**2 for r in first)/len(first))
        if key != "market":
            candidates = (dict(r, candidate=r[key],candidate_side=r[key+"_side"]) for r in records)
            item["execution"] = shadow.evaluate(db, candidates, limit, independent=True)["candidate"]
        result[key] = item
    return result


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="BTC 盘中同轮对照，默认只统计真实落库的前瞻预测")
    parser.add_argument("--db", type=Path, default=DEFAULT_GATE_DB)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--walk", action="store_true", help="用更早的 Gate 样本逐轮重训马尔可夫及 TWAP 模型")
    mode.add_argument("--replay", action="store_true", help="用历史训练集回放上线前的实时现货样本")
    args = parser.parse_args()
    with closing(sqlite3.connect(args.db.resolve().as_uri()+"?mode=ro", uri=True)) as db:
        db.row_factory = sqlite3.Row
        db.execute("BEGIN")
        report = longer_replay(db, time.time()) if args.walk else compare(db, time.time(), forward=not args.replay)
        print(json.dumps(report, indent=2))
