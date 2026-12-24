"""Idempotent public archive ingestion. Keep reduced files, bound temporary storage."""

import concurrent.futures as cf
import time
import shutil
import subprocess

from .v34_data import DIR, START, END, DAY, archive
from .okx_swaps import COINS, STOCKS
from . import v34_books, v34_flow

SYMS = tuple(COINS + STOCKS)


def jobs(start=START, end=END):
    for t in range(start, end + DAY, DAY):
        for s in SYMS:
            for k in ("trade", "book"):
                if k == "book" and t == end:
                    continue
                if not reduced(s, t, k).exists():
                    yield s, t, k


def reduced(s, t, k):
    return (v34_books if k == "book" else v34_flow).path(s, t)


def collect_one(job):
    s, t, k = job
    path, url = archive(s, t, k)
    target = reduced(*job)
    if target.exists():
        return
    if shutil.disk_usage(DIR).free < 12 * 1024**3:
        raise OSError("Space reserve reached")
    owned = not path.exists()
    if owned:
        tmp = path.with_suffix(".part-v4")
        for i in range(4):
            cmd = [
                "curl",
                "-q",
                "-fsSL",
                "--max-time",
                "600",
                "--connect-timeout",
                "18",
                "--speed-time",
                "90",
                "--speed-limit",
                "1024",
                "--proto",
                "=https",
                "-C",
                "-",
                "-o",
                str(tmp),
                url,
            ]
            rc = subprocess.run(cmd).returncode
            if not rc:
                break
            if rc in (33, 36):
                tmp.unlink(missing_ok=True)
            time.sleep(2**i)
        else:
            raise IOError("archive unavailable " + url)
        tmp.replace(path)
    try:
        if k == "book":
            v34_books.reduce_book((s, t))
        else:
            v34_flow.reduce_flow((s, t))
    except Exception:
        if owned:
            path.unlink(missing_ok=True)
        raise
    else:
        if owned and target.exists():
            path.unlink()


def run(progress=None):
    DIR.mkdir(exist_ok=True, parents=True)
    todo = list(jobs())
    print("pending", len(todo), flush=True)
    with cf.ProcessPoolExecutor(max_workers=10) as pool:
        fs = {pool.submit(collect_one, j): j for j in todo}
        for i, f in enumerate(cf.as_completed(fs), 1):
            try:
                f.result()
            except Exception as e:
                print("FAILED", fs[f], str(e)[:250], flush=True)
            if progress and (i % 4 == 0 or i == 1):
                progress()
            if i % 10 == 0:
                print("processed", i, len(todo), flush=True)
    print("missing", len(list(jobs())), flush=True)


if __name__ == "__main__":
    run()
