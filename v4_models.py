"""Two-part return models and independent early stop classifier. Research only."""

import numpy as np
from sklearn.linear_model import LogisticRegression, Ridge
from sklearn.pipeline import make_pipeline
from sklearn.preprocessing import StandardScaler
from lightgbm import LGBMClassifier, LGBMRegressor
from .v4_policy import FEATURES, permitted
from .v31_study import calibration_line


def learner(tree, classifier):
    if not tree:
        return make_pipeline(
            StandardScaler(), LogisticRegression(C=0.08, max_iter=500) if classifier else Ridge(alpha=100)
        )
    cls = LGBMClassifier if classifier else LGBMRegressor
    return cls(
        n_estimators=48,
        learning_rate=0.05,
        num_leaves=5,
        min_child_samples=10,
        reg_lambda=8,
        verbosity=-1,
        random_state=17,
        n_jobs=1,
        deterministic=True,
        force_col_wise=True,
    )


def matrix(events, fields):
    x = np.asarray([[e.s.features[i] for i in fields] for e in events], dtype=float)
    if x.shape != (len(events), len(fields)) or not np.isfinite(x).all():
        raise ValueError("Invalid feature matrix")
    return x


def vector(model, x):
    x = np.clip(x, model["lo"], model["hi"])
    prob = model["win"].predict_proba(x)[:, 1]
    up = np.maximum(0, model["up"].predict(x))
    down = np.maximum(0, model["down"].predict(x))
    risk = model["early"].predict_proba(x)[:, 1] if model["early"] is not None else np.zeros(len(x))
    if "cal" in model:
        prob = model["cal"].predict_proba(prob.reshape(-1, 1))[:, 1]
    # Returns are net R, including entry and exit costs exactly once.
    return prob * up - (1 - prob) * down, prob, up, down, risk


def train_model(train, cal, key, asset, state, tree, drop=()):
    def eligible(events):
        return [
            e
            for e in events
            if e.asset == asset and permitted(e.s, state) and e.outcomes.get(key) is not None
        ]

    train, cal = eligible(train), eligible(cal)
    info = dict(train=len(train), calibration=len(cal))
    if len(cal) < 20 or len(train) < 20:
        return None, dict(info, issue="insufficient_samples")
    fields = [
        i for i, n in enumerate(FEATURES) if n not in drop and (n != "continuation" or state == "markov")
    ]
    x = matrix(train, fields)
    cx = matrix(cal, fields)
    lo, hi = np.quantile(x, [0.005, 0.995], axis=0)
    x = np.clip(x, lo, hi)
    y, early = np.array([e.outcomes[key] for e in train]).T
    cy = np.array([e.outcomes[key][0] for e in cal])
    win = y > 0
    if min(sum(win), sum(~win)) < 5 or len(np.unique(cy > 0)) < 2:
        return None, dict(info, issue="one_class")
    model = dict(
        fields=fields,
        lo=lo,
        hi=hi,
        win=learner(tree, True).fit(x, win),
        up=learner(tree, False).fit(x[win], y[win]),
        down=learner(tree, False).fit(x[~win], -y[~win]),
        early=learner(tree, True).fit(x, early) if len(np.unique(early)) == 2 else None,
    )
    prob = vector(model, cx)[1]
    model["cal"] = LogisticRegression(C=1.0).fit(prob.reshape(-1, 1), cy > 0)
    score, p, *_ = vector(model, cx)
    slope, offset = calibration_line(score, cy)
    info.update(slope=slope, brier=float(np.mean((p - (cy > 0)) ** 2)), calibration_mean=float(cy.mean()))
    if slope <= 0 or model["cal"].coef_[0, 0] <= 0:
        return None, dict(info, issue="nonpositive_calibration")
    model.update(slope=slope, offset=offset)
    return model, info


def score_events(models, events, state, meta):
    selected = []
    for asset, model in models.items():
        group = [e for e in events if e.asset == asset and permitted(e.s, state)]
        if not group or (meta and model["early"] is None):
            continue
        ev, prob, up, down, early = vector(model, matrix(group, model["fields"]))
        adjusted = ev * model["slope"] + model["offset"]
        for i, e in enumerate(group):
            if adjusted[i] > 0 and ev[i] > 0 and (not meta or early[i] < 0.35):
                selected.append((float(adjusted[i]), e))
    return selected
