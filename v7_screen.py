"""Separate market direction, realistic execution, cost stress and ML contribution."""

from . import v7_policy as policy
from .v4_replay import order, quote, potential_liquidation
from .v6_raw import replay, split, CAPITAL
from .v4_batch import START, CAL, DAY
from .v7_models import scores


def label(e, key):
    fill = order(e, key[0], 1)
    if not fill:
        return None
    at, px, depth = fill
    terms = policy.sizing(e.s, px, e.spec, depth, CAPITAL, CAPITAL, 0)
    if not terms:
        return None
    qty, lev, mmr, _ = terms
    p = policy.open_position(e, key[1], px, qty)
    mfe = mae = 0.0
    done = False
    for t in range(at + 1, e.s.at + p.timeout + 1):
        x = quote(e, t)
        if x is None:
            return None
        if t <= at + 900:
            displacement = e.s.side * (x - px) / e.s.distance
            mfe = max(mfe, displacement)
            mae = max(mae, -displacement)
        if not done and p.advance(t, x, x, x, x):
            if t >= e.calendar or potential_liquidation(e, px, lev, mmr, at, t) is not False:
                return None
            done = True
        # Observe the full counterfactual 15-minute path, even after an early stop.
        if done and t >= at + 900:
            return p.net / (qty * e.s.distance), mfe, mae
    raise ValueError("Missing outcome")


def labels(rows, key):
    for e in rows:
        if key not in e.outcomes:
            e.outcomes[key] = label(e, key)


def screen(training, key, prior):
    if any(e.s.at >= CAL for e in training):
        raise ValueError("Train only")
    raw = {}
    pools = {a: [] for a in policy.ASSETS}
    for asset in policy.ASSETS:
        for style in range(len(policy.STYLES)):
            rows = [e for e in training if e.asset == asset and e.s.features[0] == style]
            windows = []
            for a, b in ((0, 4), (4, 8), (8, 13)):
                start, stop = START + a * DAY, START + b * DAY
                m, _ = replay([(0.0, e) for e in split(rows, start, stop)], key, False)
                windows.append(dict(m, start=start, end=stop))
            name = f"{asset}-{style}"
            book = policy.passed(windows)
            admitted = prior[name]["passed"] and book
            if admitted:
                pools[asset].append(style)
            raw[name] = dict(
                windows=windows,
                book=book,
                admitted=admitted,
                **{k: sum(w[k] for w in windows) for k in ("trades", "gross", "net", "fees", "extended")},
            )
    return raw, pools


def control(rows, key, pools, state):
    items = [(0.0, e) for e in rows if policy.accepted(e.s, pools) and policy.permitted(e.s, state)]
    return replay(items, key)[0]


def evaluate(rows, bundle, reference=None):
    key = bundle["execution"], bundle["mode"]
    if reference is None:
        reference = control(rows, key, bundle["pools"], bundle["state"])
    m, records = replay(scores(bundle, rows), key)
    m["reference"] = reference
    return m, records
