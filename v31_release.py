"""One-shot local paper configuration release. No exchange access."""

import json
from .storage import DEFAULT_INDEX_DB
from .v3_history import ROOT, store
from .v3_policy import accept
from .v31_factors import FIELDS


def stage(path, report, model):
    if not report.get("passed") or not accept(report):
        return False
    if (
        model.get("target") != "net_r"
        or model.get("version") != 3
        or model.get("fields") != list(FIELDS)
        or report["choice"] != model["choice"]
        or report["cutoff"] != model["cutoff"]
        or not report["choice"].endswith("-" + model["mode"])
    ):
        raise ValueError("Model and validation do not match")
    target = path.with_suffix(".v3-approved.json")
    ledger = path.with_suffix(f".okx-v31-{model['cutoff']}.sqlite3")
    if target.exists() or ledger.exists():
        raise FileExistsError("An approved configuration or a trial already exists")
    store(target, dict(model=model, report=report))
    return True


if __name__ == "__main__":
    from .v31_study import LAST, PLAN_HASH

    folder = ROOT / f"net-r-{LAST}"
    report = json.loads((folder / "report.json").read_text())
    model = json.loads((folder / "model.json").read_text())
    if report["plan"] != PLAN_HASH or report["cutoff"] != LAST:
        raise ValueError("Wrong study")
    print("STAGED" if stage(DEFAULT_INDEX_DB, report, model) else "FAILED_VALIDATION_NO_CHANGES")
