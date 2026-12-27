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

from .binance_events import BinanceEvents
from .binance_contracts import BinanceContracts
from .binance_reminders import ForecastReminders
from .binance_v20_shadow import V20Shadow
from .binance_kronos_shadow import KronosShadow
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
from .signals import HORIZONS, validate

SITE = Path(__file__).with_name("dashboard_ui")


def research(history, start: int, end: int):
    rows = history.rows(start, end)
    reports = {horizon: validate(rows, horizon) for horizon in HORIZONS}
    history.save_reports({horizon: json.dumps(report, allow_nan=False) for horizon, report in reports.items()})
    return reports


FILES = {
    "/": ("index.html", "text/html; charset=utf-8"),
    "/styles.css": ("styles.css", "text/css; charset=utf-8"),
    "/app.js": ("app.js", "text/javascript; charset=utf-8"),
    "/gate.js": ("gate.js", "text/javascript; charset=utf-8"),
    "/gate-walk-forward.js": ("gate-walk-forward.js", "text/javascript; charset=utf-8"),
    "/binance-contracts.js": ("binance-contracts.js", "text/javascript; charset=utf-8"),
}


def serve(path: Path, port: int):
    if not 0 <= port <= 65535:
        raise ValueError("--port 必须在 0 至 65535 之间")
    stop = threading.Event()
    gate = GateHistory(path.with_name(path.stem + ".gate.sqlite3"))
    mt_shadow = gate_mt_shadow.shadow_path_for(gate.path)
    gate_paper = GatePaper(gate, shadow=Shadow(gate))
    gate_macro = GateMacro(gate)
    gate_paper.pause()
    tape = WalletTape(gate_paper.shadow)
    gate_paper.request_refresh()
    binance = BinanceEvents(path)
    binance_contracts = BinanceContracts(path)
    reminders = ForecastReminders(path)
    v20_shadow = V20Shadow(path)
    kronos_shadow = KronosShadow(path)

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
        while not stop.wait(5):
            try:
                macro = gate_macro.state()
            except (sqlite3.Error, ValueError) as exc:
                print(f"Gate 宏观数据稍后重试（{exc}）", flush=True)

    def walk_state(full=False):
        return {"gate_twap": tape.state(), "binance": binance.state(), "macro": macro,
                "binance_wave": binance_contracts.state(compact=not full),
                "v20_shadow": v20_shadow.state(),
                "kronos_shadow": kronos_shadow.state(),
                "refresh_seconds": 1, "updated_at": int(time.time())}

    gate_review = GateReview(gate)
    gate_index = GatePublicIndex()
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
                self.send_json(dict(binance_contracts.state(minutes=int(periods[0])), reminders=reminders.status(),
                                    v20_shadow=v20_shadow.state(), kronos_shadow=kronos_shadow.state()))
                return
            if route == "/api/gate/walk-forward":
                full = parse_qs(url.query, keep_blank_values=True).get("full", ["0"]) == ["1"]
                self.send_json(walk_state(full))
                return
            if route == "/api/gate/walk-forward/stream":
                def next_walk_report(version):
                    if version >= 0:
                        stop.wait(1)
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
            if route in assets:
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
                "/api/binance/reminders": reminders.configure,
                "/api/gate/quote": gate.record_quote,
                "/api/gate/settlement": gate.record_settlement,
                "/api/gate/import": lambda payload: gate.import_csv(str(payload.get("csv", ""))),
                "/api/gate/research": lambda _: gate.research(),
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
                while not stop.is_set():
                    version, state = wait_next(version)
                    payload = json.dumps(state, allow_nan=False, separators=(",", ":"))
                    self.wfile.write(f"data: {payload}\n\n".encode())
                    self.wfile.flush()
            except OSError:
                return

        def log_message(self, *_):
            pass

    with ThreadingHTTPServer(("127.0.0.1", port), Handler) as server:
        threading.Thread(target=binance.run, args=(stop, binance_contracts.observe), name="binance-index", daemon=True).start()
        threading.Thread(target=binance_contracts.spot.run, args=(stop, binance_contracts.capture), name="binance-spot", daemon=True).start()
        threading.Thread(target=binance_contracts.run, args=(stop,), name="binance-event-contracts", daemon=True).start()
        v20_worker = threading.Thread(
            target=v20_shadow.run,
            args=(stop, binance_contracts.research_snapshot),
            name="binance-v20-shadow", daemon=True,
        )
        v20_worker.start()
        kronos_worker = threading.Thread(
            target=kronos_shadow.run, args=(stop,), name="binance-kronos-shadow", daemon=True
        )
        kronos_worker.start()
        if reminders.available:
            threading.Thread(target=reminders.run, args=(stop, lambda now: binance_contracts.state(now,compact=True)),
                             name="binance-reminders", daemon=True).start()
        threading.Thread(target=refresh_macro, name="gate-macro-cache", daemon=True).start()
        for venue in SPOT_VENUES:
            threading.Thread(target=gate_paper.shadow.spot.run, args=(venue, stop),
                             name=f"btc-spot-{venue}", daemon=True).start()
        threading.Thread(target=gate_macro.run, args=(stop,), name="gate-macro-rss", daemon=True).start()
        gate_worker = threading.Thread(target=gate_index.run, args=(stop,), name="gate-index-monitor", daemon=True)
        gate_worker.start()
        samples_worker = threading.Thread(target=gate_samples.run, args=(stop,),
                                          name="gate-twap-collector", daemon=True)
        samples_worker.start()
        payout_worker = threading.Thread(target=gate_samples.run_payouts, args=(stop,),
                                         name="gate-twap-payouts", daemon=True)
        payout_worker.start()
        settlement_worker = threading.Thread(target=gate_samples.run_settlements, args=(stop,),
                                             name="gate-twap-settlements", daemon=True)
        settlement_worker.start()
        threading.Thread(target=gate_samples.run_research, args=(stop,), name="gate-twap-validation",
                         daemon=True).start()
        threading.Thread(target=gate_paper.run, args=(stop,), name="gate-forecast-training", daemon=True).start()
        threading.Thread(target=gate_paper.shadow.run_probe, args=(stop, gate_paper.forecast),
                         name="gate-shadow-probe", daemon=True).start()
        review_worker = threading.Thread(target=gate_review.run, args=(stop,),
                                         name="gate-twap-review", daemon=True)
        review_worker.start()
        keep_awake = None
        if sys.platform == "darwin":
            try:
                keep_awake = subprocess.Popen(["/usr/bin/caffeinate", "-i", "-w", str(os.getpid())])
            except OSError as exc:
                print(f"无法开启后台防空闲休眠（{exc}）", flush=True)
        print(f"事件合约信号台 · http://127.0.0.1:{server.server_port}", flush=True)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            print("\n面板已停止。")
        finally:
            stop.set()
            v20_worker.join(timeout=4)
            kronos_worker.join(timeout=4)
            review_worker.join(timeout=2)
            if keep_awake is not None:
                keep_awake.terminate()
                keep_awake.wait()
