"""Validate the exact research artifact before staging a fresh local paper wallet."""

import json
from .storage import DEFAULT_INDEX_DB
from .v3_history import ROOT, store
from .v32_data import LAST
from .v32_policy import validated


def stage(path, report, model):
    if not validated(report, model):
        return False
    target = path.with_suffix(".v3-approved.json")
    ledger = path.with_suffix(f".okx-v32-{model['cutoff']}.sqlite3")
    if target.exists() or ledger.exists():
        raise FileExistsError("An approved configuration or trial already exists")
    store(target, dict(model=model, report=report))
    return True


if __name__ == "__main__":
    from .v32_study import PLAN

    folder = ROOT / f"pullback-{LAST}"
    report = json.loads((folder / "report.json").read_text())
    model = json.loads((folder / "model.json").read_text())
    if report["plan"] != PLAN or report["cutoff"] != LAST:
        raise ValueError("Unexpected validation batch")
    print("STAGED" if stage(DEFAULT_INDEX_DB, report, model) else "FAILED_VALIDATION_NO_CHANGES")
