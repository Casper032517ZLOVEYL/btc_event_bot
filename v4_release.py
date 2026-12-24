"""Check matched, complete historical and new-data proof before creating a paper approval."""

from pathlib import Path
import json
import math
import os
import time
from .v4_frozen import identity
from .v4_policy import FEATURES, MAX_DD
from .okx_swaps import SYMBOLS
from .v34_data import DAY, END

PLAN = "d3bf01201a063fdc4af6857136e46f7026df6e873cf25ebb574707f18065c726"


def profitable(m, strict=False):
    nums = [
        m[k] for k in ("net", "pf", "drawdown", "stress_net", "stress_dd", "win_rate", "avg_net", "payoff")
    ]
    if not all(isinstance(x, (int, float)) and math.isfinite(x) for x in nums):
        return False
    return (
        m["trades"] > 0
        and m["stress_trades"] > 0
        and not m["flags"]
        and not m["stress_flags"]
        and m["net"] > 0
        and m["stress_net"] > 0
        and m["pf"] > 1.3
        and 0 <= m["drawdown"] < MAX_DD
        and 0 <= m["stress_dd"] < MAX_DD
        and m["avg_net"] > 0
        and (
            not strict
            or (
                m["trades"] >= 300
                and m["wins"] * 2 >= m["trades"]
                and m["win_rate"] >= 0.5
                and m["payoff"] >= 1.5
            )
        )
    )


def approved(bundle):
    try:
        h, b, m = bundle["history"], bundle["blind"], bundle["model"]
        if m.get("version") == 8:
            from .v8_gate import approved as approved_v8

            return approved_v8(bundle, time.time())
        key = identity(m)
        choice = "-".join(m[k] for k in ("execution", "mode", "state", "family"))
        plan = PLAN
        if m["version"] == 5:
            from .v5_policy import PLAN as plan, valid_selection

            if not valid_selection(h, m, choice):
                return False
        if m["version"] == 6:
            from .v6_policy import PLAN as plan, valid_selection

            if not valid_selection(h, m, choice):
                return False
        if m["version"] == 7:
            from .v7_policy import PLAN as plan
            from .v7_gate import valid_selection, checks

            if not valid_selection(h, m, choice) or not checks(h, b):
                return False
        return (
            m["version"] in (4, 5, 6, 7)
            and m["features"] == list(FEATURES)
            and m["models"]
            and key == bundle["model_id"] == h["model_id"] == b["model_id"]
            and h["plan"] == m["plan"] == plan
            and h["historical_passed"] is True
            and not h["preview"]
            and h["development"]["choice"] == choice
            and m["cutoff"] == END - 9 * DAY
            and h["frozen_at"] >= END
            and b["start"] == (h["frozen_at"] // DAY + 1) * DAY
            and b["end"] == b["start"] + 3 * DAY
            and b["end"] <= time.time()
            and not b["source_conflicts"]
            and all(
                set(a) == set(SYMBOLS.values())
                and all(
                    row["matched_bars"] == 288 * days and row["stale_with_trades"] == 0
                    for row in a.values()
                )
                for a, days in ((h["audit"], 19), (h["test_audit"], 9), (b["audit"], 3))
            )
            and profitable(h["overall"], True)
            and profitable(b["metrics"])
            and [(w["start"], w["end"]) for w in h["windows"]]
            == [(END - n * DAY, END - (n - 3) * DAY) for n in (9, 6, 3)]
            and all(profitable(w[k]) for w in h["windows"] for k in ("fixed", "expanding"))
        )
    except (KeyError, TypeError, ValueError, AttributeError):
        return False


def stage(path, bundle):
    if not approved(bundle):
        return False
    target = path.with_suffix(".v3-approved.json")
    ledger = path.with_suffix(f".okx-v{bundle['model']['version']}-" + bundle["model_id"] + ".sqlite3")
    if ledger.exists() or target.exists():
        raise FileExistsError("Existing ledger or approval")
    tmp = target.with_suffix(".v4-tmp")
    with tmp.open("x") as f:
        json.dump(bundle, f, allow_nan=False)
    try:
        os.link(tmp, target)
    finally:
        tmp.unlink()
    return True
