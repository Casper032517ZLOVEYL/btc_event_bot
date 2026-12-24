"""Diagnostic only. Extend training, keep calibration and test dates fixed."""

from .v33_study import ENDS, context, train_model, evaluate, variant, EXTRA, load, split, DAY, ROOT, store


def run():
    items = []
    records = []
    for index, end in enumerate(ENDS):
        raw, missing, conflicts = load(end, 28)
        aligned, drops = context(raw, end)
        if missing or conflicts or drops:
            raise ValueError("Incomplete diagnostic history")
        items.extend(aligned)
        if not index:
            continue
        days = 28 * (index + 1)
        for name, omit in (("full", ()), ("baseline", EXTRA)):
            batch = variant(items, omit)
            m, info = train_model(batch, end, history_days=days)
            result, _ = evaluate(split(batch, end - 9 * DAY, end), m)
            row = dict(variant=name, history_days=days, **info, **result)
            print(end, name, row["train"], row["calibration"], result, flush=True)
            records.append(row)
    store(ROOT / "context-expanding.json", records)


if __name__ == "__main__":
    run()
