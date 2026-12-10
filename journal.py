import csv
import json
import sqlite3
from dataclasses import asdict
from pathlib import Path

from .market import utc
from .strategy import Book, D, SIDES, Snapshot, Settings, micros, signal, usdc

SCHEMA = """
CREATE TABLE IF NOT EXISTS account (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    starting_cash INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS markets (
    slug TEXT PRIMARY KEY,
    condition_id TEXT NOT NULL,
    end INTEGER NOT NULL,
    next_check REAL NOT NULL,
    winner TEXT,
    settled_at REAL
);
CREATE TABLE IF NOT EXISTS observations (
    observed REAL NOT NULL,
    slug TEXT NOT NULL REFERENCES markets(slug),
    payload TEXT NOT NULL,
    PRIMARY KEY (observed, slug)
);
CREATE TABLE IF NOT EXISTS trades (
    slug TEXT PRIMARY KEY REFERENCES markets(slug),
    opened_at REAL NOT NULL,
    side TEXT NOT NULL,
    shares INTEGER NOT NULL,
    premium INTEGER NOT NULL,
    fee INTEGER NOT NULL,
    probability REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS markets_pending ON markets(next_check) WHERE winner IS NULL;
"""

TRADE_DETAILS = """
SELECT trades.*, markets.winner, markets.settled_at,
       premium + fee AS cost,
       CASE WHEN winner IS NULL THEN NULL
            WHEN winner = side THEN shares * 1000000 ELSE 0 END AS payout
FROM trades JOIN markets USING (slug)
"""


class Journal:
    def __init__(self, path: Path | str, settings: Settings | None = None):
        self.writable = settings is not None
        if self.writable:
            if path != ":memory:":
                Path(path).parent.mkdir(parents=True, exist_ok=True)
            self.db = sqlite3.connect(path)
        else:
            uri = Path(path).resolve().as_uri()
            self.db = sqlite3.connect(f"{uri}?mode=ro", uri=True)
        self.db.row_factory = sqlite3.Row
        try:
            if self.writable:
                self.db.execute("PRAGMA foreign_keys = ON")
                self.db.execute("PRAGMA journal_mode = WAL")
                self.db.executescript(SCHEMA)
                initial = micros(D(str(settings.starting_cash)))
                with self.db:
                    self.db.execute("INSERT OR IGNORE INTO account VALUES (1, ?)", (initial,))
                if self.initial_cash != initial:
                    raise ValueError("初始资金与现有账本不符，请使用原配置或指定新的数据库")
        except BaseException:
            self.db.close()
            raise

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.db.close()

    @property
    def initial_cash(self) -> int:
        return self.db.execute("SELECT starting_cash FROM account WHERE id = 1").fetchone()[0]

    def observe(self, snapshot: Snapshot, settings: Settings, *, trade=True, record=True):
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            self.db.execute(
                "INSERT OR IGNORE INTO markets (slug, condition_id, end, next_check) VALUES (?, ?, ?, ?)",
                (snapshot.slug, snapshot.condition_id, snapshot.end, snapshot.end)
            )
            market = self.db.execute("SELECT * FROM markets WHERE slug = ?", (snapshot.slug,)).fetchone()
            if market["condition_id"] != snapshot.condition_id or market["end"] != snapshot.end:
                raise ValueError(f"合约标识或到期时间发生变化（{snapshot.slug}）")
            if record:
                saved = self.db.execute(
                    "INSERT OR IGNORE INTO observations VALUES (?, ?, ?)",
                    (snapshot.observed, snapshot.slug, json.dumps(asdict(snapshot), allow_nan=False))
                ).rowcount
                if not saved:
                    return None, "已记录该快照"
            if not trade:
                return None, "已采样"
            if market["winner"] is not None or self.db.execute(
                "SELECT 1 FROM trades WHERE slug = ?", (snapshot.slug,)
            ).fetchone():
                return None, "本合约已有模拟单或已结算"

            day_start = int(snapshot.observed) // 86400 * 86400
            costs = self.db.execute(f"""
                SELECT COALESCE(SUM(payout), 0) - COALESCE(SUM(cost), 0) AS cash_change,
                       COALESCE(SUM(CASE WHEN payout IS NULL THEN cost END), 0) AS exposure,
                       COUNT(*) FILTER (WHERE payout IS NULL) AS open_count,
                       COALESCE(SUM(CASE WHEN settled_at >= ? AND payout < cost
                                         THEN cost - payout END), 0) AS losses
                FROM ({TRADE_DETAILS})
            """, (day_start,)).fetchone()
            if costs["open_count"] >= settings.max_open:
                return None, "已达未结算持仓上限"
            cash = self.initial_cash + costs["cash_change"]
            risk_left = micros(D(str(settings.daily_loss_limit))) - costs["losses"] - costs["exposure"]
            budget = min(
                cash, int(cash * D(str(settings.max_cash_fraction))),
                risk_left, micros(D(str(settings.max_stake)))
            )
            if budget <= 0:
                return None, "可用资金或当日风险额度不足"
            fill, reason = signal(snapshot, budget, settings)
            if fill:
                self.db.execute(
                    "INSERT INTO trades VALUES (?, ?, ?, ?, ?, ?, ?)",
                    (snapshot.slug, snapshot.observed, fill.side, fill.shares,
                     fill.premium, fill.fee, fill.probability)
                )
            return fill, reason

    def due(self, now: float):
        return list(self.db.execute("""
            SELECT slug, condition_id FROM markets
            WHERE winner IS NULL AND next_check <= ?
            ORDER BY next_check LIMIT 6
        """, (now,)))

    def defer(self, slug: str, until: float):
        with self.db:
            self.db.execute(
                "UPDATE markets SET next_check = MAX(next_check, ?) WHERE slug = ? AND winner IS NULL",
                (until, slug)
            )

    def settle(self, slug: str, winner: str, observed: float) -> bool:
        if winner not in SIDES:
            raise ValueError(f"无法识别的结算方向（{winner}）")
        with self.db:
            update = self.db.execute("""
                UPDATE markets SET winner = ?, settled_at = ?
                WHERE slug = ? AND winner IS NULL AND end <= ?
            """, (winner, observed, slug, observed))
            return bool(update.rowcount)

    def events(self, minutes: int | None, start: float | None, end: float | None):
        prefix = f"btc-updown-{minutes}m-*" if minutes else "btc-updown-*"
        start = 0 if start is None else start
        end = 1e20 if end is None else end
        return self.db.execute("""
            SELECT observed AS at, slug, 'snapshot' AS kind, payload
            FROM observations WHERE slug GLOB ? AND observed >= ? AND observed < ?
            UNION ALL
            SELECT settled_at AS at, slug, 'resolution' AS kind, winner AS payload
            FROM markets WHERE winner IS NOT NULL AND slug GLOB ? AND settled_at >= ? AND settled_at < ?
            ORDER BY at, kind, slug
        """, (prefix, start, end, prefix, start, end))

    def rows(self):
        return self.db.execute(f"{TRADE_DETAILS} ORDER BY opened_at, slug")

    def summary(self) -> dict:
        with self.db:
            self.db.execute("BEGIN")
            rows = list(self.rows())
            initial = self.initial_cash
        resolved = sorted(
            (row for row in rows if row["payout"] is not None),
            key=lambda row: (row["settled_at"], row["slug"])
        )
        open_cost = sum(row["cost"] for row in rows if row["payout"] is None)
        equity = peak = initial
        max_drawdown = 0.0
        for row in resolved:
            equity += row["payout"] - row["cost"]
            peak = max(equity, peak)
            max_drawdown = max(max_drawdown, (peak - equity) / peak)
        return {
            "opened": len(rows), "resolved": len(resolved),
            "wins": sum(row["winner"] == row["side"] for row in resolved),
            "cash": equity - open_cost, "open_cost": open_cost,
            "pnl": equity - initial, "equity": equity,
            "fees": sum(row["fee"] for row in rows),
            "max_drawdown": max_drawdown,
        }

    def export_csv(self, path: Path):
        with path.open("x", newline="", encoding="utf-8-sig") as file:
            writer = csv.writer(file)
            writer.writerow([
                "market", "opened_utc", "side", "shares", "premium_usdc", "fee_usdc",
                "probability", "winner", "settled_utc", "payout_usdc", "pnl_usdc",
            ])
            for row in self.rows():
                settled = row["payout"] is not None
                writer.writerow([
                    row["slug"], utc(row["opened_at"]), row["side"], row["shares"],
                    usdc(row["premium"]), usdc(row["fee"]), f"{row['probability']:.6f}",
                    row["winner"] if settled else "", utc(row["settled_at"]) if settled else "",
                    usdc(row["payout"]) if settled else "",
                    usdc(row["payout"] - row["cost"]) if settled else "",
                ])


def replay(source: Journal, output: Journal, settings: Settings, *,
           minutes: int | None = None, start: float | None = None, end: float | None = None) -> int:
    count = 0
    for event in source.events(minutes, start, end):
        if event["kind"] == "resolution":
            output.settle(event["slug"], event["payload"], event["at"])
            continue
        data = json.loads(event["payload"])
        data["books"] = {side: Book(**book) for side, book in data["books"].items()}
        output.observe(Snapshot(**data), settings, record=False)
        count += 1
    return count
