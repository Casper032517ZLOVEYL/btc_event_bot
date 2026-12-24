"""Recompute the V7 admission decision from evidence, without ML dependencies."""

from math import isfinite
from . import v7_policy as policy
from .v4_policy import MAX_DD
from .v34_data import START, END, DAY
from .v7_long import long_pass, FIRST, BLOCK


def usable(m):
    return (
        m["trades"] > 0
        and m["stress_trades"] > 0
        and not m["flags"]
        and not m["stress_flags"]
        and all(isfinite(m[k]) and m[k] > 0 for k in ("net", "stress_net", "avg_net"))
        and all(0 <= m[k] < MAX_DD for k in ("drawdown", "stress_dd"))
    )


def beats(m):
    base = m["reference"]
    return (
        usable(m)
        and base["trades"] > 0
        and not base["flags"]
        and not base["stress_flags"]
        and all(isfinite(base[k]) and m[k] > base[k] for k in ("net", "avg_net"))
    )


def keys():
    for mode in policy.MODES:
        for execution in policy.EXECUTIONS:
            for state in policy.STATES:
                for family in policy.FAMILIES:
                    yield "-".join((execution, mode, state, family))


def verify_history(long):
    if (
        long["first"] != FIRST
        or long["end"] != START
        or set(long["audit"]) != set(policy.TIERS)
        or any(
            a["first"] != FIRST
            or a["end"] != START
            or a["bars"] != (START - FIRST) // 300
            or a["rates"] < 1
            or len(a["sha256"]) != 64
            for a in long["audit"].values()
        )
    ):
        return False
    for a in policy.ASSETS:
        for i in range(len(policy.STYLES)):
            r = long["rows"][f"{a}-{i}"]
            w = r["windows"]
            if (
                [(v["start"], v["end"]) for v in w]
                != [(FIRST + k * BLOCK, FIRST + (k + 1) * BLOCK) for k in range(4)]
                or any(not isfinite(v["sum_bp"]) or v["n"] < 0 for v in w)
                or r["n"] != sum(v["n"] for v in w)
                or long_pass(w) != r["passed"]
            ):
                return False
    return True


def rebuild(raw, prior):
    pool = {asset: [] for asset in policy.ASSETS}
    for asset in policy.ASSETS:
        for i in range(len(policy.STYLES)):
            name = f"{asset}-{i}"
            r = raw[name]
            windows = r["windows"]
            if (
                [(w["start"], w["end"]) for w in windows]
                != [(START + a * DAY, START + b * DAY) for a, b in ((0, 4), (4, 8), (8, 13))]
                or any(not isfinite(w["gross"]) or w["trades"] < 0 for w in windows)
                or policy.passed(windows) != r["book"]
                or (r["book"] and prior[name]["passed"]) != r["admitted"]
            ):
                raise ValueError("Non-reproducible admission")
            if r["admitted"]:
                pool[asset].append(i)
    return pool


def valid_selection(history, model, choice):
    if not (
        model["version"] == history["version"] == 7
        and model["tier_id"] == history["tier_id"] == policy.TIER_ID
        and history["plan"] == model["plan"] == policy.PLAN
        and model["models"]
        and set(model["models"]).issubset(policy.ASSETS)
        and model["cutoff"] == END - 9 * DAY
        and verify_history(history["long"])
        and choice == "-".join(model[k] for k in ("execution", "mode", "state", "family"))
    ):
        return False
    dev = history["development"]
    if set(dev["results"]) != set(keys()) or choice != dev["choice"]:
        return False
    possible = []
    for tag in keys():
        candidate = dev["results"][tag]
        e, m, state, family = tag.split("-")
        group = dev["groups"][e + "-" + m]
        pool = rebuild(group["raw"], history["long"]["rows"])
        if group["pools"] != pool or group["diagnostic"] != (not any(pool.values())):
            return False
        if not group["diagnostic"] and beats(candidate["selection"]):
            possible.append(tag)
    if (
        not possible
        or max(possible, key=lambda tag: dev["results"][tag]["selection"]["stress_net"]) != choice
    ):
        return False
    g = dev["groups"][model["execution"] + "-" + model["mode"]]
    result = dev["results"][choice]
    return (
        g["pools"] == model["pools"]
        and result["status"] == "可比较"
        and all(
            g["pools"][asset]
            and result["calibration"][asset]["train"] >= 20
            and result["calibration"][asset]["calibration"] >= 20
            and not result["calibration"][asset].get("issue")
            and result["calibration"][asset]["prob_slope"] > 0
            and result["calibration"][asset]["slope"] > 0
            for asset in model["models"]
        )
    )


def checks(history, blind):
    return (
        beats(history["overall"])
        and beats(blind["metrics"])
        and all(beats(w[k]) for w in history["windows"] for k in ("fixed", "expanding"))
    )
