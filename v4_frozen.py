"""Convert the selected fit to data-only JSON. Never unpickle model artifacts."""

import hashlib
import json
from math import exp, isfinite
from .v3_policy import raw_value
from .v4_policy import FEATURES, permitted
from .okx_swaps import COINS


def identity(value):
    return hashlib.sha256(
        json.dumps(value, sort_keys=True, allow_nan=False, separators=(",", ":")).encode()
    ).hexdigest()


def export_head(model):
    if model is None:
        return None
    if hasattr(model, "booster_"):
        return dict(
            width=model.n_features_in_,
            trees=[t["tree_structure"] for t in model.booster_.dump_model()["tree_info"]],
        )
    center, reg = model[0], model[1]
    return dict(
        width=reg.n_features_in_,
        mean=center.mean_.tolist(),
        weights=(reg.coef_.reshape(-1) / center.scale_).tolist(),
        bias=float(reg.intercept_.item()),
    )


def export_fit(model):
    return dict(
        fields=model["fields"],
        lo=model["lo"].tolist(),
        hi=model["hi"].tolist(),
        slope=model["slope"],
        offset=model["offset"],
        calibration=[float(model["cal"].coef_[0, 0]), float(model["cal"].intercept_[0])],
        heads={name: export_head(model[name]) for name in ("win", "up", "down", "early")},
    )


def sigmoid(x):
    return 1 / (1 + exp(-max(-700.0, min(700.0, x))))


def forecast(bundle, s):
    if bundle.get("version") == 8:
        from .v8_policy import forecast as v8_forecast

        return v8_forecast(bundle, s)
    if bundle.get("version") == 7:
        from .v7_policy import forecast as v7_forecast
        return v7_forecast(bundle, s)
    if bundle.get("version") in (5, 6):
        from .v5_policy import accepted

        if not accepted(s, bundle["pools"]):
            return None
    asset = "coin" if s.symbol in COINS else "equity"
    if asset not in bundle["models"] or not permitted(s, bundle["state"]):
        return None
    if len(s.features) != len(FEATURES) or not all(map(isfinite, s.features)):
        raise ValueError("Invalid features")
    m = bundle["models"][asset]
    x = [min(hi, max(lo, s.features[i])) for i, lo, hi in zip(m["fields"], m["lo"], m["hi"])]
    h = m["heads"]
    a, b = m["calibration"]
    p = sigmoid(a * sigmoid(raw_value(h["win"], x)) + b)
    up = max(0.0, raw_value(h["up"], x))
    down = max(0.0, raw_value(h["down"], x))
    early = sigmoid(raw_value(h["early"], x)) if h["early"] is not None else None
    ev = p * up - (1 - p) * down
    adjusted = ev * m["slope"] + m["offset"]
    allowed = (
        ev > 0 and adjusted > 0 and (bundle["family"] != "meta" or (early is not None and early < 0.35))
    )
    return dict(probability=p, up=up, down=down, early=early, expected=adjusted, allowed=allowed)


def freeze(variant, models, rows, plan, cutoff):
    from .v4_models import score_events

    key, state, family = variant
    bundle = dict(
        version=4,
        plan=plan,
        cutoff=cutoff,
        execution=key[0],
        mode=key[1],
        state=state,
        family=family,
        features=list(FEATURES),
        models={k: export_fit(v) for k, v in models.items()},
    )
    expected = {id(e): float(score) for score, e in score_events(models, rows, state, family == "meta")}
    for e in rows:
        f = forecast(bundle, e.s)
        if bool(f and f["allowed"]) != (id(e) in expected) or (
            id(e) in expected and abs(expected[id(e)] - f["expected"]) > 1e-8
        ):
            raise ValueError("Frozen inference drift")
    return bundle
