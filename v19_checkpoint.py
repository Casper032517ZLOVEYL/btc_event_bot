"""Paired diagnostics on development exits only. Never feeds the strategy."""

import csv
import json
from copy import copy
from math import isclose
from . import v19_replay as sim
from .v4_replay import quote, potential_liquidation
from .v14_report import utc
from .v14_policy import CHECKEXIT

OUTPUT = sim.OUT / "OKX-V19-checkpoints.csv"


def paired(t, event):
    start = event.s.at
    if (
        start != t["signal"]
        or t["symbol"] != event.s.symbol
        or t["closed"] != start + 1800
        or t["reason"] != CHECKEXIT
    ):
        raise ValueError("Unmatched checkpoint")
    p = sim.Engine("v11").open_position(event, "hold240", t["entry"], t["qty"])
    for now in range(t["at"] + 1, start + p.timeout + 1):
        ask = quote(event, now)
        if ask is None:
            raise ValueError("Incomplete exit path")
        if now == t["closed"]:
            original = copy(p)
            fill = original.advance(now, ask, ask, ask, ask)
            if not fill or fill[1] != CHECKEXIT or not isclose(original.net, t["net"], abs_tol=1e-8):
                raise ValueError("Checkpoint not reproduced")
            # Only this isolated copy ignores the time check. Preserve stops, trailing and funding.
            p.checked = True
        result = p.advance(now, ask, ask, ask, ask)
        if result:
            mmr = max(sim.paper.PAPER_TIERS[t["symbol"]][1], sim.paper.TIERS[t["symbol"]][1])
            if (
                now <= t["closed"]
                or potential_liquidation(event, p.entry, t["lev"], mmr, t["at"], now) is not False
            ):
                raise ValueError("Invalid counterfactual path")
            return dict(
                symbol=t["symbol"],
                signal_utc=utc(start),
                net=t["net"],
                continued=p.net,
                delta=p.net - t["net"],
                exit_utc=utc(now),
                reason=result[1],
            )
    raise ValueError("Unsettled counterfactual")


def main():
    dev = json.loads(sim.DEVELOPMENT.read_text())
    sim.verify(dev, sim.DEV)
    raw, ratios, _ = sim.development()
    events = sim.select(raw, ratios)
    all_rows = []
    for k in ("v16", "v19"):
        lookup = {(e.s.symbol, e.s.at): e for e in events[k]}
        rows = [
            dict(rule=k, **paired(t, lookup[t["symbol"], t["signal"]]))
            for t in dev["results"][k]["full"]["records"]
            if t["reason"] == CHECKEXIT
        ]
        print(
            k,
            len(rows),
            sum(t["continued"] > 0 for t in rows),
            sum(t["continued"] for t in rows),
            sum(t["delta"] for t in rows),
        )
        all_rows.extend(rows)
    with OUTPUT.open("w", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=list(all_rows[0]))
        writer.writeheader()
        writer.writerows(all_rows)


if __name__ == "__main__":
    main()
