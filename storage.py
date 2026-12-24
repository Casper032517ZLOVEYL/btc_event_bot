"""Select this checkout's runtime databases, keeping explicit CLI paths intact."""

from pathlib import Path

PROJECT = Path(__file__).resolve().parent
LOCAL = Path.home() / "Library/Application Support/BTCSignal/data"
MARKER = LOCAL / "project"


def default_data():
    if MARKER.is_file() and MARKER.read_text().strip() == str(PROJECT):
        return LOCAL
    return PROJECT / "data"


DEFAULT_INDEX_DB = default_data() / "btc-index.sqlite3"
DEFAULT_GATE_DB = DEFAULT_INDEX_DB.with_suffix(".gate.sqlite3")
