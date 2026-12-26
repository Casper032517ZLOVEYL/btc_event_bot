# 事件合约信号台 · 币安 10 分钟 / Gate 5 分钟

[网页控制台](dashboard_ui/) · [iOS 工程](ios/BTCSignal.xcodeproj/) · [研究技能](.agents/skills/) · [研究报告](output/)

**当前产品只保留事件合约。** OKX 永续、OKX 模拟钱包、旧监控看板及对应导航/接口已从当前网页、iPhone App 与信号台中移除；历史 OKX 研究报告和原始归档保留在 `output/`，仅供追溯，不再有产品入口。当前页面、App 底部 dock 与本地服务只围绕以下三类事件合约内容：

- **信号**：币安 BTCUSDT 10 分钟波浪/逐笔模拟；Gate BTC 5 分钟 TWAP；币安每日精选模型
- **Gate 命中率**：Gate 逐样本命中率、影子前瞻进度与宏观对照
- **复盘**：币安 10 分钟逐轮复盘、币安波浪前瞻验证、Gate 研究自检

项目不读取私钥、不修改钱包、不真实下单；所有方向、命中率和收益都是指数研究/影子记录。

## 从 GitHub 启动

在包含 `btc_event_bot` 文件夹的父目录运行：

```bash
git clone https://github.com/Casper032517ZLOVEYL/btc_event_bot.git
python3 -m pip install -r btc_event_bot/requirements.txt
python3 -m btc_event_bot dashboard
```

网页地址：`http://127.0.0.1:18765`。当前 Mac 上由 launchd 服务 `local.btc-event-bot.dashboard` 常驻。默认打开「事件信号」；顶部导航为 **事件信号 / Gate 命中率 / 复盘**。

默认将行情和影子记录写到本地 `btc_event_bot/data/`。本机使用 `~/Library/Application Support/BTCSignal/data/` 下的数据库和归档；`~/Library/Application Support/BTCSignal/data/project` 标记对应项目的绝对路径。显式指定的数据库路径优先。公开行情采集不需要交易所 API 密钥。

## 网页监控台

当前 `dashboard_ui/index.html` 只有三个事件合约视图：

| 视图 | 内容 |
|---|---|
| `#signals` 事件信号 | 币安波浪 BTC 10 分钟、逐笔模拟记录、币安每日精选模型、Gate BTC 5 分钟 TWAP |
| `#gate` Gate 命中率 | Gate market_twap 影子进度、Gate 逐样本命中率、宏观事件对照 |
| `#review` 复盘 | 币安事件合约逐轮复盘、波浪前瞻验证、Gate 研究自检 |

旧的 `#board`、`#swaps`、`#trial` 及 `swaps.js` 已移除。Web 端的静态资源、API 和启动线程也同步收窄到事件合约相关组件。

## iPhone 信号台

在 Xcode 打开 [BTCSignal.xcodeproj](ios/BTCSignal.xcodeproj)，选择 `BTCSignal` 和 iPhone。真机运行需在 Signing & Capabilities 选择开发团队。设备版本当前为 **1.6（build 7）**。

Mac 运行信号台后，在工作区根目录启动手机接口：

```bash
python3 -m btc_event_bot.mobile_bridge --bind "$(ipconfig getifaddr en0)"
```

让 iPhone 与 Mac 连接同一 Wi-Fi，在 App 的「设置」输入终端显示的地址和本机 `~/Library/Application Support/BTCSignal/mobile-token` 中的配对码，并允许本地网络访问。

**底部 dock 只保留事件信号的三个模块：**

- **信号**：币安波浪、最近模拟记录、币安每日精选、Gate TWAP
- **Gate 命中率**：Gate 逐样本命中率与验证
- **复盘**：币安波浪前瞻、Gate 研究自检、宏观事件对照

App 默认打开「信号」，不再显示「监控看板 / OKX 永续 / OKX 模拟钱包」。**1.5（build 6）** 起，在“逐笔模拟 · 持有 10 分钟”下一次入场已有方向预览时，会在入场前 60 秒发送本地通知（无预览不提醒）；**1.6（build 7）** 起 dock 改为上述三模块。设置支持深色、浅色、跟随系统及简体中文、英语、日语、韩语。

设备构建：

```bash
cd btc_event_bot
xcodebuild -project ios/BTCSignal.xcodeproj -scheme BTCSignal -configuration Release \
  -destination 'platform=iOS,id=00008150-001C54593A38C01C' \
  -derivedDataPath /tmp/btcsignal-device -allowProvisioningUpdates build
```

## 币安 BTCUSDT 10 分钟事件合约

使用币安公开现货 1 分钟 K 线、主动成交额、前 20 档深度，以及 BTC 指数价格。每 10 分钟按 UTC 切分；在 `:00`、`:03:30`、`:07:00` 三个窗口入场，每笔独立持有 600 秒。开盘前 6 秒内取同步快照并锁定，开盘后不跟随盘中变化。历史归档用分钟开盘指数；迟到不补写，平局、边界缺失、无方向轮次不计命中率。

- **波浪结构**：已收盘 1 分钟收盘价做 ZigZag，反向运动至少 1.5 倍 ATR 且达到价格的 0.04% 才确认拐点；检查二浪、四浪和五浪延伸。
- **方向**：只研究 2、4、A、C 调整浪；波浪、EMA 差、EWO、双 RSI 差、MACD 柱、近十分钟主动净额、买卖量差、K 线实体至少 6 项同向，且 RSI 差与调整方向一致；波幅比 0.6–2。随后必须通过价位门。
- **价位门（2026-12-26）**：近 30 分钟现货高低区间底部 **≤20%** 才允许做多，顶部 **≥80%** 才允许做空；中间位置不发布新模拟入场（显示“未到区间极值”）。波浪、投票、指数、动量候选都要过这一道门。
- **暂停**：纽约时间周一至周五 09:20–09:50，RSS 新闻失联或重要新闻后 30 分钟，连续三次失误后 30 分钟冷却。

历史粗测（2026-12-26，指数归档 + 公开现货 1 分钟线，深度票按中性处理）：完整规则在 10-15 至 11-24 为 48.1%（16,637 个窗口），11-24 至 12-25 为 48.0%（12,868 个）；加入价位门后近两段分别 58.4%（185 个过滤样本）和 58.0%（81 个），更早 09-01 至 10-15 为 48.4%（219 个）。样本少且不稳健，不能把近期提升当成未来保证；按赢时净付 80% 估算，保本命中率是 55.56%。

API：`GET /api/gate/walk-forward` 的 `binance_wave`；`GET /api/binance/contracts?minutes=1|3|5|15`；SSE：`/api/gate/walk-forward/stream`。数据表在 `~/Library/Application Support/BTCSignal/data/btc-index.binance-contracts.sqlite3` 的 `rounds`、`wave_calls`、`interval_calls` 等。旧规则样本归档为 `btc-index.binance-contracts.sqlite3.pre-location-20261226`。

## Gate BTC 5 分钟 TWAP

Gate 面板只做事件合约方向研究：Gate 官方结果用于复核，`market_twap` 是影子模型；Gate 相关采集、命中率、影子进度和宏观对照仍在运行，但钱包类模拟已退出当前产品。`walk_state` 仅返回 `gate_twap`、`binance`、`binance_wave`、`macro`、`refresh_seconds` 与 `updated_at`；旧的 `swaps`、`trial`、`hourly` 字段不再提供。

## 测试

```bash
cd /Users/mac/Documents/deepseek-harness/default-workspace
PYTHONPATH="/Users/mac/Documents/ChatGPT/github/tmp/v7-libs:$HOME/Library/Application Support/BTCSignal/v3-libs" \
  python3 -m unittest discover -s btc_event_bot -t .
```

全量 Python 测试当前为 476 项。iOS 使用上面的 `xcodebuild` 验证。历史 OKX 研究代码/报告仍在仓库用于审计，但不再由当前信号台启动或由网页/App 展示。
