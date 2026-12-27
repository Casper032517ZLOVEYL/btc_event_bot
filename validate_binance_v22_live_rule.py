"""Post-registration replication of the *actual* per-entry rolling live rule.

The frozen V22 audit (``validate_binance_v22.py``) refits a 365-day cohort table once
per calendar quarter and applies it to the whole quarter.  The live process instead
recomputes the trailing 365-day table for every entry start.  This script replays the
same three periods with that per-entry rolling definition (900-second whole-minute
subset, labels matured at least 30 minutes before entry) and compares the candidate
with the frozen original baseline.  It is a post-hoc robustness check, not the
pre-registered acceptance test.

No writes to live DBs; no network.
"""

from __future__ import annotations

import argparse
import json
from collections import Counter
from pathlib import Path

from . import binance_v22 as v22
from .validate_binance_v22 import DEFAULT_DATA, PERIODS, V21_CACHE, V22_CACHE, data, history

OUT = Path(__file__).parent / "output"
FILES = {
    "main": "Binance-V22-audit.json",
    "replication": "Binance-V22-replication.json",
    "unseen": "Binance-V22-unseen.json",
}


def quarters(first, stop):
    from .validate_binance_v22 import quarters as q

    return q(first, stop)


def entry_rolling(rows, first, stop, threshold=v22.THRESHOLD, window_days=v22.ROLLING_DAYS):
    """Per-entry trailing window; returns metrics, quarter nets and entry count."""
    rows = sorted(rows, key=lambda r: r["t"])
    groups = {}
    lo = hi = 0
    taken = []
    quarter_nets = []
    quarter_entries = []
    for start, end in quarters(first, stop):
        pairs = []
        for r in rows:
            t = r["t"]
            if not (start <= t < end - 600):
                continue
            left = t - window_days * 86400
            cutoff = t - 1800
            while hi < len(rows) and rows[hi]["t"] + 600 < cutoff:
                key = rows[hi]["key"]
                hit = rows[hi]["hit"]
                h, n = groups.get(key, (0, 0))
                groups[key] = (h + hit, n + 1)
                hi += 1
            while lo < hi and rows[lo]["t"] < left:
                key = rows[lo]["key"]
                hit = rows[lo]["hit"]
                h, n = groups[key]
                groups[key] = (h - hit, n - 1)
                lo += 1
            if not r["base"]:
                continue
            h, n = groups.get(r["key"], (0, 0))
            if n < v22.MIN_SAMPLES:
                continue
            p = (h + 10) / (n + 20)
            if p >= threshold:
                pairs.append(r["hit"])
        m = v22.metrics(pairs)
        taken.extend(pairs)
        quarter_nets.append(m["net"])
        quarter_entries.append(m["samples"])
    return v22.metrics(taken), quarter_nets, quarter_entries


def quarter_frozen(rows, first, stop, threshold=v22.THRESHOLD, window_days=v22.ROLLING_DAYS):
    """Reproduce the pre-registered audit: one trailing-365 table per quarter start."""
    rows = sorted(rows, key=lambda r: r["t"])
    taken = []
    quarter_nets = []
    quarter_entries = []
    for start, end in quarters(first, stop):
        groups = history(rows, start - window_days * 86400, start - 1800, False)
        pairs = []
        for r in rows:
            if not (start <= r["t"] < end - 600) or not r["base"]:
                continue
            h, n = groups.get(r["key"], (0, 0))
            if n < v22.MIN_SAMPLES:
                continue
            if (h + 10) / (n + 20) >= threshold:
                pairs.append(r["hit"])
        m = v22.metrics(pairs)
        taken.extend(pairs)
        quarter_nets.append(m["net"])
        quarter_entries.append(m["samples"])
    return v22.metrics(taken), quarter_nets, quarter_entries


def run(period, mode="per-entry", log=print):
    spec = PERIODS[period]
    cache = V22_CACHE if spec["proxy"] else V21_CACHE
    coverage = Counter()
    rows = list(data(cache, spec["proxy"], spec["begin"], spec["end"], coverage))
    metrics, qnets, qentries = (
        quarter_frozen(rows, spec["first"], spec["stop"])
        if mode == "quarter"
        else entry_rolling(rows, spec["first"], spec["stop"])
    )
    frozen = json.loads((OUT / FILES[period]).read_text())
    base = frozen["arms"]["original"]
    gates = v22.gates(base, metrics, qnets)
    log(
        f"{period}: candidate n={metrics['samples']} hit={metrics['hits']} "
        f"acc={metrics['accuracy']:.4f} net={metrics['net']} loss={metrics['loss']} "
        f"dd={metrics['drawdown']} stress={metrics['stress']} gates={gates}"
    )
    return dict(
        first=spec["first"],
        stop=spec["stop"],
        settlement=frozen.get("settlement", "index"),
        coverage=dict(coverage),
        rows=len(rows),
        candidate=metrics,
        original={k: base[k] for k in ("samples", "hits", "accuracy", "net", "loss", "drawdown", "stress")},
        quarter_nets=qnets,
        quarter_entries=qentries,
        gates=gates,
        passed=all(gates.values()),
    )


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, default=OUT / "Binance-V22-live-rule-audit.json")
    parser.add_argument("--markdown", type=Path, default=OUT / "Binance-V22-live-rule-audit.md")
    parser.add_argument("--mode", choices=("per-entry", "quarter"), default="per-entry")
    args = parser.parse_args(argv)
    mode = args.mode
    result = {"version": v22.VERSION, "mode": mode, "threshold": v22.THRESHOLD,
              "window_days": v22.ROLLING_DAYS, "periods": {}}
    for period in ("main", "replication", "unseen"):
        result["periods"][period] = run(period, mode)
    entries = sum(p["candidate"]["samples"] for p in result["periods"].values())
    summary = json.loads((OUT / "Binance-V22-summary.json").read_text())
    v21_entries = summary["arms"]["v21"]["entries"]
    result["entries"] = entries
    result["v21_entries"] = v21_entries
    result["opportunities"] = entries > v21_entries
    result["passed"] = bool(
        all(p["passed"] for p in result["periods"].values()) and result["opportunities"]
    )
    args.output.write_text(json.dumps(result, indent=2, ensure_ascii=False) + "\n")
    mode_name = "逐入场滚动（上线初版，未采用）" if mode == "per-entry" else "季度冻结（预注册 walk-forward，当前 live）"
    arm_name = "V22 逐入场滚动" if mode == "per-entry" else "V22 季度冻结"
    lines = [
        f"# V22 先验口径复核：{mode_name}",
        "",
        "本文件由 `validate_binance_v22_live_rule.py` 生成，用于对照两种 365 天滚动实现："
        f"`--mode per-entry` 为上线初版的逐入场滚动（事后复核未通过）；"
        f"`--mode quarter` 为预注册 walk-forward 使用的季初冻结窗口（当前 live 实现）。"
        f"两者均只使用 900 秒整分钟子集、标签至少提前 30 分钟到期、p≥{v22.THRESHOLD}。",
        "",
        f"| 期间 | 原版 | {arm_name} | 门槛 |",
        "|---|---|---|---|",
    ]
    for name, p in result["periods"].items():
        a, b = p["original"], p["candidate"]
        lines.append(
            f"| {name} | {a['hits']}/{a['samples']} {a['accuracy']*100:.2f}% 净 {a['net']:+.2f} "
            f"损失 {a['loss']:.2f} 回撤 {a['drawdown']:.2f} | "
            f"{b['hits']}/{b['samples']} {b['accuracy']*100:.2f}% 净 {b['net']:+.2f} "
            f"损失 {b['loss']:.2f} 回撤 {b['drawdown']:.2f} 压力 {b['stress']:+.2f} | "
            f"{'通过' if p['passed'] else '未过'} |"
        )
    lines += [
        "",
        f"- 三段合计 {entries} 笔，V21 合计 {v21_entries} 笔；机会门槛："
        f"{'通过' if result['opportunities'] else '未过'}。",
        f"- 结论：{arm_name}{'通过全部预注册门槛' if result['passed'] else '未通过全部门槛'}。",
        "",
    ]
    args.markdown.write_text("\n".join(lines) + "\n")
    print("passed", result["passed"], "entries", entries, "v21", v21_entries)
    return result


if __name__ == "__main__":
    main()
