"""Point-in-time peer and trend factors, shared between OKX paper trading and replay."""

from dataclasses import replace
from math import isfinite
from statistics import median
from .okx_swaps import COINS, STOCKS
from .v32_policy import FIELDS as BASE, calibration_issue, model_id
from .v3_policy import accept, raw_value

TARGET = "context_net_r"
LAGS = (3, 12, 48)
NAMES = ("15m", "1h", "4h")
TREND = tuple("efficiency_" + n for n in NAMES) + ("trend_alignment",)
RELATIVE = tuple(prefix + n for n in NAMES for prefix in ("rank_", "excess_"))
MARKET = tuple(prefix + n for n in NAMES for prefix in ("breadth_", "median_"))
EXTRA = TREND + RELATIVE + MARKET
# Contract sizing reads the final liquidity cap. Entry price uses the existing ATR index.
FIELDS = BASE[:-1] + EXTRA + BASE[-1:]


def group(symbol):
    if symbol in COINS:
        return COINS
    if symbol in STOCKS:
        return STOCKS
    raise ValueError("Unknown instrument")


def profile(bars, at):
    """Use the 49 closes up to and including the close immediately before at."""
    b = bars[-49:]
    if len(b) != 49 or at % 300 or any(row[0] != at - (49 - i) * 300 for i, row in enumerate(b)):
        return None
    if any(not all(map(isfinite, row)) or row[4] <= 0 or row[1] <= 0 or row[5] < 0 for row in b):
        return None
    if b[-1][5] <= 0 or any(abs(y[1] / x[4] - 1) > 0.05 for x, y in zip(b, b[1:])):
        return None
    close = b[-1][4]
    path = [abs(y[4] - x[4]) for x, y in zip(b, b[1:])]
    returns = tuple(close / b[-k - 1][4] - 1 for k in LAGS)
    efficiency = tuple((close - b[-k - 1][4]) / max(sum(path[-k:]), 1e-12) for k in LAGS)
    return returns, efficiency


def enrich(s, histories):
    universe = group(s.symbol)
    if not all(
        sym in histories and histories[sym] and histories[sym][-1][0] == s.at - 300 for sym in universe
    ):
        return None
    own = profile(histories[s.symbol], s.at)
    if not own or histories[s.symbol][-1][4] != s.anchor:
        return None
    peers = [profile(histories[sym], s.at) for sym in universe if sym != s.symbol]
    peers = [p[0] for p in peers if p is not None]
    if 2 * len(peers) < len(universe) - 1:
        return None
    d = s.side
    returns, eff = own
    trend = tuple(v * d for v in eff) + (sum(d * v > 0 for v in returns) / len(returns),)
    relative = []
    market = []
    for own_ret, others in zip(returns, zip(*peers)):
        center = median(others)
        rank = sum((own_ret > v) - (own_ret < v) for v in others) / len(others)
        breadth = sum((v > 0) - (v < 0) for v in others) / len(others)
        relative.extend((d * rank, d * (own_ret - center)))
        market.extend((d * breadth, d * center))
    return replace(s, features=s.features[:-1] + trend + tuple(relative + market) + s.features[-1:])


def expected_net(model, s):
    if (
        model.get("fields") != list(FIELDS)
        or len(s.features) != len(FIELDS)
        or not all(map(isfinite, s.features))
    ):
        raise ValueError("Invalid V3.3 context")
    x = [max(lo, min(hi, v)) for v, lo, hi in zip(s.features, model["lower"], model["upper"])]
    score = raw_value(model, x) * model["slope"] + model["intercept"]
    if not isfinite(score):
        raise ValueError("Invalid forecast")
    return score


def validated(r, m):
    return (
        r.get("passed") is True
        and accept(r)
        and not calibration_issue(r, m)
        and m.get("version") == 3
        and m.get("target") == TARGET
        and m.get("fields") == list(FIELDS)
        and m.get("mode") == "split"
        and m.get("cutoff") == r["cutoff"]
        and m.get("choice") == r["choice"]
        and r.get("model_id") == model_id(m)
        and r.get("missing") == 0
        and r.get("conflicts") == 0
        and r.get("variant") == "full"
    )
