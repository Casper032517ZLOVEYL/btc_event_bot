"""One locked, three-UTC-day prospective check after a historical pass only."""

from concurrent.futures import ProcessPoolExecutor
import json
import os
import subprocess
import time
from urllib.request import urlopen
from .v4_batch import OUT, DAY, END, PLAN
from .v4_collect import SYMS, jobs, collect_one
from .v4_frozen import identity, forecast
from .v4_replay import generate, simulate
from .v3_history import fetch, store
from .v4_marks import load
from .v4_release import stage
from .storage import DEFAULT_INDEX_DB


def run(history):
    version = history.get("version", 4)
    policy = None
    if version == 5:
        from . import v5_policy as policy
    if version == 6:
        from . import v6_policy as policy
    if version == 7:
        from . import v7_policy as policy
    if (
        version not in (4, 5, 6, 7)
        or not history["historical_passed"]
        or history["preview"]
        or history["plan"] != (policy.PLAN if policy else PLAN)
    ):
        raise ValueError("No validated candidate")
    key = history["model_id"]
    m = json.loads((OUT / f"OKX-V{version}-frozen-{key}.json").read_text())
    if identity(m) != key or m["version"] != version:
        raise ValueError("Frozen model changed")
    if version == 6 and not policy.valid_selection(history, m, history["development"]["choice"]):
        raise ValueError("Unverified V6 selection")
    if version == 7:
        from .v7_gate import valid_selection

        if not valid_selection(history, m, history["development"]["choice"]):
            raise ValueError("Unverified V7 selection")
    start = (history["frozen_at"] // DAY + 1) * DAY
    end = start + 3 * DAY
    # Last trade archive is a UTC+8 calendar day, available after end + 16h.
    if time.time() < end + 17 * 3600:
        return dict(stage="needs_fresh_blind_test", start=start, end=end, check_after=end + 17 * 3600)
    path = OUT / f"OKX-V{version}-blind-{key}.json"
    if path.exists():
        blind = json.loads(path.read_text())
    else:
        for delay in (60, 300, 1800, 7200, 0):
            try:
                folder = fetch(end, 4)
                with ProcessPoolExecutor(max_workers=8) as pool:
                    list(pool.map(collect_one, jobs(start, end)))
                for sym in SYMS:
                    load(sym, start, end, True)
                break
            except (RuntimeError, OSError) as exc:
                if not delay:
                    raise
                print("Retrying prospective public archives", delay, exc, flush=True)
                time.sleep(delay)
        data, audit = generate(SYMS, start, end, fresh=folder, policy=policy)
        signals = []
        for e in data:
            result = forecast(m, e.s)
            if result and result["allowed"]:
                signals.append((result["expected"], e))
        engine = policy if version in (6, 7) else None
        metrics, records = simulate(signals, m["execution"], m["mode"], 1, engine=engine)
        stress, _ = simulate(signals, m["execution"], m["mode"], 2, engine=engine)
        if version == 7:
            from .v7_screen import control

            metrics["reference"] = control(data, (m["execution"], m["mode"]), m["pools"], m["state"])
        metrics.update(
            stress_dd=stress["drawdown"],
            stress_flags=stress["flags"],
            stress_net=stress["net"],
            stress_trades=stress["trades"],
        )
        blind = dict(
            model_id=key,
            start=start,
            end=end,
            audit=audit,
            metrics=metrics,
            records=records,
            source_conflicts=sum(r["stale_with_trades"] for r in audit.values()),
        )
        store(path, blind)
    bundle = dict(history=history, blind=blind, model=m, model_id=key)
    if not stage(DEFAULT_INDEX_DB, bundle):
        return dict(stage="rejected_in_blind_test", metrics=blind["metrics"])
    subprocess.run(
        ["launchctl", "kickstart", "-k", f"gui/{os.getuid()}/local.btc-event-bot.dashboard"], check=True
    )
    for _ in range(30):
        time.sleep(2)
        try:
            with urlopen("http://127.0.0.1:18765/api/gate/walk-forward", timeout=4) as r:
                t = json.load(r)["trial"]
            if t and t.get("strategy") == f"V{version}" and t["principal"] == 1000 and t["start"] >= end:
                return dict(stage="paper_started", start=t["start"], metrics=blind["metrics"])
        except (OSError, ValueError, KeyError):
            continue
    raise RuntimeError("Paper restart not verified")
