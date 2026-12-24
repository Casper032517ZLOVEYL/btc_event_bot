"""One finite, resumable batch. Fail closed before touching any account."""

import fcntl
import json
import os
from pathlib import Path
import subprocess
import sys
import time
import traceback
from . import v4_marks, v4_collect
from .v3_history import store
from .v34_data import START, END, DAY
from .v4_collect import SYMS, reduced

OUT = Path(__file__).resolve().parents[1] / "output"
PROGRESS = OUT / "OKX-V4-progress.json"


def progress(stage="collecting", **extra):
    symbols = {}
    for s in SYMS:
        n = sum(reduced(s, t, "book").exists() for t in range(START, END, DAY))
        m = sum(reduced(s, t, "trade").exists() for t in range(START, END + DAY, DAY))
        k = sum((v4_marks.CACHE / f"{s}-{right}.json").exists() for right in range(END, START, -30000))
        symbols[s] = dict(books=n, flow=m, marks=k)
    totals = {k: sum(r[k] for r in symbols.values()) for k in ("books", "flow", "marks")}
    store(
        PROGRESS,
        dict(
            stage=stage,
            updated=int(time.time()),
            pid=os.getpid(),
            totals=totals,
            required=dict(books=616, flow=638, marks=1782),
            symbols=symbols,
            **extra,
        ),
    )


def run():
    OUT.mkdir(exist_ok=True)
    with (OUT / ".okx-v4.lock").open("w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        if PROGRESS.exists() and json.loads(PROGRESS.read_text())["stage"] == "finished":
            return
        try:
            progress()
            marks = subprocess.Popen([sys.executable, "-u", "-m", "btc_event_bot.v4_marks"])
            try:
                v4_collect.run(progress)
            finally:
                marks.wait()
            for retry in range(2):
                if list(v4_collect.jobs()):
                    v4_collect.run(progress)
                v4_marks.run()
                progress()
                state = json.loads(PROGRESS.read_text())
                if state["totals"] == state["required"]:
                    break
            else:
                raise RuntimeError("Missing archives or mark prices after retries")
            progress("testing")
            subprocess.run(
                [sys.executable, "-m", "unittest", "discover", "-s", "btc_event_bot", "-t", "."], check=True
            )
            progress("screening")
            from .v4_batch import run as screen

            result = screen(execute=True)
            progress("finished", decision=result["stage"])
        except Exception as exc:
            progress("failed", error=str(exc)[:300])
            traceback.print_exc()
            raise


if __name__ == "__main__":
    run()
