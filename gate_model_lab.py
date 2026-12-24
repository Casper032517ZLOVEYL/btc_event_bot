"""Read-only review lab for the Gate 5-minute TWAP stage models.

No network, no API keys, no order code and no writes: the Gate DB is opened with
``mode=ro`` and every query is a SELECT. The lab re-runs the existing split,
checks whether labels are strictly causal, and evaluates three pre-registered
changes against market / original / current baselines on a frozen snapshot.

Pre-registered changes (fixed before looking at the snapshot metrics):
  P1 ``market_twap``      logit(market)-offset logistic model (existing candidate)
  P2 ``shrink50``         logit(p) = logit(m) + 0.5 * (logit(p_orig) - logit(m))
  P3 ``market_twap_book`` P1 plus ask-depth imbalance from gate_public_previews
Baselines: ``market``, ``original``, ``current`` (the model gate_twap selects).

The holdout period is the same Dec 18-24 validation window already reported by
gate_twap, so all results are retrospective and exploratory -- never evidence
that a model is ready for production. See output/GATE-MODEL-REVIEW.md.
"""

from __future__ import annotations

import argparse
import json
import math
import sqlite3
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path
from statistics import mean, stdev

from . import gate_model, gate_twap
from .gate_congestion import congestion_reader, skip_congested
from .signals import MIN_SAMPLES, TARGET, Example, accuracy, fit, probability
from .storage import DEFAULT_GATE_DB

SNAPSHOT_AS_OF = 1798086300  # 2026-12-24 12:25:00 +08:00; last settlement in DB: 12:20:26
LOCAL = timezone(timedelta(hours=8))
SHRINK = 0.5
BIN_EDGES = (0.0, 0.35, 0.45, 0.55, 0.65, 1.0001)
BASELINES = ("market", "original", "current")
CHANGES = ("market_twap", "shrink50", "market_twap_book")
CANDIDATES = BASELINES + CHANGES
EXISTING_KINDS = ("market", "market_twap", "original", "time_scaled", "market_blend")
SIDES = ("up", "down")

READ_SQL = """
SELECT quotes.*, rounds.target, rounds.settlement, rounds.settled_at,
       rounds.official_outcome, rounds.official_settlement
FROM quotes JOIN rounds USING (start)
WHERE coalesce(rounds.official_outcome, rounds.settlement) IS NOT NULL
  AND rounds.settled_at IS NOT NULL AND rounds.settled_at <= ?
ORDER BY quotes.start, quotes.at
"""
PREVIEW_SQL = """
SELECT g.start, p.at, p.payload
FROM gate_public_previews p JOIN gate_public_rounds g USING (event_id)
WHERE p.at - g.start BETWEEN 0 AND 239
"""


def _fmt(ts):
    return datetime.fromtimestamp(ts, LOCAL).strftime("%Y-%m-%d %H:%M:%S") if ts is not None else None


def parse_as_of(value):
    if value in (None, ""):
        return SNAPSHOT_AS_OF
    if isinstance(value, (int, float)):
        return int(value)
    text = str(value).strip()
    if text.isdigit():
        return int(text)
    parsed = datetime.fromisoformat(text)
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=LOCAL)
    return int(parsed.timestamp())


def connect_readonly(path=DEFAULT_GATE_DB):
    """Open SQLite strictly read-only; callers only issue SELECTs."""
    path = Path(path).expanduser().resolve()
    db = sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)
    db.row_factory = sqlite3.Row
    db.execute("PRAGMA query_only = ON")
    return db


def load_rows(db, as_of=SNAPSHOT_AS_OF):
    rows = list(db.execute(READ_SQL, (int(as_of),)))
    if not rows:
        raise ValueError(f"截至 {_fmt(as_of)} 没有已结算的 Gate TWAP 配对样本")
    return rows


def load_previews(db):
    return {(row["start"], row["at"]): row["payload"] for row in db.execute(PREVIEW_SQL)}


def book_imbalance(payload, at):
    """Ask-depth imbalance of complementary Up/Down contracts at this quote."""
    if not payload:
        return None
    try:
        data = json.loads(payload) if isinstance(payload, str) else payload
        sides = data["sides"]
        stamps = [int(sides[side]["book_at_ms"]) for side in SIDES]
        if not all((at - 10) * 1000 <= stamp < (at + 1) * 1000 for stamp in stamps):
            return None
        if abs(stamps[0] - stamps[1]) > 3000:
            return None

        def depth(side):
            return sum(float(size) / (i + 1) for i, (_, size) in enumerate(sides[side]["asks"]))

        up, down = depth("up"), depth("down")
        if not (math.isfinite(up) and math.isfinite(down)) or up + down <= 0:
            return None
        return (down - up) / (down + up)
    except (KeyError, TypeError, ValueError, AttributeError, json.JSONDecodeError):
        return None


def _book_features(sample, previews):
    imbalance = book_imbalance(previews.get((sample.quote.start, sample.quote.at)), sample.quote.at)
    return (*gate_model.model_features("market_twap", sample.features), 0.0 if imbalance is None else imbalance)


def _clip(p):
    return min(1.0 - 1e-6, max(1e-6, float(p)))


def _logit(p):
    p = _clip(p)
    return math.log(p / (1 - p))


def _sigmoid(x):
    return 1.0 / (1.0 + math.exp(-max(-30.0, min(30.0, x))))


def shrink_probability(market, original, weight=SHRINK):
    """Shrink original log-odds towards the market log-odds; weight=0 is market."""
    if weight == 1:
        return _clip(original)
    if weight == 0:
        return _clip(market)
    return _sigmoid(_logit(market) + weight * (_logit(original) - _logit(market)))


def split_samples(samples):
    """Same 50/25/25 split as gate_twap.validate_stage, with a causality audit.

    A label is usable in a segment only if its *settled_at* is strictly before
    the next segment's first quote timestamp. Holdout is never passed to a fit
    or rule selection here.
    """
    n = len(samples)
    if n < 4:
        raise ValueError("至少需要 4 个样本才能进行 50/25/25 时间切分")
    half, three = n // 2, n * 3 // 4
    train_boundary, calibration_boundary = samples[half].quote.at, samples[three].quote.at
    training = [s for s in samples[:half] if s.settled_at is not None and s.settled_at < train_boundary]
    calibration = [s for s in samples[half:three]
                   if s.settled_at is not None and s.settled_at < calibration_boundary]
    holdout = list(samples[three:])
    audit = {
        "total": n, "cut_index_half": half, "cut_index_three_quarters": three,
        "training": len(training), "calibration": len(calibration), "holdout": len(holdout),
        "dropped_from_training": half - len(training),
        "dropped_from_calibration": (three - half) - len(calibration),
        "train_boundary_at": train_boundary, "calibration_boundary_at": calibration_boundary,
        "training_labels_before_calibration": all(s.settled_at < train_boundary for s in training),
        "calibration_labels_before_holdout": all(s.settled_at < calibration_boundary for s in calibration),
        "holdout_labels_present": all(s.settled_at is not None for s in holdout),
        "holdout_used_for_fit_or_selection": False,
    }
    for key, seq in (("training", training), ("calibration", calibration), ("holdout", holdout)):
        audit[f"{key}_first_at"] = seq[0].quote.at if seq else None
        audit[f"{key}_last_at"] = seq[-1].quote.at if seq else None
        settled = [s.settled_at for s in seq if s.settled_at is not None]
        audit[f"{key}_last_settled"] = max(settled) if settled else None
    audit["strictly_causal"] = bool(
        audit["training_labels_before_calibration"] and audit["calibration_labels_before_holdout"]
        and audit["holdout_labels_present"] and training and calibration and holdout)
    return training, calibration, holdout, audit


def fit_stage(stage, training, previews, existing):
    """Fit all existing candidates plus the pre-registered challengers on training only."""
    examples = gate_twap.stage_examples(training)
    candidates = dict(gate_model.model_candidates(examples))
    book_examples = [Example(s.quote.at, _book_features(s, previews), float(s.actual == "up"))
                     for s in training]
    book_weights = fit(book_examples, offsets=[gate_model.market_log_odds(s.features) for s in training])
    kind = existing.get("model_kind") or "original"
    weights = existing.get("weights")
    if weights is None or (kind not in candidates and kind != "market"):
        kind, weights = "original", candidates["original"]
    return {"candidates": candidates, "book_weights": book_weights,
            "current_kind": kind, "current_weights": weights}


def predict(sample, candidate, models, previews):
    values = sample.features
    if candidate == "market":
        return gate_model.model_probability("market", [], values)
    if candidate == "original":
        return gate_model.model_probability("original", models["candidates"]["original"], values)
    if candidate == "current":
        return gate_model.model_probability(models["current_kind"], models["current_weights"], values)
    if candidate == "market_twap":
        return gate_model.model_probability("market_twap", models["candidates"]["market_twap"], values)
    if candidate == "shrink50":
        market = gate_model.model_probability("market", [], values)
        original = gate_model.model_probability("original", models["candidates"]["original"], values)
        return shrink_probability(market, original)
    if candidate == "market_twap_book":
        return probability(models["book_weights"], _book_features(sample, previews),
                           offset=gate_model.market_log_odds(values))
    raise ValueError(f"unknown candidate: {candidate}")


def brier(probs, outcomes):
    return sum((p - y) ** 2 for p, y in zip(probs, outcomes)) / len(probs)


def log_loss(probs, outcomes):
    return -sum(y * math.log(_clip(p)) + (1 - y) * math.log(1 - _clip(p))
                for p, y in zip(probs, outcomes)) / len(probs)


def hit_count(probs, outcomes):
    return sum(p != 0.5 and (p > 0.5) == bool(y) for p, y in zip(probs, outcomes))


def probability_metrics(probs, outcomes, market_probs=None):
    n = len(probs)
    hits = hit_count(probs, outcomes)
    result = {"samples": n, "brier": brier(probs, outcomes), "log_loss": log_loss(probs, outcomes),
              "hits": hits, "accuracy": hits / n, "abstain": sum(p == 0.5 for p in probs),
              "hit_lower_95": accuracy(n, hits).lower}
    if market_probs is not None:
        diffs = [(p - y) ** 2 - (m - y) ** 2 for p, m, y in zip(probs, market_probs, outcomes)]
        delta = mean(diffs)
        se = stdev(diffs) / math.sqrt(n) if n > 1 else 0.0
        result.update({"delta_brier_vs_market": delta, "se_delta_brier": se,
                       "z_vs_market": delta / se if se > 0 else None})
    return result


def calibration_bins(probs, outcomes):
    bins = []
    for low, high in zip(BIN_EDGES, BIN_EDGES[1:]):
        idx = [i for i, p in enumerate(probs) if low <= p < high]
        if idx:
            bins.append({"low": low, "high": high, "samples": len(idx),
                         "predicted": mean(probs[i] for i in idx),
                         "observed": mean(outcomes[i] for i in idx)})
    return bins


def expected_calibration_error(bins, n):
    return sum(b["samples"] / n * abs(b["predicted"] - b["observed"]) for b in bins)


def existing_candidate_table(candidates, calibration, holdout):
    outcomes = [float(s.actual == "up") for s in holdout]
    rows = []
    for kind in EXISTING_KINDS:
        weights = candidates[kind]
        cal_scores = gate_twap.stage_scores(kind, weights, calibration)
        ho_scores = gate_twap.stage_scores(kind, weights, holdout)
        ho_probs = [up for _, up, _ in ho_scores]
        rows.append({"kind": kind,
                     "calibration_brier": sum((up - float(a == "up")) ** 2 for _, up, a in cal_scores) / len(cal_scores),
                     "holdout_brier": brier(ho_probs, outcomes),
                     "holdout_log_loss": log_loss(ho_probs, outcomes),
                     "holdout_hits": hit_count(ho_probs, outcomes)})
    best = min(rows, key=lambda row: row["calibration_brier"])
    return rows, best["kind"]


def block_stability(holdout, hold_probs, blocks=4):
    n = len(holdout)
    bounds = [n * i // blocks for i in range(blocks + 1)]
    out = []
    for i in range(blocks):
        chunk = holdout[bounds[i]:bounds[i + 1]]
        ys = [float(s.actual == "up") for s in chunk]
        out.append({"first_at": chunk[0].quote.at, "last_at": chunk[-1].quote.at, "samples": len(chunk),
                    "brier": {cid: brier(hold_probs[cid][bounds[i]:bounds[i + 1]], ys) for cid in CANDIDATES}})
    return out


def entry_experiment(calibration, holdout, cal_probs, hold_probs):
    """Use gate_twap's own calibration-selected entry rules and fee/payout replay."""
    result = {}
    for cid in CANDIDATES:
        cal_entries = [(s.quote, p, s.actual) for s, p in zip(calibration, cal_probs[cid])
                       if not skip_congested(s.congestion, p)]
        hold_entries = [(s.quote, p, s.actual) for s, p in zip(holdout, hold_probs[cid])
                        if not skip_congested(s.congestion, p)]
        sides = {}
        for side in SIDES:
            cutoff, cap, selected = gate_twap.select_entry_rule(cal_entries, side)
            test = gate_twap.evaluate(hold_entries, side, cutoff, cap)
            sides[side] = {"cutoff": cutoff, "price_cap": cap, "calibration": selected, "holdout": test,
                           "qualified": bool(selected["qualified"] and test["qualified"])}
        result[cid] = sides
    return result


def _reproduces_existing(entries, directions):
    for side in SIDES:
        probe = entries["current"][side]
        ref = directions[side]
        if (probe["cutoff"], probe["price_cap"]) != (ref["cutoff"], ref["price_cap"]):
            return False
        if (probe["holdout"]["samples"], probe["holdout"]["hits"]) != (ref["samples"], ref["hits"]):
            return False
        if abs(probe["holdout"]["net_usdt"] - ref["net_usdt"]) > 1e-6 or probe["qualified"] != ref["qualified"]:
            return False
    return True


def existing_summary(validated):
    keys = ("ready", "rounds", "training_rounds", "calibration_rounds", "validation_rounds",
            "model_kind", "hits", "original_hits", "model_brier", "market_brier",
            "validation_start", "validation_end")
    out = {key: validated.get(key) for key in keys}
    out["directions"] = {side: {k: d.get(k) for k in
                                ("samples", "hits", "accuracy", "lower", "net_usdt", "qualified", "cutoff", "price_cap")}
                         for side, d in validated.get("directions", {}).items()}
    out["weights"] = validated.get("weights")
    return out


def run_stage(stage, samples, previews):
    training, calibration, holdout, audit = split_samples(samples)
    validated = gate_twap.validate_stage(samples)
    models = fit_stage(stage, training, previews, validated)
    existing_rows, brier_best = existing_candidate_table(models["candidates"], calibration, holdout)
    outcomes = [float(s.actual == "up") for s in holdout]
    market_probs = [predict(s, "market", models, previews) for s in holdout]
    hold_probs = {cid: [predict(s, cid, models, previews) for s in holdout] for cid in CANDIDATES}
    cal_probs = {cid: [predict(s, cid, models, previews) for s in calibration] for cid in CANDIDATES}
    metrics = {cid: probability_metrics(hold_probs[cid], outcomes, market_probs) for cid in CANDIDATES}
    bins = {cid: calibration_bins(hold_probs[cid], outcomes) for cid in CANDIDATES}
    ece = {cid: expected_calibration_error(bins[cid], len(outcomes)) for cid in CANDIDATES}
    entries = entry_experiment(calibration, holdout, cal_probs, hold_probs)
    valid_previews = sum(book_imbalance(previews.get((s.quote.start, s.quote.at)), s.quote.at) is not None
                         for s in samples)
    return {
        "samples": len(samples), "audit": audit,
        "preview_coverage": {"samples": len(samples), "valid_imbalance": valid_previews},
        "existing_gate": existing_summary(validated), "existing_candidates": existing_rows,
        "calibration_brier_best": brier_best,
        "reproduces_existing_gate": _reproduces_existing(entries, validated["directions"]),
        "holdout_metrics": metrics, "calibration_bins": bins, "ece": ece,
        "blocks": block_stability(holdout, hold_probs), "entries": entries,
    }


def shadow_summary(db, as_of):
    """Compact read-only summary of existing shadow challengers (lazy import)."""
    from . import gate_shadow

    raw = gate_shadow.report(db, int(as_of))
    independent = raw.get("independent", {})
    calibration = raw.get("calibration", {})
    flow = raw.get("spot_flow", {})
    return {
        "book_path": {"rounds": raw.get("rounds"), "brier": raw.get("brier"), "passed": raw.get("passed")},
        "price_v2": {"rounds": independent.get("rounds"), "market_brier": independent.get("market", {}).get("brier"),
                     "price_brier": independent.get("price", {}).get("brier"), "passed": independent.get("passed")},
        "calibration": {"rounds": calibration.get("rounds"), "market_brier": calibration.get("brier", {}).get("market"),
                        "direction_brier": calibration.get("brier", {}).get("direction_up"),
                        "passed": calibration.get("passed")},
        # flow_report has no "passed" field; treat a missing pass flag as not passed.
        "spot_flow": {"rounds": flow.get("predicted_rounds"), "market_brier": flow.get("brier", {}).get("market"),
                      "direction_brier": flow.get("brier", {}).get("direction_up"),
                      "passed": bool(flow.get("passed"))},
    }


def build_conclusion(stages):
    flags = {}
    any_qualified = False
    for stage, result in stages.items():
        metrics = result["holdout_metrics"]
        qualified = {cid: [side for side in SIDES if result["entries"][cid][side]["qualified"]]
                     for cid in CANDIDATES}
        any_qualified = any_qualified or any(qualified.values())
        flags[stage] = {
            "current_brier_worse_than_market": metrics["current"]["brier"] > metrics["market"]["brier"],
            "current_brier_delta_z": metrics["current"]["z_vs_market"],
            "market_twap_brier_delta_z": metrics["market_twap"]["z_vs_market"],
            "book_brier_delta_vs_market_twap": metrics["market_twap_book"]["brier"] - metrics["market_twap"]["brier"],
            "qualified_directions": qualified,
        }
    return {
        "exploratory": True,
        "production_ready": False,
        "live_gate_changed": False,
        "thresholds_relaxed": False,
        "thresholds": {"target": TARGET, "min_samples": MIN_SAMPLES, "min_edge": gate_twap.MIN_EDGE,
                       "cutoffs": list(gate_twap.CUTOFFS), "price_caps": list(gate_twap.PRICE_CAPS)},
        "any_candidate_qualified": any_qualified,
        "flags": flags,
        "verdict": ("不调整现行放行门槛，Gate 保持 observe-only；仅将 market_twap 作为 shadow-only 候选，"
                    "待全新时段验证。" if not any_qualified else
                    "回溯验证中有候选达到交易门槛，但仍非前瞻独立证据，不能直接上线。"),
        "caveat": ("所有可用标签（截至固定快照）均已被历史报告和 challenger 查看；本结果是回溯性、探索性的，"
                   "不是前瞻 OOS，不能作为上线依据。"),
        "next_step": ("冻结 market_twap 定义（不改参数），在快照之后的新轮次上 shadow-only 记录并对比 market/original；"
                      "保留 60% 置信下限、≥40 方向样本、MIN_EDGE 与 price cap，不放宽；"
                      "只有新时段 Brier/log-loss 优于市场且交易门槛通过后才讨论切换。"),
    }


def run_lab(db_path=DEFAULT_GATE_DB, as_of=SNAPSHOT_AS_OF, with_shadow=False):
    path = Path(db_path).expanduser().resolve()
    if not path.is_file():
        raise FileNotFoundError(f"找不到 Gate DB: {path}")
    as_of = int(as_of)
    with closing(connect_readonly(path)) as db:
        rows = load_rows(db, as_of)
        previews = load_previews(db)
        samples = gate_twap.stage_samples(rows, congestion_at=congestion_reader(db))
        shadow = shadow_summary(db, as_of) if with_shadow else None
    stages = {}
    for stage in ("open", "middle"):
        if stage not in samples or not samples[stage]:
            raise ValueError(f"快照缺少 {stage} 阶段样本")
        stages[stage] = run_stage(stage, samples[stage], previews)
    result = {
        "meta": {"as_of": as_of, "as_of_local": _fmt(as_of), "db": str(path),
                 "read_only": True, "network": False, "rows": len(rows),
                 "note": "Retrospective, exploratory only; pinned snapshot; no live gate or DB changed."},
        "stages": stages,
        "conclusion": build_conclusion(stages),
    }
    if shadow is not None:
        result["shadow"] = shadow
    return result


def render_text(result):
    meta, conclusion = result["meta"], result["conclusion"]
    lines = [f"Gate model lab snapshot {meta['as_of_local']} (read-only, exploratory)",
             "stage   n     tr/cal/ho   model           brier   market  hits   z_vs_mkt",
             "-" * 78]
    for stage in ("open", "middle"):
        item = result["stages"][stage]
        current = item["holdout_metrics"]["current"]
        market = item["holdout_metrics"]["market"]
        lines.append(f"{stage:6s}  {item['samples']:4d}  {item['audit']['training']}/{item['audit']['calibration']}/"
                     f"{item['audit']['holdout']}  {item['existing_gate']['model_kind']:14s}  "
                     f"{current['brier']:.5f} {market['brier']:.5f}  {current['hits']:3d}   "
                     f"{current['z_vs_market']:+.2f}")
        for cid in CHANGES:
            m = item["holdout_metrics"][cid]
            lines.append(f"        {cid:22s} brier={m['brier']:.5f} d={m['delta_brier_vs_market']:+.5f} "
                         f"z={m['z_vs_market'] if m['z_vs_market'] is None else round(m['z_vs_market'], 2)}")
    qualified = {s: {cid: [side for side in SIDES if result['stages'][s]['entries'][cid][side]['qualified']]
                     for cid in CANDIDATES} for s in ("open", "middle")}
    lines += [f"causal split: {[result['stages'][s]['audit']['strictly_causal'] for s in ('open', 'middle')]}",
              f"reproduces gate_twap: {[result['stages'][s]['reproduces_existing_gate'] for s in ('open', 'middle')]}",
              f"qualified directions: {qualified}",
              f"production_ready={conclusion['production_ready']} thresholds_relaxed={conclusion['thresholds_relaxed']}",
              conclusion["verdict"]]
    return "\n".join(lines)


def main(argv=None):
    parser = argparse.ArgumentParser(description="Gate 5m TWAP 阶段模型只读复核")
    parser.add_argument("--db", type=Path, default=DEFAULT_GATE_DB)
    parser.add_argument("--as-of", default=None, help=f"快照时间（ISO 或 epoch 秒），默认 {SNAPSHOT_AS_OF}")
    parser.add_argument("--json", action="store_true", help="输出完整 JSON")
    parser.add_argument("--with-shadow", action="store_true", help="附现有 shadow challenger 摘要（仍只读）")
    args = parser.parse_args(argv)
    result = run_lab(args.db, parse_as_of(args.as_of), with_shadow=args.with_shadow)
    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=2, allow_nan=False))
    else:
        print(render_text(result))


if __name__ == "__main__":
    main()
