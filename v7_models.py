"""Research-only estimators. Freeze numeric JSON, never pickle live models."""

from pathlib import Path
import json
import tempfile
import numpy as np
from catboost import CatBoostClassifier, CatBoostRegressor
from sklearn.linear_model import LogisticRegression
from .v4_models import learner, matrix, calibration_line
from .v4_frozen import export_head
from .v7_policy import FEATURES, permitted, ASSETS, forecast


def train_head(family, classifier, x, y):
    if family == "catboost":
        cls = CatBoostClassifier if classifier else CatBoostRegressor
        model = cls(
            depth=3,
            iterations=48,
            learning_rate=0.05,
            l2_leaf_reg=8,
            random_seed=17,
            thread_count=1,
            verbose=False,
            allow_writing_files=False,
        )
    elif family in ("linear", "lightgbm"):
        model = learner(family == "lightgbm", classifier)
    else:
        raise ValueError("Unregistered estimator")
    return model.fit(x, y)


def portable(model, width):
    if not isinstance(model, (CatBoostClassifier, CatBoostRegressor)):
        return export_head(model)
    with tempfile.TemporaryDirectory() as directory:
        file = Path(directory) / "head.json"
        model.save_model(str(file), format="json")
        doc = json.loads(file.read_text())
    scale, (bias,) = doc["scale_and_bias"]
    trees = []
    for tree in doc["oblivious_trees"]:
        splits = tree["splits"] or []
        if any(s["split_type"] != "FloatFeature" for s in splits):
            raise ValueError("Unsupported CatBoost split")
        tests = [[s["float_feature_index"], s["border"]] for s in splits]
        if len(tree["leaf_values"]) != 2 ** len(tests):
            raise ValueError("Invalid tree")
        trees.append([tests, tree["leaf_values"]])
    return dict(width=width, scale=scale, bias=bias, oblivious=trees)


def predict(head, x):
    return {k: (m.predict_proba(x)[:, 1] if k == "win" else m.predict(x)) for k, m in head.items()}


def fit_one(train, cal, key, state, family):
    diag = dict(train=len(train), calibration=len(cal))
    if min(len(train), len(cal)) < 20:
        return None, dict(diag, issue="insufficient_samples")
    fields = [i for i, f in enumerate(FEATURES) if f != "continuation" or state == "markov"]
    x = matrix(train, fields)
    lo, hi = np.quantile(x, [0.005, 0.995], axis=0)
    x = np.clip(x, lo, hi)
    cx = np.clip(matrix(cal, fields), lo, hi)
    y, mfe, mae = np.asarray([e.outcomes[key] for e in train]).T
    cy = np.array([e.outcomes[key][0] for e in cal])
    if min(sum(y > 0), sum(y <= 0)) < 5 or len(np.unique(cy > 0)) != 2:
        return None, dict(diag, issue="one_class")
    targets = dict(win=y > 0, net=y, mfe=mfe, mae=mae)
    heads = {k: train_head(family, k == "win", x, t) for k, t in targets.items()}
    pred = predict(heads, cx)
    cal_p = LogisticRegression(C=1.0).fit(pred["win"].reshape(-1, 1), cy > 0)
    slope, offset = calibration_line(pred["net"], cy)
    a, b = float(cal_p.coef_[0, 0]), float(cal_p.intercept_[0])
    p = cal_p.predict_proba(pred["win"].reshape(-1, 1))[:, 1]
    diag.update(
        slope=slope,
        prob_slope=a,
        brier=float(np.mean((p - (cy > 0)) ** 2)),
        mae_error=float(np.mean(abs(pred["mae"] - [e.outcomes[key][2] for e in cal]))),
        mfe_error=float(np.mean(abs(pred["mfe"] - [e.outcomes[key][1] for e in cal]))),
    )
    if slope <= 0 or a <= 0:
        return None, dict(diag, issue="nonpositive_calibration")
    output = dict(
        fields=fields,
        lo=lo.tolist(),
        hi=hi.tolist(),
        heads={k: portable(h, len(fields)) for k, h in heads.items()},
        slope=slope,
        offset=offset,
        calibration=[a, b],
    )
    return output, diag


def fit(train, cal, key, pools, state, family):
    from .v7_policy import PLAN, TIER_ID, accepted
    from .v4_batch import TEST

    bundle = dict(
        version=7,
        cutoff=TEST,
        features=list(FEATURES),
        plan=PLAN,
        tier_id=TIER_ID,
        pools=pools,
        execution=key[0],
        mode=key[1],
        state=state,
        family=family,
        models={},
    )
    diag = {}
    for asset in ASSETS:

        def eligible(rows):
            return [
                e
                for e in rows
                if e.asset == asset
                and accepted(e.s, pools)
                and permitted(e.s, state)
                and e.outcomes.get(key) is not None
            ]

        model, diag[asset] = fit_one(eligible(train), eligible(cal), key, state, family)
        if model is not None:
            bundle["models"][asset] = model
    return bundle, diag


def scores(bundle, rows):
    result = []
    for e in rows:
        f = forecast(bundle, e.s)
        if f and f["allowed"]:
            result.append((f["expected"], e))
    return result
