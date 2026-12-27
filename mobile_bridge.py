"""LAN access to the BTC dashboard."""

import argparse
import hmac
import ipaddress
import json
import os
import re
import secrets
import subprocess
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.error import URLError
from urllib.parse import parse_qs, urlencode, urlsplit
from urllib.request import urlopen

TOKEN_FILE = Path.home() / "Library/Application Support/BTCSignal/mobile-token"
ROUTES = {
    "/v1/gate": "/api/gate",
    # The app expands both ledgers to their full history, so it asks the dashboard
    # for the non-compact state; the Web event page keeps using /api/binance/contracts.
    "/v1/walk": "/api/gate/walk-forward?full=1",
}


def upstream_route(path):
    request = urlsplit(path)
    if request.scheme or request.netloc or request.fragment:
        return None
    if request.path != "/v1/review":
        return ROUTES.get(request.path) if not request.query else None
    params = parse_qs(request.query, keep_blank_values=True)
    stage, page = params.get("stage", []), params.get("page", [])
    if sorted(params) != ["page", "stage"] or stage not in (["open"], ["middle"]):
        return None
    if len(page) != 1 or not re.fullmatch(r"[1-9][0-9]{0,5}", page[0]):
        return None
    return "/api/gate/review?" + urlencode({"stage": stage[0], "page": page[0]})


def read_token(path):
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except FileExistsError:
        pass
    else:
        with os.fdopen(fd, "w") as file:
            file.write(secrets.token_urlsafe(24) + "\n")
    token = path.read_text().strip()
    if not re.fullmatch(r"[A-Za-z0-9_-]{32,128}", token):
        raise ValueError("手机访问令牌无效")
    return token


def wifi_address():
    if sys.platform != "darwin":
        return None
    try:
        result = subprocess.run(["/usr/sbin/ipconfig", "getifaddr", "en0"], timeout=3,
                                capture_output=True, text=True)
        return result.stdout.strip() or None
    except (OSError, subprocess.TimeoutExpired):
        return None


def follow_wifi(server, initial, stopped):
    # launchd resolves en0 again on exit. Never listen on all interfaces.
    while not stopped.wait(10):
        current = wifi_address()
        if current and current != initial:
            server.shutdown()
            return


def serve(bind, port, upstream_port, token):
    if not (address := ipaddress.IPv4Address(bind)).is_private or address.is_unspecified:
        raise ValueError("手机接口需绑定到本机的内网 IPv4")
    upstream = f"http://127.0.0.1:{upstream_port}"
    expected = b"Bearer " + token.encode("ascii")

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            if not hmac.compare_digest(self.headers.get("Authorization", "").encode("latin-1"), expected):
                self.send_error(401, "Pairing required")
                return
            endpoint = upstream_route(self.path)
            if endpoint is None:
                self.send_error(404)
                return
            try:
                response = urlopen(upstream + endpoint, timeout=6)
            except (URLError, OSError):
                self.send_error(503, "Local dashboard unavailable")
                return
            try:
                with response:
                    self.connection.settimeout(8)
                    if endpoint == "/api/quotes":
                        self.send_response(200)
                        self.send_header("Content-Type", "text/event-stream")
                        self.send_header("Cache-Control", "no-store")
                        self.end_headers()
                        while line := response.readline():
                            self.wfile.write(line)
                            self.wfile.flush()
                    else:
                        state = json.load(response)
                        if endpoint == "/api/state":
                            keys = ("now", "quote", "quote_is_live", "quote_source", "quote_received_at",
                                    "quote_error", "events", "error")
                            state = {key: state.get(key) for key in keys}
                            state["events"] = {key: {"signal": value["signal"]} for key, value in state["events"].items()}
                        if endpoint == "/api/gate":
                            collector = state.get("collector") or {}
                            state["collector"] = {key: collector.get(key) for key in (
                                "connection", "preview_paired", "final_prices")}
                            report = state.get("report") or {}
                            for stage in report.get("stages", {}).values():
                                stage.pop("weights", None)
                        payload = json.dumps(state, allow_nan=False, separators=(",", ":")).encode()
                        self.send_response(200)
                        self.send_header("Content-Type", "application/json")
                        self.send_header("Content-Length", str(len(payload)))
                        self.send_header("Cache-Control", "no-store")
                        self.end_headers()
                        self.wfile.write(payload)
            except OSError:
                return

        def log_message(self, *_):
            pass

    with ThreadingHTTPServer((bind, port), Handler) as server:
        print(f"BTC Signal iPhone · http://{bind}:{server.server_port}", flush=True)
        stopped = threading.Event()
        if os.environ.get("XPC_SERVICE_NAME") == "local.btc-event-bot.iphone" and bind == wifi_address():
            threading.Thread(target=follow_wifi, args=(server, bind, stopped), daemon=True).start()
        try:
            server.serve_forever()
        finally:
            stopped.set()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--bind", required=True, help="Mac 的内网 IPv4 地址")
    parser.add_argument("--port", type=int, default=18766)
    parser.add_argument("--dashboard-port", type=int, default=18765)
    parser.add_argument("--token-file", type=Path, default=TOKEN_FILE)
    args = parser.parse_args()
    serve(args.bind, args.port, args.dashboard_port, read_token(args.token_file))


if __name__ == "__main__":
    main()
