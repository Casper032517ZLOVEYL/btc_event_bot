"""Extend public L2 before V7 in complete UTC days. Never overwrite an existing archive."""

from concurrent.futures import ThreadPoolExecutor, ProcessPoolExecutor, as_completed
import fcntl
from .v4_collect import SYMS, jobs, collect_one, DIR, START, DAY
from . import v4_marks

DAYS = 14
FIRST = START - DAYS * DAY


def collect(progress=None):
    DIR.mkdir(parents=True, exist_ok=True)
    v4_marks.CACHE.mkdir(parents=True, exist_ok=True)
    with (DIR / ".v8-download.lock").open("w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        with ProcessPoolExecutor(max_workers=8) as pool, ThreadPoolExecutor(4) as marks:
            work = {}
            for stop in range(START, FIRST, -DAY):
                for s in SYMS:
                    work[marks.submit(v4_marks.load, s, stop - DAY, stop, True)] = (s, stop, "mark")
                for job in jobs(stop - DAY, stop):
                    if job[1] < stop:
                        work[pool.submit(collect_one, job)] = job
            errors = []
            for count, f in enumerate(as_completed(work), 1):
                if progress and count % 10 == 0:
                    progress("collecting")
                if exc := f.exception():
                    errors.append(work[f])
                    print("FAILED", work[f], str(exc)[:200], flush=True)
            print("missing", len(list(jobs(FIRST, START))), "errors", len(errors), flush=True)
            if errors:
                raise SystemExit(1)


if __name__ == "__main__":
    collect()
