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
| `#signals` 事件信号 | 币安 BTC 10 分钟每轮预测与模拟入场、币安每日精选模型、Gate BTC 5 分钟 TWAP。币安快捷栏提供波浪、预测、入场、提醒和规则。 |
| `#gate` Gate 命中率 | Gate market_twap 影子进度、Gate 逐样本命中率、宏观事件对照 |
| `#review` 复盘 | 币安事件合约逐轮复盘、波浪前瞻验证、Gate 研究自检 |

旧的 `#board`、`#swaps`、`#trial` 及 `swaps.js` 已移除。Web 端的静态资源、API 和启动线程也同步收窄到事件合约相关组件。

## iPhone 信号台

在 Xcode 打开 [BTCSignal.xcodeproj](ios/BTCSignal.xcodeproj)，选择 `BTCSignal` 和 iPhone。真机运行需在 Signing & Capabilities 选择开发团队。设备版本当前为 **2.6（build 19）**。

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

网页与 iPhone 同时展示两张独立表。「符合入场条件」仅显示经过到点复核并锁定首秒指数的模拟入场。「每轮预测」显示所有实际记录的普通预测。两表各自计算命中率，分开展开和收起。网页快捷栏可直接跳到「入场」或「预测」。按北京时间每小时的 00 分、07 分 30 秒、15 分、22 分 30 秒、30 分、37 分 30 秒、45 分、52 分 30 秒检查，不满足条件的时点直接跳过。每笔独立观察 600 秒。同向入场可以重叠 150 秒，前一笔尚未到期时跳过反向入场。北京时间每天最多 25 笔。

- 采用近 30 分钟已收盘现货价格区间。底部 10% 允许看涨，顶部 10% 允许看跌。依次尝试波浪确认、指标投票、指数模型和动量。
- 提前 60 秒初筛，通过后才提醒。到点前 6 秒内复核方向并取最新有效快照。方向改变、行情失效、进入避让期或缺少首秒指数时不记入场。累计命中率含历史规则的模拟入场，平局、未到期和缺结算不计分。
- Mac 提醒由信号台后台发送，可在事件信号页开启。Mac 需保持唤醒、行情在线且允许通知。重启和睡眠恢复后不补发。
- iPhone 需打开 App 并完成配对，在「设置 → 币安 BTC · 每轮预测」启停提醒。App 进入前台时移除旧的定时提醒，前台刷新收到有效预览后每个时点最多提醒一次。没有配置远程推送，锁屏或后台时请使用 Mac 提醒。实际到达时间受网络、设备时钟和通知权限影响。

设备构建：

```bash
cd btc_event_bot
xcodebuild -project ios/BTCSignal.xcodeproj -scheme BTCSignal -configuration Release \
  -destination 'platform=iOS,id=00008150-001C54593A38C01C' \
  -derivedDataPath /tmp/btcsignal-device -allowProvisioningUpdates build
```

## 现货图表技术指标

Web「币安现货」与 iPhone 波浪卡片的现货图都支持一键切换技术指标：**EMA 7 / EMA 25 / EMA 99**、**布林带 BOLL(20,2)**、**KDJ(9,3,3) 副图**。默认显示三条 EMA 与 KDJ 副图，BOLL 默认关闭；点击图表上方各指标 chip 可分别开关，关闭 KDJ 后画布会自动收起副图。Web 端保留成交量与 EWO 5/35 附图，并在图例中显示当前所选 K 线的 EMA、BOLL 上中下轨与 K/D/J 数值；iPhone 端同样使用服务器返回的 120 根已收盘 K 线计算，EMA99 有足够预热数据。手机版本为 **2.4（build 17）**。

## 币安 BTCUSDT 10 分钟事件合约

使用币安公开现货 1 分钟 K 线、主动成交额、前 20 档深度，以及 BTC 指数价格。后台研究样本按 UTC 每 10 分钟的开盘、+3 分 30 秒、+7 分钟三个时点分别预测后续 600 秒的方向。模拟入场采用独立的 450 秒间隔。开盘前 6 秒内取同步快照并锁定，开盘后不跟随盘中变化。历史归档用分钟开盘指数；迟到不补写，平局、边界缺失、无方向轮次不计命中率。

- **波浪结构**：已收盘 1 分钟收盘价做 ZigZag，反向运动至少 1.5 倍 ATR 且达到价格的 0.04% 才确认拐点；检查二浪、四浪和五浪延伸。
- **波浪确认分支**只研究 2、4、A、C 调整浪；波浪、EMA 差、EWO、双 RSI 差、MACD 柱、近十分钟主动净额、买卖量差、K 线实体至少 6 项同向，且 RSI 差与调整方向一致；波幅比 0.6–2。随后必须通过价位门。
- **价位门（2026-12-27）**：近 30 分钟现货高低区间底部 **≤10%** 才允许做多，顶部 **≥90%** 才允许做空；中间位置不发布新模拟入场。波浪、投票、指数、动量候选都要过这一道门。绝对最高/最低 tick 太罕见，因此“最高/最低点”按 30 分钟区间最高/最低 10% 尾区执行。
- **暂停**：纽约时间周一至周五 09:20–09:50，RSS 新闻失联或重要新闻后 30 分钟，独立波浪复盘连续三次失误后冷却 30 分钟。另对所有币安 10 分钟模拟入场合并计算连续失误。三连错后暂停，后续已收盘分钟必须先回到区间中部，再到任一侧极值区，才能重新参加筛选。平局、未到期、缺结算和普通预测不影响计数。暂停期间重启或重叠持仓命中不会解除暂停。

### 币安极值反转与校准

- 以已收盘的分钟线计算 EMA(7/25)、BOLL(20,2)、KDJ(9,3,3)、MACD(12,26,9)、成交额和主动买卖差。区间宽度、15 分钟方向效率与 EMA 识别单边涨跌、宽幅震荡、窄幅横盘。横盘不开新仓。极值后的价格、量能、订单流及动量需确认，逆单边趋势时要求三个动量项都转向。实时前 20 档买卖深度必须支持方向。
- 预览按行情、方向、反转条件满足数分组。至少 20 个已判定样本，使用 `(命中+10)/(样本+20)` 向 50% 收缩。**2026-12-27 起 live 改用 V22 规则：取消加速条件，先验每季初用过去 365 天重估、季内冻结，按 `p ≥ 0.56` 放行**（`p=0.56` 略低于含成本保本线 56.111%，是冻结协议内的有意选择）。假设赢时净付 80%，每次另预留本金的 1% 作为成本；未接入真实兑付报价。初筛冻结估计，到点复核价格、订单流、动量、深度和风险。独立研究预测不受此筛选限制。
- 历史先验覆盖 2025-10-01 至 2026-12-26 UTC 的 10,019 条已到期极值标签，包含规则拒绝的极值；`binance_reversal.json` 保存带时间戳的 `rows`。live 按当前季度起点取此前 365 天窗口（当前 2026Q4 为 2025-10-01 至 2026-10-01 UTC，2027Q1 起自动换窗），并合并 `interval_reversals` 中 900 秒整分钟、非美股开盘窗口的新标签。至少 30 分钟前已到期的标签才可用。只使用整分钟的精确 600 秒指数结果，未虚构半分钟价格、盘口或新闻；2026-12-26 的现货与指数日档已核验，新增 16 条。12-27 00:00 UTC 起使用本地实时采样。
- 本轮先验可用 `python3 -m btc_event_bot.build_binance_v22_calibration` 从 `~/Library/Application Support/BTCSignal/data/binance-v22-live-20261227` 重建（2025-10 至 2026-05 月档为 2026-12-27 下载校验，其余复用 `binance-direction-20261226`）。旧版累计先验脚本 `validate_binance_reversal` 仍保留，但 live 已不再使用其输出。

### V23 反转与校准研究（2026-12-27）

[事前约定](output/Binance-V23-protocol.md) · [研究报告](output/Binance-V23-report.md) · [逐季结果](output/Binance-V23-audit.json)

**V23 未通过历史验收。** 2025-01-01 至 2026-12-25 的分钟线回放中，V22 命中 53/100，净值变化 −5.60 个模拟单位。V23 有 257 次技术确认，0 笔入场，无法计算命中率。模拟仍运行 V22。旧验证与近期回放的时间和数据范围不同。

网页与 iPhone 的「符合入场条件」会列出最近 24 小时内已结束的复核时点，起点最早为北京时间 2026-12-27 12:00。展开「V22 概率筛选」可以查看过滤原因。漏采、通过初筛但没有入场、普通预测都不计为模拟交易。行情的指数与现货回调共用提前 60 秒的同一个 3 秒窗口，仅冻结第一份有效快照。

接口 `sequence.v22` 下的 `monitor` 是近期采样与模拟结果，`recent` 是固定历史回放，`research` 仅对新到的实时报价记录概率。对比同一轮、同一采集时间、同一方向且均有概率、具备首秒指数和到期首秒指数的非平局样本。Brier 分数越小表示这批样本的概率预测误差越小。V23 研究记录不产生入场、提醒或自动替换。

### 上下影线入场研究（2026-12-28）

[报告](output/Binance-Wick-report.md) · [冻结协议](output/Binance-Wick-protocol.md) · [结果](output/Binance-Wick-study.json)。**结论：影线不能稳定用于 live 入场，不改 V22/V23 或旧账本。** 测试“长上影线做空 / 长下影线做多”：在 30 分钟区间两端 10% 内，用已收盘 1m 现货 K 线的上/下影线占振幅比例（40%/50%/60%）、影线/ATR、5m 合成影线、15m 合成影线，以及加 V22 过滤；900 秒整分钟网格，2020–2026。

- 纯影线（`W1_50`）466/1474/938/747 笔（2021/2023–24/2025/2026），命中率 54.08%/56.31%/51.92%/52.88%，净收益 −17.06/+5.26/−70.78/−43.47；机会远多于 V22，但亏损总额与回撤远大于 V22，且 2025/2026 为负。
- 2023–24 的“好时段”（如 `W1_60` 58.29%、净 +42.54）在 2021/2025/2026 反向；上影线做空与下影线做多的优势随年份翻转（2021 上影线好、2026 下影线好）。
- `V22+W1_50` 每段只剩 3–7 笔，命中率 66.67%/57.14%/33.33%/28.57%，无稳定改善；`V22+W5_50` 每段 1–4 笔，无统计意义。
- 唯一近期亮点 `W5_50` 2026 年 151 笔 57.62%、净 +4.09，但 2021/2023–24/2025 均亏损，且 2026 损失总额 64.64、回撤 14.37 均高于 V22 同段（20.20、8.08），不通过。
- 结论：影线不适合单独作为入场理由，也不适合硬过滤 V22；若继续做，应作为次级特征与成交量/主动流/盘口/多分钟结构联合建模，或用于否决/止盈止损位置，另立预注册协议。

### Kronos 方向研究影子（2026-12-27）

[报告](output/Binance-Kronos-report.md) · [冻结协议](output/Binance-Kronos-protocol.md) · [离线结果](output/Binance-Kronos-study.json)。零样本 Kronos-small（vendored 推理代码 `kronos_model/`，权重放在 `~/Library/Application Support/BTCSignal/models/`，依赖 `requirements-kronos.txt`）用 512 根已收盘 1m 现货线预测未来 11 根 1m 收盘方向，5 条采样路径。

权重不入库，首次使用可执行：`huggingface-cli download NeoQuasar/Kronos-Tokenizer-base --local-dir "$HOME/Library/Application Support/BTCSignal/models/kronos-tokenizer-base"` 与 `huggingface-cli download NeoQuasar/Kronos-small --local-dir "$HOME/Library/Application Support/BTCSignal/models/kronos-small"`；离线评估：`python3 -m btc_event_bot.validate_binance_kronos`；测试：`python3 -m unittest btc_event_bot.test_binance_kronos`。

**结论：未通过预注册方向门槛，不进入 live。** 开发段 2026-12-01..24（n=377）Kronos 50.93%、冻结 spot+index 基线 49.87%，Δ+1.06pp 95% 区间 [−3.43,+5.84]；最终未见 2026-10-01..11-30（n=961）49.74% vs 49.32%，Δ+0.42pp [−3.95,+4.90]；Brier 0.36 vs 0.25 显著更差。历史验证是 900 秒整分钟子集；实时影子按 10 分钟整点运行，只做研究。

实时影子 `binance_kronos_shadow.py` 每 10 分钟整点在 `data-api.binance.vision` 取 512 根已收盘现货线，在 MPS 上推理并写入独立数据库 `~/Library/Application Support/BTCSignal/data/btc-index.kronos.sqlite3`；结果用现有指数 `rounds` 账本核对，不参与 V22/V23 入场、提醒、暂停或旧账本。事件信号页和 iPhone 新增「Kronos 方向研究 · 影子中」卡片，显示 0/200 样本进度、命中率/Brier、最新预测；接口字段 `kronos_shadow`（手机 `kronosShadow`）。即使累计到 200 个已判定预测也不会自动放行；需另行预注册验证。

### V22 概率筛选（2026-12-27 上线）

[验证报告](output/Binance-V22-report.md) · [冻结协议](output/Binance-V22-protocol.md) · [汇总](output/Binance-V22-summary.json) · [上线记录](output/Binance-V22-live-rollout.md)。V22 在读取 2019 结果前冻结协议：**原反转规则（不要求加速）+ 原 10/20 同组估计 + 365 天滚动（每季初重估、季内冻结）+ p≥0.56**；深度、T−6 复核、冷却、每日上限、反向限制、连错暂停及新闻/美股避让全部保留。

| 期间（结算） | 原版 | V22 | V21 |
|---|---|---|---|
| 2023–2024 主检（指数） | 43 笔 60.47%，净 +3.37，回撤 4.13 | **42 笔 64.29%，净 +6.18，回撤 3.12** | 0 笔 |
| 2021 复核（指数） | 47 笔 59.57%，净 +2.93，回撤 4.92 | **47 笔 59.57%，净 +2.93，回撤 4.92** | 68 笔 55.88%，净 −0.28，回撤 8.39 |
| 2019 未见（现货开盘近似） | 32 笔 59.38%，净 +1.88，损失 13.13，回撤 4.48 | **28 笔 60.71%，净 +2.32，损失 11.11，回撤 4.48** | 37 笔 59.46%，净 +2.23，回撤 4.70 |

三段逐段通过预注册门槛（胜率/净收益不低于原版，损失总额与最大回撤不增加，压力净 >0，至少两个盈利季）；合计入场 117 > V21 105。**口径复核**：上线初版曾按逐入场滚动，事后三段复核未通过（主检 49 笔 57.14%、回撤 6.68），已改为与预注册一致的季度冻结；[季度重放](output/Binance-V22-quarter-replay.md) 复现 42/47/28，[逐入场复核](output/Binance-V22-per-entry-rolling.md) 保留失败记录。**如实限制**：2019 只有现货开盘方向，非指数结算，样本 28 笔偏小；相对原版合计少 5 笔（117 vs 122），机会优势仅在合计口径对 V21 成立；365 天窗口敏感（270/400/500 天开发期更差）；p=0.56 低于保本线；历史只覆盖 900 秒整分钟子集且排除美股开盘，线上 450 秒会重叠 150 秒，深度、T−6、冷却、连错暂停与每日上限需前瞻核对。12-26 的归档缺口已补齐。历史模拟不构成收益承诺。

网页与 iPhone 在「符合入场条件」下展示「V22 概率筛选」：规则、三段历史对照、当前分组先验与样本、归档/实盘标签数及上述限制。接口字段为 `sequence.v22`（手机 `binance_wave.sequence.v22`）；`sequence.strategy` 同时给出当前 `threshold` 与 `window_days`。V21 作为已失败的历史实验保留其独立影子记录，不再决定 live，也不再展示。

**V22 新旧账本拆分（2026-12-28）**：网页和 iPhone 把累计「符合入场条件」账本拆成「V22 新规则账本（2026-12-27 12:00 北京上线后）」与「旧账本（上线前，历史基线）」。接口为 `sequence.v22.entries = {live, legacy, live_from}`，每个账本含 `samples/hits/accuracy/lower/net/loss/drawdown/stress`，按每笔 1 单位、赢 +0.80、输 −1、成本 0.01 计算；旧 50 笔仍保留在总账和旧账本中，不再被当作 V22 成绩。最近 24 小时漏斗由 `sequence.v22.monitor` 给出（`observed/expected/missed/entered/outside/confirmation/calibration/...`）。上线后至 2026-12-28 08:20 北京，V22 新规则入场仍为 0 笔，旧账本 25/50，因此当前应只看旧账本作历史基线，不能用它判断 V22 表现。

### V21 反转验证（历史实验，已被 V22 替换）

[本轮报告](output/Binance-V21-report.md) · [验证约定](output/Binance-V21-protocol.md)。历史主检和独立复核均未通过；2026-12-27 起 live 已由 V22 替换。V21 只保留独立候选记录用于审计，不参与 live 入场或提醒，界面不再展示其卡片。计数只含已到期、非平局的 V21 模拟入场。每轮预测和旧账本单独保留。

V21 用分组之外的合格记录收缩概率，要求主动买卖加速或三个动量指标都反转且收盘方向一致。预检锁定概率，最后 6 秒检查最近三份不同盘口和指数方向。V20 同时改为入场前采集同轮特征，旧的迟到快照标为 `legacy_late`。两者独立计数。前瞻只在首批 200 笔完成时判定一次。历史与前瞻均通过才允许替换模拟策略。接口字段为 `sequence.validation`，手机端为 `binance_wave.sequence.validation`。

在项目的上级目录运行以下命令。使用已下载的月档及各自的校验和，主检、复核各自读取 `spot` 和 `index` 下的 `YYYY-MM.zip` 和 `YYYY-MM.sha`，结果写入临时目录，不覆盖冻结报告或账本。

```bash
cache="$HOME/Library/Application Support/BTCSignal/data/binance-v21-20261227"
checkdir="$(mktemp -d)"
python3 -m btc_event_bot.validate_binance_v21 "$cache" "$checkdir/audit.json"
python3 -m btc_event_bot.validate_binance_v21 "$cache/older" "$checkdir/replication.json" --replication
cmp "$checkdir/audit.json" btc_event_bot/output/Binance-V21-audit.json
cmp "$checkdir/replication.json" btc_event_bot/output/Binance-V21-replication.json
```

### 逐轮预测与筛选模拟

两端各自读取 `sequence.rows` 和 `sequence.predictions.rows`。两表都按每页 10 笔分页，带页码、上一页/下一页和「第 X / Y 页 · 共 N 笔」；不再截断为 100/12 条（当前预测约 360 笔、入场 50 笔）。同一时点出现两个方向也独立保留。`sequence.timeline` 供旧版兼容。普通预测使用 `sequence.predictions` 的累计统计，模拟入场使用 `sequence` 的累计统计。提醒只读取 `sequence.preview` 和对应的 `notice_at`。Gate 和币安每日精选独立统计。

后台的 `sequence.predictions` 保留研究记录，`sequence.rows` 单独保留入场记录。只有两套模型均提前给出明确方向，且首秒指数在 600 秒后有明确涨跌时，才计入 `paired`。这些记录不产生入场提醒。结果只验证指数方向，未使用事件合约实际兑付。

[2026 年 12 月 27 日策略检查](output/Binance-entry-audit-2026-12-27.md)区分了入场间隔、方向来源、冷却与支付率假设。

[验证报告与复现方法](output/Binance-direction-2026-12-26.md)记录了按时序分段的对照结果。旧版价位门粗测将半分钟时点向后取整，和新口径不一致，不能用于评估这一版。

API：`GET /api/gate/walk-forward` 的 `binance_wave`；`GET /api/binance/contracts?minutes=1|3|5|15`；SSE：`/api/gate/walk-forward/stream`。数据表在 `~/Library/Application Support/BTCSignal/data/btc-index.binance-contracts.sqlite3` 的 `rounds`、`wave_calls`、`interval_calls`、`interval_predictions` 等。旧规则样本归档为 `btc-index.binance-contracts.sqlite3.pre-location-20261226`。

## Gate BTC 5 分钟 TWAP

Gate 面板只做事件合约方向研究：Gate 官方结果用于复核，`market_twap` 是影子模型；Gate 相关采集、命中率、影子进度和宏观对照仍在运行，但钱包类模拟已退出当前产品。`walk_state` 仅返回 `gate_twap`、`binance`、`binance_wave`、`macro`、`refresh_seconds` 与 `updated_at`；旧的 `swaps`、`trial`、`hourly` 字段不再提供。

## V20 新信息影子（2026-12-27 启动）

**状态：历史首轮未发现稳定增益；实时严格影子期从 0/200 开始，未改 live 入场。**

- 历史研究（[报告](output/Binance-V20-feature-study.md)）加入：premium 1m 基差、funding proxy、5 分钟 OI/多空比、ETH 1m 跨市场、FRED DXY/SPX/VIX 日线。训练 09-28..11-30，验证 12-01..12-12 与 12-13..12-24；7.5 分钟入场网格只使用可精确对齐的整分钟子集（4/小时），3.5 分钟预测网格用 `{0,420}` 整分钟子集，不取整、不伪造。
- 结果：7.5m 全网格 holdout，冻结 spot+index 50.87%，HGB 仅价格 51.04%，HGB 加 32 个新特征 49.83%；3.5m 全网格 51.25% → 51.13% → 50.64%。30 分钟 10% 极值子集同样没有稳定提升（7.5m：54.70% → 49.17%；3.5m：53.52% → 51.05%）。新特征没有通过“dev/holdout 一致且区间不含 0”的门槛。历史无盘口深度和逐笔大单，暂不能判断这两类信息。
- **实时影子**：`binance_v20_shadow.py` 每 450 秒记录一次检查；采集当前 20 档深度/买卖占比、CVD/短长主动流、aggTrade 大单（≥$50k）净额、ETH 1/5/15 分钟收益、spot-index 价差，以及可得的 funding/basis/OI（本机 fapi 451，资金费/OI/基差用 data.binance.vision 归档，滞后如实标记）。数据写入 `~/Library/Application Support/BTCSignal/data/btc-index.v20.sqlite3`。
- **200 样本门**：只统计 V20Shadow 首次启动后新记录并到期的 actual entries；旧账本 50 笔只显示为基线，不计入。`samples>=200` 且 Wilson 95% 下限 ≥60% 前 `ready=false`，即使达标也 `shadow_only=true`、不自动放行；当前 0/200。
- 事件信号页在币安模块下方显示“V20 新信息影子 · 影子中”卡片；V20 不修改入场、提醒及原账本。影子字段与覆盖状态可在 `/api/gate/walk-forward` 的 `v20_shadow` 查看，数据库路径独立，不参与 live 决策。
- **全检查点研究（2026-12-28）**：200 门只统计新入场，而 V22 上线后入场很少；为尽快判断盘口深度、大单流等新信息是否有用，V20 额外对每 10 分钟整点、有盘口深度且 `capture_source=live` 的**所有检查点**做研究性诊断（不要求是实际入场），用 `rounds` 的指数方向作标签。`v20_shadow.all_checks` 报告已判定/待判定/平局、`pred_side` 基线、`candidate_up`/`model_up` 的 Brier，以及盘口深度（>0.5）、主动净流、大单净流、ETH 收益、CVD、主动流等单变量方向（>0/低于 0.5 看跌）的命中率与 Wilson 95% 下限；零值作为中性剔除，`agg_large_share_5m` 是幅度不是方向，不进入方向诊断。网页 V20 卡片显示已判定/待判定、基线、盘口方向与大单 1m。该口径**不计入 200 门、不进入 live、不改变提醒或风控**；样本少、未做多重比较校正，只用于决定是否值得另立预注册模型，不能据此上线。截至 2026-12-28 08:20 北京约 40 个已判定、3 个待判定；`pred_side` 基线 22/40（55.0%），盘口方向 24/40（60.0%），大单 1m 净流 13/22（59.1%）。

下一步：保留 200 个已判定入场的独立门，同时用全检查点研究积累更快的探索样本；优先验证盘口深度/大单流增量，若仍无稳定增益，不切换模型。历史研究脚本与数据缓存可复现，缓存位于 `~/Library/Application Support/BTCSignal/data/binance-v20-20261227`。

## 测试

```bash
cd /Users/mac/Documents/deepseek-harness/default-workspace
PYTHONPATH="/Users/mac/Documents/ChatGPT/github/tmp/v7-libs:$HOME/Library/Application Support/BTCSignal/v3-libs" \
  python3 -m unittest discover -s btc_event_bot -t .
```

本轮通过 635 项 Python 测试。iOS 使用上面的 `xcodebuild` 验证。历史 OKX 研究代码/报告仍在仓库用于审计，但不再由当前信号台启动或由网页/App 展示。
