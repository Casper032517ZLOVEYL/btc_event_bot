"""Offline, time-ordered V8 research. No wallet access."""

from collections import defaultdict
import numpy as np
from sklearn.linear_model import LogisticRegression
from . import v8_policy as p, v8_gate as gate, v4_marks
from .v4_batch import SYMS, START, END, DAY, generate, identity
from .v4_models import learner, matrix, calibration_line
from .v4_frozen import export_head
from .v4_replay import simulate
from .v6_raw import replay, label


def marks(sym, first, end):
    if end != END or first < gate.FIRST:
        raise ValueError("Unexpected archive dates")
    data = v4_marks.load(sym)
    for stop in range(START, first, -DAY):
        data.update(v4_marks.load(sym, stop - DAY, stop))
    if set(data) != set(range(first, end, 300)):
        raise ValueError("Missing mark grid")
    return data


def partition(rows, start, end):
    return [e for e in rows if start <= e.s.at and e.s.at + 1800 < end]


def measure(rows, execution, pools=None, models=None, triple=False):
    scored = []
    for e in rows:
        if pools is not None and not p.accepted(e.s, pools):
            continue
        if models is None:
            scored.append((0.0, e))
        else:
            f = p.forecast(models, e.s)
            if f and f["allowed"]:
                scored.append((f["expected"], e))
    result, trades = replay(scored, (execution, p.MODE))
    if triple:
        extra, _ = simulate(scored, execution, p.MODE, 3, engine=p)
        result.update(triple_net=extra["net"], triple_flags=extra["flags"], triple_trades=extra["trades"])
    return result, trades


def evaluate(rows, model):
    base, _ = measure(rows, model["execution"], model["pools"])
    m, records = measure(rows, model["execution"], model["pools"], model)
    m["reference"] = base
    return m, records


def screen(train, start, end, execution):
    if any(e.s.at < start or e.s.at + 1800 >= end for e in train):
        raise ValueError("Not training data")
    classified = defaultdict(list)
    for e in train:
        classified[p.group(e.s), int(e.s.features[0])].append(e)
    cuts = [start + ((end - start) // DAY * i // 3) * DAY for i in range(4)]
    raw, pools = {}, {}
    for g in p.GROUPS:
        for i in range(len(p.STYLES)):
            windows = []
            for a, b in zip(cuts, cuts[1:]):
                m, _ = measure(partition(classified[g, i], a, b), execution, triple=True)
                windows.append(dict(m, start=a, end=b))
            issues = gate.raw_issues(windows)
            raw[f"{g}-{i}"] = dict(windows=windows, issues=issues)
            if not issues:
                pools.setdefault(g, []).append(i)
            print(
                execution,
                g,
                i,
                sum(w["trades"] for w in windows),
                round(sum(w["net"] for w in windows), 3),
                issues,
                flush=True,
            )
    return raw, pools


def label_end(e, mode):
    from .v6_policy import minutes
    stop = e.s.at + minutes(mode) * 60
    return min(stop, e.calendar - 60) if hasattr(e, "calendar") else stop


def independent(rows, execution, styles, g, mode=p.MODE):
    key = (execution, mode)
    out = []
    busy = {}
    for e in sorted(rows, key=lambda r: r.s.at):
        if p.group(e.s) != g or e.s.features[0] not in styles or e.s.at < busy.get(e.s.symbol, 0):
            continue
        if key not in e.outcomes:
            e.outcomes[key] = label(e, key)
        if e.outcomes[key] is not None:
            out.append(e)
            busy[e.s.symbol] = label_end(e, mode)
    return out


def fit_one(train, cal, execution, mode=p.MODE):
    diag = dict(train=len(train), calibration=len(cal))
    if len(train) < gate.MIN_TRAIN or len(cal) < gate.MIN_CAL:
        return None, dict(diag, issue="训练或校准样本不足")
    if max(label_end(e, mode) for e in train) >= min(e.s.at for e in cal):
        raise ValueError("Overlapping labels")
    key = (execution, mode)
    y, cy = [np.array([e.outcomes[key][0] for e in part]) for part in (train, cal)]
    if not np.isfinite(y).all() or not np.isfinite(cy).all():
        raise ValueError("Invalid return")
    if any(min(sum(x > 0), sum(x <= 0)) < 10 for x in (y, cy)):
        return None, dict(diag, issue="单侧结果样本不足")
    x = matrix(train, p.FIELDS)
    lo, hi = np.quantile(x, [0.01, 0.99], axis=0)
    x = np.clip(x, lo, hi)
    cx = np.clip(matrix(cal, p.FIELDS), lo, hi)
    win = learner(False, True).fit(x, y > 0)
    net = learner(False, False).fit(x, y)
    logits = win.decision_function(cx).reshape(-1, 1)
    calibration = LogisticRegression(C=1.0).fit(logits, cy > 0)
    prob = calibration.predict_proba(logits)[:, 1]
    slope, offset = calibration_line(net.predict(cx), cy)
    gain, loss = y[y > 0].mean(), -y[y <= 0].mean()
    diag.update(
        slope=slope,
        prob_slope=float(calibration.coef_[0, 0]),
        break_even=float(loss / (gain + loss)),
        brier=float(np.mean((prob - (cy > 0)) ** 2)),
    )
    if not gate.qualified(diag):
        return None, dict(diag, issue="校准未通过")
    return (
        dict(
            diag,
            win=export_head(win),
            net=export_head(net),
            lo=lo.tolist(),
            hi=hi.tolist(),
            prob_bias=float(calibration.intercept_[0]),
            offset=offset,
        ),
        diag,
    )


def fit(train, cal, execution, pools, cutoff):
    if any(e.s.at + 1800 >= cutoff for e in cal + train):
        raise ValueError("Future information")
    heads, diag = {}, {}
    for g, styles in pools.items():
        tr, ca = [independent(part, execution, styles, g) for part in (train, cal)]
        head, diag[g] = fit_one(tr, ca, execution)
        if head:
            heads[g] = head
    return (
        dict(
            version=8,
            execution=execution,
            mode=p.MODE,
            plan=p.PLAN,
            tier_id=p.TIER_ID,
            cutoff=cutoff,
            features=list(p.FEATURES),
            factors=list(p.FACTORS),
            models=heads,
            pools={k: pools[k] for k in heads},
        ),
        diag,
    )


def development(first):
    preview = first == START
    if not preview and first != gate.FIRST:
        raise ValueError("Incomplete history")
    select = END - (6 if preview else 9) * DAY
    cal = select - 6 * DAY
    data, audit = generate(SYMS, first, END, policy=p, mark_loader=marks)
    parts = [partition(data, a, b) for a, b in ((first, cal), (cal, select), (select, END))]
    train, ca, rows = parts
    report = dict(
        version=8,
        plan=p.PLAN,
        first=first,
        end=END,
        preview=preview,
        audit=audit,
        counts=list(map(len, parts)),
        results={},
        choice=None,
        historical_passed=False,
        wallet_changed=False,
        stage="preview" if preview else "rejected_in_selection",
    )
    candidates = {}
    for execution in p.EXECUTIONS:
        raw, pools = screen(train, first, cal, execution)
        model, diag = fit(train, ca, execution, pools, select)
        item = dict(raw=raw, diagnostics=diag, model_id=identity(model), metrics=None, records=[])
        report["results"][execution] = item
        if not model["models"]:
            continue
        m, records = evaluate(rows, model)
        item.update(metrics=m, records=records)
        if gate.selected(m, records, select, END):
            candidates[execution] = model
    if not gate.complete(audit, (END - first) // DAY):
        report["stage"] = "invalid_data"
    elif candidates and not preview:
        winner = max(candidates, key=lambda k: report["results"][k]["metrics"]["stress_net"])
        model = candidates[winner]
        report.update(choice=winner, stage="selected", model_id=identity(model))
        return report, model
    return report, None
