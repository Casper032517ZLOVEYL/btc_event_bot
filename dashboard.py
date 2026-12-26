import json
import os
import sqlite3
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from .okx_swaps import SwapMonitor
from .swap_paper import Paper
from .binance_events import BinanceEvents
from .binance_contracts import BinanceContracts
from .gate_api import GatePublicIndex
from .gate_macro import GateMacro
from . import gate_mt_shadow
from .gate_paper import GatePaper
from .gate_review import GateReview
from .gate_samples import GateSamples
from .gate_shadow import Shadow
from .spot_flow import URLS as SPOT_VENUES
from .gate_twap import COLUMNS, MODEL_STAGES, GateHistory
from .gate_wallet import WalletTape
from .indicators import CHART_PERIODS, ChartFeed
from .index_history import IndexHistory, index_quote, latest_candles, minute_cutoff
from .live_index import LiveIndex, Tick
from .market import FeedError
from .signals import HORIZON, HORIZONS, MIN_ENTRY_USDT, MIN_SAMPLES, TARGET, decision, validate

SITE = Path(__file__).with_name("dashboard_ui")
INTERVAL = 5
LOOKBACK_MINUTES = 120


def research(history, start: int, end: int):
    rows = history.rows(start, end)
    reports = {horizon: validate(rows, horizon) for horizon in HORIZONS}
    history.save_reports({horizon: json.dumps(report, allow_nan=False) for horizon, report in reports.items()})
    return reports


class Monitor:
    def __init__(self, history):
        self.history = history
        self.index = LiveIndex()
        self.status_error = None
        self.stop = threading.Event()
        self.lock = threading.Lock()

    def refresh(self):
        errors = []
        if not self.index.websocket_fresh():
            try:
                price, at = index_quote()
                self.index.publish(Tick(price, at, time.time(), "rest"))
            except FeedError as exc:
                errors.append(str(exc))
        cutoff = minute_cutoff(time.time() - 2)
        try:
            if not self.history.rows(cutoff - 60, cutoff):
                self.history.insert(latest_candles(cutoff))
        except (FeedError, KeyError, TypeError, ValueError, IndexError, sqlite3.Error) as exc:
            errors.append(f"分钟线更新失败（{exc}）")
        with self.lock:
            self.status_error = " · ".join(errors) or None

    def state(self):
        cutoff = minute_cutoff(time.time())
        rows = self.history.rows(cutoff - (LOOKBACK_MINUTES + 1) * 60, cutoff)
        reports = self.history.reports()
        quote = self.index.snapshot()
        now = time.time()
        with self.lock:
            error = self.status_error
        events = {}
        live_quote = quote["quote"] if quote["quote_is_live"] else None
        for horizon in HORIZONS:
            saved = reports.get(horizon)
            report = json.loads(saved) if saved else None
            if report and (report.get("target") != TARGET or report.get("horizon") != horizon):
                report = None
            events[str(horizon // 60)] = {"report": report, "signal": decision(report, rows, live_quote, now, horizon)}
        last = rows[-1] if rows else None
        prior = next((row for row in reversed(rows) if last and row[0] == last[0] - HORIZON), None)
        return {
            "now": now, **quote, "candles": rows, "error": error, "events": events,
            **events[str(HORIZON // 60)], "change": last[4] / prior[4] - 1 if prior else None,
            "target": TARGET, "min_samples": MIN_SAMPLES, "min_entry_usdt": MIN_ENTRY_USDT,
        }

    def run(self):
        while not self.stop.is_set():
            started = time.monotonic()
            try:
                self.refresh()
                for minutes, event in self.state()["events"].items():
                    signal = event["signal"]
                    if signal["status"] == "signal" and self.history.record_alert(
                        signal["at"], signal["direction"], signal["score"], int(minutes) * 60
                    ):
                        clock = time.strftime("%H:%M:%S", time.gmtime(signal["at"] + 8 * 3600))
                        side = "看涨" if signal["direction"] == "up" else "看跌"
                        print(f"BTC {minutes} 分钟信号 | {clock} UTC+8 | {side} | 参考指数 {signal['entry']:,.2f}"
                              f" | 最低入场 {signal['min_entry_usdt']} USDT", flush=True)
            except (OSError, sqlite3.Error, ValueError) as exc:
                with self.lock:
                    self.status_error = str(exc)
            self.stop.wait(max(0, INTERVAL - (time.monotonic() - started)))


FILES = {
    "/": ("index.html", "text/html; charset=utf-8"),
    "/styles.css": ("styles.css", "text/css; charset=utf-8"),
    "/swaps.js": ("swaps.js", "text/javascript; charset=utf-8"),
    "/app.js": ("app.js", "text/javascript; charset=utf-8"),
    "/gate.js": ("gate.js", "text/javascript; charset=utf-8"),
    "/gate-walk-forward.js": ("gate-walk-forward.js", "text/javascript; charset=utf-8"),
    "/binance-contracts.js": ("binance-contracts.js", "text/javascript; charset=utf-8"),
    "/chart.js": ("chart.js", "text/javascript; charset=utf-8"),
    "/chart_data.js": ("chart_data.js", "text/javascript; charset=utf-8"),
}


def hourly_review():
    for name in ("summary", "progress"):
        try:
            data = json.loads((SITE.parents[1] / "output" / f"OKX-V11-{name}.json").read_text())
            if name == "progress" and time.time() - data["updated"] > 180:
                data["status"] = "paused"
            return data
        except (OSError, ValueError, KeyError, TypeError):
            continue
    return None


def serve(path: Path, port: int):
    if not 0 <= port <= 65535:
        raise ValueError("--port 必须在 0 至 65535 之间")
    monitor = Monitor(IndexHistory(path))
    gate = GateHistory(path.with_name(path.stem + ".gate.sqlite3"))
    mt_shadow = gate_mt_shadow.shadow_path_for(gate.path)
    gate_paper = GatePaper(gate, shadow=Shadow(gate))
    gate_macro = GateMacro(gate)
    gate_paper.pause()
    tape = WalletTape(gate_paper.shadow)
    gate_paper.request_refresh()
    binance = BinanceEvents(path)
    binance_contracts = BinanceContracts(path)
    approved = path.with_suffix(".v3-approved.json")
    if approved.exists():
        from .v3_live import approved_trial, monitor_for
        trial = approved_trial(path, json.loads(approved.read_text()))
        swaps = monitor_for(trial.model)
    else:
        swaps = SwapMonitor()
        trial = Paper(path.with_suffix(".okx72.sqlite3"))

    def record_preview(db, event_id, quote, payload):
        # Keep observations for independent model evaluation, with no paper order path.
        gate_paper.observe(db, event_id, quote, payload)
        try:
            gate_macro.record(db, event_id, quote)
        except (sqlite3.Error, ValueError, KeyError) as exc:
            print(f"Gate 宏观预测记录失败（{exc}）", flush=True)
        return False

    gate_samples = GateSamples(gate, on_preview=record_preview, on_live_quote=tape.observe,
                               on_settlement=gate_paper.request_refresh)

    macro = gate_macro.state()
    binance_contracts.macro = lambda: macro

    def refresh_macro():
        nonlocal macro
        while not monitor.stop.wait(5):
            try:
                macro = gate_macro.state()
            except (sqlite3.Error, ValueError) as exc:
                print(f"Gate 宏观数据稍后重试（{exc}）", flush=True)

    def walk_state():
        quotes = swaps.state()
        for row in quotes:
            row.pop("v3", None)  # strategy features are internal, not part of the mobile API
        return {"hourly": hourly_review(), "trial": trial.state(), "swaps": quotes, "gate_twap": tape.state(), "binance": binance.state(), "macro": macro,
                "binance_wave": binance_contracts.state(compact=True),
                "refresh_seconds": 1, "updated_at": int(time.time())}

    def restart_paper_trial(payload):
        if payload.get("confirm") != "restart-paper-trial":
            raise ValueError("缺少新一轮模拟的确认字段")
        archive = trial.restart()
        return {"ok": True, "archived": archive.name, "state": trial.state()}

    def set_paper_observe_only(payload):
        if payload.get("confirm") != "set-observe-only":
            raise ValueError("缺少观察模式确认字段")
        enabled = payload.get("observe_only")
        if not isinstance(enabled, bool):
            raise ValueError("observe_only 须为布尔值")
        return {"ok": True, "observe_only": trial.set_observe_only(enabled), "state": trial.state()}

    gate_review = GateReview(gate)
    gate_index = GatePublicIndex()
    charts = ChartFeed()
    assets = {route: (kind, (SITE / file).read_bytes()) for route, (file, kind) in FILES.items()}

    class Handler(BaseHTTPRequestHandler):
        def allowed_host(self):
            return self.headers.get("Host", "") in (f"127.0.0.1:{server.server_port}", f"localhost:{server.server_port}")

        def do_GET(self):
            if not self.allowed_host():
                self.send_error(403)
                return
            url = urlsplit(self.path)
            route = url.path
            if route == "/api/quotes":
                self.stream_events(monitor.index.wait_next)
                return
            if route == "/api/okx/trial":
                self.send_json(trial.ledger())
                return
            if route == "/api/gate":
                self.send_json({**gate.state(), "reference_index": gate_index.state(), "collector": gate_samples.state()})
                return
            if route == "/api/gate/mt-shadow":
                self.send_json(gate_mt_shadow.report(mt_shadow))
                return
            if route == "/api/binance/contracts":
                periods = parse_qs(url.query, keep_blank_values=True).get("minutes", ["1"])
                if len(periods) != 1 or periods[0] not in ("1", "3", "5", "15"):
                    self.send_error(400)
                    return
                self.send_json(binance_contracts.state(minutes=int(periods[0])))
                return
            if route == "/api/gate/walk-forward":
                self.send_json(walk_state())
                return
            if route == "/api/gate/walk-forward/stream":
                def next_walk_report(version):
                    if version >= 0:
                        monitor.stop.wait(1)
                    return version + 1, walk_state()

                self.stream_events(next_walk_report)
                return
            if route == "/api/gate/review":
                params = parse_qs(url.query)
                stage = params.get("stage", ["middle"])[0]
                page = params.get("page", ["1"])[0]
                if stage not in {item.key for item in MODEL_STAGES} or not page.isascii() or not page.isdecimal() or len(page) > 6 or int(page) < 1:
                    self.send_error(400)
                    return
                self.send_json(gate_review.state(stage, int(page)))
                return
            if route == "/gate-samples.csv":
                self.send_body("text/csv; charset=utf-8", (",".join(COLUMNS) + "\n").encode())
                return
            if route == "/api/chart":
                values = parse_qs(url.query).get("minutes", [])
                if len(values) != 1 or values[0] not in map(str, CHART_PERIODS):
                    self.send_error(400)
                    return
                body = json.dumps(charts.read(int(values[0])), allow_nan=False).encode()
                mime = "application/json"
            elif route == "/api/state":
                try:
                    body = json.dumps(monitor.state(), allow_nan=False).encode()
                except (OSError, sqlite3.Error, ValueError):
                    self.send_error(503)
                    return
                mime = "application/json"
            elif route in assets:
                mime, body = assets[route]
            else:
                self.send_error(404)
                return
            self.send_body(mime, body)

        def do_POST(self):
            origin = self.headers.get("Origin")
            if not self.allowed_host() or (origin and origin != f"http://{self.headers['Host']}"):
                self.send_error(403)
                return
            operations = {
                "/api/gate/quote": gate.record_quote,
                "/api/gate/settlement": gate.record_settlement,
                "/api/gate/import": lambda payload: gate.import_csv(str(payload.get("csv", ""))),
                "/api/gate/research": lambda _: gate.research(),
                "/api/okx/trial/restart": restart_paper_trial,
                "/api/okx/trial/observe": set_paper_observe_only,
            }
            route = urlsplit(self.path).path
            operation = operations.get(route)
            if operation is None:
                self.send_error(404)
                return
            if self.headers.get_content_type() != "application/json":
                self.send_error(415)
                return
            self.connection.settimeout(5)
            try:
                length = int(self.headers.get("Content-Length", "0"))
                if not 0 < length <= 4 * 1024 * 1024:
                    raise ValueError("请求为空或超过 4 MB")
                values = json.loads(self.rfile.read(length))
                if not isinstance(values, dict):
                    raise ValueError("请求必须为 JSON 对象")
                result = operation(values)
                if route.startswith("/api/gate/") and route != "/api/gate/research":
                    gate_samples.request_research()
                self.send_json(result)
            except (ValueError, TypeError, OSError, sqlite3.Error) as exc:
                self.send_json({"error": str(exc)}, 400)

        def send_json(self, state, status=200):
            self.send_body("application/json; charset=utf-8", json.dumps(state, allow_nan=False).encode(), status)

        def send_body(self, mime, body, status=200):
            self.send_response(status)
            self.send_header("Content-Type", mime)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Content-Security-Policy", "default-src 'self'; frame-ancestors 'none'")
            self.end_headers()
            self.wfile.write(body)

        def stream_events(self, wait_next):
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.end_headers()
            self.connection.settimeout(5)
            version = -1
            try:
                while not monitor.stop.is_set():
                    version, state = wait_next(version)
                    payload = json.dumps(state, allow_nan=False, separators=(",", ":"))
                    self.wfile.write(f"data: {payload}\n\n".encode())
                    self.wfile.flush()
            except OSError:
                return

        def log_message(self, *_):
            pass

    with ThreadingHTTPServer(("127.0.0.1", port), Handler) as server:
        threading.Thread(target=trial.run, args=(swaps, monitor.stop), name="okx-paper", daemon=True).start()
        for worker in (swaps.run, swaps.refresh):
            threading.Thread(target=worker, args=(monitor.stop,), name="okx-" + worker.__name__, daemon=True).start()
        threading.Thread(target=binance.run, args=(monitor.stop, binance_contracts.observe), name="binance-index", daemon=True).start()
        threading.Thread(target=binance_contracts.spot.run, args=(monitor.stop, binance_contracts.capture), name="binance-spot", daemon=True).start()
        threading.Thread(target=binance_contracts.run, args=(monitor.stop,), name="binance-event-contracts", daemon=True).start()
        threading.Thread(target=refresh_macro, name="gate-macro-cache", daemon=True).start()
        for venue in SPOT_VENUES:
            threading.Thread(target=gate_paper.shadow.spot.run, args=(venue, monitor.stop),
                             name=f"btc-spot-{venue}", daemon=True).start()
        threading.Thread(target=gate_macro.run, args=(monitor.stop,), name="gate-macro-rss", daemon=True).start()
        gate_worker = threading.Thread(target=gate_index.run, args=(monitor.stop,), name="gate-index-monitor", daemon=True)
        gate_worker.start()
        samples_worker = threading.Thread(target=gate_samples.run, args=(monitor.stop,),
                                          name="gate-twap-collector", daemon=True)
        samples_worker.start()
        payout_worker = threading.Thread(target=gate_samples.run_payouts, args=(monitor.stop,),
                                         name="gate-twap-payouts", daemon=True)
        payout_worker.start()
        settlement_worker = threading.Thread(target=gate_samples.run_settlements, args=(monitor.stop,),
                                             name="gate-twap-settlements", daemon=True)
        settlement_worker.start()
        threading.Thread(target=gate_samples.run_research, args=(monitor.stop,), name="gate-twap-validation",
                         daemon=True).start()
        threading.Thread(target=gate_paper.run, args=(monitor.stop,), name="gate-forecast-training", daemon=True).start()
        threading.Thread(target=gate_paper.shadow.run_probe, args=(monitor.stop, gate_paper.forecast),
                         name="gate-shadow-probe", daemon=True).start()
        review_worker = threading.Thread(target=gate_review.run, args=(monitor.stop,),
                                         name="gate-twap-review", daemon=True)
        review_worker.start()
        feed = threading.Thread(target=monitor.index.run, args=(monitor.stop,), name="okx-index-websocket", daemon=True)
        feed.start()
        worker = threading.Thread(target=monitor.run, name="okx-index-monitor", daemon=True)
        worker.start()
        keep_awake = None
        if sys.platform == "darwin":
            try:
                keep_awake = subprocess.Popen(["/usr/bin/caffeinate", "-i", "-w", str(os.getpid())])
            except OSError as exc:
                print(f"无法开启后台防空闲休眠（{exc}）", flush=True)
        print(f"BTC 5 / 10 分钟信号台 · http://127.0.0.1:{server.server_port}", flush=True)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            print("\n面板已停止。")
        finally:
            monitor.stop.set()
            review_worker.join(timeout=2)
            if keep_awake is not None:
                keep_awake.terminate()
                keep_awake.wait()
