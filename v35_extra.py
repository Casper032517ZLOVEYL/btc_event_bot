"""Download the next day of book data and the spillover trade file for rechecking frozen decisions."""

from concurrent.futures import ThreadPoolExecutor, ProcessPoolExecutor
from .v34_data import DAY, END, UNIVERSE, get
from .v34_flow import reduce_flow
from .v34_books import reduce_book


def collect():
    with ThreadPoolExecutor(max_workers=4) as pool:
        list(
            pool.map(
                get, [(s, END, "book") for s in UNIVERSE] + [(s, END + DAY, "trade") for s in UNIVERSE]
            )
        )
    with ProcessPoolExecutor(max_workers=4) as pool:
        list(pool.map(reduce_flow, [(s, END + DAY) for s in UNIVERSE]))
        list(pool.map(reduce_book, [(s, END) for s in UNIVERSE]))


if __name__ == "__main__":
    collect()
