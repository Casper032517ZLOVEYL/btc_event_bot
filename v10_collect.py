"""Extend the archived public depth, taker, mark and candle grids. No wallet access."""

from concurrent.futures import ProcessPoolExecutor, ThreadPoolExecutor, as_completed
import fcntl
from .v4_collect import SYMS, jobs, collect_one, DIR, END, DAY
from .v4_marks import load
from .v3_history import fetch

STOP = END + 4 * DAY


def run():
    with (DIR / ".v10.lock").open("w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        fetch(STOP, 10)
        todo = sorted(
            (j for j in jobs(END, STOP) if j[1] < STOP),
            key=lambda j: (j[1] < END + 2 * DAY, j[2] == "book", -j[1], SYMS.index(j[0])),
        )
        print("pending", len(todo), flush=True)
        issues = []
        with ProcessPoolExecutor(8) as p, ThreadPoolExecutor(4) as m:
            tasks = {m.submit(load, s, END, STOP, True): s for s in SYMS}
            tasks.update({p.submit(collect_one, j): j for j in todo})
            for f in as_completed(tasks):
                if f.exception():
                    issues.append(tasks[f])
                    print("failed", tasks[f], str(f.exception())[:180], flush=True)
        print("pending", len([j for j in jobs(END, STOP) if j[1] < STOP]), "failed", issues, flush=True)
        if issues or any(j[1] < STOP for j in jobs(END, STOP)):
            raise SystemExit(1)


if __name__ == "__main__":
    run()
