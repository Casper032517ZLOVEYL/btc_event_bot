"""One local review, including unit tests, diagnostic exports and conditional paper approval."""

from pathlib import Path
import subprocess
import sys
from . import v35_extra, v35_study, v35_attribution, v35_export, v35_release
from .v32_data import read
from .storage import DEFAULT_INDEX_DB


def run():
    root = Path(__file__).resolve().parents[1]
    subprocess.run(
        [sys.executable, "-m", "unittest", "discover", "-s", "btc_event_bot", "-t", "."],
        cwd=root,
        check=True,
    )
    v35_extra.collect()
    v35_study.run()
    v35_attribution.run()
    v35_export.run()
    folder = v35_study.DIR
    ok = v35_release.stage(DEFAULT_INDEX_DB, read(folder, "report"), read(folder, "model"))
    print("STAGED" if ok else "FAILED_VALIDATION_NO_CHANGES")


if __name__ == "__main__":
    run()
