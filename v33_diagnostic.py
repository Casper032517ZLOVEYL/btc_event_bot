"""Describe forecast ranking without changing model selection, gates or wallet."""

from statistics import mean, correlation
from math import ceil
from .v33_study import (
    ROOT,
    LAST,
    DAY,
    read,
    load,
    context,
    eligible,
    variant,
    EXTRA,
    split,
    train_model,
    model_id,
    expected_net,
    store,
)


def ranking(data):
    scores = [r["forecast_r"] for r in data]
    realized = [r["realized_r"] for r in data]
    n = ceil(len(data) / 4)
    order = sorted(data, key=lambda r: -r["forecast_r"])
    threshold = order[n - 1]["forecast_r"]
    highest = [r for r in order if r["forecast_r"] >= threshold]
    return dict(
        total=len(data),
        mean_r=mean(realized),
        wins=sum(x > 0 for x in realized),
        rank_correlation=(
            correlation(scores, realized, method="ranked")
            if len(set(scores)) > 1 and len(set(realized)) > 1
            else None
        ),
        top_count=len(highest),
        top_mean_r=mean(r["realized_r"] for r in highest),
        top_wins=sum(r["realized_r"] > 0 for r in highest),
    )


def run():
    raw, missing, conflicts = load(LAST, 28)
    samples, drops = context(raw, LAST)
    if missing or conflicts or drops:
        raise ValueError("Incomplete samples")
    out = ROOT / f"context-{LAST}"
    comparison = read(out, "comparison")
    summary = {}
    for name, omit in (("full", ()), ("baseline", EXTRA)):
        batch = variant(samples, omit)
        model, _ = train_model(batch, LAST)
        if model_id(model) != comparison[name]["model_id"]:
            raise ValueError("Model drift")
        labels = eligible(split(batch, LAST - 9 * DAY, LAST))
        rows = [
            dict(
                symbol=e.s.symbol,
                at=e.s.at,
                side=e.s.side,
                forecast_r=expected_net(model, e.s),
                realized_r=e.outcomes["split"],
            )
            for e in labels
        ]
        stats = ranking(rows)
        print(name, stats)
        summary[name] = dict(stats, observations=rows)
    store(out / "diagnostic.json", summary)


if __name__ == "__main__":
    run()
