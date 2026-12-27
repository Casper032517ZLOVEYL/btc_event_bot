"""Rebuild the timestamped V22 calibration rows from checksum-verified archives.

The V22 audit trains only on labels that matured before each test boundary.  The live
strategy uses the same cohort definition: every checked 30-minute extreme (whether or
not the reversal rule passed), settled at t+600 and non-tied.  The rows cover
2025-10-01 through the last available archive (2026-12-25 at build time), enough for
the current and next quarter's trailing-365-day window.  The live process anchors the
window at each UTC quarter start and combines these rows with its own 900-second,
non-US-open ``interval_reversals`` labels.

No order book, wallet or private API is involved.  The archive cache is not committed;
it lives under ``~/Library/Application Support/BTCSignal/data``.
"""

from __future__ import annotations

import argparse
import json
from collections import Counter, defaultdict
from pathlib import Path

from . import binance_reversal as rev
from . import binance_v22 as v22
from .validate_binance_direction import timestamp
from .validate_binance_v22 import monthly, observations

DEFAULT_CACHE = (
    Path.home() / "Library/Application Support/BTCSignal/data/binance-v22-live-20261227"
)
TARGET_START = timestamp("2025-10-01")
# The 2026-12-26 daily archive was not published when the cache was built; the last
# available day is 2026-12-25 (the last observed label is 17:45 UTC).  Live DB rows
# start after this ``until`` boundary.
TARGET_END = timestamp("2026-12-26")
MONTHS = tuple(
    f"{year}-{month:02d}"
    for year, month in (
        [(2025, 10), (2025, 11), (2025, 12)]
        + [(2026, m) for m in range(1, 12)]
    )
)
DAYS = tuple(f"2026-12-{day:02d}" for day in range(1, 26))


def labels(cache):
    """(label, left, right) in chronological order; months first, then December days."""
    out = []
    for label in MONTHS:
        left = timestamp(label + "-01")
        year, month = (int(x) for x in label.split("-"))
        right = timestamp(f"{year + (month == 12)}-{month % 12 + 1:02d}-01")
        out.append((label, left, right))
    for label in DAYS:
        left = timestamp(label)
        out.append((label, left, left + 86400))
    return out


def build(cache=DEFAULT_CACHE, start=TARGET_START, end=TARGET_END, log=print):
    cache = Path(cache)
    coverage = Counter()
    rows = []
    spot = {}
    for label, left, right in labels(cache):
        if right <= start or left >= end:
            # Still keep warm-up months before the target start (2025-12).
            if right <= start:
                pass
            else:
                continue
        for kind, target in (("spot", spot), ("index", {})):
            for t, row in monthly([cache], kind, label, coverage):
                if not left <= t < right:
                    raise ValueError(f"misfiled {kind} {label} {t}")
                target[t] = row
        begin = max(left, start)
        stop = min(right, end)
        if begin < stop:
            for row in observations(spot, target, begin, stop, coverage):
                rows.append((row["t"], row["key"], row["hit"]))
        spot = {t: row for t, row in spot.items() if t >= right - 241 * 60}
        log(f"{label}: total={len(rows)}")
    rows.sort()
    if len({t for t, _, _ in rows}) != len(rows):
        raise ValueError("duplicate observation timestamp")
    groups = defaultdict(lambda: [0, 0])
    for _, key, hit in rows:
        groups[key][0] += hit
        groups[key][1] += 1
    return dict(
        version=rev.VERSION,
        policy=v22.VERSION,
        start=start,
        until=end,
        last_label=labels(cache)[-1][0],
        threshold=v22.THRESHOLD,
        window_days=v22.ROLLING_DAYS,
        rows=[[t, key, hit] for t, key, hit in rows],
        groups={k: list(v) for k, v in sorted(groups.items())},
        coverage=dict(coverage),
    )


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--cache", type=Path, default=DEFAULT_CACHE)
    parser.add_argument("--output", type=Path, default=Path(rev.MODEL))
    parser.add_argument("--start", type=int, default=TARGET_START)
    parser.add_argument("--end", type=int, default=TARGET_END)
    args = parser.parse_args(argv)
    result = build(args.cache, args.start, args.end)
    write_calibration(args.output, result)
    print(
        "rows", len(result["rows"]), "groups", len(result["groups"]),
        "coverage", result["coverage"], "until", result["until"], "->", args.output,
    )


def write_calibration(path, result):
    """Keep metadata readable and write one compact row per line (32k lines -> 8k)."""
    payload = dict(result)
    rows = payload.pop("rows")
    text = json.dumps(payload, sort_keys=True, indent=1).rstrip()
    if not text.endswith("}"):
        raise ValueError("unexpected calibration payload")
    body = ",\n  ".join(json.dumps(row, separators=(",", ":")) for row in rows)
    path.write_text(
        text[:-1] + ',\n "rows": [\n  ' + body + "\n ]\n}\n"
    )


if __name__ == "__main__":
    main()
