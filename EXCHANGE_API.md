# 交易所只读 API 健康检查（OKX / Gate）

`exchange_check.py` 只做一件事：诊断 OKX、Gate 的只读接口与 API 凭据是否可用。它**不参与策略、不读写账本、不下单、不撤单、不划转、不借贷、不提币**；全模块只发送只读 `GET`，签名函数甚至不接受 HTTP method 参数。

## 检查项

| 检查 | 请求（均为 GET） | 需要凭据 | 输出摘要 |
| --- | --- | --- | --- |
| OKX 公共接口 | `https://www.okx.com/api/v5/public/time` | 否 | 服务器时间、本机时钟偏差 |
| Gate 公共接口 | `https://api.gateio.ws/api/v4/futures/usdt/tickers?contract=BTC_USDT` | 否 | 合约、最新价/指数价/标记价 |
| OKX 私有只读 | `https://www.okx.com/api/v5/account/config` | 是（三项） | 权限列表、是否含提币权限、账户模式、持仓模式 |
| Gate 私有只读 | `https://api.gateio.ws/api/v4/spot/accounts` | 是（两项） | 币种数量（不输出余额明细） |

不读取 OKX 余额、不输出 UID、余额、密钥、Passphrase 或签名；服务端错误信息只保留截断并脱敏的短文本（`detail`）。Gate 私有只读固定使用现货账户接口；若该 Key 仅开通合约权限，本检查不会读取合约账户。

## 凭据配置

只从环境变量读取，不自动加载 `.env`、不写入任何文件、不打印：

| 变量 | OKX | Gate |
| --- | --- | --- |
| `OKX_API_KEY` / `OKX_API_SECRET` / `OKX_API_PASSPHRASE` | 三项缺一不可 | — |
| `GATE_API_KEY` / `GATE_API_SECRET` | — | 两项缺一不可 |

建议在**当前终端会话**临时注入，不要把真实值写入 README、脚本或 git：

```bash
export OKX_API_KEY='...'
export OKX_API_SECRET='...'
export OKX_API_PASSPHRASE='...'   # 创建 API Key 时自行设置的第三项，不是登录密码
export GATE_API_KEY='...'
export GATE_API_SECRET='...'
```

如已有本地未跟踪的 `.env`（`.gitignore` 已忽略 `.env` / `.env.*`），可手动 `set -a; . ./.env; set +a` 后运行；本模块自身不读文件。**不要只配置一部分后把值贴出来排查**，也不要提交 `.env`。

## 运行与退出码

在仓库父目录运行：

```bash
python3 -m btc_event_bot.exchange_check              # 可读中文文本
python3 -m btc_event_bot.exchange_check --json       # 结构化 JSON
python3 -m btc_event_bot.exchange_check --public-only  # 不读私有凭据，只测公共接口
python3 -m btc_event_bot.exchange_check --timeout 10 # 单请求超时秒数，默认 8
```

| 退出码 | 含义 |
| --- | --- |
| `0` | 公共检查全部通过，且所有私有检查都实际执行并通过（`--public-only` 时：公共全部通过） |
| `1` | 任一公共检查失败，或任一已发起请求的私有检查失败（鉴权、IP 白名单、限频、网络、超时、上游异常、响应异常等） |
| `2` | 没有失败，但有私有检查未验证：未配置（`not_configured`）、凭据不完整（`credentials_incomplete`）或缺少 Passphrase（`missing_passphrase`）。**这不是鉴权失败** |

只配置一家时，另一家未配置仍会得到退出码 `2`；补齐双方凭据并验证通过后才为 `0`。截至 2026-12-24 的实测：只跑 `--public-only` 为 `0`；在 OKX 有 Key+Secret、Gate 有 Key+Secret 的实际环境变量下，OKX 因缺 Passphrase 未发起请求，Gate 因当前出口 IP 不在白名单返回 403，所以整体为 `1`。若 Gate 的 Secret 也未配置，则整体为 `2`。

## JSON 结构

`run_checks()` 返回可 JSON 序列化的 dict；顶层有 `ok`、`status`（`ok` / `incomplete` / `failed`）、`exit_code`、`mode`、`public_ok`、`private_ok`、`generated_at`、`duration_ms`、`summary`、`checks`。`checks` 固定含 `okx_public`、`gate_public`、`okx_private`、`gate_private`（`--public-only` 时仅前两项）。

每项检查含 `status`、`ok`、`message`、`remedy`、`attempted`、`http_status`、`checked_at`、`duration_ms`；私有项另有 `configured`，失败时可能有 `code`（OKX）、`label`/`ip`（Gate）、`detail` 或 `warnings`。`summary.issues` 只列非 `ok` 项，`summary.missing_credentials` 列出缺失的环境变量名。

主要 `status`：`ok`、`not_configured`、`credentials_incomplete`、`missing_passphrase`、`auth_failed`、`ip_not_whitelisted`、`cloudflare_1010`、`blocked`、`rate_limited`、`timeout`、`network_error`、`upstream_error`、`request_failed`、`invalid_response`、`internal_error`。单家失败不会阻止另一家检查，异常不会带出响应体或请求头。

## 本次已知问题与处理

- **OKX Cloudflare `error code: 1010`**：Python 默认 User-Agent 会被 OKX 的 Cloudflare 以 HTTP 403 `error code: 1010` 拦截，**与密钥无关**。本模块所有请求都带正常浏览器 User-Agent；`cloudflare_1010` 时请检查代理/出口网络，而不是反复换 Key。
- **OKX `50105 Request header OK-ACCESS-PASSPHRASE incorrect`**：在浏览器 UA 下，本次实测只给了 API Key 与 Secret，缺少 OKX 要求的第三项 **Passphrase**。Passphrase 是创建 API Key 时自行设置的，不能由 Key/Secret 推导，也不是登录密码或资金密码。未提供 `OKX_API_PASSPHRASE` 时模块直接报 `missing_passphrase` 且**不发起私有请求**；填错时返回 `auth_failed`、`code: 50105`。处理：到 OKX 后台查看该只读 Key 的 Passphrase，或新建仅读取权限的 Key；忘记则只能重建。**不要猜测或暴力尝试**。
- **Gate `403 Request IP not in whitelist`**：本次实测返回 `Request IP not in whitelist: 172.96.160.165`（示例，实际 IP 可能随网络/代理变化；代码未写死）。模块会从错误中提取 IP 到 `ip` 字段，并提示到 **Gate 后台 → API 管理 → 编辑该 API Key → 把当前出口 IP 加入白名单**后重试；出口 IP 变化后需重新添加，不要把密钥发给他人。
- **Gate 凭据不完整（例如只配置 API Key、缺 Secret）**：APIv4 的 Secret 通常只在创建时显示一次，无法从后台重新查看。模块报 `credentials_incomplete` 并指出缺少 `GATE_API_SECRET`，不发起请求；请到 Gate 后台重建仅读取权限的 APIv4 Key 并保存 Secret。有 Secret 但 IP 未放行时返回的是 `ip_not_whitelisted`（退出码 `1`），不是凭据缺失。

## 安全建议与验证

- 只读诊断只需**只读权限**：OKX 不要勾选交易/提币，Gate 只勾读取；如 Key 带 `withdraw` 权限，结果会给出 `withdrawal_enabled: true` 与提示，建议关闭或更换。若曾泄露，直接到交易所删除并重建 Key。
- 只读检查通过只证明“此刻能读取账户配置/现货账户”，不代表有交易权限，也不验证下单能力；Gate 白名单和出口 IP 绑定可能随网络变化。
- 公共接口无需密钥。2026-12-24 实测 `--public-only` 通过（OKX/Gate 均 HTTP 200，退出码 `0`）。同日只读诊断用环境变量复核：OKX 缺 Passphrase 未发起私有请求，Gate 的只读账户请求被 IP 白名单拒绝；输出不含密钥或签名。
- 测试不联网、不用真实凭据，全部使用 mock `urlopen` 与哨兵值：

```bash
python3 -m unittest btc_event_bot.test_exchange_check
```

签名实现：OKX 为 `base64(HMAC-SHA256(secret, timestamp + "GET" + requestPath + body))`，头部 `OK-ACCESS-*` 与 ISO8601 UTC 毫秒时间戳；Gate 为 `hex(HMAC-SHA512(secret, "GET\nURL\nQUERY\nSHA512(body)\nTimestamp"))`。请求均为 GET，签名函数不含 HTTP method/body 参数，避免误用为写接口。
