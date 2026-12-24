"""Shared paper admission criteria. No ML dependencies."""

from math import isfinite
from . import v8_policy as p
from .v4_policy import MAX_DD
from .v34_data import DAY, END, START
from .v4_frozen import identity
from .v7_gate import beats
from .okx_swaps import SYMBOLS

MIN_TRAIN, MIN_CAL = 120, 40
FIRST = START - 14 * DAY


def clean(m):
    return (
        not m["flags"]
        and not m["stress_flags"]
        and all(0 <= m[k] < MAX_DD for k in ("drawdown", "stress_dd"))
        and all(isfinite(m[k]) for k in ("net", "stress_net"))
    )


def raw_issues(w):
    if len(w) != 3 or not all(map(clean, w)):
        return ["数据或风控异常"]
    net = [m["net"] for m in w]
    tests = (
        (sum(m["trades"] for m in w) >= 60, "不足60笔"),
        (sum(m["clusters"] for m in w) >= 40, "独立时段不足"),
        (sum(x > 0 for x in net) >= 2, "盈利分段不足"),
        (sum(net) > 0, "含费亏损或持平"),
        (sum(m["stress_net"] for m in w) > 0, "双倍成本未盈利"),
        (sum(net) - max(net) > 0, "依赖最佳分段"),
    )
    return [reason for ok, reason in tests if not ok]


def viable(m):
    return clean(m) and beats(m) and (m["pf"] or 0) > 1.3 and isfinite(m["pf"]) and clean(m["reference"])


def selected(m, records, start, end):
    if not viable(m) or m["trades"] < 30 or m["clusters"] < 20 or len(records) != m["trades"]:
        return False
    daily = {}
    folds = [0.0, 0.0, 0.0]
    for t in records:
        if not start <= t["at"] < t["closed"] < end or not isfinite(t["net"]):
            return False
        day = t["at"] // DAY
        daily[day] = daily.get(day, 0.0) + t["net"]
        folds[(t["at"] - start) * 3 // (end - start)] += t["net"]
    return (
        len(daily) >= 4
        and min(folds) > 0
        and abs(sum(folds) - m["net"]) < 1e-6
        and m["net"] > max(daily.values())
    )


def complete(audit, days):
    return set(audit) == set(SYMBOLS.values()) and all(
        r["matched_bars"] == days * 288 and r["seconds"] == days * DAY and not r["stale_with_trades"]
        for r in audit.values()
    )


def qualified(m):
    return (
        m["train"] >= MIN_TRAIN
        and m["calibration"] >= MIN_CAL
        and not m.get("issue")
        and m["slope"] > 0
        and m["prob_slope"] > 0
        and 0 < m["break_even"] < 1
    )


def valid_selection(h, model):
    if (
        h["preview"]
        or h["version"] != 8
        or h["plan"] != p.PLAN
        or h["first"] != FIRST
        or h["end"] != END
        or not complete(h["audit"], 42)
        or identity(model) != h["model_id"]
        or model["version"] != 8
        or model["tier_id"] != p.TIER_ID
        or model["plan"] != p.PLAN
        or model["cutoff"] != END - 9 * DAY
        or model["features"] != list(p.FEATURES)
        or model["factors"] != list(p.FACTORS)
        or model["mode"] != p.MODE
        or not model["models"]
        or h["frozen_at"] < END
    ):
        return False
    eligible = {}
    for execution in p.EXECUTIONS:
        item = h["results"][execution]
        pools = {}
        for g in p.GROUPS:
            passed = []
            for i in range(len(p.STYLES)):
                w = item["raw"][f"{g}-{i}"]["windows"]
                if [(r["start"], r["end"]) for r in w] != [
                    (FIRST + j * 9 * DAY, FIRST + (j + 1) * 9 * DAY) for j in range(3)
                ]:
                    return False
                if not raw_issues(w):
                    passed.append(i)
            if passed and qualified(item["diagnostics"][g]):
                pools[g] = passed
        if pools and selected(item["metrics"], item["records"], END - 9 * DAY, END):
            eligible[execution] = item["metrics"]["stress_net"]
        if execution == model["execution"]:
            if (
                pools != model["pools"]
                or set(pools) != set(model["models"])
                or item["model_id"] != identity(model)
            ):
                return False
            for g, head in model["models"].items():
                if not qualified(head) or any(head[k] != v for k, v in item["diagnostics"][g].items()):
                    return False
    return bool(eligible) and max(eligible, key=eligible.get) == model["execution"] == h["choice"]


def history_ok(h):
    m = h["overall"]
    start = (h["frozen_at"] // DAY + 1) * DAY
    return (
        h["test_start"] == start
        and complete(h["test_audit"], 9)
        and viable(m)
        and m["trades"] >= 300
        and m["wins"] * 2 >= m["trades"]
        and m["win_rate"] >= 0.5
        and (m["payoff"] or 0) >= 1.5
        and [(w["start"], w["end"]) for w in h["windows"]]
        == [(start + i * DAY, start + (i + 3) * DAY) for i in (0, 3, 6)]
        and all(viable(w[k]) for w in h["windows"] for k in ("fixed", "rolling", "expanding"))
    )


def approved(bundle, now):
    h, b, model = bundle["history"], bundle["blind"], bundle["model"]
    return (
        valid_selection(h, model)
        and h["historical_passed"] is True
        and history_ok(h)
        and h["model_id"] == b["model_id"] == bundle["model_id"]
        and b["start"] == h["test_start"] + 9 * DAY
        and b["end"] == b["start"] + 3 * DAY
        and b["end"] <= now
        and complete(b["audit"], 3)
        and viable(b["metrics"])
    )
