"""Stage a fresh, isolated OKX paper ledger only after the V3.5 review passes."""

from .v34_release import stage_flow
from .v35_policy import validated
from .v3_history import ROOT
from .storage import DEFAULT_INDEX_DB
from .v32_data import read


def stage(path, report, model):
    return stage_flow(path, report, model, validated, "v35")


if __name__ == "__main__":
    folder = ROOT / "v35"
    print(
        "STAGED"
        if stage(DEFAULT_INDEX_DB, read(folder, "report"), read(folder, "model"))
        else "FAILED_VALIDATION_NO_CHANGES"
    )
