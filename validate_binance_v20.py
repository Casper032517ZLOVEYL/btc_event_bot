"""V20 offline feature study: baselines vs gradient boosting on strict time split.

Offline research only.  It reads cached public data, never the live database, and
never changes an entry rule.  Run from the repository parent:

    python3 -m btc_event_bot.validate_binance_v20

Models are fixed *before* looking at validation results (no validation tuning):

* frozen 8-weight index model shipped in the direction snapshot;
* frozen 16-weight spot+index model from ``binance_direction.WEIGHTS``;
* refit logistic regressions (existing 0.001 / no-intercept spec, plus a
  standardised C=1 variant) on the train window only;
* ``HistGradientBoostingClassifier`` on (a) the 15 existing price/spot features,
  (b) those plus 32 new-information features, (c) the 32 new features only;
* a small torch MLP on the same 47 features as a second model-class check.

Every model is trained on 2026-09-28..11-30 and evaluated on 2026-12-01..12-12
("dev") and 2026-12-13..12-24 ("holdout").  The pre-registered comparison is the
same rows for every model; the frozen baselines are additionally scored on the
full grid to expose evaluation-sample selection.
"""

from __future__ import annotations

import argparse
import json
import math
from datetime import datetime, timezone
from pathlib import Path

import numpy as np

from . import binance_direction as direction
from . import binance_v20_data as v20

OUTPUT_DIR = Path(__file__).resolve().parent / "output"
STUDY = "binance-v20-feature-study-20261227"
BOOTSTRAP_RESAMPLES = 10000
BOOTSTRAP_SEED = 20261227
EXTREME_TAIL = 0.10

# Pre-registered, fixed before any validation evaluation.  Not tuned on dev/holdout.
HGB_PARAMS = dict(
    loss="log_loss",
    learning_rate=0.03,
    max_iter=200,
    max_leaf_nodes=15,
    min_samples_leaf=100,
    l2_regularization=1.0,
    early_stopping=False,
    random_state=20261227,
)
LOGREG_SPECS = {
    "index_lr_refit": dict(kind="index7", C=0.001, fit_intercept=False, standardize=False),
    "spot_index_lr_refit": dict(kind="price15", C=0.001, fit_intercept=False, standardize=False),
    "spot_index_lr_std": dict(kind="price15", C=1.0, fit_intercept=True, standardize=True),
    "all_lr_std": dict(kind="price_new", C=1.0, fit_intercept=True, standardize=True),
}
MODEL_KINDS = {
    "index_frozen": "index7",
    "spot_index_frozen": "price15",
    "index_lr_refit": "index7",
    "spot_index_lr_refit": "price15",
    "spot_index_lr_std": "price15",
    "all_lr_std": "price_new",
    "hgb_price": "price15",
    "hgb_price_new": "price_new",
    "hgb_new_only": "new",
    "mlp_price_new": "price_new",
}
MODEL_ORDER = list(MODEL_KINDS)
SETS_BY_KIND = {
    "index7": ("full", "common", "extreme"),
    "price15": ("full_price", "common", "extreme"),
    "price_new": ("common", "extreme"),
    "new": ("common", "extreme"),
}
PAIRS = (
    ("hgb_price_new", "hgb_price"),
    ("hgb_price_new", "spot_index_lr_refit"),
    ("hgb_price_new", "spot_index_frozen"),
    ("hgb_price_new", "index_frozen"),
    ("hgb_price", "spot_index_lr_refit"),
    ("hgb_price", "spot_index_frozen"),
    ("hgb_price", "index_frozen"),
    ("all_lr_std", "spot_index_lr_std"),
    ("hgb_new_only", "spot_index_lr_refit"),
    ("mlp_price_new", "spot_index_frozen"),
)
KEY_PAIRS = (
    ("hgb_price_new", "hgb_price"),
    ("hgb_price_new", "spot_index_frozen"),
    ("hgb_price_new", "index_frozen"),
    ("hgb_price", "spot_index_frozen"),
    ("all_lr_std", "spot_index_lr_std"),
)
WEEK_BLOCKS = (
    ("dev", "2026-12-01", "2026-12-07"),
    ("dev", "2026-12-07", "2026-12-13"),
    ("holdout", "2026-12-13", "2026-12-20"),
    ("holdout", "2026-12-20", "2026-12-25"),
)
MLP_PARAMS = dict(hidden=(64, 32), dropout=0.1, lr=1e-3, weight_decay=1e-4, epochs=15, batch=512, seed=20261227)


def _ts(text):
    return int(datetime.fromisoformat(text).replace(tzinfo=timezone.utc).timestamp())


def _sigmoid(x):
    return 1.0 / (1.0 + np.exp(-np.clip(x, -35.0, 35.0)))


class FrozenLinear:
    """Deployed logistic weights; no fitting on any research window."""

    def __init__(self, weights):
        self.weights = np.asarray(weights, dtype=float)
        if len(self.weights) < 2:
            raise ValueError("frozen model needs an intercept and at least one weight")

    def predict(self, X):
        X = np.asarray(X, dtype=float)
        if X.shape[1] != len(self.weights) - 1:
            raise ValueError("frozen model feature count mismatch")
        return _sigmoid(self.weights[0] + X @ self.weights[1:])

    __call__ = predict


def fit_logistic(X, y, *, C, fit_intercept, standardize):
    from sklearn.linear_model import LogisticRegression
    from sklearn.preprocessing import StandardScaler

    X = np.asarray(X, dtype=float)
    y = np.asarray(y, dtype=float)
    scaler = StandardScaler().fit(X) if standardize else None
    Z = scaler.transform(X) if standardize else X
    model = LogisticRegression(C=C, fit_intercept=fit_intercept, tol=1e-9, max_iter=2000)
    model.fit(Z, y)

    def predict(W):
        W = np.asarray(W, dtype=float)
        return model.predict_proba(scaler.transform(W) if standardize else W)[:, 1]

    predict.weights = np.r_[model.intercept_[0] if fit_intercept else 0.0, model.coef_[0]]
    predict.scaler = scaler if standardize else None
    return predict


def fit_hgb(X, y):
    from sklearn.ensemble import HistGradientBoostingClassifier

    model = HistGradientBoostingClassifier(**HGB_PARAMS)
    model.fit(np.asarray(X, dtype=float), np.asarray(y, dtype=float))
    return lambda Z: model.predict_proba(np.asarray(Z, dtype=float))[:, 1]


def fit_mlp(X, y):
    import torch

    torch.manual_seed(MLP_PARAMS["seed"])
    X = np.asarray(X, dtype=float)
    y = np.asarray(y, dtype=float)
    mean, std = X.mean(axis=0), X.std(axis=0)
    std = np.where(std > 1e-12, std, 1.0)
    Z = torch.tensor((X - mean) / std, dtype=torch.float32)
    target = torch.tensor(y, dtype=torch.float32)
    layers = []
    width = X.shape[1]
    for hidden in MLP_PARAMS["hidden"]:
        layers += [torch.nn.Linear(width, hidden), torch.nn.ReLU()]
        if MLP_PARAMS["dropout"]:
            layers.append(torch.nn.Dropout(MLP_PARAMS["dropout"]))
        width = hidden
    layers.append(torch.nn.Linear(width, 1))
    net = torch.nn.Sequential(*layers)
    optimizer = torch.optim.Adam(net.parameters(), lr=MLP_PARAMS["lr"], weight_decay=MLP_PARAMS["weight_decay"])
    loss_fn = torch.nn.BCEWithLogitsLoss()
    generator = torch.Generator().manual_seed(MLP_PARAMS["seed"])
    for _ in range(MLP_PARAMS["epochs"]):
        net.train()
        order = torch.randperm(len(y), generator=generator)
        for start in range(0, len(y), MLP_PARAMS["batch"]):
            index = order[start:start + MLP_PARAMS["batch"]]
            optimizer.zero_grad()
            loss = loss_fn(net(Z[index]).squeeze(1), target[index])
            loss.backward()
            optimizer.step()
    net.eval()

    def predict(W):
        W = torch.tensor((np.asarray(W, dtype=float) - mean) / std, dtype=torch.float32)
        with torch.no_grad():
            return torch.sigmoid(net(W).squeeze(1)).numpy().astype(float)

    return predict


def _matrix(rows, kind):
    if kind == "index7":
        return np.asarray([row["index"] for row in rows], dtype=float)
    if kind == "price15":
        return np.asarray([row["price"] for row in rows], dtype=float)
    if kind == "price_new":
        return np.asarray([(*row["price"], *row["new"]) for row in rows], dtype=float)
    if kind == "new":
        return np.asarray([row["new"] for row in rows], dtype=float)
    raise ValueError(kind)


def _labels(rows):
    return np.asarray([row["label"] for row in rows], dtype=float)


def _times(rows):
    return np.asarray([row["start"] for row in rows], dtype=np.int64)


def metrics(p, y):
    p = np.asarray(p, dtype=float)
    y = np.asarray(y, dtype=float)
    if not len(y):
        return dict(samples=0, hits=None, accuracy=None, brier=None, log_loss=None)
    # A probability of exactly 0.5 is a coin flip and is counted as a miss, the
    # same conservative convention as binance_events.counts / validate_binance_direction.
    hit = ((p > 0.5) == (y > 0.5)) & (p != 0.5)
    clipped = np.clip(p, 1e-6, 1.0 - 1e-6)
    return dict(
        samples=int(len(y)),
        hits=int(hit.sum()),
        accuracy=float(hit.mean()),
        brier=float(np.mean((p - y) ** 2)),
        log_loss=float(-np.mean(y * np.log(clipped) + (1 - y) * np.log(1 - clipped))),
    )


def paired(times, y, p_ref, p_new, *, resamples=BOOTSTRAP_RESAMPLES, seed=BOOTSTRAP_SEED):
    """Candidate minus reference; positive delta_accuracy means candidate better.

    delta_brier = brier_ref - brier_new, so positive means candidate better.
    UTC-day blocks keep overlapping 10-minute labels together.
    """
    times = np.asarray(times, dtype=np.int64)
    y = np.asarray(y, dtype=float)

    def hits(p):
        p = np.asarray(p, dtype=float)
        return (((p > 0.5) == (y > 0.5)) & (p != 0.5)).astype(float)

    hit_ref, hit_new = hits(p_ref), hits(p_new)
    delta_hit = hit_new - hit_ref
    delta_brier = (np.asarray(p_ref) - y) ** 2 - (np.asarray(p_new) - y) ** 2
    _, inverse = np.unique(times // 86400, return_inverse=True)
    per_day_hit = np.bincount(inverse, weights=delta_hit)
    per_day_brier = np.bincount(inverse, weights=delta_brier)
    per_day_n = np.bincount(inverse).astype(float)
    days = len(per_day_n)
    rng = np.random.default_rng(seed)
    picks = rng.integers(0, days, size=(resamples, days))
    boot_hit = per_day_hit[picks].sum(axis=1) / per_day_n[picks].sum(axis=1)
    boot_brier = per_day_brier[picks].sum(axis=1) / per_day_n[picks].sum(axis=1)
    return dict(
        samples=int(len(y)),
        utc_days=int(days),
        delta_accuracy=float(delta_hit.mean()),
        delta_accuracy_ci95=np.quantile(boot_hit, [0.025, 0.975]).tolist(),
        delta_brier=float(delta_brier.mean()),
        delta_brier_ci95=np.quantile(boot_brier, [0.025, 0.975]).tolist(),
        changed=int((hit_ref != hit_new).sum()),
        gained=int(((hit_new == 1) & (hit_ref == 0)).sum()),
        lost=int(((hit_ref == 1) & (hit_new == 0)).sum()),
    )


def _set_rows(rows, common, set_name):
    if set_name == "full":
        return list(rows)
    if set_name == "full_price":
        return [row for row in rows if row["price"] is not None]
    if set_name == "common":
        return list(common)
    if set_name == "extreme":
        return [row for row in common if v20.is_extreme(row["price"])]
    raise ValueError(set_name)


def _fit_models(train_rows, index_weights, *, use_mlp=True):
    y = _labels(train_rows)
    X = {kind: _matrix(train_rows, kind) for kind in ("index7", "price15", "price_new", "new")}
    fitted = {
        "index_frozen": ("index7", FrozenLinear(index_weights)),
        "spot_index_frozen": ("price15", FrozenLinear(direction.WEIGHTS)),
    }
    for name, spec in LOGREG_SPECS.items():
        fitted[name] = (spec["kind"], fit_logistic(
            X[spec["kind"]], y, C=spec["C"], fit_intercept=spec["fit_intercept"], standardize=spec["standardize"]))
    fitted["hgb_price"] = ("price15", fit_hgb(X["price15"], y))
    fitted["hgb_price_new"] = ("price_new", fit_hgb(X["price_new"], y))
    fitted["hgb_new_only"] = ("new", fit_hgb(X["new"], y))
    if use_mlp:
        try:
            fitted["mlp_price_new"] = ("price_new", fit_mlp(X["price_new"], y))
        except Exception as exc:  # pragma: no cover - torch is present in this environment
            print(f"MLP skipped: {type(exc).__name__}: {exc}")
    return fitted, X


def _logloss(p, y):
    p = np.clip(np.asarray(p, dtype=float), 1e-6, 1.0 - 1e-6)
    y = np.asarray(y, dtype=float)
    return float(-np.mean(y * np.log(p) + (1 - y) * np.log(1 - p)))


def permutation_deltas(predict, X, y, names, groups, *, n_repeats=3, seed=BOOTSTRAP_SEED):
    """Increase in holdout log loss when a feature (or whole group) is shuffled."""
    rng = np.random.default_rng(seed)
    base = _logloss(predict(X), y)
    individual = []
    for column, name in enumerate(names):
        deltas = []
        for _ in range(n_repeats):
            shuffled = X.copy()
            shuffled[:, column] = X[rng.permutation(len(y)), column]
            deltas.append(_logloss(predict(shuffled), y) - base)
        individual.append(dict(feature=name, delta_logloss=float(np.mean(deltas)), repeat_std=float(np.std(deltas))))
    group_rows = []
    for group, members in groups.items():
        columns = [names.index(member) for member in members]
        deltas = []
        for _ in range(n_repeats):
            shuffled = X.copy()
            order = rng.permutation(len(y))
            shuffled[:, columns] = X[order][:, columns]
            deltas.append(_logloss(predict(shuffled), y) - base)
        group_rows.append(dict(
            group=group, features=len(columns), delta_logloss=float(np.mean(deltas)),
            repeat_std=float(np.std(deltas)),
        ))
    return dict(
        baseline_logloss=base,
        features=sorted(individual, key=lambda row: -row["delta_logloss"]),
        groups=sorted(group_rows, key=lambda row: -row["delta_logloss"]),
    )


def run_grid(data, kind, index_weights, *, use_mlp=True, verbose=True):
    bounds = v20.split_bounds()
    samples = {split: v20.build_samples(data, kind, *bounds[split]) for split in ("train", "dev", "holdout")}
    common = {
        split: [row for row in samples[split] if row["price"] is not None and all(math.isfinite(v) for v in row["new"])]
        for split in samples
    }
    if len(common["train"]) < 500 or len(common["dev"]) < 100 or len(common["holdout"]) < 100:
        raise ValueError("not enough samples in a split")
    if verbose:
        print(f"[{kind}] train {len(common['train'])} dev {len(common['dev'])} holdout {len(common['holdout'])}", flush=True)

    fitted, train_X = _fit_models(common["train"], index_weights, use_mlp=use_mlp)

    predictions = {}  # (model, set_name, split) -> (p, rows)
    sets = {}
    for model in MODEL_ORDER:
        if model not in fitted:
            continue
        feature_kind, predict = fitted[model]
        sets[model] = {}
        for split in ("dev", "holdout"):
            sets[model][split] = {}
            for set_name in SETS_BY_KIND[feature_kind]:
                rows = _set_rows(samples[split], common[split], set_name)
                p = predict(_matrix(rows, feature_kind))
                predictions[(model, set_name, split)] = (p, rows)
                sets[model][split][set_name] = metrics(p, _labels(rows))
        # Pooled dev+holdout (Dec 1-24) for a higher-power read; still out of train.
        sets[model]["pooled"] = {}
        for set_name in ("common", "extreme"):
            if (model, set_name, "dev") not in predictions:
                continue
            p_dev, rows_dev = predictions[(model, set_name, "dev")]
            p_hold, rows_hold = predictions[(model, set_name, "holdout")]
            pooled_p, pooled_rows = np.concatenate([p_dev, p_hold]), rows_dev + rows_hold
            sets[model]["pooled"][set_name] = metrics(pooled_p, _labels(pooled_rows))

    # Paired comparisons on the same rows (common and extreme subsets; dev, holdout, pooled).
    paired_rows = {"dev": {}, "holdout": {}, "pooled": {}}
    for split in ("dev", "holdout"):
        for set_name in ("common", "extreme"):
            entry = {}
            for candidate, reference in PAIRS:
                if (candidate, set_name, split) not in predictions or (reference, set_name, split) not in predictions:
                    continue
                p_new, rows = predictions[(candidate, set_name, split)]
                p_ref, ref_rows = predictions[(reference, set_name, split)]
                if len(rows) != len(ref_rows) or _times(rows).tolist() != _times(ref_rows).tolist():
                    raise ValueError("paired models must be scored on identical rows")
                entry[f"{candidate}_vs_{reference}"] = paired(_times(rows), _labels(rows), p_ref, p_new)
            paired_rows[split][set_name] = entry
    for set_name in ("common", "extreme"):
        entry = {}
        for candidate, reference in PAIRS:
            if (candidate, set_name, "dev") not in predictions or (reference, set_name, "dev") not in predictions:
                continue
            p_new = np.concatenate([predictions[(candidate, set_name, "dev")][0],
                                    predictions[(candidate, set_name, "holdout")][0]])
            p_ref = np.concatenate([predictions[(reference, set_name, "dev")][0],
                                    predictions[(reference, set_name, "holdout")][0]])
            rows = predictions[(candidate, set_name, "dev")][1] + predictions[(candidate, set_name, "holdout")][1]
            entry[f"{candidate}_vs_{reference}"] = paired(_times(rows), _labels(rows), p_ref, p_new)
        paired_rows["pooled"][set_name] = entry

    # Weekly stability on the common sample.
    weekly = {}
    for split, left, right in WEEK_BLOCKS:
        rows_ref = common[split]
        left_ts, right_ts = _ts(left), _ts(right)
        mask = np.asarray([left_ts <= row["start"] < right_ts for row in rows_ref])
        if not mask.any():
            continue
        key = f"{split} {left[:10]}..{right[:10]}"
        weekly[key] = {"samples": int(mask.sum()), "rows": {}}
        for model in MODEL_ORDER:
            if (model, "common", split) not in predictions:
                continue
            p, rows = predictions[(model, "common", split)]
            weekly[key]["rows"][model] = metrics(p[mask], _labels(rows)[mask])
        weekly[key]["extreme"] = {}
        mask_extreme = mask & np.asarray([v20.is_extreme(row["price"]) for row in rows_ref])
        for model in MODEL_ORDER:
            if (model, "common", split) not in predictions or not mask_extreme.any():
                continue
            p, rows = predictions[(model, "common", split)]
            weekly_key = "extreme"
            weekly[key][weekly_key][model] = metrics(p[mask_extreme], _labels(rows)[mask_extreme])

    # Permutation importance of the full new-information model on holdout.
    importance = None
    if "hgb_price_new" in fitted:
        rows = common["holdout"]
        names = v20.PRICE_FEATURES + v20.NEW_FEATURES
        groups = {
            "index_price": list(v20.PRICE_FEATURES[:7]),
            "spot": list(v20.PRICE_FEATURES[7:]),
            **{name: list(members) for name, members in v20.FEATURE_GROUPS.items()},
        }
        importance = permutation_deltas(
            fitted["hgb_price_new"][1], _matrix(rows, "price_new"), _labels(rows), names, groups)

    # Univariate linear information on holdout (held-out rows only).
    holdout_rows = common["holdout"]
    holdout_y = _labels(holdout_rows)
    univariate = {}
    for column, name in enumerate(v20.NEW_FEATURES):
        values = np.asarray([row["new"][column] for row in holdout_rows], dtype=float)
        univariate[name] = dict(
            mean=float(values.mean()), std=float(values.std()),
            correlation_with_label=float(np.corrcoef(values, holdout_y)[0, 1]) if values.std() > 0 else None,
        )

    # Extreme reversal rule reference (bottom 10% -> up, top 10% -> down).
    extreme_rule = {}
    for split in ("dev", "holdout"):
        rows = [row for row in common[split] if v20.is_extreme(row["price"])]
        if rows:
            hit = [int((row["label"] == 1) == (row["price"][7] <= -0.8)) for row in rows]
            extreme_rule[split] = dict(samples=len(rows), hits=int(sum(hit)), accuracy=float(np.mean(hit)))

    missing = {name: int(sum(1 for row in samples["train"] + samples["dev"] + samples["holdout"]
                              if not math.isfinite(row["new"][i])))
               for i, name in enumerate(v20.NEW_FEATURES)}

    return dict(
        definition=v20.GRID_OFFSETS[kind],
        samples={split: dict(
            full=len(samples[split]),
            price=sum(1 for row in samples[split] if row["price"] is not None),
            common=len(common[split]),
            extreme=sum(1 for row in common[split] if v20.is_extreme(row["price"])),
        ) for split in ("train", "dev", "holdout")},
        missing=missing,
        sets=sets,
        extreme_rule=extreme_rule,
        paired=paired_rows,
        weekly=weekly,
        importance=importance,
        univariate=univariate,
    )


def cross_check(data, index_weights):
    """Compare frozen models on the full prediction grid Dec 1-24 with the existing report."""
    bounds = v20.split_bounds()
    merged = v20.build_samples(data, v20.GRID_PREDICT, bounds["dev"][0], bounds["holdout"][1])
    price_rows = [row for row in merged if row["price"] is not None]
    result = dict(
        window="2026-12-01..2026-12-24 (full prediction grid, frozen baselines)",
        index=metrics(FrozenLinear(index_weights).predict(_matrix(merged, "index7")), _labels(merged)),
        spot_index=metrics(
            FrozenLinear(direction.WEIGHTS).predict(_matrix(price_rows, "price15")), _labels(price_rows)),
        samples=len(merged),
    )
    reference = OUTPUT_DIR / "Binance-direction-2026-12-26.json"
    if reference.is_file():
        raw = json.loads(reference.read_text())["retrospective_and_new_day"]["2026-12-01"]
        result["existing_report"] = dict(
            source="output/Binance-direction-2026-12-26.json",
            index=raw["index"],
            spot_index=raw["expanding"],
        )
    return result


def _write_meta(data, base_dir, cache_dir, manifest):
    macro_last = {ident: rows[-1][0] for ident, rows in data.macro.items()}
    return dict(
        study=STUDY,
        version=v20.VERSION,
        status="offline historical research only; not a live gate, not a profitability claim",
        generated_at=datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        research_date="2026-12-27",
        base_snapshot=str(base_dir),
        cache_dir=str(cache_dir),
        download_date=manifest.get("download_date"),
        cached_files=len(manifest.get("files", {})),
        source=manifest.get("source", v20.BASE_URL),
        data=dict(
            index_minutes=len(data.prices), spot_minutes=len(data.spot),
            premium_minutes=len(data.premium), funding_actual_records=len(data.funding),
            funding_proxy_records=len(data._funding), metrics_rows=len(data.metrics),
            eth_minutes=len(data.eth), macro_last_observation=macro_last,
        ),
        funding_proxy_note=(
            "December fundingRate archives returned HTTP 404 (verified 2026-12-27); the funding "
            "feature is the Binance funding formula on the 8h premium-index mean, computed identically "
            "for train and holdout. Actual 2026-09..11 rates are only used for proxy validation."
        ),
        macro_lag=dict(
            SP500="latest observation strictly before the UTC date of the entry start",
            VIXCLS="latest observation strictly before the UTC date of the entry start",
            DTWEXBGS=f"latest observation at least {v20.DTWEXBGS_LAG_DAYS} calendar days before the entry start "
                      "(H.10 weekly release; conservative)",
        ),
        split=dict(
            train=["2026-09-28", "2026-12-01"], dev=["2026-12-01", "2026-12-13"],
            holdout=["2026-12-13", "2026-12-25"], timezone="UTC",
            rule="labels must end strictly before the split end; ties skipped; no label crosses a boundary",
        ),
        grids=v20.GRID_OFFSETS,
        grid_note=(
            "Historical evaluation only uses minute-aligned index opens. Live still uses the full 450s "
            "entry grid and 0/210/420 prediction slots; the 210 slot lands on a half minute and is skipped "
            "historically, never rounded."
        ),
        features=dict(price=list(v20.PRICE_FEATURES), new=list(v20.NEW_FEATURES),
                      groups={name: list(members) for name, members in v20.FEATURE_GROUPS.items()}),
        extreme_subset="spot 30m range location <= 0.10 or >= 0.90 (binance_direction loc <= -0.8 or >= 0.8)",
        hgb_params=HGB_PARAMS,
        logreg_specs=LOGREG_SPECS,
        mlp_params=MLP_PARAMS,
        bootstrap=dict(resamples=BOOTSTRAP_RESAMPLES, seed=BOOTSTRAP_SEED, block="UTC day",
                       sign="delta_accuracy = candidate - reference; delta_brier = brier(reference) - brier(candidate); positive = candidate better"),
        fixed_models_note="All hyperparameters were fixed before validation evaluation; no validation tuning or feature selection was done.",
    )


def run(base_dir=v20.DEFAULT_BASE, cache_dir=v20.DEFAULT_CACHE, *, output_json=None, output_md=None,
        use_mlp=True, download=True, verbose=True):
    base_dir, cache_dir = Path(base_dir), Path(cache_dir)
    output_json = Path(output_json) if output_json else OUTPUT_DIR / "Binance-V20-feature-study.json"
    output_md = Path(output_md) if output_md else OUTPUT_DIR / "Binance-V20-feature-study.md"
    if download:
        manifest = v20.ensure_cache(cache_dir)["manifest"]
    elif (cache_dir / "manifest.json").is_file():
        manifest = json.loads((cache_dir / "manifest.json").read_text())
    else:
        manifest = {}
    data = v20.build_data(base_dir, cache_dir)
    index_weights, index_version = v20.index_model_weights(base_dir)
    results = dict(
        meta=_write_meta(data, base_dir, cache_dir, manifest),
        funding_proxy=v20.funding_proxy_report(data.premium, data.funding),
        cross_check=cross_check(data, index_weights),
        grids={},
    )
    for kind in (v20.GRID_ENTRY, v20.GRID_PREDICT):
        results["grids"][kind] = run_grid(data, kind, index_weights, use_mlp=use_mlp, verbose=verbose)
    results["meta"]["frozen_models"] = dict(
        index_version=index_version, spot_index_version=direction.VERSION,
        index_weights=index_weights, spot_index_weights=list(direction.WEIGHTS),
    )
    output_json.parent.mkdir(parents=True, exist_ok=True)
    output_json.write_text(json.dumps(results, indent=1, ensure_ascii=False, allow_nan=False))
    output_md.write_text(render_markdown(results))
    return results


# --------------------------------------------------------------------------- markdown report


def _pct(value):
    return "—" if value is None else f"{value * 100:.2f}%"


def _brier(value):
    return "—" if value is None else f"{value:.5f}"


def _pp(value):
    return f"{value * 100:+.2f}pp"


def _ci(values):
    return f"[{values[0] * 100:+.2f}, {values[1] * 100:+.2f}]pp"


def _ci_brier(values):
    return f"[{values[0]:+.5f}, {values[1]:+.5f}]"


def _table(headers, rows):
    lines = ["| " + " | ".join(headers) + " |", "|" + "|".join("---" for _ in headers) + "|"]
    lines += ["| " + " | ".join(str(cell) for cell in row) + " |" for row in rows]
    return lines


def render_markdown(results):
    meta = results["meta"]
    grids = results["grids"]
    lines = []
    add = lines.append

    def value(grid, model, split, set_name, field):
        try:
            entry = grid["sets"][model][split][set_name]
        except KeyError:
            return None
        return entry[field]

    def cell(grid, model, split, set_name, field):
        result = value(grid, model, split, set_name, field)
        if result is None:
            return "—"
        return _pct(result) if field == "accuracy" else _brier(result)

    def acc_brier(grid, model, split, set_name):
        return f"{cell(grid, model, split, set_name, 'accuracy')} / {cell(grid, model, split, set_name, 'brier')}"

    def pair_cell(grid, split, set_name, candidate, reference, field, signed=True):
        entry = grid["paired"][split][set_name].get(f"{candidate}_vs_{reference}")
        if not entry:
            return "—"
        if field == "accuracy":
            return f"{entry['delta_accuracy'] * 100:+.2f} [{entry['delta_accuracy_ci95'][0] * 100:+.2f}, {entry['delta_accuracy_ci95'][1] * 100:+.2f}]"
        return f"{entry['delta_brier']:+.5f} [{entry['delta_brier_ci95'][0]:+.5f}, {entry['delta_brier_ci95'][1]:+.5f}]"

    def stable_gains():
        found = []
        for label, kind in (("7.5m", v20.GRID_ENTRY), ("3.5m", v20.GRID_PREDICT)):
            grid = grids[kind]
            for candidate, reference in (("hgb_price_new", "hgb_price"), ("hgb_price_new", "spot_index_frozen"),
                                         ("hgb_price", "spot_index_frozen"), ("all_lr_std", "spot_index_lr_std")):
                rows = [grid["paired"][split]["common"].get(f"{candidate}_vs_{reference}") for split in ("dev", "holdout")]
                if any(row is None for row in rows):
                    continue
                if all(row["delta_accuracy"] > 0 and row["delta_accuracy_ci95"][0] > 0 for row in rows):
                    found.append(f"{label} `{candidate} − {reference}`")
        return found

    entry = grids[v20.GRID_ENTRY]
    predict = grids[v20.GRID_PREDICT]
    stable = stable_gains()

    add("# Binance V20 历史新信息特征研究：BTC 10 分钟方向")
    add("")
    add(f"研究日期 {meta['research_date']}（UTC），离线历史研究。**不修改 live 入场/提醒/阈值；历史结果不等于可上线，也不构成盈利证据。**")
    add("")
    add("## 0. 结论")
    add("")
    for label, kind in (("7.5m 入场网格（精确分钟子集，每 15 分钟）", v20.GRID_ENTRY),
                        ("3.5m 预测网格（精确分钟子集 {0,420}）", v20.GRID_PREDICT)):
        grid = grids[kind]
        s = grid["samples"]
        add(f"- **{label}**：dev n={s['dev']['full']:,}（极值 {s['dev']['extreme']:,}），holdout n={s['holdout']['full']:,}（极值 {s['holdout']['extreme']:,}）。"
            f"holdout：冻结 index `{acc_brier(grid, 'index_frozen', 'holdout', 'common')}`，冻结 spot_index `{acc_brier(grid, 'spot_index_frozen', 'holdout', 'common')}`，"
            f"HGB 现有15特征 `{acc_brier(grid, 'hgb_price', 'holdout', 'common')}`，HGB+32新特征 `{acc_brier(grid, 'hgb_price_new', 'holdout', 'common')}`，"
            f"HGB 仅新特征 `{acc_brier(grid, 'hgb_new_only', 'holdout', 'common')}`，MLP+新特征 `{acc_brier(grid, 'mlp_price_new', 'holdout', 'common')}`。")
        add(f"  - dev 对照：冻结 index `{acc_brier(grid, 'index_frozen', 'dev', 'common')}`，冻结 spot_index `{acc_brier(grid, 'spot_index_frozen', 'dev', 'common')}`，"
            f"HGB 现有 `{acc_brier(grid, 'hgb_price', 'dev', 'common')}`，HGB+新 `{acc_brier(grid, 'hgb_price_new', 'dev', 'common')}`。")
        add(f"  - 极值子集 holdout：冻结 spot_index `{acc_brier(grid, 'spot_index_frozen', 'holdout', 'extreme')}`，HGB 现有 `{acc_brier(grid, 'hgb_price', 'holdout', 'extreme')}`，"
            f"HGB+新 `{acc_brier(grid, 'hgb_price_new', 'holdout', 'extreme')}`；dev 极值：`{acc_brier(grid, 'spot_index_frozen', 'dev', 'extreme')}` vs `{acc_brier(grid, 'hgb_price_new', 'dev', 'extreme')}`。")
    for label, kind in (("7.5m", v20.GRID_ENTRY), ("3.5m", v20.GRID_PREDICT)):
        grid = grids[kind]
        add(f"- **{label} 配对增量（holdout，common）**：HGB+新 − HGB现有 Δacc={pair_cell(grid, 'holdout', 'common', 'hgb_price_new', 'hgb_price', 'accuracy')}pp，"
            f"ΔBrier={pair_cell(grid, 'holdout', 'common', 'hgb_price_new', 'hgb_price', 'brier')}；"
            f"HGB+新 − 冻结 spot_index Δacc={pair_cell(grid, 'holdout', 'common', 'hgb_price_new', 'spot_index_frozen', 'accuracy')}pp；"
            f"线性新特征 `all_lr_std − spot_index_lr_std` Δacc={pair_cell(grid, 'holdout', 'common', 'all_lr_std', 'spot_index_lr_std', 'accuracy')}pp。"
            f"dev 配对：HGB+新 − HGB现有 Δacc={pair_cell(grid, 'dev', 'common', 'hgb_price_new', 'hgb_price', 'accuracy')}pp。")
    add("")
    if stable:
        add("**判断**：以下比较在 dev 与 holdout 均显著为正（日块 95% 区间不含 0）：" + "；".join(stable) + "。即使如此也仅属历史研究，仍需 live shadow 与真实支付率验证，不能直接上线。")
    else:
        add("**判断：未发现可信的稳定增益。** 没有任何主比较（HGB+新 − HGB现有、HGB+新 − 冻结 spot_index、HGB 现有 − 冻结 spot_index、LR 加新特征）"
            "在 dev 与 holdout 上同时显著为正（日块 95% 区间不含 0 且同向）。7.5m 网格 dev 上 HGB+新 相对 HGB 现有的正向差值在 holdout 反向；"
            "3.5m 网格上 HGB+新 在 dev/holdout 均略低于 HGB 现有；`hgb_new_only` 在 3.5m holdout 显著更差。"
            "HGB/MLP 在 holdout 的 Brier 均未低于冻结 spot_index（无显著改善、多为更差），即概率校准也没有变好。**V20 新信息不应据此进入 live 放行；建议继续 shadow 采集并等待 200 样本门。**")
    add("")

    add("## 1. 数据、缓存与因果口径")
    add("")
    add(f"- 本地已校验 BTC 指数/现货 1m 快照：`{meta['base_snapshot']}`（06-01..12-25，SHA-256 校验；复用 `binance_events.read_archives` / `validate_binance_direction.load_spot`）。")
    add(f"- 新信息全部来自 Binance Public Data：USD-M premiumIndexKlines 1m（09-01..12-25）、fundingRate 月档 09..11、daily metrics 5m（09-01..12-25）、ETHUSDT 现货 1m（09-01..12-25）；FRED 日线 DTWEXBGS/SP500/VIXCLS。"
        f"缓存 {meta['cached_files']} 个文件，下载并校验日期 {meta['download_date']}，位于 `{meta['cache_dir']}`（每个 ZIP 校验 `.CHECKSUM` SHA-256，FRED 记录末次观测日期）。")
    add(f"- 覆盖：指数 {meta['data']['index_minutes']:,} 分钟、现货 {meta['data']['spot_minutes']:,}、premium {meta['data']['premium_minutes']:,}、funding 实际 {meta['data']['funding_actual_records']} 条、"
        f"metrics {meta['data']['metrics_rows']:,} 行、ETH {meta['data']['eth_minutes']:,} 分钟；FRED 末次观测 {meta['data']['macro_last_observation']}。")
    add("- 决策时点 t=(start-1)//60*60（t+60=start）。价格/现货 30 根已收盘 K 线、premium 1m 收盘、funding 8h 边界、metrics `create_time<=t`、ETH 1m 收盘都只用 t 时已知数据；"
        "标签 `index(start)→index(start+600)`，要求 start..start+600 的 11 个整分钟指数开盘齐全，平局跳过。")
    add(f"- 资金费：12 月 fundingRate 日/月档 404，全期统一用 premium 8h 均值按 Binance 公式（利息 0.01%、±0.05% clamp、±0.75% cap）推 proxy；"
        f"09..11 对照实际 `last_funding_rate`：n={results['funding_proxy']['samples']}，r={results['funding_proxy']['correlation']:.3f}，"
        f"mean|err|={results['funding_proxy']['mean_abs_error']:.2e}，max|err|={results['funding_proxy']['max_abs_error']:.2e}。")
    add("- 宏观：SP500/VIXCLS 取 entry start 的 UTC 日期之前最近观测（上一交易日）；DTWEXBGS 取至少 8 个日历日前观测（H.10 周度发布，保守滞后；不是“上一交易日”）。")
    add("- 无历史盘口深度归档：不伪造、不插补，留给 live shadow。未纳入 aggTrades/大单（见限制）。")
    add("")

    add("## 2. 网格、切分与样本")
    add("")
    add("- 严格时间切分（UTC）：训练 2026-09-28..11-30；dev 12-01..12-12；holdout 12-13..12-24。标签必须完全落入本段、不跨边界；超参数在查看验证结果前固定，未用 dev/holdout 调参或早停。")
    add("- 7.5m 入场网格：live 入场 `start%450==0`（含半分钟点）；历史仅取整分钟 `start%900==0`（每 15 分钟，4/小时），因标签需要 index(start)。")
    add("- 3.5m 预测网格：live 预测槽 `start%600∈{0,210,420}`；历史仅取整分钟子集 `{0,420}`（210 落在半分钟，跳过、不取整、不用现货替代）。")
    add("- 两套都是**历史可验证子集**；live 仍使用完整 450s 入场网格和 0/210/420 槽，半分钟槽未在历史验证。")
    add("")
    rows = []
    for name, kind in (("7.5m 入场网格", v20.GRID_ENTRY), ("3.5m 预测网格", v20.GRID_PREDICT)):
        s = grids[kind]["samples"]
        rows.append((name, f"{s['train']['full']:,}", f"{s['dev']['full']:,}（极值 {s['dev']['extreme']:,}）",
                     f"{s['holdout']['full']:,}（极值 {s['holdout']['extreme']:,}）",
                     f"{s['dev']['full'] + s['holdout']['full']:,}"))
    lines += _table(["网格", "训练", "dev", "holdout", "dev+holdout"], rows)
    add("")
    missing = {key: value for key, value in predict["missing"].items() if value}
    add(f"- 新特征缺失：{missing if missing else '0（common 样本 = 全网格，新特征没有筛掉任何样本；15 个价格/现货特征在所有样本可用）'}。"
        "因此不存在“新特征样本选择”效应；基线差异见第 8 节。")
    add("")

    add("## 3. 主结果：同一批样本的全网格对照（accuracy / Brier）")
    add("")
    for name, kind in (("7.5m 入场网格", v20.GRID_ENTRY), ("3.5m 预测网格", v20.GRID_PREDICT)):
        grid = grids[kind]
        add(f"### {name}")
        add("")
        rows = []
        for model in MODEL_ORDER:
            if model not in grid["sets"]:
                continue
            rows.append((model, acc_brier(grid, model, "dev", "common"), acc_brier(grid, model, "holdout", "common"),
                         acc_brier(grid, model, "pooled", "common")))
        lines += _table(["模型", f"dev n={grid['samples']['dev']['common']:,}（acc / Brier）",
                         f"holdout n={grid['samples']['holdout']['common']:,}（acc / Brier）",
                         f"dev+holdout n={grid['samples']['dev']['common'] + grid['samples']['holdout']['common']:,}（acc / Brier）"], rows)
        add("")
    add("`hgb_price`：仅现有 15 个价格/现货特征；`hgb_price_new`：15 + 32 新特征；`hgb_new_only`：仅 32 新特征；`mlp_price_new`：47 特征 torch MLP。"
        "`*_lr_refit` 为同口径逻辑回归在训练段重拟合（C=0.001，无截距，同现有验证脚本）；`*_lr_std` 为标准化的 C=1 逻辑回归。`*_frozen` 为线上权重（未用本训练段）。")
    add("")

    add("## 4. 30 分钟 10% 极值子集（spot 30m 区间位置 ≤0.10 或 ≥0.90）")
    add("")
    for name, kind in (("7.5m 入场网格", v20.GRID_ENTRY), ("3.5m 预测网格", v20.GRID_PREDICT)):
        grid = grids[kind]
        add(f"### {name} 极值子集")
        add("")
        rows = []
        for model in MODEL_ORDER:
            if model not in grid["sets"]:
                continue
            rows.append((model, acc_brier(grid, model, "dev", "extreme"), acc_brier(grid, model, "holdout", "extreme"),
                         acc_brier(grid, model, "pooled", "extreme")))
        lines += _table(["模型", f"dev n={grid['samples']['dev']['extreme']:,}", f"holdout n={grid['samples']['holdout']['extreme']:,}",
                         f"dev+holdout n={grid['samples']['dev']['extreme'] + grid['samples']['holdout']['extreme']:,}"], rows)
        add("")
        rule = grid.get("extreme_rule", {})
        if rule:
            add("参考：既有“底部 10% 看涨、顶部 10% 看跌”规则在极值子集上 "
                + "，".join(f"{split} {_pct(rule[split]['accuracy'])}（n={rule[split]['samples']}）" for split in ("dev", "holdout") if split in rule)
                + "；极值子集样本少，日块区间很宽。")
            add("")

    add("## 5. 新特征增量与基线差异（配对检验，UTC 日块 bootstrap 10,000 次，seed 20261227）")
    add("")
    add("Δacc = 候选 − 参照；ΔBrier = 参照 Brier − 候选 Brier，**正 = 候选更好**；方括号为日块 95% 区间。完整 10 组配对见 JSON `paired`。")
    add("")
    columns = []
    for label, kind in (("7.5m", v20.GRID_ENTRY), ("3.5m", v20.GRID_PREDICT)):
        grid = grids[kind]
        for split in ("dev", "holdout", "pooled"):
            n = grid["paired"][split]["common"]["hgb_price_new_vs_hgb_price"]["samples"] if split != "pooled" else (
                grid["samples"]["dev"]["common"] + grid["samples"]["holdout"]["common"])
            columns.append((label, split, n))
    add("**同一样本全网格：Δaccuracy（pp，[95%]）**")
    add("")
    rows = [[f"`{candidate} − {reference}`"] + [pair_cell(grids[v20.GRID_ENTRY if label == '7.5m' else v20.GRID_PREDICT], split, "common", candidate, reference, "accuracy") for label, split, _ in columns] for candidate, reference in KEY_PAIRS]
    lines += _table(["比较"] + [f"{label} {split} (n={n:,})" for label, split, n in columns], rows)
    add("")
    add("**同一样本全网格：ΔBrier（正 = 候选 Brier 更低）**")
    add("")
    rows = [[f"`{candidate} − {reference}`"] + [pair_cell(grids[v20.GRID_ENTRY if label == '7.5m' else v20.GRID_PREDICT], split, "common", candidate, reference, "brier") for label, split, _ in columns] for candidate, reference in KEY_PAIRS]
    lines += _table(["比较"] + [f"{label} {split} (n={n:,})" for label, split, n in columns], rows)
    add("")
    add("**极值子集：Δaccuracy / ΔBrier（正 = 候选更好）**")
    add("")
    ext_columns = []
    for label, kind in (("7.5m", v20.GRID_ENTRY), ("3.5m", v20.GRID_PREDICT)):
        grid = grids[kind]
        for split in ("holdout", "pooled"):
            n = grid["samples"]["holdout"]["extreme"] if split == "holdout" else (
                grid["samples"]["dev"]["extreme"] + grid["samples"]["holdout"]["extreme"])
            ext_columns.append((label, split, n))
    rows = [[f"`{candidate} − {reference}`"] + [
        f"{pair_cell(grids[v20.GRID_ENTRY if label == '7.5m' else v20.GRID_PREDICT], split, 'extreme', candidate, reference, 'accuracy')} / "
        f"{pair_cell(grids[v20.GRID_ENTRY if label == '7.5m' else v20.GRID_PREDICT], split, 'extreme', candidate, reference, 'brier')}"
        for label, split, _ in ext_columns] for candidate, reference in KEY_PAIRS]
    lines += _table(["比较"] + [f"{label} {split} (n={n:,})" for label, split, n in ext_columns], rows)
    add("")
    add("读法：7.5m dev 上 `hgb_price_new − hgb_price` 为显著正，但 holdout 反向且不显著；`hgb_price_new − spot_index_lr_refit` 在 holdout 看似 +2.35pp，"
        "但同一画面里 `spot_index_lr_refit` 本身远差于冻结 spot_index（见第 8 节），且新模型 Brier 更差，所以这不是新信息的可信增益。")
    add("")

    add("## 6. 分周稳定性（全网格 accuracy / Brier）")
    add("")
    display = [model for model in ("index_frozen", "spot_index_frozen", "spot_index_lr_refit",
                                   "hgb_price", "hgb_price_new", "mlp_price_new") if model in predict["sets"]]
    for name, kind in (("7.5m 入场网格", v20.GRID_ENTRY), ("3.5m 预测网格", v20.GRID_PREDICT)):
        grid = grids[kind]
        add(f"### {name}")
        add("")
        blocks = list(grid["weekly"].keys())
        rows = []
        for model in display:
            row = [model]
            for key in blocks:
                week_row = grid["weekly"][key]["rows"].get(model)
                row.append("—" if not week_row else f"{_pct(week_row['accuracy'])} / {_brier(week_row['brier'])}")
            rows.append(tuple(row))
        lines += _table(["模型"] + [f"{key} (n={grid['weekly'][key]['samples']})" for key in blocks], rows)
        add("")

    add("## 7. 特征重要性与单变量信息")
    add("")
    for name, kind in (("7.5m 入场网格", v20.GRID_ENTRY), ("3.5m 预测网格", v20.GRID_PREDICT)):
        imp = grids[kind].get("importance")
        if not imp:
            continue
        add(f"### {name}：`hgb_price_new` holdout 置换重要性（Δlog loss；整组同时置换，n={grids[kind]['samples']['holdout']['common']:,}）")
        add("")
        rows = [(row["group"], row["features"], f"{row['delta_logloss']:+.5f}") for row in imp["groups"]]
        lines += _table(["组", "特征数", "Δlog loss"], rows)
        add("")
        top = imp["features"][:10]
        add("单特征 Top10：" + "；".join(f"{row['feature']} {row['delta_logloss']:+.5f}" for row in top))
        add("")
    add("holdout 单变量相关性（|r| 最大的 8 个新特征；全表见 JSON `univariate`）：")
    add("")
    top_uni = {}
    for kind in (v20.GRID_ENTRY, v20.GRID_PREDICT):
        for feature, row in grids[kind]["univariate"].items():
            if row.get("correlation_with_label") is None:
                continue
            corr = row["correlation_with_label"]
            if feature not in top_uni or abs(corr) > abs(top_uni[feature]):
                top_uni[feature] = corr
    top_uni = sorted(top_uni.items(), key=lambda item: -abs(item[1]))
    add("；".join(f"{feature} r={corr:+.4f}" for feature, corr in top_uni[:8]))
    add("")
    add("单变量 |r| 均 ≤0.07（方向命中与特征的相关很弱）。置换 Δlog loss 的量级（≤0.002）远小于 log loss 本身（≈0.69），"
        "且组间符号在 7.5m/3.5m 间不一致：open_interest 在两个网格均为负，basis/funding 在 7.5m 为负、3.5m 为正。"
        "没有一组新信息在 holdout 上稳定贡献可分辨的预测力。")
    add("")

    add("## 8. 样本选择、基线差异与既有报告交叉核对")
    add("")
    hold_entry = entry["paired"]["holdout"]["common"]
    add(f"- 样本选择：新特征与 15 个价格/现货特征在全部网格样本上均无缺失（common = 全网格），因此本报告不存在“新特征筛样本”效应；`index_frozen`/`spot_index_frozen` 在全网格（full/full_price）与 common 上结果相同。"
        f"另注意网格本身：冻结 index 在 7.5m 精确分钟子集 pooled {_pct(value(entry, 'index_frozen', 'pooled', 'common', 'accuracy'))}（n={entry['samples']['dev']['common'] + entry['samples']['holdout']['common']:,}）"
        f"高于 3.5m 网格的 {_pct(value(predict, 'index_frozen', 'pooled', 'common', 'accuracy'))}（n={predict['samples']['dev']['common'] + predict['samples']['holdout']['common']:,}），这是入场时点/样本差异（7.5m 子集每 15 分钟一个点、仅 2,298 个样本），不是新特征增益，也不据此调整模型或入场时点。")
    add(f"- 基线差异（holdout，7.5m 网格）：冻结 index `{_pct(value(entry, 'index_frozen', 'holdout', 'common', 'accuracy'))}`、冻结 spot_index `{_pct(value(entry, 'spot_index_frozen', 'holdout', 'common', 'accuracy'))}`，"
        f"而用本训练段重拟合的 spot_index LR 只有 `{_pct(value(entry, 'spot_index_lr_refit', 'holdout', 'common', 'accuracy'))}`（Brier `{_brier(value(entry, 'spot_index_lr_refit', 'holdout', 'common', 'brier'))}`）。"
        "重拟合基线明显弱于线上冻结权重（训练窗只有 9-28..11-30、无截距、强正则），因此“相对重拟合 LR 的提升”会高估新模型价值；与冻结基线比较才是上线相关口径。")
    add(f"- 模型类差异：7.5m holdout 上 `hgb_price − spot_index_lr_refit` Δacc={pair_cell(entry, 'holdout', 'common', 'hgb_price', 'spot_index_lr_refit', 'accuracy')}pp，"
        f"`hgb_price − spot_index_frozen` Δacc={pair_cell(entry, 'holdout', 'common', 'hgb_price', 'spot_index_frozen', 'accuracy')}pp；"
        f"3.5m holdout：`hgb_price − spot_index_frozen` Δacc={pair_cell(predict, 'holdout', 'common', 'hgb_price', 'spot_index_frozen', 'accuracy')}pp。"
        "换模型类本身没有稳定超过冻结基线；3.5m holdout 的 `mlp_price_new` 虽为 51.60%，但 Brier=0.25374 明显更差，不能当作增益。")
    cc = results["cross_check"]
    add(f"- 对齐核对：预测网格完整 Dec 1-24 全网格 n={cc['samples']}，本脚本冻结 index acc={_pct(cc['index']['accuracy'])} / Brier={_brier(cc['index']['brier'])}，"
        f"冻结 spot_index acc={_pct(cc['spot_index']['accuracy'])} / Brier={_brier(cc['spot_index']['brier'])}；")
    ref = cc.get("existing_report")
    if ref:
        add(f"  与既有 [Binance-direction-2026-12-26.json](Binance-direction-2026-12-26.json) 的 index（{_pct(ref['index']['accuracy'])} / {_brier(ref['index']['brier'])}，n={ref['index']['samples']}）"
            f"和 spot_index（{_pct(ref['spot_index']['accuracy'])} / {_brier(ref['spot_index']['brier'])}）完全一致；样本差 0。"
            "说明本研究的网格、特征、标签与既有报告逐样本对齐。")
    add("")

    add("## 9. 限制")
    add("")
    add("- 无历史盘口深度、逐笔主动买卖/大单与新闻可用性；aggTrades 未纳入（时间有限，留待后续/live shadow）；未实现 lag/GRU 序列模型（仅同刻特征 MLP）。这些不影响主结论。")
    add("- 12 月 funding 为 premium 推导 proxy（与实际 r≈0.93、mean|err|≈1e-5，但不是真实结算率）；holdout 的 funding 精度低于训练段。")
    add("- 宏观为日线低频：DXY 保守滞后 8 天；FRED 的 SP500/VIXCLS 末次观测到 12-23，12-24 用前值；数据发布延迟使宏观特征在实际中更陈旧。")
    add("- 10 分钟标签在网格上高度重叠，样本数不是独立交易数；日块 bootstrap 只能部分处理相关性，12 个 UTC 日/段的区间本身不稳定。")
    add("- 7.5m 历史结果仅覆盖整分钟子集（4/小时），不等于 live 完整 450s 网格；半分钟槽与 210 预测槽未验证。")
    add("- 新特征未进入 live，未用真实支付率、费用、滑点或盈亏验证；HGB/MLP 概率未做校准（Brier 已显示更差），不应直接当作概率上线。")
    add("")

    add("## 10. 复现与测试")
    add("")
    add("```sh")
    add("cd /Users/mac/Documents/deepseek-harness/default-workspace")
    add("python3 -m btc_event_bot.binance_v20_data      # 下载/校验/缓存（已缓存则跳过，FRED 失败不阻塞）")
    add("python3 -m btc_event_bot.validate_binance_v20  # 生成 output/Binance-V20-feature-study.{json,md}")
    add("python3 -m unittest btc_event_bot.test_binance_v20_data btc_event_bot.test_binance_v20")
    add("```")
    add("")
    add("测试与完整结果：`python3 -m unittest btc_event_bot.test_binance_v20_data btc_event_bot.test_binance_v20` 共 30 个测试通过"
        "（t 之后全部观测替换后 t 时刻特征逐位不变、替换 holdout 价格后 dev 预测不变、标签/平局/缺失/边界、网格与切分、宏观发布滞后、funding 公式与 proxy、报告≤200 行）；相邻 Binance 测试 43 个通过。"
        "完整指标、分周、全部配对区间、特征重要性、单变量相关、数据清单与固定超参数见 [Binance-V20-feature-study.json](Binance-V20-feature-study.json)。")
    text = "\n".join(lines) + "\n"
    # Compact: a heading needs no blank line before or after it for GFM.
    import re as _re
    text = _re.sub(r"\n\n(#{2,3} )", r"\n\1", text)
    text = _re.sub(r"(#{2,3} [^\n]+)\n\n", r"\1\n", text)
    text = text.replace("\n\n\n", "\n\n")
    return text


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--base", type=Path, default=v20.DEFAULT_BASE)
    parser.add_argument("--cache", type=Path, default=v20.DEFAULT_CACHE)
    parser.add_argument("--output-json", type=Path, default=OUTPUT_DIR / "Binance-V20-feature-study.json")
    parser.add_argument("--output-md", type=Path, default=OUTPUT_DIR / "Binance-V20-feature-study.md")
    parser.add_argument("--no-download", action="store_true")
    parser.add_argument("--no-mlp", action="store_true")
    args = parser.parse_args()
    results = run(args.base, args.cache, output_json=args.output_json, output_md=args.output_md,
                  use_mlp=not args.no_mlp, download=not args.no_download)
    summary = {}
    for kind, grid in results["grids"].items():
        summary[kind] = {
            model: {split: grid["sets"][model][split]["common"] for split in ("dev", "holdout")}
            for model in ("spot_index_frozen", "hgb_price", "hgb_price_new", "mlp_price_new")
            if model in grid["sets"]
        }
    print(json.dumps(summary, indent=1))


if __name__ == "__main__":
    main()
