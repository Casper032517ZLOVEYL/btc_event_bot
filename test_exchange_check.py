"""Tests for the read-only exchange health check; no real network or secrets."""
import io, json, os, time, unittest
from contextlib import redirect_stderr, redirect_stdout
from unittest import mock
from urllib.error import HTTPError, URLError

from . import exchange_check as ec

OKX_KEY = "test-okx-key-DO-NOT-LEAK-4f2a"
OKX_SECRET = "test-okx-secret-DO-NOT-LEAK-9c7d"
OKX_PASS = "test-okx-pass-DO-NOT-LEAK-1e3b"
GATE_KEY = "test-gate-key-DO-NOT-LEAK-77aa"
GATE_SECRET = "test-gate-secret-DO-NOT-LEAK-55bc"
SECRETS = (OKX_KEY, OKX_SECRET, OKX_PASS, GATE_KEY, GATE_SECRET)
ENV_ALL = {"OKX_API_KEY": OKX_KEY, "OKX_API_SECRET": OKX_SECRET, "OKX_API_PASSPHRASE": OKX_PASS,
           "GATE_API_KEY": GATE_KEY, "GATE_API_SECRET": GATE_SECRET}
OKX_PUBLIC_URL = ec.OKX_BASE + ec.OKX_PUBLIC
OKX_CONFIG_URL = ec.OKX_BASE + ec.OKX_CONFIG
GATE_PUBLIC_URL = ec.GATE_BASE + ec.GATE_TICKERS
GATE_SPOT_URL = ec.GATE_BASE + ec.GATE_SPOT
OKX_SIGN = "WXXhDNHoXLnBClpJXYoLeT0E53oVA1+MZWy2xfphlJE="
GATE_SIGN = "bf10e70b4d3a466627e2ff83e42b8707bb8c8de24f6c0354b2e684ac794ac43e7379a2c8204ea96fbbe5d5b068fb9878769430ea59f42c290fa9389de77b111c"

class Reply:
    def __init__(self, body, status=200):
        self.status, self.body = status, body if isinstance(body, bytes) else json.dumps(body).encode()
    def read(self, limit=None): return self.body if limit is None else self.body[:limit]
    def __enter__(self): return self
    def __exit__(self, *exc): return False


def fail(status, body):
    raw = body if isinstance(body, bytes) else json.dumps(body).encode()
    return HTTPError("https://example.invalid/x", status, "error", {}, io.BytesIO(raw))

class Transport:
    """Fake urlopen: records requests, returns or raises the routed item."""
    def __init__(self, routes):
        self.routes, self.calls = dict(routes), []
    def __call__(self, request, timeout=None):
        self.calls.append({"method": request.get_method(), "url": request.full_url, "timeout": timeout,
                           "headers": {key.lower(): value for key, value in request.header_items()}})
        route = self.routes.get(request.full_url)
        if route is None: raise AssertionError("unexpected URL: " + request.full_url)
        if isinstance(route, BaseException): raise route
        return route


def routes(private=True, perm="read_only,spot"):
    result = {
        OKX_PUBLIC_URL: Reply({"code": "0", "data": [{"ts": str(int(time.time() * 1000))}], "msg": ""}),
        GATE_PUBLIC_URL: Reply([{"contract": "BTC_USDT", "last": "47056", "index_price": "47077.26", "mark_price": "47059.83"}]),
        OKX_CONFIG_URL: Reply({"code": "0", "data": [{"uid": "uid-DO-NOT-LEAK", "acctLv": "2", "posMode": "net_mode", "perm": perm}], "msg": ""}),
        GATE_SPOT_URL: Reply([{"currency": "BTC", "available": "1.5", "locked": "0"}, {"currency": "USDT", "available": "0", "locked": "0"}]),
    }
    if not private:
        result.pop(OKX_CONFIG_URL); result.pop(GATE_SPOT_URL)
    return result


def bad_routes():
    result = routes()
    result[OKX_CONFIG_URL] = fail(401, {"code": "50105", "msg": "Request header OK-ACCESS-PASSPHRASE incorrect"})
    result[GATE_SPOT_URL] = fail(403, {"label": "FORBIDDEN", "message": "Request IP not in whitelist: 203.0.113.7"})
    return result

class Base(unittest.TestCase):
    def call(self, fn, routes, *args, **kwargs):
        transport = Transport(routes)
        with mock.patch.object(ec, "urlopen", transport):
            result = fn(*args, **kwargs)
        return result, transport

    def cli(self, argv, routes, env=None):
        transport, out, err = Transport(routes), io.StringIO(), io.StringIO()
        with mock.patch.object(ec, "urlopen", transport), mock.patch.dict(os.environ, ENV_ALL if env is None else env, clear=True), \
                redirect_stdout(out), redirect_stderr(err):
            code = ec.main(argv)
        return code, out.getvalue(), err.getvalue(), transport

    def no_leak(self, value, transport=None):
        text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)
        sigs = tuple(call["headers"][key] for call in (transport.calls if transport else [])
                     for key in ("ok-access-sign", "sign") if key in call["headers"])
        for secret in SECRETS + sigs:
            self.assertNotIn(secret, text)

class SigningTests(Base):
    def test_vectors_headers_and_query(self):
        ts = "2026-12-24T03:00:00.000Z"
        self.assertEqual(ec.okx_signature(OKX_SECRET, ts), OKX_SIGN)
        self.assertEqual(ec.okx_signature(OKX_SECRET, ts, "/api/v5/account/balance?ccy=BTC"), "HG6trHTEQJrt4bJa8JEtiKc2P+v5ByiEZCpfwD8R6KY=")
        headers = ec.okx_headers(OKX_KEY, OKX_SECRET, OKX_PASS, timestamp=ts)
        self.assertEqual((headers["OK-ACCESS-KEY"], headers["OK-ACCESS-SIGN"], headers["OK-ACCESS-TIMESTAMP"],
                          headers["OK-ACCESS-PASSPHRASE"], headers["Content-Type"]), (OKX_KEY, OKX_SIGN, ts, OKX_PASS, "application/json"))
        self.assertTrue(headers["User-Agent"].startswith("Mozilla/5.0")); self.assertNotIn("Python", headers["User-Agent"])
        self.assertRegex(ec.okx_headers(OKX_KEY, OKX_SECRET, OKX_PASS)["OK-ACCESS-TIMESTAMP"], r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\.\d{3}Z$")
        self.assertEqual(ec.gate_signature(GATE_SECRET, 1798082879), GATE_SIGN)
        query_sign = "0b0daf46633f42f40ecd22136266f6c123099091d4ca842e94b9377dd528660b4e8c5ff04b89d8af3d7f384fe8f5ec35fe6a51cc959c8f7205dcff5a751e83b5"
        self.assertEqual(ec.gate_signature(GATE_SECRET, 1798082879, query="currency=USDT"), query_sign)
        self.assertEqual(ec.gate_signature(GATE_SECRET, 1798082879, query="?currency=USDT"), query_sign)
        gate = ec.gate_headers(GATE_KEY, GATE_SECRET, timestamp=1798082879)
        self.assertEqual((gate["KEY"], gate["SIGN"], gate["Timestamp"], gate["Accept"]), (GATE_KEY, GATE_SIGN, "1798082879", "application/json"))
        self.assertTrue(gate["User-Agent"].startswith("Mozilla/5.0"))

class PendingTests(Base):
    def test_pending_states_skip_network(self):
        result, transport = self.call(ec.check_okx_private, {}, {"OKX_API_KEY": OKX_KEY, "OKX_API_SECRET": OKX_SECRET})
        self.assertEqual((result["status"], result["configured"], result["attempted"], result["missing"]),
                         ("missing_passphrase", False, False, ["OKX_API_PASSPHRASE"]))
        self.assertIn("Passphrase", result["message"]); self.assertIn("不要猜测", result["remedy"])
        self.assertEqual(transport.calls, []); self.no_leak(result)
        result, transport = self.call(ec.check_gate_private, {}, {"GATE_API_KEY": GATE_KEY})
        self.assertEqual((result["status"], result["missing"], result["attempted"]), ("credentials_incomplete", ["GATE_API_SECRET"], False))
        self.assertIn("重建", result["message"]); self.assertEqual(transport.calls, []); self.no_leak(result)
        result, transport = self.call(ec.check_okx_private, {}, {})
        self.assertEqual((result["status"], len(result["missing"]), transport.calls), ("not_configured", 3, []))
        result, transport = self.call(ec.check_gate_private, {}, {})
        self.assertEqual((result["status"], result["missing"], transport.calls), ("not_configured", ["GATE_API_KEY", "GATE_API_SECRET"], []))

class OkxPrivateTests(Base):
    def test_success_summary_headers_and_no_leak(self):
        result, transport = self.call(ec.check_okx_private, routes(), ENV_ALL, timeout=2.5)
        self.assertEqual((result["status"], result["ok"], result["configured"], result["attempted"], result["http_status"]),
                         ("ok", True, True, True, 200))
        summary = result["summary"]
        self.assertEqual((summary["permissions"], summary["withdrawal_enabled"], summary["account_mode"],
                          summary["account_mode_label"], summary["position_mode"], summary["position_mode_label"]),
                         (["read_only", "spot"], False, "2", "合约模式", "net_mode", "单向持仓"))
        self.assertNotIn("currency_count", summary); self.assertNotIn("uid-DO-NOT-LEAK", json.dumps(result))
        call, = transport.calls
        self.assertEqual((call["method"], call["url"], call["timeout"]), ("GET", OKX_CONFIG_URL, 2.5))
        headers = call["headers"]
        self.assertEqual((headers["ok-access-key"], headers["ok-access-passphrase"]), (OKX_KEY, OKX_PASS))
        self.assertEqual(headers["ok-access-sign"], ec.okx_signature(OKX_SECRET, headers["ok-access-timestamp"]))
        self.assertTrue(headers["user-agent"].startswith("Mozilla/5.0")); self.no_leak(result, transport)
        warned, _ = self.call(ec.check_okx_private, routes(perm="read_only,withdraw"), ENV_ALL)
        self.assertTrue(warned["summary"]["withdrawal_enabled"]); self.assertTrue(any("提币" in item for item in warned["warnings"]))

    def test_passphrase_rejected_and_cloudflare_1010(self):
        route = {OKX_CONFIG_URL: fail(401, {"code": "50105", "msg": "Request header OK-ACCESS-PASSPHRASE incorrect"})}
        result, transport = self.call(ec.check_okx_private, route, ENV_ALL)
        self.assertEqual((result["status"], result["code"], result["http_status"], result["configured"]), ("auth_failed", "50105", 401, True))
        self.assertIn("50105", result["message"]); self.assertIn("不要猜测", result["remedy"]); self.assertIn("PASSPHRASE", result["detail"])
        self.assertEqual(len(transport.calls), 1); self.no_leak(result, transport)
        html = b"<html><title>Access denied | Cloudflare</title> raw-marker error code: 1010</html>"
        result, transport = self.call(ec.check_okx_private, {OKX_CONFIG_URL: fail(403, html)}, ENV_ALL)
        self.assertEqual((result["status"], result["http_status"], result["configured"]), ("cloudflare_1010", 403, True))
        self.assertIn("User-Agent", result["message"]); self.assertNotIn("raw-marker", json.dumps(result))
        self.assertTrue(transport.calls[0]["headers"]["user-agent"].startswith("Mozilla/5.0")); self.no_leak(result, transport)

    def test_error_classification_redaction_and_whitelist(self):
        cases = [(fail(429, {"code": "50011"}), "rate_limited"), (fail(502, b"bad gateway"), "upstream_error"),
                 (fail(400, {"code": "51000", "msg": "Parameter error"}), "request_failed"),
                 (Reply(b"<html>oops</html>"), "invalid_response"), (URLError("dns"), "network_error"), (TimeoutError("slow"), "timeout")]
        for route, status in cases:
            with self.subTest(status=status):
                result, _ = self.call(ec.check_okx_private, {OKX_CONFIG_URL: route}, ENV_ALL)
                self.assertEqual(result["status"], status); self.assertTrue(result["configured"]); self.no_leak(result)
        result, _ = self.call(ec.check_okx_private, {OKX_CONFIG_URL: fail(400, {"code": "51000", "msg": f"bad {OKX_KEY} {OKX_SECRET} {OKX_PASS}"})}, ENV_ALL)
        self.assertIn("***", result["detail"]); self.assertNotIn(OKX_SECRET, result["detail"])
        result, _ = self.call(ec.check_okx_private, {OKX_CONFIG_URL: fail(401, {"code": "50110", "msg": "IP 203.0.113.9 not in whitelist"})}, ENV_ALL)
        self.assertEqual((result["status"], result["ip"]), ("ip_not_whitelisted", "203.0.113.9"))
        self.assertIn("203.0.113.9", result["remedy"]); self.no_leak(result)

class GatePrivateTests(Base):
    def test_success_headers_and_no_leak(self):
        result, transport = self.call(ec.check_gate_private, routes(), ENV_ALL, timeout=3)
        self.assertEqual((result["status"], result["ok"], result["configured"], result["http_status"], result["summary"]),
                         ("ok", True, True, 200, {"currency_count": 2}))
        self.assertNotIn("1.5", json.dumps(result))
        call, = transport.calls
        self.assertEqual((call["method"], call["url"], call["timeout"]), ("GET", GATE_SPOT_URL, 3.0))
        headers = call["headers"]
        self.assertEqual((headers["key"], headers["sign"]), (GATE_KEY, ec.gate_signature(GATE_SECRET, headers["timestamp"])))
        self.assertTrue(headers["user-agent"].startswith("Mozilla/5.0")); self.no_leak(result, transport)

    def test_ip_whitelist_403_remedy_and_no_raw_body(self):
        body = {"label": "FORBIDDEN", "message": "Request IP not in whitelist: 203.0.113.7", "raw": "RAW-BODY-MARKER"}
        result, transport = self.call(ec.check_gate_private, {GATE_SPOT_URL: fail(403, body)}, ENV_ALL)
        self.assertEqual((result["status"], result["http_status"], result["configured"], result["ip"]),
                         ("ip_not_whitelisted", 403, True, "203.0.113.7"))
        self.assertIn("白名单", result["message"]); self.assertIn("Gate 后台", result["remedy"]); self.assertIn("203.0.113.7", result["remedy"])
        self.assertNotIn("RAW-BODY-MARKER", json.dumps(result)); self.no_leak(result, transport)

    def test_auth_status_classification_and_redaction(self):
        cases = [(fail(401, {"label": "INVALID_KEY", "message": "Invalid key"}), "auth_failed", "INVALID_KEY"),
                 (fail(401, {"label": "INVALID_SIGNATURE", "message": "Bad sign"}), "auth_failed", "INVALID_SIGNATURE"),
                 (fail(403, {"label": "FORBIDDEN", "message": "forbidden by policy"}), "blocked", "FORBIDDEN"),
                 (fail(429, {"label": "TOO_MANY_REQUESTS"}), "rate_limited", "TOO_MANY_REQUESTS"),
                 (fail(502, b"bad gateway"), "upstream_error", None),
                 (fail(400, {"label": "INVALID_PARAM_VALUE", "message": "bad"}), "request_failed", "INVALID_PARAM_VALUE"),
                 (Reply(b"<html>oops</html>"), "invalid_response", None)]
        for route, status, label in cases:
            with self.subTest(status=status):
                result, _ = self.call(ec.check_gate_private, {GATE_SPOT_URL: route}, ENV_ALL)
                self.assertEqual((result["status"], result.get("label")), (status, label)); self.assertTrue(result["configured"]); self.no_leak(result)
        for route, status in ((URLError("dns"), "network_error"), (TimeoutError("slow"), "timeout")):
            result, _ = self.call(ec.check_gate_private, {GATE_SPOT_URL: route}, ENV_ALL)
            self.assertEqual((result["status"], result["configured"]), (status, True))
        result, _ = self.call(ec.check_gate_private, {GATE_SPOT_URL: fail(401, {"label": "INVALID_KEY", "message": f"key {GATE_KEY} secret {GATE_SECRET}"})}, ENV_ALL)
        self.assertIn("***", result["detail"]); self.assertNotIn(GATE_SECRET, result["detail"])

class RunChecksTests(Base):
    def test_all_ok_exit_0_and_only_read_only_endpoints(self):
        report, transport = self.call(ec.run_checks, routes(), ENV_ALL)
        self.assertEqual((report["ok"], report["status"], report["exit_code"], report["mode"], report["public_ok"], report["private_ok"]),
                         (True, "ok", 0, "full", True, True))
        self.assertEqual((report["summary"]["issues"], report["summary"]["missing_credentials"]), ([], []))
        self.assertEqual(list(report["checks"]), ["okx_public", "gate_public", "okx_private", "gate_private"])
        self.assertEqual(len(transport.calls), 4)
        for call in transport.calls:
            self.assertEqual(call["method"], "GET"); self.assertIn(call["url"], ec.ENDPOINTS)
        self.assertIn("server_time", report["checks"]["okx_public"]["summary"])
        self.assertEqual(report["checks"]["gate_public"]["summary"]["last"], 47056.0); self.no_leak(report, transport)

    def test_current_incomplete_state_exit_2_without_private_requests(self):
        env = {"OKX_API_KEY": OKX_KEY, "OKX_API_SECRET": OKX_SECRET, "GATE_API_KEY": GATE_KEY}
        report, transport = self.call(ec.run_checks, routes(private=False), env)
        self.assertEqual((report["ok"], report["status"], report["exit_code"], report["public_ok"], report["private_ok"]),
                         (False, "incomplete", 2, True, False))
        self.assertEqual((report["checks"]["okx_private"]["status"], report["checks"]["gate_private"]["status"]),
                         ("missing_passphrase", "credentials_incomplete"))
        self.assertEqual(report["summary"]["missing_credentials"], ["OKX_API_PASSPHRASE", "GATE_API_SECRET"])
        self.assertEqual([call["url"] for call in transport.calls], [OKX_PUBLIC_URL, GATE_PUBLIC_URL])
        self.assertIn("私有只读检查尚未完成", report["summary"]["headline"]); self.assertEqual(len(report["summary"]["issues"]), 2); self.no_leak(report, transport)

    def test_failure_isolated_and_other_checks_still_run(self):
        bad = routes()
        bad[GATE_PUBLIC_URL] = fail(503, b"bad gateway")
        bad[OKX_CONFIG_URL] = fail(401, {"code": "50105", "msg": "passphrase incorrect"})
        report, transport = self.call(ec.run_checks, bad, ENV_ALL)
        self.assertEqual((report["ok"], report["status"], report["exit_code"], report["public_ok"], report["private_ok"]),
                         (False, "failed", 1, False, False))
        self.assertEqual([item["check"] for item in report["summary"]["issues"]], ["gate_public", "okx_private"])
        self.assertEqual((report["checks"]["gate_private"]["status"], report["checks"]["okx_public"]["status"]), ("ok", "ok"))
        self.assertEqual(len(transport.calls), 4); self.assertIn("检查失败", report["summary"]["headline"]); self.no_leak(report, transport)

    def test_public_only_no_credentials_and_public_errors(self):
        report, transport = self.call(ec.run_checks, routes(private=False), dict(ENV_ALL), include_private=False)
        self.assertEqual((report["ok"], report["status"], report["exit_code"], report["mode"], report["private_ok"]),
                         (True, "ok", 0, "public-only", None))
        self.assertEqual((list(report["checks"]), len(transport.calls)), (["okx_public", "gate_public"], 2)); self.no_leak(report, transport)
        report, transport = self.call(ec.run_checks, routes(private=False), {})
        self.assertEqual((report["status"], report["exit_code"], len(transport.calls)), ("incomplete", 2, 2))
        self.assertEqual(len(report["summary"]["missing_credentials"]), 5)
        with self.assertRaises(ValueError):
            ec.run_checks({}, timeout=0, include_private=False)
        result, _ = self.call(ec.check_okx_public, {OKX_PUBLIC_URL: TimeoutError("slow")}, timeout=1.2)
        self.assertEqual((result["status"], result["http_status"], result["attempted"]), ("timeout", None, True)); self.assertIn("1.2", result["message"])
        cases = [(ec.check_gate_public, GATE_PUBLIC_URL, URLError("dns"), "network_error"),
                 (ec.check_okx_public, OKX_PUBLIC_URL, Reply({"code": "0", "data": []}), "invalid_response"),
                 (ec.check_gate_public, GATE_PUBLIC_URL, Reply([{"contract": "ETH_USDT", "last": "1"}]), "invalid_response"),
                 (ec.check_okx_public, OKX_PUBLIC_URL, fail(403, b"<html>Cloudflare error code: 1010</html>"), "cloudflare_1010"),
                 (ec.check_gate_public, GATE_PUBLIC_URL, fail(429, b"slow down"), "rate_limited")]
        for fn, url, route, status in cases:
            with self.subTest(status=status):
                result, _ = self.call(fn, {url: route}); self.assertEqual(result["status"], status)

class CliTests(Base):
    def test_text_incomplete_exit_2(self):
        env = {"OKX_API_KEY": OKX_KEY, "OKX_API_SECRET": OKX_SECRET, "GATE_API_KEY": GATE_KEY}
        code, out, err, transport = self.cli([], routes(private=False), env)
        self.assertEqual((code, err), (2, ""))
        for expected in ("缺少 Passphrase", "凭据不完整", "缺少环境变量: OKX_API_PASSPHRASE", "退出码 2"):
            self.assertIn(expected, out)
        self.assertEqual(len(transport.calls), 2); self.no_leak(out)

    def test_json_all_ok_timeout_flag_and_public_only(self):
        code, out, err, transport = self.cli(["--json", "--timeout", "1.5"], routes())
        self.assertEqual((code, err), (0, "")); report = json.loads(out)
        self.assertEqual((report["exit_code"], report["status"], report["mode"]), (0, "ok", "full"))
        self.assertTrue(all(call["timeout"] == 1.5 for call in transport.calls)); self.assertEqual(len(transport.calls), 4); self.no_leak(out, transport)
        code, out, err, transport = self.cli(["--public-only", "--json"], routes(private=False))
        self.assertEqual((code, err), (0, "")); report = json.loads(out)
        self.assertEqual((report["mode"], report["private_ok"], list(report["checks"])), ("public-only", None, ["okx_public", "gate_public"]))
        self.assertEqual(len(transport.calls), 2); self.no_leak(out)

    def test_auth_failure_json_and_text_do_not_leak(self):
        code, out, err, transport = self.cli(["--json"], bad_routes())
        self.assertEqual((code, err), (1, "")); report = json.loads(out)
        self.assertEqual((report["status"], report["exit_code"]), ("failed", 1))
        self.assertEqual((report["checks"]["okx_private"]["status"], report["checks"]["gate_private"]["status"], report["checks"]["gate_private"]["ip"]),
                         ("auth_failed", "ip_not_whitelisted", "203.0.113.7"))
        self.assertEqual(len(transport.calls), 4); self.no_leak(out, transport)
        code, text, err, transport = self.cli([], bad_routes())
        self.assertEqual((code, err), (1, ""))
        for expected in ("鉴权失败", "IP 不在白名单", "203.0.113.7", "处理建议", "退出码 1"):
            self.assertIn(expected, text)
        self.no_leak(text, transport)


if __name__ == "__main__":
    unittest.main()
