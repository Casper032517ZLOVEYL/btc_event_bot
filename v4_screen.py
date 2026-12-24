"""Single-pass OKX research screen. No account, approval or ledger writes."""
import json
from pathlib import Path
from time import monotonic

import numpy as np
from .v31_study import fit, calibration_line
from .v32_policy import calibration_issue
from .v34_data import START, END, UNIVERSE, DAY
from .v34_policy import STYLES, FIELDS, style, expected_net
from .v34_study import generate, split, evaluate, entry, quote
from .v35_policy import AdaptivePosition, MODE
from .v3_policy import Position, size_for, HORIZON
from .swap_paper import CAPITAL

TRAIN_END = END - 15 * DAY
CAL_END = END - 12 * DAY
DEV_END = END - 9 * DAY
EXITS = {"split": Position, "fixed": Position, MODE: AdaptivePosition}
MIN_TEST = 300  # Proposed research target only, not a change to the wallet rules.


def label(e, mode):
    """Reuse identical fills and precomputed split labels. Reject missing quotes."""
    px, cap = entry(e, 1)
    qty = size_for(e.s, px, e.spec, CAPITAL, CAPITAL, cap)
    p = EXITS[mode].open(e.s, px, qty, e.spec, mode)
    for t in range(e.s.at + e.lag + 1, e.s.at + HORIZON * 300 + 1):
        x = quote(e, t)
        if x is None:
            raise ValueError("Incomplete training path")
        if p.advance(t, x, x, x, x):
            return p.net / (qty * e.s.distance)
    raise ValueError("Unclosed training position")


def prepare(rows):
    labeled = [e for e in rows if 'split' in e.outcomes]
    train = split(labeled, START, TRAIN_END)
    cal = split(labeled, TRAIN_END, CAL_END)
    for e in train + cal:
        for mode in EXITS:
            if mode not in e.outcomes:
                e.outcomes[mode] = label(e, mode)
    return train, cal, split(rows, CAL_END, DEV_END)


def folds(rows):
    """Three disjoint forecast blocks. Purge any target crossing a cutoff."""
    for end in (TRAIN_END - 3 * DAY, TRAIN_END, CAL_END):
        start = end - 3 * DAY
        yield split(rows, START, start), split(rows, start, end)


def fitted(a, b, mode, family, cutoff):
    return fit(a, b, mode, family, cutoff, fields=FIELDS, predict=expected_net,
               target="screen_net_r", small_sample_tree=True)


def expanding_fit(blocks, mode, family):
    # Keep the final 13-day fit frozen. Only the calibration line uses earlier
    # predictions, each from a model that had not yet seen its forecast block.
    predictions, outcomes = [], []
    for a, b in blocks:
        model = fitted(a, b, mode, family, b[0].s.at)
        model.update(slope=1.0, intercept=0.0)
        predictions.extend(expected_net(model, e.s) for e in b)
        outcomes.extend(e.outcomes[mode] for e in b)
    slope, intercept = calibration_line(np.asarray(predictions), np.asarray(outcomes))
    model.update(slope=slope, intercept=intercept)
    return model


def screen(train, cal, selection, mode, family, expanding=False):
    models = {}
    details = {}
    for name in STYLES:
        a = [e for e in train if style(e.s) == name]
        b = [e for e in cal if style(e.s) == name]
        blocks = list(folds(a + b)) if expanding else [(a, b)]
        info = details[name] = dict(train=len(a), calibration=sum(len(y) for _, y in blocks))
        if any(not x or not y for x, y in blocks):
            info['issue'] = '训练或校准段缺失'
            continue
        if info['calibration'] < 20:
            info['issue'] = calibration_issue(info, {})
            continue
        model = expanding_fit(blocks, mode, family) if expanding else fitted(a, b, mode, family, TRAIN_END)
        info.update(slope=model['slope'], issue=calibration_issue(info, model))
        if not info['issue']:
            models[name] = model
    result = dict(mode=mode, family=family, expanding=expanding, calibration=details)
    if not models:
        return dict(result, status="校准未通过")
    metrics, _ = evaluate(selection, models, position=EXITS[mode], mode=mode)
    if metrics['gaps'] or metrics['stress_gaps']:
        status = "报价缺口"
    elif not metrics['trades']:
        status = "选型无成交"
    elif metrics['stress_net'] <= 0 or metrics['net'] <= 0:
        status = "选型收益未通过"
    else:
        status = "待独立验证"
    return dict(result, selection=metrics, status=status)


def run():
    start = monotonic()
    # Do not generate quotes or labels from the old nine-day test or additional day.
    rows, counts, _ = generate(START, DEV_END)
    seconds = (DEV_END - START) * len(UNIVERSE)
    if (counts.get('volume_conflicts') != 0 or counts.get('no_context')
            or counts['bars'] * 300 != seconds or counts['book_seconds'] != seconds):
        raise ValueError("Missing or inconsistent inputs")
    train, cal, selection = prepare(rows)
    results = [screen(train, cal, selection, mode, family, expanding)
               for expanding in (False, True)
               for mode in EXITS for family in ('ridge', 'lightgbm')]
    report = dict(start=START, train_end=TRAIN_END, calibration_end=CAL_END,
                  development_end=DEV_END, universe=list(UNIVERSE), counts=counts,
                  selection_candidates=len(selection), results=results,
                  independent_trades_required=MIN_TEST, independent_test_run=False,
                  seconds=round(monotonic() - start, 2))
    out = Path(__file__).resolve().parents[1] / "output" / "OKX-V4-screen.json"
    out.parent.mkdir(exist_ok=True)
    out.write_text(json.dumps(report, ensure_ascii=False, allow_nan=False, indent=2))
    print(out, report['seconds'], flush=True)
    for row in results:
        print(row['expanding'], row['mode'], row['family'], row['status'], row.get('selection'))


if __name__ == '__main__':
    run()
