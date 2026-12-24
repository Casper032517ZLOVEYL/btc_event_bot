"""Read-only OKX / Gate API health checks.

Diagnostic only: every request is a GET to ``ENDPOINTS``; signing functions take
no HTTP method argument, so this module cannot place/cancel orders or transfer,
borrow or withdraw. Credentials come only from OKX_API_KEY, OKX_API_SECRET,
OKX_API_PASSPHRASE, GATE_API_KEY and GATE_API_SECRET; they are never written,
logged or returned. Results contain permissions, account modes and counts only:
no balances, UID, raw response bodies or signatures.

CLI: python3 -m btc_event_bot.exchange_check [--json] [--public-only] [--timeout SECONDS]
Exit codes: 0 all checks verified; 1 a public or attempted private check failed;
2 no failure but a private check was not verified (credentials missing/incomplete).
See EXCHANGE_API.md.
"""
import argparse, base64, hashlib, hmac, ipaddress, json, math, os, re, socket, sys, time
from datetime import datetime, timezone
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

OKX_BASE = "https://www.okx.com"
GATE_BASE = "https://api.gateio.ws"
OKX_PUBLIC = "/api/v5/public/time"
OKX_CONFIG = "/api/v5/account/config"
GATE_SPOT = "/api/v4/spot/accounts"
GATE_TICKERS = "/api/v4/futures/usdt/tickers?contract=BTC_USDT"
OKX_ENV = ("OKX_API_KEY", "OKX_API_SECRET", "OKX_API_PASSPHRASE")
GATE_ENV = ("GATE_API_KEY", "GATE_API_SECRET")
# OKX's Cloudflare rejects Python's default User-Agent with 403 error code 1010.
UA = ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36")
TIMEOUT = 8.0
MAX_BYTES = 1 << 20
PENDING = frozenset({"not_configured", "credentials_incomplete", "missing_passphrase"})
ENDPOINTS = (OKX_BASE + OKX_PUBLIC, GATE_BASE + GATE_TICKERS, OKX_BASE + OKX_CONFIG, GATE_BASE + GATE_SPOT)
LABELS = {
    "ok": "通过", "not_configured": "未配置", "credentials_incomplete": "凭据不完整",
    "missing_passphrase": "缺少 Passphrase", "auth_failed": "鉴权失败",
    "ip_not_whitelisted": "IP 不在白名单", "cloudflare_1010": "Cloudflare 拦截",
    "blocked": "请求被拒绝", "rate_limited": "被限频", "timeout": "超时",
    "network_error": "网络错误", "upstream_error": "上游异常", "request_failed": "请求失败",
    "invalid_response": "响应异常", "internal_error": "内部错误",
}
SUMMARY_LABELS = {"server_time": "服务器时间", "clock_skew_seconds": "时钟偏差(秒)", "contract": "合约",
                  "last": "最新价", "index_price": "指数价", "mark_price": "标记价",
                  "permissions": "权限", "account_mode": "账户模式", "position_mode": "持仓模式",
                  "currency_count": "币种数量"}
OKX_MODES = {"1": "现货模式", "2": "合约模式", "3": "跨币种保证金模式", "4": "组合保证金模式"}
OKX_POSITIONS = {"long_short_mode": "双向持仓", "net_mode": "单向持仓"}
SHORT = {"okx_public": "OKX 公共接口", "gate_public": "Gate 公共接口",
         "okx_private": "OKX 私有只读", "gate_private": "Gate 私有只读"}
_IPV4 = re.compile(r"(?<![\d.])(?:\d{1,3}\.){3}\d{1,3}(?![\d.])")
_IPV6 = re.compile(r"[0-9A-Fa-f]{0,4}(?::[0-9A-Fa-f]{0,4}){2,7}")

def _now():
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def okx_signature(secret, timestamp, path=OKX_CONFIG):
    """base64(HMAC-SHA256(secret, timestamp + GET + requestPath + query))."""
    return base64.b64encode(hmac.new(secret.encode(), f"{timestamp}GET{path}".encode(), hashlib.sha256).digest()).decode()


def okx_headers(key, secret, passphrase, *, timestamp=None, path=OKX_CONFIG):
    if timestamp is None:
        moment = datetime.now(timezone.utc)
        timestamp = moment.strftime("%Y-%m-%dT%H:%M:%S.") + f"{moment.microsecond // 1000:03d}Z"
    return {"OK-ACCESS-KEY": key, "OK-ACCESS-SIGN": okx_signature(secret, timestamp, path),
            "OK-ACCESS-TIMESTAMP": timestamp, "OK-ACCESS-PASSPHRASE": passphrase,
            "Content-Type": "application/json", "Accept": "application/json", "User-Agent": UA}


def gate_signature(secret, timestamp, path=GATE_SPOT, query=""):
    """hex(HMAC-SHA512(secret, GET\\nURL\\nQUERY\\nSHA512(BODY)\\nTimestamp)); GET body is empty."""
    prehash = "\n".join(("GET", path, query.lstrip("?"), hashlib.sha512(b"").hexdigest(), str(timestamp)))
    return hmac.new(secret.encode(), prehash.encode(), hashlib.sha512).hexdigest()


def gate_headers(key, secret, *, timestamp=None, path=GATE_SPOT, query=""):
    stamp = int(time.time()) if timestamp is None else int(timestamp)
    return {"KEY": key, "SIGN": gate_signature(secret, stamp, path, query), "Timestamp": str(stamp),
            "Accept": "application/json", "Content-Type": "application/json", "User-Agent": UA}

def _clean(value, secrets):
    if not isinstance(value, str): return None
    text = " ".join(value.split())
    for secret in secrets:
        if secret: text = text.replace(secret, "***")
    return "".join(ch for ch in text if ch.isprintable())[:180] or None


def _token(value, limit=64):
    text = str(value).strip() if value is not None and not isinstance(value, bool) else ""
    return text if 0 < len(text) <= limit and re.fullmatch(r"[A-Za-z0-9_.:-]+", text) else None


def _extract_ip(text):
    for pattern in (_IPV4, _IPV6):
        for match in pattern.finditer(text or ""):
            try:
                return str(ipaddress.ip_address(match.group(0)))
            except ValueError:
                pass
    return None


def _number(value):
    try: number = float(value)
    except (TypeError, ValueError): return None
    return number if math.isfinite(number) else None


class NetError(Exception):
    def __init__(self, kind):
        super().__init__(kind)
        self.kind = kind


def _get(url, headers, timeout):
    """One read-only GET; returns (status, body) and never surfaces headers."""
    try:
        with urlopen(Request(url, headers=headers), timeout=timeout) as response:
            return int(getattr(response, "status", 200) or 200), response.read(MAX_BYTES)
    except HTTPError as exc:
        try: return int(exc.code), exc.read(MAX_BYTES) or b""
        except Exception: return int(exc.code), b""
    except (TimeoutError, socket.timeout):
        raise NetError("timeout") from None
    except URLError as exc:
        if isinstance(exc.reason, (TimeoutError, socket.timeout)):
            raise NetError("timeout") from None
        raise NetError("network") from None
    except OSError:
        raise NetError("network") from None


def _out(status, message, *, remedy=None, attempted=True, configured=None, http_status=None, **extra):
    body = {"status": status, "ok": status == "ok", "message": message, "remedy": remedy,
            "attempted": attempted, "http_status": http_status}
    if configured is not None: body["configured"] = configured
    body.update({key: value for key, value in extra.items() if value is not None})
    return body


def _invalid(message, *, private=False, status=200):
    return _out("invalid_response", message, remedy="稍后重试；若持续出现，可能是接口变更或网络中间件改写了响应。",
                configured=True if private else None, http_status=status)


def _net_error(kind, label, timeout, *, private=False):
    configured = True if private else None
    if kind == "timeout":
        return _out("timeout", f"{label} 请求超时（单次超过 {timeout:g} 秒）。", remedy="检查网络或代理后重试；确认网络正常后可适当调大 --timeout。", configured=configured)
    return _out("network_error", f"无法连接 {label}（DNS、连接或 TLS 失败）。", remedy="检查本机网络、代理与系统时间后重试；该错误与密钥内容无关。", configured=configured)


def _cloudflare(c):
    return _out("cloudflare_1010", "被 Cloudflare 拦截（HTTP 403，error code 1010）；这是 User-Agent/出口网络问题，不是密钥无效。",
                remedy="本模块已使用浏览器 User-Agent；若仍出现，请检查代理/出口网络或稍后重试。", **c)


def _http_fallback(name, status, c, private):
    """Shared HTTP status fallback; exchange-specific branches run before this."""
    if status == 401:
        return _out("auth_failed", f"{name} 鉴权失败（HTTP 401）。", remedy="核对 Key、Secret" + ("、Passphrase" if name == "OKX" else "") + "、系统时间与 IP 白名单。", **c)
    if status == 403:
        return _out("blocked" if private else "request_failed", f"{name} 拒绝请求（HTTP 403）。", remedy="核对只读权限、IP 白名单或代理出口。" if private else "公共接口无需密钥；稍后重试或检查出口网络。", **c)
    if status == 429:
        return _out("rate_limited", f"{name} 限频（HTTP 429）。", remedy="降低检查频率，稍后重试。", **c)
    if status >= 500:
        return _out("upstream_error", f"{name} 上游异常（HTTP {status}）。", remedy="稍后重试。", **c)
    return None


def _okx_error(status, body, secrets, private=False):
    try: data = json.loads(body.decode("utf-8"))
    except Exception: data = None
    data = data if isinstance(data, dict) else {}
    code = str(data.get("code") or "")
    text = body[:4096].decode("utf-8", "replace")
    c = dict(attempted=True, configured=True if private else None, http_status=status,
             detail=_clean(data.get("msg"), secrets), code=code or None)
    if status == 403 and "1010" in text and ("cloudflare" in text.lower() or "error code" in text.lower()):
        return _cloudflare(c)
    if code == "50110":
        ip = _extract_ip(text)
        return _out("ip_not_whitelisted", "OKX 拒绝（50110）：当前出口 IP 不在该 Key 的 IP 白名单中。" + (f"出口 IP：{ip}。" if ip else ""),
                    remedy="在 OKX 后台 → API → 编辑该 Key，把当前出口 IP 加入白名单后重试。" + (f"本次 IP 为 {ip}；出口 IP 变化后需同步更新。" if ip else ""), ip=ip, **c)
    if code == "50105":
        return _out("auth_failed", "OKX 鉴权失败（50105）：API Passphrase 不正确。",
                    remedy="核对 OKX_API_PASSPHRASE 是否为创建该 Key 时设置的 Passphrase（不是登录/资金密码）；只拿到 Key+Secret 时需到 OKX 后台新建/查看只读 Key，不要猜测或反复尝试。", **c)
    if status == 429 or code == "50011":
        return _out("rate_limited", "OKX 限频（HTTP 429/50011）。", remedy="降低检查频率，稍后重试。", **c)
    fallback = _http_fallback("OKX", status, c, private)
    if fallback:
        return fallback
    if status >= 400 or code:
        return _out("request_failed", f"OKX 请求失败（HTTP {status}{f'，错误码 {code}' if code else ''}）。", remedy="核对 OKX 错误码说明后重试；本工具只发送只读 GET。", **c)
    return _out("invalid_response", f"OKX 响应未预期（HTTP {status}）。", remedy="稍后重试；若持续出现可能是接口变更或代理改写响应。", **c)


def _gate_error(status, body, secrets, private=False):
    try: data = json.loads(body.decode("utf-8"))
    except Exception: data = None
    data = data if isinstance(data, dict) else {}
    label = str(data.get("label") or "")
    raw = data.get("message") if isinstance(data.get("message"), str) else ""
    text = body[:4096].decode("utf-8", "replace")
    upper = label.upper()
    c = dict(attempted=True, configured=True if private else None, http_status=status,
             detail=_clean(raw, secrets), label=label or None)
    if status == 403 and "1010" in text and ("cloudflare" in text.lower() or "error code" in text.lower()):
        return _cloudflare(c)
    if private and ("whitelist" in text.lower() or "白名单" in raw or upper in ("IP_FORBIDDEN", "IP_NOT_WHITELISTED")):
        ip = _extract_ip(raw)
        remedy = (f"在 Gate 后台 → API 管理 → 编辑该 API Key，把出口 IP {ip} 加入 IP 白名单并保存后重试；出口 IP 变化后需重新添加。"
                  if ip else "在 Gate 后台 → API 管理 → 编辑该 API Key，把本机当前公网出口 IP 加入 IP 白名单并保存后重试。")
        return _out("ip_not_whitelisted", "Gate 拒绝请求（HTTP 403）：当前出口 IP 不在该 Key 的 IP 白名单中。" + (f"检测到的出口 IP：{ip}。" if ip else ""), remedy=remedy, ip=ip, **c)
    if private and upper in ("INVALID_KEY", "API_KEY_INVALID"):
        return _out("auth_failed", "Gate 鉴权失败（INVALID_KEY）：API Key 无效或已删除。", remedy="核对 GATE_API_KEY 与 GATE_API_SECRET 是否来自同一个有效 APIv4 Key；Secret 丢失或 Key 泄露请重建只读 Key。", **c)
    if private and upper in ("INVALID_SIGNATURE", "SIGNATURE_INVALID"):
        return _out("auth_failed", "Gate 鉴权失败（INVALID_SIGNATURE）：签名无效。", remedy="核对 GATE_API_SECRET 与系统时间，并确认 Key/Secret 同属一个 APIv4 Key。", **c)
    if status == 429 or upper in ("TOO_MANY_REQUESTS", "RATE_LIMIT_EXCEEDED"):
        return _out("rate_limited", "Gate 限频（HTTP 429）。", remedy="降低检查频率，稍后重试。", **c)
    fallback = _http_fallback("Gate", status, c, private)
    if fallback:
        return fallback
    if status >= 400 or label:
        return _out("request_failed", f"Gate 请求失败（HTTP {status}{f'，label={label}' if label else ''}）。", remedy="核对 Gate 错误说明后重试；本工具只发送只读 GET。", **c)
    return _out("invalid_response", f"Gate 响应未预期（HTTP {status}）。", remedy="稍后重试；若持续出现可能是接口变更。", **c)

def _okx_pending(key, secret, phrase):
    missing = [name for name, value in zip(OKX_ENV, (key, secret, phrase)) if not value.strip()]
    common = dict(attempted=False, configured=False, missing=missing)
    if len(missing) == 3:
        return _out("not_configured", "未检测到 OKX_API_KEY / OKX_API_SECRET / OKX_API_PASSPHRASE，已跳过（未发起请求）。", remedy="如需验证：用仅读取权限的 API Key 临时注入三项环境变量；不要写入仓库。", **common)
    if missing == ["OKX_API_PASSPHRASE"]:
        return _out("missing_passphrase", "已有 API Key 与 Secret，但缺少 OKX_API_PASSPHRASE。OKX 私有接口必须同时提供创建 Key 时设置的 Passphrase，仅 Key+Secret 无法鉴权；未发起请求。", remedy="到 OKX 后台 → API 查看/新建只读 Key 取得 Passphrase 后临时注入。Passphrase 忘记无法找回，只能重建；不要猜测或反复尝试。", **common)
    return _out("credentials_incomplete", f"OKX 凭据不完整，缺少 {', '.join(missing)}；未发起请求。", remedy="OKX 私有只读需要 API_KEY、SECRET、PASSPHRASE 三项齐全且属于同一个只读 Key。", **common)


def _gate_pending(key, secret):
    missing = [name for name, value in zip(GATE_ENV, (key, secret)) if not value.strip()]
    common = dict(attempted=False, configured=False, missing=missing)
    if len(missing) == 2:
        return _out("not_configured", "未检测到 GATE_API_KEY / GATE_API_SECRET，已跳过（未发起请求）。", remedy="如需验证：在 Gate 后台新建仅读取权限、绑定 IP 白名单的 APIv4 Key，并临时注入 KEY 与 SECRET；不要写入仓库。", **common)
    message = ("已检测到 GATE_API_KEY，但缺少 GATE_API_SECRET。Gate APIv4 的 Secret 通常只在创建时显示一次，丢失后只能重建 Key；未发起请求。"
               if not secret.strip() else "已检测到 GATE_API_SECRET，但缺少 GATE_API_KEY；未发起请求。")
    return _out("credentials_incomplete", message, remedy="在 Gate 后台 → API 管理 新建仅读取权限、绑定 IP 白名单的 APIv4 Key，保存 KEY 与 SECRET 后临时注入再重试。", **common)


def _okx_summary(row):
    raw = row.get("perm")
    items = raw.split(",") if isinstance(raw, str) else raw if isinstance(raw, list) else []
    permissions = [token for item in items if (token := _token(item, 24))]
    summary = {"permissions": permissions, "withdrawal_enabled": "withdraw" in permissions}
    mode, position = _token(row.get("acctLv"), 8), _token(row.get("posMode"), 32)
    if mode: summary.update(account_mode=mode, account_mode_label=OKX_MODES.get(mode, mode))
    if position: summary.update(position_mode=position, position_mode_label=OKX_POSITIONS.get(position, position))
    return summary


def _probe_okx_public(timeout):
    try: status, body = _get(OKX_BASE + OKX_PUBLIC, {"Accept": "application/json", "User-Agent": UA}, timeout)
    except NetError as exc: return _net_error(exc.kind, "OKX", timeout)
    try: payload = json.loads(body.decode("utf-8"))
    except Exception: payload = None
    if status != 200 or not isinstance(payload, dict) or str(payload.get("code")) != "0":
        return _okx_error(status, body, ())
    try:
        milliseconds = int(payload["data"][0]["ts"])
        if milliseconds <= 0: raise ValueError("timestamp")
        server_time = datetime.fromtimestamp(milliseconds / 1000, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    except (KeyError, IndexError, TypeError, ValueError, OverflowError, OSError):
        return _invalid("OKX 公共时间响应缺少有效时间戳。", status=status)
    skew = round(milliseconds / 1000 - time.time(), 1)
    warnings = [f"本机时钟与 OKX 相差约 {skew:+.1f} 秒，可能影响私有接口时间戳签名。"] if abs(skew) > 30 else None
    return _out("ok", "OKX 公共时间接口可访问。", http_status=status, summary={"server_time": server_time, "clock_skew_seconds": skew}, warnings=warnings)


def _probe_gate_public(timeout):
    try: status, body = _get(GATE_BASE + GATE_TICKERS, {"Accept": "application/json", "User-Agent": UA}, timeout)
    except NetError as exc: return _net_error(exc.kind, "Gate", timeout)
    try: payload = json.loads(body.decode("utf-8"))
    except Exception: payload = None
    if status != 200 or not isinstance(payload, list):
        return _gate_error(status, body, ())
    row = next((item for item in payload if isinstance(item, dict) and item.get("contract") == "BTC_USDT"), None)
    last = _number(row.get("last")) if row else None
    if row is None or last is None or last <= 0:
        return _invalid("Gate 公共行情响应中没有有效的 BTC_USDT 报价。", status=status)
    summary = {"contract": "BTC_USDT", "last": last}
    for key in ("index_price", "mark_price"):
        value = _number(row.get(key))
        if value is not None and value > 0: summary[key] = value
    return _out("ok", "Gate BTC_USDT 永续公共行情可访问。", http_status=status, summary=summary)


def _probe_okx_private(env, timeout):
    source = os.environ if env is None else env
    key, secret, phrase = (str(source.get(name) or "") for name in OKX_ENV)
    if not (key.strip() and secret.strip() and phrase.strip()):
        return _okx_pending(key, secret, phrase)
    try: status, body = _get(OKX_BASE + OKX_CONFIG, okx_headers(key, secret, phrase), timeout)
    except NetError as exc: return _net_error(exc.kind, "OKX", timeout, private=True)
    try: payload = json.loads(body.decode("utf-8"))
    except Exception: payload = None
    if status != 200 or not isinstance(payload, dict) or str(payload.get("code")) != "0":
        return _okx_error(status, body, (key, secret, phrase), private=True)
    rows = payload.get("data")
    if not isinstance(rows, list) or not rows or not isinstance(rows[0], dict):
        return _invalid("OKX 账户配置响应缺少 data[0]。", private=True, status=status)
    summary = _okx_summary(rows[0])
    warnings = ["该 Key 带有提币权限（withdraw）；本工具只读，建议关闭提币权限或改用只读 Key。"] if summary["withdrawal_enabled"] else None
    return _out("ok", "OKX 私有只读鉴权成功（仅汇总权限与账户模式，不读取或输出余额）。", configured=True, http_status=status, summary=summary, warnings=warnings)


def _probe_gate_private(env, timeout):
    source = os.environ if env is None else env
    key, secret = (str(source.get(name) or "") for name in GATE_ENV)
    if not (key.strip() and secret.strip()):
        return _gate_pending(key, secret)
    try: status, body = _get(GATE_BASE + GATE_SPOT, gate_headers(key, secret), timeout)
    except NetError as exc: return _net_error(exc.kind, "Gate", timeout, private=True)
    try: payload = json.loads(body.decode("utf-8"))
    except Exception: payload = None
    if status != 200 or not isinstance(payload, list) or any(not isinstance(row, dict) for row in payload):
        return _gate_error(status, body, (key, secret), private=True)
    return _out("ok", "Gate 现货账户只读鉴权成功（仅汇总数量，不输出余额明细）。", configured=True, http_status=status,
                summary={"currency_count": len(payload)})


def _checked(exchange, kind, name, probe):
    started = time.monotonic()
    try: body = probe()
    except Exception as exc:  # keep diagnostics alive; never echo exception text
        body = _out("internal_error", f"{name} 检查内部错误（{type(exc).__name__}），未输出异常详情。", remedy="请检查本机 Python 运行环境后重试。", attempted=False)
    result = {"exchange": exchange, "kind": kind, "name": name}
    result.update(body)
    if kind == "private": result.setdefault("configured", False)
    result["checked_at"] = _now()
    result["duration_ms"] = int(round((time.monotonic() - started) * 1000))
    return result


def check_okx_public(timeout=TIMEOUT): return _checked("okx", "public", "OKX 公共时间接口", lambda: _probe_okx_public(timeout))
def check_gate_public(timeout=TIMEOUT): return _checked("gate", "public", "Gate BTC_USDT 永续公共行情", lambda: _probe_gate_public(timeout))
def check_okx_private(env=None, timeout=TIMEOUT): return _checked("okx", "private", "OKX 账户配置只读", lambda: _probe_okx_private(env, timeout))
def check_gate_private(env=None, timeout=TIMEOUT): return _checked("gate", "private", "Gate 现货账户只读", lambda: _probe_gate_private(env, timeout))

def run_checks(env=None, *, timeout=TIMEOUT, include_private=True):
    """Run all checks; one exchange failing never stops the others. Returns a dict."""
    try: timeout = float(timeout)
    except (TypeError, ValueError): raise ValueError("timeout 必须是正数") from None
    if not math.isfinite(timeout) or timeout <= 0: raise ValueError("timeout 必须是正数")
    started = time.monotonic()
    checks = {"okx_public": check_okx_public(timeout), "gate_public": check_gate_public(timeout)}
    if include_private:
        checks["okx_private"] = check_okx_private(env, timeout)
        checks["gate_private"] = check_gate_private(env, timeout)
    bad = [key for key, check in checks.items() if check["status"] != "ok" and check["status"] not in PENDING]
    pending = [key for key, check in checks.items() if check["status"] in PENDING]
    exit_code = 1 if bad else 2 if pending else 0
    status = {0: "ok", 1: "failed", 2: "incomplete"}[exit_code]
    if bad: headline = "检查失败：" + "、".join(SHORT[key] for key in bad) + "。"
    elif pending: headline = "公共只读接口全部通过；私有只读检查尚未完成（凭据未配置或不完整，未发起请求的检查不会调用交易所）。"
    elif not include_private: headline = "公共只读接口全部通过（仅公共检查模式，未读取私有凭据）。"
    else: headline = "公共与私有只读检查全部通过。"
    missing = []
    for key in ("okx_private", "gate_private"):
        for name in checks.get(key, {}).get("missing", []):
            if name not in missing: missing.append(name)
    private_checks = [check for check in checks.values() if check["kind"] == "private"]
    return {"ok": exit_code == 0, "status": status, "exit_code": exit_code,
            "mode": "full" if include_private else "public-only",
            "generated_at": _now(), "duration_ms": int(round((time.monotonic() - started) * 1000)),
            "public_ok": all(check["ok"] for check in checks.values() if check["kind"] == "public"),
            "private_ok": all(check["ok"] for check in private_checks) if include_private else None,
            "summary": {"headline": headline,
                        "issues": [{"check": key, "status": check["status"], "message": check["message"]}
                                   for key, check in checks.items() if check["status"] != "ok"],
                        "missing_credentials": missing},
            "checks": checks}


def _summary_text(check):
    summary = check.get("summary")
    if not isinstance(summary, dict) or not summary: return ""
    parts = []
    for key, value in summary.items():
        if key.endswith("_label"): continue
        if key == "permissions" and isinstance(value, list): value = ", ".join(str(item) for item in value) or "（空）"
        if key in ("account_mode", "position_mode") and summary.get(key + "_label"): value = f"{value}（{summary[key + '_label']}）"
        parts.append(f"{SUMMARY_LABELS.get(key, key)}: {value}")
    return "；".join(parts)


def render_text(report):
    """Render a run_checks() report as readable Chinese plain text."""
    lines = ["交易所只读健康检查（只读诊断，不参与策略，不下单）",
             f"时间: {report.get('generated_at', '')} · 耗时: {report.get('duration_ms', 0)} ms · 模式: {'全部检查' if report.get('mode') == 'full' else '仅公共检查'}"]
    for exchange, title in (("okx", "OKX"), ("gate", "Gate")):
        lines += ["", f"[{title}]"]
        group = [check for check in report.get("checks", {}).values() if check.get("exchange") == exchange]
        if not group: lines.append("  （未检查）")
        for check in group:
            lines.append(f"  [{LABELS.get(check.get('status'), check.get('status'))}] {check.get('name', '')}")
            lines.append(f"    {check.get('message', '')}")
            if check.get("missing"): lines.append("    缺少环境变量: " + ", ".join(check["missing"]))
            summary = _summary_text(check)
            if summary: lines.append("    " + summary)
            if check.get("ip"): lines.append(f"    出口 IP: {check['ip']}")
            if check.get("detail"): lines.append(f"    服务端提示: {check['detail']}")
            for warning in check.get("warnings") or []: lines.append(f"    提示: {warning}")
            if check.get("remedy"): lines.append(f"    处理建议: {check['remedy']}")
    lines += ["", "[结论]", f"  {report.get('summary', {}).get('headline', '')}",
              f"  退出码 {report.get('exit_code')}：0=本次应检查项全部通过；1=存在失败项；2=无失败但有未配置/凭据不完整项"]
    return "\n".join(lines)


def _positive(text):
    try: value = float(text)
    except ValueError: raise argparse.ArgumentTypeError("必须是正数") from None
    if not math.isfinite(value) or value <= 0: raise argparse.ArgumentTypeError("必须是正数")
    return value


def main(argv=None):
    parser = argparse.ArgumentParser(prog="python3 -m btc_event_bot.exchange_check",
                                     description="OKX / Gate 只读 API 健康检查：只发送只读 GET，不下单、不撤单、不划转、不借贷、不提币。")
    parser.add_argument("--json", action="store_true", help="输出结构化 JSON（默认输出可读文本）")
    parser.add_argument("--public-only", action="store_true", help="只检查无需密钥的公共接口，不读取私有凭据")
    parser.add_argument("--timeout", type=_positive, default=TIMEOUT, metavar="SECONDS", help=f"单个 HTTP 请求超时秒数（默认 {TIMEOUT:g}）")
    args = parser.parse_args(argv)
    try:
        report = run_checks(timeout=args.timeout, include_private=not args.public_only)
    except KeyboardInterrupt:
        sys.stderr.write("已中断。\n")
        return 130
    except Exception as exc:  # no traceback: it may contain environment details
        sys.stderr.write(f"只读健康检查未能完成（内部错误：{type(exc).__name__}）。\n")
        return 1
    sys.stdout.write((json.dumps(report, ensure_ascii=False, indent=2) if args.json else render_text(report)) + "\n")
    sys.stdout.flush()
    return int(report["exit_code"])


if __name__ == "__main__":
    sys.exit(main())
