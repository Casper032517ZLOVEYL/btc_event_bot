"""Offline zero-shot Kronos evaluation for BTC 10-minute index direction.

Protocol: output/Binance-Kronos-protocol.md (locked before reading the final
2026-10-01..2026-11-30 period).  No live DB/API writes; no network after loading
local weights and checksum-verified minute archives.
"""

from __future__ import annotations

import argparse
import json
import math
import time
from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path

import numpy as np
import pandas as pd
import torch

from . import binance_direction as direction
from .binance_events import read_archives
from .binance_wave import us_open
from .kronos_model import Kronos, KronosPredictor, KronosTokenizer
from .validate_binance_direction import load_spot

ROOT = Path(__file__).parent
MODEL_ROOT = Path.home() / "Library/Application Support/BTCSignal/models"
DATA_ROOT = Path.home() / "Library/Application Support/BTCSignal/data/binance-direction-20261226"
OUT = ROOT / "output"
VERSION = "kronos-small-zeroshot-1"
LOOK, PRED, SAMPLES = 512, 11, 5
SAMPLE_STEP = 6
DEV = ("dev", "2026-12-01", "2026-12-25")
FINAL = ("final", "2026-10-01", "2026-12-01")


def ts(text):
    return int(datetime.fromisoformat(text).replace(tzinfo=timezone.utc).timestamp())


def load_inputs():
    spot = load_spot(DATA_ROOT / "spot")
    index = read_archives(DATA_ROOT / "index")
    return spot, index


def candidates(spot, index, begin, end, step=SAMPLE_STEP):
    starts = [t for t in range(begin, end - 600, 900) if not us_open(t)]
    starts = starts[::step]
    out, missing = [], defaultdict(int)
    for start in starts:
        t = start - 60
        xs = [start - 120 - 60 * (LOOK - 1 - i) for i in range(LOOK)]
        if any(k not in spot for k in xs):
            missing["spot"] += 1
            continue
        if any(k not in index for k in range(start, start + 601, 60)):
            missing["index"] += 1
            continue
        if index[start] == index[start + 600]:
            missing["tie"] += 1
            continue
        if start + 600 not in spot:
            missing["spot_label"] += 1
            continue
        bars = [spot[k] for k in range(t - 1800, t, 60)]
        if len(bars) != 30 or any(y[0] - x[0] != 60 for x, y in zip(bars, bars[1:])):
            missing["base_spot"] += 1
            continue
        snap = direction.spot_features(bars)
        if snap is None:
            missing["base_spot"] += 1
            continue
        values = direction.features(index, t, snap)
        if values is None or len(direction.WEIGHTS) != len(values) + 1:
            missing["base_index"] += 1
            continue
        base_p = direction.probability(direction.WEIGHTS, values)
        label = int(index[start + 600] > index[start])
        spot_label = int(spot[start + 600][4] > spot[start][4])
        rows = [spot[k] for k in xs]
        df = pd.DataFrame(
            [dict(open=r[1], high=r[2], low=r[3], close=r[4], volume=r[5], amount=r[6]) for r in rows]
        )
        x_ts = pd.Series(pd.to_datetime(xs, unit="s", utc=True))
        y_ts = pd.Series(pd.to_datetime([start - 60 + 60 * i for i in range(PRED)], unit="s", utc=True))
        out.append(
            dict(
                start=start,
                t=t,
                df=df,
                x_ts=x_ts,
                y_ts=y_ts,
                baseline=float(base_p),
                label=label,
                spot_label=spot_label,
                location=float(snap["location"]),
                bar_open=float(bars[-1][1]),
                bar_close=float(bars[-1][4]),
            )
        )
    return out, dict(missing)


def run_model(items, *, batch=16, log=print):
    tokenizer = KronosTokenizer.from_pretrained(str(MODEL_ROOT / "kronos-tokenizer-base"))
    model = Kronos.from_pretrained(str(MODEL_ROOT / "kronos-small"))
    model.eval()
    predictor = KronosPredictor(model, tokenizer, device="mps" if torch.backends.mps.is_available() else "cpu", max_context=512)
    # Warmup outside measured loops.
    first = items[0]
    predictor.predict(first["df"], first["x_ts"], first["y_ts"], pred_len=PRED, T=1.0, top_p=0.9, sample_count=1, verbose=False)
    probs = np.zeros(len(items), dtype=np.int8)
    t0 = time.time()
    for sample in range(SAMPLES):
        torch.manual_seed(1000 + sample)
        for i in range(0, len(items), batch):
            chunk = items[i : i + batch]
            outputs = predictor.predict_batch(
                [c["df"] for c in chunk],
                [c["x_ts"] for c in chunk],
                [c["y_ts"] for c in chunk],
                pred_len=PRED,
                T=1.0,
                top_p=0.9,
                sample_count=1,
                verbose=False,
            )
            for j, out in enumerate(outputs):
                close = out["close"].to_numpy()
                if close[-1] > close[0]:
                    probs[i + j] += 1
        log(f"sample {sample + 1}/{SAMPLES} elapsed={time.time() - t0:.1f}s")
    return probs.astype(float) / SAMPLES, time.time() - t0


def metrics(items, probs):
    y = np.array([x["label"] for x in items], dtype=int)
    sy = np.array([x["spot_label"] for x in items], dtype=int)
    base = np.array([x["baseline"] for x in items], dtype=float)
    signal = (probs > 0.5).astype(int)
    out = dict(
        samples=int(len(y)),
        up_rate=float(y.mean()) if len(y) else None,
        kronos=dict(
            accuracy=float((signal == y).mean()) if len(y) else None,
            brier=float(((probs - y) ** 2).mean()) if len(y) else None,
            mean_probability=float(probs.mean()) if len(y) else None,
            up_signals=int(signal.sum()),
            spot_label_accuracy=float((signal == sy).mean()) if len(y) else None,
        ),
        baseline=dict(
            accuracy=float(((base > 0.5) == y).mean()) if len(y) else None,
            brier=float(((base - y) ** 2).mean()) if len(y) else None,
            mean_probability=float(base.mean()) if len(y) else None,
            up_signals=int((base > 0.5).sum()),
        ),
    )
    extreme = [i for i, x in enumerate(items) if x["location"] <= 0.10 or x["location"] >= 0.90]
    high = [i for i, p in enumerate(probs) if p > 0.5]
    low = [i for i, p in enumerate(probs) if p < 0.5]
    def sub(indices):
        if not indices:
            return dict(samples=0)
        idx = np.array(indices, dtype=int)
        return dict(
            samples=int(len(idx)),
            up_rate=float(y[idx].mean()),
            kronos_accuracy=float((signal[idx] == y[idx]).mean()),
            kronos_brier=float(((probs[idx] - y[idx]) ** 2).mean()),
            baseline_accuracy=float(((base[idx] > 0.5) == y[idx]).mean()),
            baseline_brier=float(((base[idx] - y[idx]) ** 2).mean()),
        )
    out["extreme"] = sub(extreme)
    out["kronos_up"] = sub(high)
    out["kronos_down"] = sub(low)
    # With 5 samples p lies on {0, .2, .4, .6, .8, 1}; only 0.8/0.2 or stronger is
    # a meaningful confidence split.  (The first run's 0.6/0.4 split was all rows.)
    out["high_confidence"] = sub([i for i, p in enumerate(probs) if p >= 0.8 or p <= 0.2])
    # Daily block bootstrap for paired accuracy / Brier differences.
    days = defaultdict(list)
    for i, x in enumerate(items):
        days[int(x["start"] // 86400)].append(i)
    blocks = list(days.values())
    rng = np.random.default_rng(20261227)
    da, db = [], []
    for _ in range(10000):
        chosen = rng.integers(0, len(blocks), len(blocks))
        idx = np.concatenate([blocks[j] for j in chosen])
        if len(idx) == 0:
            continue
        da.append((signal[idx] == y[idx]).mean() - ((base[idx] > 0.5) == y[idx]).mean())
        db.append(((probs[idx] - y[idx]) ** 2).mean() - ((base[idx] - y[idx]) ** 2).mean())
    def ci(values):
        if not values:
            return [None, None]
        return [float(np.percentile(values, 2.5)), float(np.percentile(values, 97.5))]
    out["paired"] = dict(
        delta_accuracy=out["kronos"]["accuracy"] - out["baseline"]["accuracy"],
        delta_accuracy_ci95=ci(da),
        delta_brier=out["kronos"]["brier"] - out["baseline"]["brier"],
        delta_brier_ci95=ci(db),
        days=len(blocks),
    )
    return out


def render(results):
    lines = [
        "# Kronos BTC 10 分钟方向 · 零样本验证",
        "",
        "协议：[Binance-Kronos-protocol.md](Binance-Kronos-protocol.md)。**仅离线研究；不修改 live。**",
        "",
        "| 期间 | n | Kronos acc | 基线 acc | Kronos Brier | 基线 Brier | Δacc [95%] | ΔBrier [95%] |",
        "|---|---:|---:|---:|---:|---:|---|---|",
    ]
    for name, r in results["periods"].items():
        k, b, p = r["kronos"], r["baseline"], r["paired"]
        lines.append(
            f"| {name} | {r['samples']} | {k['accuracy']*100:.2f}% | {b['accuracy']*100:.2f}% | "
            f"{k['brier']:.4f} | {b['brier']:.4f} | {p['delta_accuracy']*100:+.2f}pp [{p['delta_accuracy_ci95'][0]*100:+.2f},{p['delta_accuracy_ci95'][1]*100:+.2f}] | "
            f"{p['delta_brier']:+.4f} [{p['delta_brier_ci95'][0]:+.4f},{p['delta_brier_ci95'][1]:+.4f}] |"
        )
    lines += [
        "",
        "## 通过判定",
        "",
        f"- 结果：{'通过' if results['passed'] else '未通过'}。",
        f"- 判定：{results['verdict']}",
        "",
        "## 细节",
        "",
        "```json",
        json.dumps({k: v for k, v in results.items() if k != "periods"}, ensure_ascii=False, indent=2),
        "```",
        "",
        "## 样本与限制",
        "",
        "- 历史仅验证 900 秒整分钟子集（每 6 个取 1），排除美股开盘；线上 450 秒与半分钟未验证。",
        "- Kronos 零样本、未微调；5 条采样路径的概率分辨率有限；权重为 2026-12-27 本地下载。",
        "- 2026-10-01..11-30 为协议锁定后才读取的最终段；开发段 2026-12-01..24 之前已有小样本 pilot。",
        "- 无盘口、深度、新闻、资金费或真实交易；历史模拟不构成收益承诺。",
    ]
    return "\n".join(lines) + "\n"


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--period", choices=("dev", "final", "both"), default="both")
    parser.add_argument("--limit", type=int, default=0)
    parser.add_argument("--output", type=Path, default=OUT / "Binance-Kronos-study.json")
    parser.add_argument("--markdown", type=Path, default=OUT / "Binance-Kronos-study.md")
    args = parser.parse_args(argv)
    spot, index = load_inputs()
    periods = {}
    for name, begin, end in (DEV, FINAL):
        if args.period != "both" and args.period != name:
            continue
        items, missing = candidates(spot, index, ts(begin), ts(end))
        if args.limit:
            items = items[: args.limit]
        print(name, "candidates", len(items), "missing", missing, flush=True)
        if not items:
            continue
        probs, elapsed = run_model(items)
        m = metrics(items, probs)
        m["missing"] = missing
        m["elapsed_seconds"] = round(elapsed, 1)
        periods[name] = m
        print(name, "kronos acc", round(m["kronos"]["accuracy"], 4), "brier", round(m["kronos"]["brier"], 4),
              "base acc", round(m["baseline"]["accuracy"], 4), "brier", round(m["baseline"]["brier"], 4), flush=True)
    if args.period == "both" and "dev" in periods and "final" in periods:
        ok = True
        for m in periods.values():
            p = m["paired"]
            ok = ok and (
                p["delta_accuracy"] > 0
                and p["delta_brier"] < 0
                and p["delta_accuracy_ci95"][0] > 0
                and p["delta_brier_ci95"][1] < 0
            )
        passed = bool(ok)
        verdict = (
            "零样本 Kronos 在开发与最终未见两段均显著优于冻结基线；仅可进入独立前瞻影子，不直接上线。"
            if passed
            else "零样本 Kronos 未在开发与最终未见两段同时显著优于冻结基线；不进入 live，仅保留研究与影子记录。"
        )
    else:
        passed, verdict = None, "仅运行单段，未做最终判定。"
    results = dict(
        version=VERSION,
        model="NeoQuasar/Kronos-small",
        tokenizer="NeoQuasar/Kronos-Tokenizer-base",
        upstream_commit="67b630e67f6a18c9e9be918d9b4337c960db1e9a",
        lookback=LOOK,
        pred_len=PRED,
        samples=SAMPLES,
        sample_step=SAMPLE_STEP,
        periods=periods,
        passed=passed,
        verdict=verdict,
    )
    args.output.write_text(json.dumps(results, ensure_ascii=False, indent=2) + "\n")
    args.markdown.write_text(render(results))
    print("wrote", args.output, args.markdown)


if __name__ == "__main__":
    main()
