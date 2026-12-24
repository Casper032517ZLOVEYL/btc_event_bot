"""Retrospective execution diagnostics only. Never imported by the entry rules."""

from math import isclose
from statistics import median
import csv, json
from . import v16_replay as v
from .v14_policy import CHECKEXIT
from .v4_replay import quote
from .v3_policy import adverse
from .swap_paper import FEE
from .v14_report import utc


def review(t, e):
    if t["closed"] != e.s.at + 1800 or t["reason"] != CHECKEXIT:
        raise ValueError("Not a checkpoint exit")
    if t["side"] != -1 or t["symbol"] != e.s.symbol or t["signal"] != e.s.at:
        raise ValueError("Wrong signal")
    pos = v.r.policy.Engine("v11").open_position(e, "hold240", t["entry"], t["qty"])
    peak = float("-inf")
    first = None
    seconds = 0
    for now in range(t["at"] + 1, t["closed"] + 1):
        ask = quote(e, now)
        if ask is None:
            raise ValueError("Missing ask")
        px = adverse(ask, 1, pos.tick)
        mark = pos.net + pos.left * (pos.entry - px - (pos.entry + px) * FEE)
        if mark > 0:
            seconds += 1
            first = first or now - t["at"]
        peak = max(peak, mark)
        closed = pos.advance(now, ask, ask, ask, ask)
        if closed and (now != t["closed"] or closed[1] != CHECKEXIT):
            raise ValueError("Position path mismatch")
    if not closed or not isclose(t["net"], pos.net, abs_tol=1e-8):
        raise ValueError("Checkpoint did not reconcile")
    return dict(
        symbol=t["symbol"],
        signal_utc=utc(t["signal"]),
        entry_utc=utc(t["at"]),
        net=t["net"],
        best_mark_after_cost=peak,
        seconds_positive=seconds,
        first_positive_seconds=first,
    )


def main():
    dev = json.loads(v.DEVELOPMENT.read_text())
    v.verify(dev, v.DEV)
    rows, _, audit = v.development_events()
    if dev["audit"] != audit:
        raise ValueError("Wrong cache")
    details = []
    for k in ("v11", "raw", "v16"):
        lookup = {(e.s.symbol, e.s.at): e for e in rows[k]}
        subset = [
            dict(rule=k, **review(t, lookup[t["symbol"], t["signal"]]))
            for t in dev["results"][k]["full"]["records"]
            if t["reason"] == CHECKEXIT
        ]
        details.extend(subset)
        good = [x for x in subset if x["seconds_positive"]]
        print(
            k,
            len(subset),
            len(good),
            sum(x["net"] for x in subset),
            median(x["best_mark_after_cost"] for x in subset) if subset else None,
        )
    if details:
        with (v.OUT / "OKX-V16-checkpoints.csv").open("w", newline="") as f:
            writer = csv.DictWriter(f, fieldnames=list(details[0]))
            writer.writeheader()
            writer.writerows(details)


if __name__ == "__main__":
    main()
