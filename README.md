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
| `#signals` 事件信号 | 币安 BTC 10 分钟逐轮预测、同轮对照、筛选模拟记录、币安每日精选模型、Gate BTC 5 分钟 TWAP；**币安事件模块底部固定 dock**：波浪 / 预测 / 入场 / 提醒 / 规则（入场只筛符合入场条件的记录；其他模块不显示此 dock） |
| `#gate` Gate 命中率 | Gate market_twap 影子进度、Gate 逐样本命中率、宏观事件对照 |
| `#review` 复盘 | 币安事件合约逐轮复盘、波浪前瞻验证、Gate 研究自检 |

旧的 `#board`、`#swaps`、`#trial` 及 `swaps.js` 已移除。Web 端的静态资源、API 和启动线程也同步收窄到事件合约相关组件。

## iPhone 信号台

在 Xcode 打开 [BTCSignal.xcodeproj](ios/BTCSignal.xcodeproj)，选择 `BTCSignal` 和 iPhone。真机运行需在 Signing & Capabilities 选择开发团队。设备版本当前为 **2.1（build 12）**。

Mac 运行信号台后，在工作区根目录启动手机接口：

```bash
python3 -m btc_event_bot.mobile_bridge --bind "$(ipconfig getifaddr en0)"
```

让 iPhone 与 Mac 连接同一 Wi-Fi，在 App 的「设置」输入终端显示的地址和本机 `~/Library/Application Support/BTCSignal/mobile-token` 中的配对码，并允许本地网络访问。

**底部 dock 只保留事件信号的三个模块：**

- **信号**：币安波浪、最近模拟记录、币安每日精选、Gate TWAP
- **Gate 命中率**：Gate 逐样本命中率与验证
- **复盘**：币安波浪前瞻、Gate 研究自检、宏观事件对照

App 默认打开「信号」。设置支持深色、浅色、跟随系统及简体中文、英语、日语、韩语。

### 每轮预测、入场筛选与提醒

**预测与模拟入场分开累计。** 每 3.5 分钟记录一次方向预测，持续积累模型样本；**每 7.5 分钟才检查一次模拟入场**，比 10 分钟持有期短 2.5 分钟，因此同向入场可以滚动，但不会每 3.5 分钟就开一笔。7.5 分钟的检查时点落在北京时间每小时的 `:00`、`:07:30`、`:15:00`、`:22:30`、`:30:00`、`:37:30`、`:45:00`、`:52:30`，每小时 8 次。

| 北京时间 | 动作 |
|---|---|
| 17:00:00 | 模拟入场检查（上一笔 16:52:30 的合约仍有效） |
| 17:07:30 | 模拟入场检查（16:52:30 合约已到期） |
| 17:15:00 | 模拟入场检查 |
| 17:22:30 | 模拟入场检查 |
| 每 10 分钟 `:00 / :03:30 / :07:00` | 每轮预测（不改变入场间隔） |

**入场筛选规则：**

- 必须通过原有的波浪/指标/指数/动量方向判断与近 30 分钟极值门（底部 ≤10% 才看涨，顶部 ≥90% 才看跌；即 30 分钟最高/最低 10% 极值区）。
- 入场前 60 秒先冻结一次“入场预览”，入场前 6 秒用最新行情复核；方向不一致、数据缺失或避让期直接跳过，不补录。
- **避免连续追单 / 方向反转**：如果上一笔模拟入场尚未到期（10 分钟持有）而本次方向相反，本次不进场，等下一检查点或上一笔到期后重新评估；同向则允许按 7.5 分钟间隔滚动。
- **每日上限**：按北京时间自然日最多 **25 次**模拟入场；10% 极值门通常把频率压到约 20–25 次/天，若行情清淡不足 25 次也不强行补单、不降低门槛。
- 页面把每轮预测与筛选入场放在同一列表：每行标注 **仅预测** 或 **符合入场条件**；筛选入场行带有入场方向、锁定指数和入场累计命中率。入场预览在 T-60 冻结，最终以 T-6 复核为准。页面同时显示“今日入场 / 25”。

**提醒：**

- **Mac**　在网页「事件信号」的 BTC 栏启停。Mac 服务在每次 7.5 分钟入场检查前 60 秒发系统通知：有冻结预览时写 **“符合入场条件 · 方向 · 时间”**，没有通过时写 **“仅预测 · 未达入场条件 · 时间”**。选项保存在本地数据库，默认关闭；Mac 需保持唤醒。
- **iPhone**　在「设置 → 币安 BTC · 每轮预测」启停；iOS 登记 8 个每小时重复的本地入场检查通知，提前 60 秒提醒，点开进入信号页。由于 iOS 本地通知挂起时无法动态改文案，通知本身是“1 分钟后入场检查”；前台横幅、列表和 Mac 通知会显示本次是 **仅预测** 还是 **符合入场条件**。通知权限、专注模式和声音受系统设置影响。
- **时点和行情**　网页与 App 只使用有效、新鲜的行情；预览不生成订单，也不参与入场命中率。

设备构建：

```bash
cd btc_event_bot
xcodebuild -project ios/BTCSignal.xcodeproj -scheme BTCSignal -configuration Release \
  -destination 'platform=iOS,id=00008150-001C54593A38C01C' \
  -derivedDataPath /tmp/btcsignal-device -allowProvisioningUpdates build
```

## 现货图表技术指标

Web「币安现货」与 iPhone 波浪卡片的现货图都支持一键切换技术指标：**EMA 7 / EMA 25 / EMA 99**、**布林带 BOLL(20,2)**、**KDJ(9,3,3) 副图**。默认显示三条 EMA 与 KDJ 副图，BOLL 默认关闭；点击图表上方各指标 chip 可分别开关，关闭 KDJ 后画布会自动收起副图。Web 端保留成交量与 EWO 5/35 附图，并在图例中显示当前所选 K 线的 EMA、BOLL 上中下轨与 K/D/J 数值；iPhone 端同样使用服务器返回的 120 根已收盘 K 线计算，EMA99 有足够预热数据。手机版本为 **2.1（build 12）**。

## 币安 BTCUSDT 10 分钟事件合约

使用币安公开现货 1 分钟 K 线、主动成交额、前 20 档深度，以及 BTC 指数价格。每 10 分钟按 UTC 切分；每轮在开盘、+3 分 30 秒、+7 分钟三个时点分别预测后续 600 秒的方向。开盘前 6 秒内取同步快照并锁定，开盘后不跟随盘中变化。历史归档用分钟开盘指数；迟到不补写，平局、边界缺失、无方向轮次不计命中率。

- **波浪结构**：已收盘 1 分钟收盘价做 ZigZag，反向运动至少 1.5 倍 ATR 且达到价格的 0.04% 才确认拐点；检查二浪、四浪和五浪延伸。
- **方向**：只研究 2、4、A、C 调整浪；波浪、EMA 差、EWO、双 RSI 差、MACD 柱、近十分钟主动净额、买卖量差、K 线实体至少 6 项同向，且 RSI 差与调整方向一致；波幅比 0.6–2。随后必须通过价位门。
- **价位门（2026-12-27）**：近 30 分钟现货高低区间底部 **≤10%** 才允许做多，顶部 **≥90%** 才允许做空；中间位置不发布新模拟入场。波浪、投票、指数、动量候选都要过这一道门。绝对最高/最低 tick 太罕见，因此“最高/最低点”按 30 分钟区间最高/最低 10% 尾区执行。
- **暂停**：纽约时间周一至周五 09:20–09:50，RSS 新闻失联或重要新闻后 30 分钟，连续三次失误后 30 分钟冷却。

### 逐轮预测与筛选模拟

网页和 iPhone 将两组记录分开。每轮预测用现货与指数联合模型，输入不足时依次尝试原指数模型、原始指标多数、短线动量。无有效方向时留缺。筛选入场仍然使用原有价位门与模拟规则。模型与指标可以指向不同方向。原始指标多数不再因位置过滤显示为平票。每轮预测每 3.5 分钟一次；模拟入场每 7.5 分钟检查一次，上一笔仍有效时反向信号跳过。

`sequence.predictions` 是逐轮锁定的研究记录（3.5 分钟节奏）。`sequence.rows` 只保存通过筛选的模拟入场（7.5 分钟检查节奏）；`sequence.timeline` 把两者合并，带 `entry_status`（`符合入场` / `仅预测`），供网页和 App 直接显示。只有两套模型均提前给出明确方向，且首秒指数在 600 秒后有明确涨跌时，才计入 `paired`。旧时点无法追溯的空缺、区间过滤、行情缺失分列，升级前不补写。结果只验证指数方向，未使用事件合约实际兑付。

[验证报告与复现方法](output/Binance-direction-2026-12-26.md)记录了按时序分段的对照结果。旧版价位门粗测将半分钟时点向后取整，和新口径不一致，不能用于评估这一版。

API：`GET /api/gate/walk-forward` 的 `binance_wave`；`GET /api/binance/contracts?minutes=1|3|5|15`；SSE：`/api/gate/walk-forward/stream`。数据表在 `~/Library/Application Support/BTCSignal/data/btc-index.binance-contracts.sqlite3` 的 `rounds`、`wave_calls`、`interval_calls`、`interval_predictions` 等。旧规则样本归档为 `btc-index.binance-contracts.sqlite3.pre-location-20261226`。

## Gate BTC 5 分钟 TWAP

Gate 面板只做事件合约方向研究：Gate 官方结果用于复核，`market_twap` 是影子模型；Gate 相关采集、命中率、影子进度和宏观对照仍在运行，但钱包类模拟已退出当前产品。`walk_state` 仅返回 `gate_twap`、`binance`、`binance_wave`、`macro`、`refresh_seconds` 与 `updated_at`；旧的 `swaps`、`trial`、`hourly` 字段不再提供。

## 测试

```bash
cd /Users/mac/Documents/deepseek-harness/default-workspace
PYTHONPATH="/Users/mac/Documents/ChatGPT/github/tmp/v7-libs:$HOME/Library/Application Support/BTCSignal/v3-libs" \
  python3 -m unittest discover -s btc_event_bot -t .
```

全量 Python 测试当前为 497 项。iOS 使用上面的 `xcodebuild` 验证。历史 OKX 研究代码/报告仍在仓库用于审计，但不再由当前信号台启动或由网页/App 展示。
