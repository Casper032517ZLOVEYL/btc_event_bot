"""Only stage an approved V3.4 model. A failed study must not open or reset the active ledger."""

from .storage import DEFAULT_INDEX_DB
from .v34_policy import validated
from .v34_data import DIR
from .v32_data import read
from .v3_history import store


def stage(path, report, model):
    return stage_flow(path, report, model, validated, "v34")


def stage_flow(path, report, model, check, version):
    if not check(report, model):
        return False
    target = path.with_suffix(".v3-approved.json")
    ledger = path.with_suffix(f".okx-{version}-{model['cutoff']}.sqlite3")
    if target.exists() or ledger.exists():
        raise FileExistsError("Existing approval or trial")
    store(target, dict(report=report, model=model))
    return True


if __name__ == "__main__":
    print(
        "STAGED"
        if stage(DEFAULT_INDEX_DB, read(DIR, "report"), read(DIR, "model"))
        else "FAILED_VALIDATION_NO_CHANGES"
    )
