"""Frozen V3.3 study, matched V3.2 baseline and feature ablations."""

import argparse, hashlib
from collections import Counter
from dataclasses import replace
from pathlib import Path
from statistics import mean

from . import v33_recent as recent
from .v3_history import ROOT, store
from .v32_data import LAST, DAY, read, SYMBOLS
from .v31_study import fit
from .v3_policy import accept
from .v3_study import split
from .v32_policy import model_id, calibration_issue
from .v32_study import eligible, load, metrics
from .v33_policy import TARGET, FIELDS, EXTRA, TREND, RELATIVE, MARKET, enrich, group, expected_net

PLAN = "a8fa59279f694c8bdb1cf327a90a45ae83ea5145a319cc10f898afde428f825c"
ENDS = (LAST - 56 * DAY, LAST - 28 * DAY, LAST)
VARIANTS = {"full": (), "baseline": EXTRA, "no_trend": TREND, "no_relative": RELATIVE, "no_market": MARKET}


def histories(end, sym):
    rows = read(ROOT / f"bars-{end}-28", sym)
    if end == LAST:
        rows.extend(b for b in read(ROOT / f"bars-{recent.START}-1", sym) if b[0] >= end)
        rows.extend(read(recent.DIR, sym)["bars"])
    if any(b[0] != end - 28 * DAY + i * 300 for i, b in enumerate(rows)):
        raise ValueError(f"Noncontiguous history for {sym}")
    return rows


def context(items, end):
    by_sym = {sym: histories(end, sym) for sym in SYMBOLS.values()}
    aligned = []
    drops = Counter()
    for e in items:
        s = e.s
        index = (s.at - (end - 28 * DAY)) // 300
        batch = {sym: by_sym[sym][index - 49 : index] for sym in group(s.symbol)}
        new = enrich(s, batch)
        if new:
            aligned.append(replace(e, s=new, outcomes={}))
        else:
            drops[s.symbol] += 1
    return aligned, dict(drops)


def variant(items, omit):
    # Constant columns are removed by scaling or ignored by trees. Do not change
    # the execution features or the signal population between comparisons.
    if not omit:
        return items

    def mask(s):
        return replace(s, features=tuple(0.0 if k in omit else v for k, v in zip(FIELDS, s.features)))

    return [replace(e, s=mask(e.s), outcomes={}) for e in items]


def evaluate(items, m):
    if not items:
        return (
            dict(
                candidates=0,
                trades=0,
                wins=0,
                pf=None,
                drawdown=0.0,
                net=0.0,
                stress_net=0.0,
                positive_ev=0,
                labels=0,
                mae=None,
                error_bias=None,
            ),
            [],
        )
    result, trades = metrics(items, m, predict=expected_net)
    labels = eligible(items)
    err = [expected_net(m, e.s) - e.outcomes["split"] for e in labels]
    result.update(
        labels=len(err), mae=mean(map(abs, err)) if err else None, error_bias=mean(err) if err else None
    )
    return result, trades


def train_model(items, end, history_days=28):
    train = eligible(split(items, end - history_days * DAY, end - 15 * DAY))
    cal = eligible(split(items, end - 15 * DAY, end - 12 * DAY))
    select = split(items, end - 12 * DAY, end - 9 * DAY)
    if not train or not cal or not select:
        raise ValueError("Insufficient data")
    models = {}
    scores = {}
    for name in ("ridge", "lightgbm"):
        m = fit(train, cal, "split", name, end, fields=FIELDS, predict=expected_net, target=TARGET)
        key = m["choice"]
        scores[key] = evaluate(select, m)[0]
        models[key] = m
    active = [k for k, v in scores.items() if v["trades"]]
    choice = max(active or list(scores), key=lambda k: (scores[k]["stress_net"], scores[k]["net"]))
    model = models[choice]
    return model, dict(
        choice=choice,
        train=len(train),
        calibration=len(cal),
        selection=scores,
        cutoff=end,
        model_id=model_id(model),
        slope=model["slope"],
        plan=PLAN,
        version=3,
    )


def run(end):
    if hashlib.sha256(Path(__file__).with_name("OKX_V33_PLAN.md").read_bytes()).hexdigest() != PLAN:
        raise ValueError("Study plan changed")
    raw, missing, conflicts = load(end, 28)
    if end == LAST:
        extra, a, b = load(recent.START, 1, source=recent.setups(), stop=recent.END)
        missing += a
        conflicts += b
        raw += extra
    samples, drops = context(raw, end)
    out = ROOT / f"context-{end}"
    out.mkdir(exist_ok=True)
    results = {}
    for name, omit in VARIANTS.items():
        batch = variant(samples, omit)
        model, report = train_model(batch, end)
        report.update(
            variant=name,
            missing=missing,
            conflicts=conflicts,
            raw=len(raw),
            context_drops=drops,
            windows=[],
        )
        if name == "full":
            store(out / "model.json", model)
            model = read(out, "model")
        for i in (9, 6, 3):
            start = end - i * DAY
            seg = split(batch, start, start + 3 * DAY)
            report["windows"].append(dict(start=start, end=start + 3 * DAY, **evaluate(seg, model)[0]))
        test = split(batch, end - 9 * DAY, end)
        total, fills = evaluate(test, model)
        report.update(total)
        report["calibration_issue"] = calibration_issue(report, model)
        report["passed"] = bool(
            name == "full"
            and accept(report)
            and not report["calibration_issue"]
            and not missing
            and not conflicts
        )
        results[name] = report
        print(
            end,
            name,
            report["choice"],
            "train/cal",
            report["train"],
            report["calibration"],
            {k: report[k] for k in ("candidates", "trades", "net", "stress_net", "mae", "passed")},
            flush=True,
        )
        if name == "full":
            if end == LAST:
                report["additional"] = evaluate(split(batch, end, recent.START), model)[0]
                report["recent"] = evaluate(split(batch, recent.START, recent.END), model)[0]
            store(out / "trades.json", fills)
            store(out / "report.json", report)
    store(out / "comparison.json", results)


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--end", type=int, required=True, choices=ENDS)
    run(ap.parse_args().end)
