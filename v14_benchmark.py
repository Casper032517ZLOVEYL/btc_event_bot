"""Incremental development-only replay for V11 policy edits. No holdout or wallet access."""

from concurrent.futures import ProcessPoolExecutor
import argparse, hashlib, json, time
from . import v14_replay as r
from .v14_data import CACHE
from .v3_history import store


def fingerprint(a, b, k, events):
    raw = dict(code=r.identity(), period=[a, b], case=k, input_sha=events)
    return hashlib.sha256(json.dumps(raw, sort_keys=True).encode()).hexdigest()


def read_result(path, token):
    if not path.exists():
        return None
    stored = json.loads(path.read_text())
    raw = json.dumps(stored["result"], sort_keys=True, allow_nan=False).encode()
    if stored["key"] != token or hashlib.sha256(raw).hexdigest() != stored["sha"]:
        raise ValueError("Development result cache damaged")
    return stored["result"]


def run(job):
    a, b, k = job
    if (a, b) not in r.PERIODS or k not in r.policy.CASES:
        raise ValueError("Only pre-existing development panels allowed")
    events, _, signature = r.cache.panel(a, b)
    key = fingerprint(a, b, k, signature)
    folder = CACHE / "development"
    folder.mkdir(exist_ok=True)
    path = folder / (key + ".json")
    result = read_result(path, key)
    if result is not None:
        return result, True
    result = r.one(events, a, b, k)
    if fingerprint(a, b, k, signature) != key:
        raise RuntimeError("Sources changed during replay")
    sha = hashlib.sha256(json.dumps(result, sort_keys=True, allow_nan=False).encode()).hexdigest()
    store(path, dict(result=result, key=key, sha=sha))
    return result, False


def benchmark(cases):
    start = time.monotonic()
    jobs = [(a, b, k) for k in cases for a, b in r.PERIODS]
    if len(set(jobs)) != len(jobs) or not jobs:
        raise ValueError("Select distinct rules")
    output = {k: [] for k in cases}
    count = 0
    # Check for complete data before spawning workers. Only development files are eligible.
    found = {}
    missing = []
    source = r.cache.signature()
    for a, b in r.PERIODS:
        archive = CACHE / f"signals-{a}-{b}-{source[:16]}.npz"
        signature = None
        if archive.exists():
            signature = r.cache.digest(archive)
            if archive.with_suffix(".sha256").read_text() != signature:
                raise ValueError("Corrupt development archive")
        for k in cases:
            if k not in r.policy.CASES:
                raise ValueError("Unrecognized rule")
            token = fingerprint(a, b, k, signature)
            cached = read_result(CACHE / "development" / (token + ".json"), token) if signature else None
            if cached is not None:
                found[a, b, k] = cached
                count += 1
            else:
                missing.append((a, b, k))
    if missing:
        with ProcessPoolExecutor(min(6, len(missing))) as pool:
            for job, (res, hit) in zip(missing, pool.map(run, missing)):
                found[job] = res
                count += int(hit)
    for a, b, k in jobs:
        output[k].append(found[a, b, k])
    for k, panels in output.items():
        x = r.summarize([t for p in panels for t in p["records"]])
        print(
            f"{k} | {x['trades']} fills | {x['net']:+.3f} USDT | 2x {sum(p['metrics']['stress_net'] for p in panels):+.3f}"
        )
    print(f"Development only | reused {count}/{len(jobs)} | {time.monotonic()-start:.3f}s")
    return output


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "cases", nargs="*", help="V11 variants to compare. Default is baseline and combined."
    )
    args = parser.parse_args()
    benchmark(args.cases or ["v11", "combined"])
