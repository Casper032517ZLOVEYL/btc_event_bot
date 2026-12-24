"""V6 paper-only trade sizing and exit policy, shared by historical and streaming quotes."""

from dataclasses import dataclass
from decimal import Decimal
from hashlib import sha256
import json
from math import floor, isfinite
from pathlib import Path
from .swap_paper import FEE, SLIP
from .v3_policy import RISK, adverse
from .v4_policy import Runner, PORTFOLIO_RISK, FEATURES
from .v5_policy import context, confirmed, ASSETS, passed

PLAN = "06a305fd2b03973fc0dc453c2236e4b96bda0a6c853e7918c0332fd02632bec4"
TIER_ID = "953a538ff929600c99de465ffa1453604fca3c0d61b965d89acfca57452cffa0"
MINUTES = (30, 60, 120, 240)
FOCUS = (2, 5)
CHECKPOINT = 1800
MAX_LEVERAGE = 10
COST = FEATURES.index("cost_r")


def read_tiers():
    raw = Path(__file__).with_name("v6_tiers.json").read_bytes()
    if sha256(raw).hexdigest() != TIER_ID:
        raise ValueError("Binance tier snapshot mismatch")
    tiers = json.loads(raw)["tiers"]
    for sym, r in tiers.items():
        if not (
            r["symbol"] == sym + "USDT"
            and 0 < r["mmr"] < 1
            and 0 < r["cap"] < 1e12
            and type(r["maximum"]) is int
            and 1 <= r["maximum"] <= 1000
        ):
            raise ValueError("Invalid tier")
    return tiers


TIERS = read_tiers()


def quote_horizon(s):
    # Other families are needed only for a like-for-like sizing count.
    return max(MINUTES) * 60 if s.features[0] in FOCUS else 45


def risk_terms(s, px, tick, mult=1):
    tier = TIERS.get(s.symbol)
    if not tier or not all(isfinite(x) and x > 0 for x in (px, tick, s.distance, mult)):
        return None
    if mult < 1 or s.side not in (-1, 1) or s.distance >= px:
        return None
    # Budget for the more expensive short-side stop and adverse rounding on either side.
    stop = px + s.distance
    exit_bound = stop * (1 + mult * SLIP) + tick
    unit = exit_bound - px + (px + exit_bound) * FEE * mult
    mmr = tier["mmr"]
    # Bound liquidation on either side using the higher stressed mark. Do not
    # reject the trade solely because it would be unsafe at the exchange maximum.
    buffer = 4 * unit / px
    rate = mmr + FEE * mult
    leverage = min(MAX_LEVERAGE, tier["maximum"], floor(1 / (buffer + (1 + buffer) * rate)))
    if leverage < 1 or 1 / leverage - buffer < (1 + buffer) * rate:
        return None
    return unit, leverage, mmr


def sizing(s, px, spec, depth, equity, free, reserved, mult=1):
    if len(s.features) != len(FEATURES) or not all(map(isfinite, s.features)):
        return None
    tick, contract, lot, minimum = (spec[k] for k in ("tickSz", "ctVal", "lotSz", "minSz"))
    if not all(
        isfinite(x) and x > 0 for x in (depth, equity, free, contract, lot, minimum, s.features[-1])
    ):
        return None
    if not isfinite(reserved) or reserved < 0 or s.features[COST] < 0:
        return None
    terms = risk_terms(s, px, tick, mult)
    if not terms:
        return None
    unit, lev, mmr = terms
    fraction = RISK * (0.5 if s.features[-2] else 1.0) / max(1, 4 * s.features[COST])
    budget = min(equity * fraction, equity * PORTFOLIO_RISK - reserved)
    if budget <= 0:
        return None
    unit_limit = min(
        budget / unit,
        min(equity * 0.5, TIERS[s.symbol]["cap"]) / px,
        free / (px * (1 / lev + mult * FEE)),
    )
    # Stay on the instrument's decimal grid. A floating product such as
    # 0.1 * 0.1 otherwise turns ten available lots into nine.
    lot_d, ct_d = Decimal(str(lot)), Decimal(str(contract))
    n = min(Decimal(str(unit_limit)) // (ct_d * lot_d), Decimal(str(min(depth, s.features[-1]))) // lot_d)
    contracts = n * lot_d
    if contracts < Decimal(str(minimum)):
        return None
    return float(contracts * ct_d), lev, mmr, unit


def minutes(mode):
    for value in MINUTES:
        if mode == f"hold{value}":
            return value
    raise ValueError("Unknown holding period")


@dataclass
class ProtectedRunner(Runner):
    timeout: int = CHECKPOINT
    funding_cut: int = 0
    checked: bool = False

    @classmethod
    def create(cls, s, px, qty, spec, mode, calendar):
        if calendar <= s.at + CHECKPOINT + 60:
            raise ValueError("Funding too close")
        p = cls.open(s, px, qty, spec, mode)
        p.funding_cut = calendar - 60
        p.timeout = min(minutes(mode) * 60, p.funding_cut - s.at)
        return p

    def advance(self, now, high, low, close, first, multiplier=1, force=None):
        if not force and now >= self.funding_cut:
            force = "资金费前退出"
        if (
            not force
            and not self.checked
            and self.timeout > CHECKPOINT
            and now >= self.signal.at + CHECKPOINT
        ):
            self.checked = True
            px = adverse(close, -self.signal.side, self.tick, multiplier)
            net = self.net + self.left * (
                (px - self.entry) * self.signal.side - (px + self.entry) * FEE * multiplier
            )
            if net <= 0 and self.signal.side * (close - self.stop) > 0:
                force = "延长前净收益不足"
        return super().advance(now, high, low, close, first, multiplier, force)


def open_position(e, mode, px, qty):
    return ProtectedRunner.create(e.s, px, qty, e.spec, mode, e.calendar)


def valid_selection(history, model, choice):
    """Reconstruct the raw pools and selection decision before a V6 paper release."""
    from .v34_data import START, DAY
    from .v4_policy import MAX_DD

    execution = model["execution"]
    mode = model["mode"]
    if not (
        history["version"] == model["version"] == 6
        and model["tier_id"] == history["tier_id"] == TIER_ID
        and model["plan"] == history["plan"] == PLAN
        and model["state"] == "rule"
        and execution in ("market", "limit")
        and minutes(mode) in MINUTES
        and model["family"] in ("linear", "tree", "meta")
        and model["models"]
        and set(model["models"]).issubset(ASSETS)
    ):
        return False
    dev = history["development"]
    group = dev["groups"][f"{execution}-{mode}"]
    pools = {asset: [] for asset in ASSETS}
    for asset in ASSETS:
        for style in FOCUS:
            row = group["raw"][f"{asset}-{style}"]
            windows = row["windows"]
            if (
                row["asset"] != asset
                or row["style"] != style
                or [(w["start"], w["end"]) for w in windows]
                != [(START + a * DAY, START + b * DAY) for a, b in ((0, 4), (4, 8), (8, 13))]
                or any(not isfinite(w["gross"]) or w["trades"] < 0 for w in windows)
                or passed(windows) != row["passed"]
            ):
                return False
            if row["passed"]:
                pools[asset].append(style)
    expected = [
        f"{method}-hold{length}-rule-{family}"
        for length in MINUTES
        for method in ("market", "limit")
        for family in ("linear", "tree", "meta")
    ]
    if set(dev["results"]) != set(expected):
        return False
    valid = []
    for tag in expected:
        m = dev["results"][tag]["selection"]
        if (
            m["trades"] > 0
            and m["stress_trades"] > 0
            and not m["flags"]
            and not m["stress_flags"]
            and all(isfinite(m[k]) and m[k] > 0 for k in ("net", "stress_net"))
            and all(0 <= m[k] < MAX_DD for k in ("drawdown", "stress_dd"))
        ):
            valid.append(tag)
    if not valid or max(valid, key=lambda tag: dev["results"][tag]["selection"]["stress_net"]) != choice:
        return False
    result = dev["results"][choice]
    return (
        dev["choice"] == choice
        and result["status"] == "可比较"
        and pools == group["pools"] == model["pools"]
        and all(
            pools[a]
            and not result["calibration"][a].get("issue")
            and result["calibration"][a]["calibration"] >= 20
            and result["calibration"][a]["slope"] > 0
            for a in model["models"]
        )
    )
