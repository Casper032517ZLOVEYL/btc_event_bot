import argparse
import random
import sqlite3
import sys
import time
import tomllib
from datetime import datetime, timedelta, timezone
from math import isfinite
from pathlib import Path

from .index_history import DEFAULT_INDEX_DB, IndexHistory, backfill
from .journal import Journal, replay
from .market import FeedError, MarketFeed, Unavailable, epoch, window
from .strategy import Book, SIDES, Settings, Snapshot, probability_up, usdc

DEFAULT_DB = Path("btc_event_bot/data/paper.sqlite3")
SHANGHAI = timezone(timedelta(hours=8))


def timestamp(seconds: float) -> str:
    return datetime.fromtimestamp(seconds, SHANGHAI).strftime("%m-%d %H:%M:%S UTC+8")


def log(message: str):
    print(f"[{timestamp(time.time())}] {message}", flush=True)


def load_settings(path: Path | None, minutes: int | None) -> Settings:
    if path is None:
        return Settings()
    with path.open("rb") as file:
        values = tomllib.load(file)
    if set(values) != {"strategy"}:
        raise ValueError("配置文件须包含 [strategy] 表")
    for name, value in values["strategy"].items():
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise ValueError(f"{name} 须为数值")
    integer_keys = {"max_open", "min_elapsed_sec", "min_remaining_sec"}
    if any(not isinstance(value, int) for name, value in values["strategy"].items() if name in integer_keys):
        raise ValueError("持仓上限与入场时间须为整数")
    settings = Settings(**values["strategy"])
    if minutes and settings.min_elapsed_sec + settings.min_remaining_sec >= minutes * 60:
        raise ValueError("配置的入场窗口短于采样所需时间")
    return settings


def describe(snapshot: Snapshot, settings: Settings) -> str:
    asks = " ".join(
        f"{side}={snapshot.books[side].asks[0][0]:.3f}" if snapshot.books[side].asks else f"{side}=无卖单"
        for side in SIDES
    )
    return (
        f"{snapshot.slug} | 剩余 {int(snapshot.end - snapshot.observed)}s | "
        f"OKX BTC-USD {snapshot.spot:,.2f} | 结算基准 {snapshot.price_to_beat:,.2f} | "
        f"买入报价 {asks} | 模型 P(Up)={probability_up(snapshot, settings):.1%}"
    )


def print_summary(journal: Journal):
    summary = journal.summary()
    win_rate = f"{summary['wins'] / summary['resolved']:.1%}" if summary["resolved"] else "—"
    print(
        f"模拟成交 {summary['opened']} 笔 | 已结算 {summary['resolved']} 笔"
        f" | 待结算 {summary['opened'] - summary['resolved']} 笔 | 已结算胜率 {win_rate}"
    )
    print(
        f"可用 {usdc(summary['cash']):,.2f} | 待结算成本 {usdc(summary['open_cost']):,.2f}"
        f" | 账面权益 {usdc(summary['equity']):,.2f} USDC"
    )
    print(
        f"已实现盈亏 {usdc(summary['pnl']):+,.2f} USDC | 累计成交手续费"
        f" {usdc(summary['fees']):,.4f} USDC | 已实现权益最大回撤 {summary['max_drawdown']:.2%}"
    )


def settle_due(journal: Journal, feed: MarketFeed):
    for event, side, error in feed.resolutions(journal.due(time.time())):
        now = time.time()
        if side is None:
            journal.defer(event["slug"], now + (60 if error else 20))
            if error:
                log(f"{event['slug']} 等待重新查询结算（{error}）")
        elif journal.settle(event["slug"], side, now):
            log(f"{event['slug']} 平台已结算 → {side}")


def run_paper(args, settings: Settings) -> int:
    if not isfinite(args.poll) or args.poll < 5:
        raise ValueError("--poll 必须至少为 5 秒")
    if args.seconds is not None and (not isfinite(args.seconds) or args.seconds <= 0):
        raise ValueError("--seconds 必须为正数")
    deadline = float("inf") if args.seconds is None else time.monotonic() + args.seconds
    sampled = consecutive_errors = 0
    with Journal(args.db, settings) as journal, MarketFeed() as feed:
        log(f"Polymarket BTC {args.minutes} 分钟 | OKX BTC-USD | {'采样' if args.collect_only else '模拟交易'}")
        try:
            while time.monotonic() < deadline:
                started = time.monotonic()
                settle_due(journal, feed)
                delay = args.poll
                try:
                    snapshot = feed.snapshot(args.minutes)
                    fill, reason = journal.observe(snapshot, settings, trade=not args.collect_only)
                    sampled += 1
                    consecutive_errors = 0
                    if fill:
                        reason += (
                            f" {fill.side} {fill.shares} 份 / 成本 {usdc(fill.cost):.4f} USDC"
                            f" / 净优势 {fill.edge:+.1%}"
                        )
                    log(f"{describe(snapshot, settings)} | {reason}")
                except Unavailable as exc:
                    consecutive_errors = 0
                    log(str(exc))
                except FeedError as exc:
                    consecutive_errors += 1
                    delay = max(args.poll, min(60, args.poll * 2 ** min(consecutive_errors, 4)))
                    log(f"{exc}，将在 {delay:g} 秒内重试")
                sleep_for = min(deadline, started + delay) - time.monotonic()
                if sleep_for > 0:
                    time.sleep(sleep_for)
        except KeyboardInterrupt:
            print("\n已停止采样。")
            print_summary(journal)
            return 0
        print_summary(journal)
    return 0 if sampled else 1


def run_demo(args, settings: Settings):
    if not 1 <= args.windows <= 10_000:
        raise ValueError("--windows 须在 1 至 10000 之间")
    rng = random.Random(213)
    with Journal(":memory:", settings) as source, Journal(":memory:", settings) as output:
        price = 60_000.0
        for step in range(args.windows):
            slug, start, end = window(args.minutes, 1_767_225_600 + step * args.minutes * 60)
            initial_move = rng.gauss(0, 0.0014)
            final_move = initial_move + rng.gauss(0, 0.0014)
            for offset in (45, args.minutes * 30):
                observed = start + offset
                mid = rng.uniform(0.45, 0.55)
                books = {
                    side: Book(observed - 1, round(value - 0.01, 3), [
                        [round(value + 0.01, 3), 16],
                        [round(value + 0.02, 3), 40],
                    ], 5, 0.001)
                    for side, value in zip(SIDES, (mid, 1 - mid))
                }
                source.observe(Snapshot(
                    slug, f"demo-{step}", start, end, observed, price, price * 1.0001,
                    price * (1.0001 + initial_move), observed - 1, 0.00065, 0.05, books
                ), settings, trade=False)
            source.settle(slug, "Up" if final_move >= 0 else "Down", end + 20)
            price *= 1 + final_move
        observations = replay(source, output, settings)
        print(f"离线合成数据演示 | {args.windows} 个合约窗口、{observations} 条盘口快照")
        print_summary(output)
        if args.csv:
            output.export_csv(args.csv)


def cli():
    parser = argparse.ArgumentParser(description="BTC 事件合约信号台与模拟交易机器人")
    commands = parser.add_subparsers(dest="command", required=True)
    check = commands.add_parser("check", help="联网检查 OKX 指数和 Polymarket 盘口")
    paper = commands.add_parser("paper", help="采集实时盘口并模拟交易")
    status = commands.add_parser("status", help="查看模拟账本")
    backtest = commands.add_parser("backtest", help="按时间回放数据库里的盘口和实际结算")
    demo = commands.add_parser("demo", help="用固定随机种子的合成数据离线演示")
    dashboard = commands.add_parser("dashboard", help="启动 BTC 5 / 10 分钟本地信号台")
    research = commands.add_parser("research", help="下载 OKX 历史指数并验证 5 / 10 分钟信号")
    dashboard.add_argument("--port", type=int, default=18765, help="本地网页端口，默认 18765")
    research.add_argument("--days", type=int, default=90, help="需要验证的历史天数，默认 90 天")
    for command in (dashboard, research):
        command.add_argument("--index-db", type=Path, default=DEFAULT_INDEX_DB, help="OKX 指数数据库")
    for command in (check, paper, demo, backtest):
        command.add_argument("--config", type=Path, help="策略参数 TOML 文件")
        command.add_argument("--minutes", type=int, choices=(5, 15),
                             default=None if command == backtest else 5, help="BTC 合约周期")
    for command in (paper, status, backtest):
        command.add_argument("--db", type=Path, default=DEFAULT_DB, help="SQLite 数据库路径")
    for command in (status, backtest, demo):
        command.add_argument("--csv", type=Path, help="导出明细到新的 CSV 文件")
    paper.add_argument("--poll", type=float, default=10, help="轮询间隔，默认 10 秒")
    paper.add_argument("--seconds", type=float, help="自动停止前的运行秒数")
    paper.add_argument("--collect-only", action="store_true", help="仅记录盘口和结算")
    backtest.add_argument("--from", dest="start", type=epoch, help="起点（带时区的 ISO 8601）")
    backtest.add_argument("--until", dest="end", type=epoch, help="终点（带时区的 ISO 8601，右开）")
    demo.add_argument("--windows", type=int, default=48, help="演示的合约数")
    return parser.parse_args()


def main() -> int:
    args = cli()
    try:
        if args.command == "dashboard":
            from .dashboard import serve

            serve(args.index_db, args.port)
            return 0
        if args.command == "research":
            from .dashboard import research

            history = IndexHistory(args.index_db)
            start, end, count, failed = backfill(history, args.days)
            reports = research(history, start, end)
            print(f"OKX 已确认分钟线 {count:,} 条 | 未完成批次 {failed}")
            for horizon, report in reports.items():
                start_at = timestamp(report["validation_start"])
                end_at = timestamp(report["validation_end"])
                print(f"{horizon // 60} 分钟事件 | 独立验证区间 {start_at} 至 {end_at}")
                for side, name in (("up", "看涨"), ("down", "看跌")):
                    stats = report["directions"][side]
                    accuracy = f"{stats['accuracy']:.1%}" if stats["samples"] else "—"
                    lower = f"{stats['lower']:.1%}" if stats["samples"] else "—"
                    result = "放行" if stats["qualified"] else "未达标"
                    print(f"{name} {stats['hits']}/{stats['samples']} | 命中率 {accuracy} | 95% 下限 {lower} | {result}")
            return 0
        if args.command == "status":
            with Journal(args.db) as journal:
                print_summary(journal)
                if args.csv:
                    journal.export_csv(args.csv)
            return 0
        settings = load_settings(args.config, args.minutes)
        if args.command == "paper":
            return run_paper(args, settings)
        if args.command == "check":
            with MarketFeed() as feed:
                snapshot = feed.snapshot(args.minutes)
            print(describe(snapshot, settings))
            print(
                f"OKX 行情延迟 {snapshot.observed - snapshot.spot_time:.2f}s | "
                f"盘口最大延迟 {max(snapshot.observed - book.timestamp for book in snapshot.books.values()):.2f}s"
            )
        elif args.command == "demo":
            run_demo(args, settings)
        elif args.command == "backtest":
            if args.start is not None and args.end is not None and args.start >= args.end:
                raise ValueError("回放起点必须早于终点")
            with Journal(args.db) as source, Journal(":memory:", settings) as output:
                count = replay(source, output, settings, minutes=args.minutes, start=args.start, end=args.end)
                if not count:
                    raise ValueError("选定范围内没有可回放的盘口快照")
                print(f"历史回放 | {count:,} 条盘口快照")
                print_summary(output)
                if args.csv:
                    output.export_csv(args.csv)
    except (FeedError, OSError, sqlite3.Error, ValueError, TypeError) as exc:
        print(f"执行失败：{exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
