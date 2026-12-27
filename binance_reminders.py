"""Optional Mac reminders for screened entries. No trade or signal side effects."""

from contextlib import closing
from datetime import datetime, timedelta, timezone
import sqlite3
import subprocess
import sys
import threading
import time

from .binance_intervals import next_entry, NOTICE, ENTRY_INTERVAL

BEIJING = timezone(timedelta(hours=8))
SCRIPT = """on run argv
    display notification (item 1 of argv) with title "币安 BTC · 模拟入场预览" sound name "Glass"
end run"""


def message(slot, state, now):
    series = state.get("sequence") or {}
    cur = state.get("current") or {}
    fresh = (
        series.get("next_at") == slot and series.get("entry_interval") == ENTRY_INTERVAL
        and cur.get("fresh") and -1 <= now - (cur.get("current_at") or 0) < 6
    )
    if not fresh:
        return None
    side = {"up": "看涨", "down": "看跌"}.get(series.get("preview"))
    checked = series.get("notice_at")
    if not side or checked is None or not slot - NOTICE <= checked < slot - NOTICE + 3 or checked > now:
        return None
    at = datetime.fromtimestamp(slot, BEIJING).strftime("%H:%M:%S")
    return f"北京时间 {at} · 预览{side} · 到点复核"


def notify(body):
    subprocess.run(["/usr/bin/osascript", "-e", SCRIPT, body], timeout=5, capture_output=True, check=True)


class ForecastReminders:
    def __init__(self, path, *, available=None):
        self.path = path.with_suffix(".binance-reminders.sqlite3")
        self.available = sys.platform == "darwin" if available is None else available
        self.lock = threading.Lock()
        self.error = False
        with closing(self.connect()) as db, db:
            db.execute(
                """CREATE TABLE IF NOT EXISTS reminders(
                id INTEGER PRIMARY KEY, enabled INTEGER NOT NULL, last_slot INTEGER)"""
            )
            db.execute("INSERT OR IGNORE INTO reminders VALUES(1,0,NULL)")
            active, last = db.execute("SELECT enabled,last_slot FROM reminders WHERE id=1").fetchone()
            self.enabled = bool(active and self.available)
            self.last = last

    def connect(self):
        return sqlite3.connect(self.path, timeout=2)

    def status(self):
        with self.lock:
            return dict(enabled=self.enabled, available=self.available, last_slot=self.last, error=self.error)

    def configure(self, payload):
        enabled = payload.get("enabled")
        if type(enabled) is not bool or (enabled and not self.available):
            raise ValueError("无法设置 Mac 提醒")
        with self.lock, closing(self.connect()) as db, db:
            db.execute("UPDATE reminders SET enabled=? WHERE id=1", (enabled,))
            self.enabled = enabled
            self.error = False
        return self.status()

    def tick(self, now, snapshot, send=notify):
        slot = next_entry(now)
        # Never send stale reminders after sleep, or repeat them on restart.
        if not 0 <= now - (slot - NOTICE) < 4:
            return
        with self.lock:
            if not self.enabled or (self.last is not None and slot <= self.last):
                return
        # The feed may not have published the notice on our first poll.
        try:
            body = message(slot, snapshot(now), now)
        except (sqlite3.Error, ValueError, OSError):
            return
        if not body:
            return
        with self.lock:
            if not self.enabled:
                return
            with closing(self.connect()) as db, db:
                changed = db.execute(
                    """UPDATE reminders SET last_slot=? WHERE id=1 AND enabled=1
                    AND (last_slot IS NULL OR last_slot<?)""",
                    (slot, slot),
                )
                if not changed.rowcount:
                    return
            self.last = slot
        try:
            send(body)
        except (OSError, subprocess.SubprocessError):
            self.error = True

    def run(self, stop, snapshot):
        while not stop.is_set():
            now = time.time()
            try:
                self.tick(now, snapshot)
            except sqlite3.Error:
                self.error = True
            delay = next_entry(now) - NOTICE - now
            stop.wait(min(15, delay) if delay > 0 else (0.2 if delay > -4 else 2))
