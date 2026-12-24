"""Raw direction screen. Every partial fill has its own contemporaneous mid."""

from math import isclose
from .v4_replay import simulate
from .v3_study import split
from .v34_data import START, DAY
from .v5_policy import STYLES, ASSETS, passed

EXECUTIONS = ("market", "limit")
MODE = "runner"


class Costs:
    def __init__(self, event, t, position, execution):
        self.event = event
        self.side = position.signal.side
        bid, ask = event.quotes[t - event.s.at - 1, 1:3]
        self.mid = float((bid + ask) / 2)
        self.gross = 0.0
        self.spread = float(ask - bid) * position.qty / 2
        touch = ask if self.side == 1 else bid
        self.limit_delta = (
            float(self.side * (touch - position.entry) * position.qty) if execution == "limit" else 0.0
        )

    def exit(self, t, qty):
        bid, ask = self.event.quotes[t - self.event.s.at - 1, 1:3]
        self.gross += self.side * (float((bid + ask) / 2) - self.mid) * qty
        self.spread += float(ask - bid) * qty / 2

    def result(self, p):
        # The remaining shortfall includes tick rounding and profit fills capped at their trigger.
        slip = self.gross - self.spread + self.limit_delta - p.fees - p.net
        if slip < -1e-7:
            raise ArithmeticError("Execution better than feasible market touch")
        return dict(
            gross=self.gross,
            spread=self.spread,
            limit_delta=self.limit_delta,
            slippage=slip,
            style=int(p.signal.features[0]),
        )


def total(records, metrics):
    numbers = {
        k: sum(r[k] for r in records) for k in ("gross", "spread", "limit_delta", "slippage", "fees", "net")
    }
    if not isclose(
        numbers["gross"]
        - numbers["spread"]
        + numbers["limit_delta"]
        - numbers["slippage"]
        - numbers["fees"],
        metrics["net"],
        abs_tol=1e-7,
    ):
        raise ArithmeticError("Gross-to-net reconciliation failed")
    return dict(
        numbers,
        trades=metrics["trades"],
        flags=metrics["flags"],
        drawdown=metrics["drawdown"],
        clusters=metrics["clusters"],
        skips=metrics["skips"],
    )


def screen(training, cutoff):
    if cutoff != START + 13 * DAY:
        raise ValueError("Unexpected raw screen cutoff")
    result = {}
    pools = {}
    for execution in EXECUTIONS:
        pools[execution] = {a: [] for a in ASSETS}
        for asset in ASSETS:
            for style in range(len(STYLES)):
                rows = [e for e in training if e.asset == asset and e.s.features[0] == style]
                windows = []
                for begin, end in (
                    (START, START + 4 * DAY),
                    (START + 4 * DAY, START + 8 * DAY),
                    (START + 8 * DAY, cutoff),
                ):
                    scored = [(0.0, e) for e in split(rows, begin, end)]
                    m, records = simulate(scored, execution, MODE, 1, attribution=Costs)
                    windows.append(dict(total(records, m), start=begin, end=end, signals=len(scored)))
                fields = ("signals", "trades", "gross", "spread", "limit_delta", "slippage", "fees", "net")
                key = f"{execution}-{asset}-{style}"
                result[key] = dict(
                    execution=execution,
                    asset=asset,
                    style=style,
                    windows=windows,
                    passed=passed(windows),
                    **{k: sum(w[k] for w in windows) for k in fields},
                )
                if result[key]["passed"]:
                    pools[execution][asset].append(style)
                print(
                    key,
                    result[key]["trades"],
                    round(result[key]["gross"], 2),
                    round(result[key]["net"], 2),
                    passed(windows),
                    flush=True,
                )
    return result, pools
