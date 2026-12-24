"""Local direction checks for dashboard forecasts. No order or private APIs."""

import hashlib, json, subprocess, sqlite3
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
from .storage import DEFAULT_INDEX_DB
from . import binance_events as bn
from .gate_price_calibration import slope, logit, sigmoid
from .v3_history import store

OUT = Path(__file__).resolve().parents[1] / "output"
ARCHIVE = DEFAULT_INDEX_DB.parent / "binance-index-archives"


def fetch(day):
    date = f"2026-12-{day:02}"
    name = f"BTCUSDT-1m-{date}.zip"
    url = "https://data.binance.vision/data/futures/um/daily/indexPriceKlines/BTCUSDT/1m/" + name
    path = ARCHIVE / date
    if path.with_suffix(".sha").exists():
        return

    def get(u):
        return subprocess.check_output(["curl", "-q", "-fsS", "--max-time", "25", "--retry", "3", u])

    checksum = get(url + ".CHECKSUM")
    blob = get(url)
    if checksum.decode().split() != [hashlib.sha256(blob).hexdigest(), name]:
        raise ValueError(date)
    path.with_suffix(".zip").write_bytes(blob)
    path.with_suffix(".sha").write_bytes(checksum)


def spaced(rows):
    until = 0
    for t, p, y in rows:
        if t >= until:
            yield t, p, y
            until = t + bn.DURATION


def check_binance():
    with ThreadPoolExecutor(4) as pool:
        list(pool.map(fetch, range(13, 21)))
    path = DEFAULT_INDEX_DB.with_suffix(".binance.json")
    model = bn.valid_model(json.loads(path.read_text()))
    data = bn.read_archives(ARCHIVE)
    data = {t: v for t, v in data.items() if t < model["end"] + 8 * 86400}

    def scores(a, b):
        return [
            (x.at, bn.probability(model["weights"], x.features), x.outcome) for x in bn.examples(data, a, b)
        ]

    val = list(spaced(scores(model["valid_start"], model["test_start"])))
    scale = slope([(0, logit(p), y) for _, p, y in val], 1.0, 0.2, 5.0)

    def report(rows):
        total = len(rows)

        def loss(k):
            return sum((sigmoid(logit(p) * k) - y) ** 2 for _, p, y in rows) / total

        return dict(n=total, raw=loss(1), calibrated=loss(scale))

    end = model["end"]
    if max(data) + 60 != end + 8 * 86400:
        raise ValueError("Unexpected archive boundary")
    after = scores(end, end + 8 * 86400)

    def compare(rows):
        chosen = list(spaced((t, p, y) for t, p, y in rows if bn.candidate(p, model["cutoffs"])))
        raw = shrunk = 0.0
        for _, p, y in chosen:
            side = bn.candidate(p, model["cutoffs"])
            hit = int(y == float(side == "up"))
            raw += (max(p, 1 - p) - hit) ** 2
            shrunk += (bn.candidate_confidence(model, side) - hit) ** 2
        return dict(n=len(chosen), raw=raw / len(chosen), shrunk=shrunk / len(chosen))

    prior = scores(model["test_start"], end)
    historical = report(list(spaced(prior)))
    new = report(list(spaced(after)))
    return dict(
        scale=scale,
        model=hashlib.sha256(path.read_bytes()).hexdigest(),
        n=len(val),
        historical=historical,
        new=new,
        earlier=compare(prior),
        recent=compare(after),
        top=bn.counts(after, model["cutoffs"]),
        end=end + 8 * 86400,
    )


def check_gate():
    from . import gate_price_calibration as cal, gate_price_model as pm
    from collections import defaultdict

    path = DEFAULT_INDEX_DB.with_suffix(".gate.sqlite3")
    results = defaultdict(dict)
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as db:
        db.execute("BEGIN")
        quotes = defaultdict(list)
        for event, t, p in db.execute(
            "SELECT event_id,at,twap FROM gate_public_quotes ORDER BY event_id,at"
        ):
            quotes[event].append((t, float(p)))
        for event, start, t, p, raw, outcome, target in db.execute(
            """
           SELECT c.event_id,c.start,c.at,c.direction_up,p.up,g.official_outcome,g.target
           FROM gate_price_adjusted c JOIN gate_price_forecasts p USING(start,event_id,at)
           JOIN gate_public_rounds g USING(start,event_id)
           WHERE c.version=? AND p.version=? AND g.final_price_verified=1 AND g.settlement IS NOT NULL
           AND c.at-c.calibrated_through BETWEEN 1 AND 3600 AND p.at-p.trained_through BETWEEN 1 AND 3600
           AND g.official_outcome IN ('Up','Down') AND g.settled_at>=g.start+300
           AND c.at-g.start BETWEEN 60 AND 239 ORDER BY c.start,c.at""",
            (cal.VERSION, pm.VERSION),
        ):
            y = int(outcome == "Up")
            results["first"].setdefault(start, (p, y, raw))
            path = [(ts, v) for ts, v in quotes[event] if t - 60 <= ts <= t]
            if (
                not path
                or path[-1][0] != t
                or path[0][0] > t - 45
                or any(not 0 < b[0] - a[0] < 6 for a, b in zip(path, path[1:]))
            ):
                continue
            v = path[-1][1]
            short, long = [v - next(pr for ts, pr in reversed(path) if ts <= t - h) for h in (15, 30)]
            if min(v, path[-2][1]) > float(target) and long > short > 0:
                side = 1
            elif max(v, path[-2][1]) < float(target) and long < short < 0:
                side = 0
            else:
                continue
            results["trend"].setdefault(start, (side, y, raw))
            if (p if side else 1 - p) >= 0.55:
                results["agreement"].setdefault(start, (p, y, raw))

    def report(group):
        n = len(group)
        if not n:
            return dict(n=0, hits=0)
        return dict(
            n=n, hits=sum((p > 0.5) == y for p, y, _ in group.values()), start=min(group), end=max(group)
        )

    # Compare like-for-like on the same rounds, and separately show the rounds skipped.
    kept = results["agreement"]
    trend = results["trend"]
    results["matched_baseline"] = {t: trend[t] for t in kept}
    results["skipped_baseline"] = {t: row for t, row in trend.items() if t not in kept}
    rows = results["first"]
    metrics = {k: report(g) for k, g in results.items()}
    metrics["paired"] = dict(
        fixed=sum((p > 0.5) == y and trend[t][0] != y for t, (p, y, _) in kept.items()),
        lost=sum((p > 0.5) != y and trend[t][0] == y for t, (p, y, _) in kept.items()),
    )
    metrics["first"].update(
        raw=sum((r - y) ** 2 for p, y, r in rows.values()) / len(rows),
        adjusted=sum((p - y) ** 2 for p, y, r in rows.values()) / len(rows),
    )
    return metrics


if __name__ == "__main__":
    for name, fn in (("Gate-twap-check", check_gate), ("Binance-index-check", check_binance)):
        r = fn()
        store(OUT / (name + ".json"), r)
        print(r, flush=True)
