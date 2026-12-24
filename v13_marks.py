"""Preload public mark ranges independently of trade outcomes."""

from concurrent.futures import ThreadPoolExecutor
from .v13_data import inputs, d


def marks(sym, t, download=False):
    return d.load(sym, t, t + 14700, download)


if __name__ == "__main__":
    data, _, groups = inputs()
    with ThreadPoolExecutor(3) as pool:
        tasks = [
            pool.submit(marks, s, ctx[0].at, True) for (s, _), items in groups.items() for ctx in items
        ]
        for i, task in enumerate(tasks, 1):
            if task.exception():
                print(i, task.exception())
            elif i % 20 == 0:
                print(i, len(tasks))
