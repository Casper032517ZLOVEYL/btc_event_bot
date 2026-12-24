"""Single resumable, guarded V8 paper study. Reruns read completed decisions."""

import fcntl
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import time
from concurrent.futures import ProcessPoolExecutor
from urllib.request import urlopen

from . import v8_gate as gate, v8_policy as p, v8_study as study, v8_collect, v4_marks
from .storage import DEFAULT_INDEX_DB
from .v3_history import fetch, store
from .v4_batch import OUT, START, END, SYMS, DAY, generate, identity
from .v4_collect import collect_one, jobs
from .v4_release import stage
from .v8_report import publish

REPORT = OUT / "OKX-V8-batch.json"
PREVIEW = OUT / "OKX-V8-preview.json"
PROGRESS = OUT / "OKX-V8-progress.json"


def verify_plan():
    if hashlib.sha256(Path(__file__).with_name("OKX_V8_PLAN.md").read_bytes()).hexdigest() != p.PLAN:
        raise ValueError("Changed V8 plan")


def progress(step, **extra):
    missing = list(jobs(gate.FIRST, START))
    n = len(SYMS) * 14
    remaining = {k: sum(j[2] == k and j[1] < START for j in missing) for k in ("book", "trade")}
    marks = sum(
        (v4_marks.CACHE / f"{s}-{r}.json").exists()
        for s in SYMS
        for stop in range(START, gate.FIRST, -DAY)
        for r in range(stop, stop - DAY, -30000)
    )
    info = dict(
        stage=step,
        updated=int(time.time()),
        target_per_type=n,
        books=n - remaining["book"],
        trades=n - remaining["trade"],
        mark_pages=marks,
        mark_pages_target=n * 3,
        **extra,
    )
    store(PROGRESS, info)
    labels = {
        "collecting": "正在补齐 14 天公开行情",
        "screening": "正在筛选 42 天数据",
        "selected": "已冻结，等待九天独立验证",
        "needs_blind": "等待三天盲测",
        "retry": "等待重试",
        "error": "任务中断，请查看日志",
        "rejected_in_selection": "选型未通过",
        "rejected_in_validation": "独立验证未通过",
        "rejected_in_blind": "盲测未通过",
        "approved": "正在核对模拟钱包",
        "paper_started": "新模拟钱包已启动",
        "invalid_data": "行情校验失败",
    }
    lines = [
        "# OKX V8 · " + labels.get(step, step),
        "",
        time.strftime("%Y-%m-%d %H:%M:%S %Z"),
        "",
        f"新增逐秒盘口 {info['books']} / {n} 份，主动成交 {info['trades']} / {n} 份，标记价格 {marks} / {n*3} 页。",
        "文件数按合约和交易日计算，完整性由回放时再次核对。",
        "",
        "[28 天流程自检](OKX-V8-preview.md)",
    ]
    if REPORT.exists():
        lines.append("[正式回测结果](OKX-V8-batch.md)")
    if extra.get("check_after"):
        lines.append(
            "下次检查时间为 " + time.strftime("%Y-%m-%d %H:%M:%S %Z", time.localtime(extra["check_after"]))
        )
    PROGRESS.with_suffix(".md").write_text("\n".join(lines) + "\n")


def save(h):
    store(REPORT, h)
    publish(REPORT, h)
    progress(h["stage"])


def preview():
    verify_plan()
    if not PREVIEW.exists():
        report, _ = study.development(START)
        store(PREVIEW, report)
    r = json.loads(PREVIEW.read_text())
    if not r["preview"] or r["plan"] != p.PLAN or r["stage"] != "preview":
        raise ValueError("Preview not valid")
    publish(PREVIEW, r)


def archive(start, days):
    end = start + days * DAY
    if time.time() < end + 17 * 3600:
        raise ValueError("Future archive")
    folder = fetch(end, days + 1)
    with ProcessPoolExecutor(max_workers=8) as pool:
        list(pool.map(collect_one, jobs(start, end)))
    for sym in SYMS:
        v4_marks.load(sym, start, end, True)
    return generate(SYMS, start, end, policy=p, fresh=folder)


def validate(h, model):
    start = h["test_start"]
    future, audit = archive(start, 9)
    base, old = generate(SYMS, gate.FIRST, END, policy=p, mark_loader=study.marks)
    if old != h["audit"]:
        raise ValueError("Training coverage changed")
    overall, records = study.evaluate(study.partition(future, start, start + 9 * DAY), model)
    # No labels from the unobserved gap. Use only the development set and completed folds.
    past = study.partition(base, gate.FIRST, END)
    windows = []
    for j in range(3):
        left = start + j * 3 * DAY
        right = left + 3 * DAY
        block = study.partition(future, left, right)
        fixed, _ = study.evaluate(block, model)
        window = dict(start=left, end=right, fixed=fixed)
        for name in ("expanding", "rolling"):
            if j == 0:
                window[name] = fixed
                continue
            # Count observed UTC days, not missing days between development and freeze.
            cutoff = END - 3 * DAY if j == 1 else start
            tr = [
                e
                for e in past
                if (name == "expanding" or e.s.at >= gate.FIRST + (9 + 3 * j) * DAY)
                and e.s.at + 1800 < cutoff
            ]
            ca = [e for e in past if cutoff <= e.s.at and e.s.at + 1800 < left]
            refit, diag = study.fit(tr, ca, model["execution"], model["pools"], left)
            window[name], _ = study.evaluate(block, refit)
            window[name + "_fit"] = diag
        windows.append(window)
        past.extend(block)
    h.update(overall=overall, records=records, test_audit=audit, windows=windows)
    h["historical_passed"] = gate.history_ok(h)
    h["stage"] = "needs_blind" if h["historical_passed"] else "rejected_in_validation"
    save(h)


def verify_wallet(start):
    for _ in range(30):
        try:
            with urlopen("http://127.0.0.1:18765/api/gate/walk-forward", timeout=4) as r:
                trial = json.load(r)["trial"]
            if (
                trial
                and trial.get("strategy") == "V8"
                and trial["principal"] == 1000
                and trial["start"] >= start
            ):
                return
        except (OSError, ValueError, KeyError):
            pass
        time.sleep(2)
    raise RuntimeError("V8 paper start not verified")


def activate(h, model, blind):
    bundle = dict(model=model, history=h, blind=blind, model_id=h["model_id"])
    if not gate.approved(bundle, time.time()):
        raise ValueError("Unverified paper candidate")
    target = DEFAULT_INDEX_DB.with_suffix(".v3-approved.json")
    if target.exists():
        if identity(json.loads(target.read_text())) != identity(bundle):
            raise FileExistsError("Different paper trial")
    else:
        if not stage(DEFAULT_INDEX_DB, bundle):
            raise ValueError("Release rejected")
        subprocess.run(
            ["launchctl", "kickstart", "-k", f"gui/{os.getuid()}/local.btc-event-bot.dashboard"], check=True
        )
    verify_wallet(blind["end"])
    h.update(stage="paper_started", wallet_changed=True)
    save(h)


def process(execute):
    preview()
    if not REPORT.exists():
        progress("screening")
        h, model = study.development(gate.FIRST)
        if model:
            frozen = int(time.time())
            h.update(frozen_at=frozen, test_start=(frozen // DAY + 1) * DAY)
            if not gate.valid_selection(h, model):
                raise ValueError("Selection evidence mismatch")
            with (OUT / f"OKX-V8-frozen-{h['model_id']}.json").open("x") as f:
                json.dump(model, f, allow_nan=False)
        save(h)
    h = json.loads(REPORT.read_text())
    if h["plan"] != p.PLAN or h["preview"]:
        raise ValueError("Wrong batch")
    if h["stage"] not in ("selected", "needs_blind", "approved"):
        publish(REPORT, h)
        progress(h["stage"])
        return h["stage"]
    key = h["model_id"]
    model = json.loads((OUT / f"OKX-V8-frozen-{key}.json").read_text())
    if not gate.valid_selection(h, model):
        raise ValueError("Frozen model mismatch")
    start = h["test_start"]
    if h["stage"] == "selected":
        ready = start + 9 * DAY + 17 * 3600
        if time.time() < ready:
            progress("selected", check_after=ready)
            return "waiting"
        validate(h, model)
    if h["stage"] == "needs_blind":
        if not gate.history_ok(h):
            raise ValueError("Failed forward validation")
        ready = start + 12 * DAY + 17 * 3600
        if time.time() < ready:
            progress("needs_blind", check_after=ready)
            return "waiting"
        data, audit = archive(start + 9 * DAY, 3)
        metrics, records = study.evaluate(study.partition(data, start + 9 * DAY, start + 12 * DAY), model)
        blind = dict(
            start=start + 9 * DAY,
            end=start + 12 * DAY,
            metrics=metrics,
            records=records,
            audit=audit,
            model_id=key,
        )
        store(OUT / f"OKX-V8-blind-{key}.json", blind)
        h.update(
            blind_metrics=metrics,
            stage="approved" if gate.complete(audit, 3) and gate.viable(metrics) else "rejected_in_blind",
        )
        save(h)
    if h["stage"] == "approved" and execute:
        blind = json.loads((OUT / f"OKX-V8-blind-{key}.json").read_text())
        activate(h, model, blind)
    return h["stage"]


def run(execute=False):
    OUT.mkdir(parents=True, exist_ok=True)
    with (OUT / ".okx-v8.lock").open("w") as guard:
        fcntl.flock(guard, fcntl.LOCK_EX | fcntl.LOCK_NB)
        verify_plan()
        if not REPORT.exists():
            progress("collecting")
            try:
                v8_collect.collect(progress)
            except BlockingIOError:
                return "collecting"
            except SystemExit as failure:
                raise OSError("Public archive files missing") from failure
        if execute:
            subprocess.run(
                [sys.executable, "-B", "-m", "unittest", "discover", "-s", "btc_event_bot", "-t", "."],
                check=True,
            )
        return process(execute)


def supervise():
    """One finite job. Wait for the current download lock and any necessary new UTC days."""
    failures = 0
    while True:
        try:
            status = run(True)
            print(time.ctime(), status, flush=True)
            failures = 0
            if status == "waiting":
                ready = json.loads(PROGRESS.read_text())["check_after"]
                time.sleep(max(1, ready - time.time()))
            elif status == "collecting":
                time.sleep(60)
            else:
                return status
        except (OSError, RuntimeError, subprocess.CalledProcessError) as exc:
            failures += 1
            print(time.ctime(), repr(exc), flush=True)
            if failures >= 5 or isinstance(exc, FileExistsError):
                progress("error")
                raise
            progress("retry")
            time.sleep(60 * failures)
        except Exception:
            progress("error")
            raise


if __name__ == "__main__":
    import argparse

    parser = argparse.ArgumentParser()
    parser.add_argument("--execute", action="store_true", help="Enable validated paper activation only")
    parser.add_argument("--supervise", action="store_true", help="Resume through data waits and retries")
    args = parser.parse_args()
    if args.supervise and not args.execute:
        parser.error("--supervise requires --execute")
    print(supervise() if args.supervise else run(args.execute))
