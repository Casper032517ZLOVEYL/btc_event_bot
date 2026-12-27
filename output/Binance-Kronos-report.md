# Kronos 接入与研究结论

2026-12-27，北京时间。上游：[shiyu-coder/Kronos](https://github.com/shiyu-coder/Kronos)（MIT，提交 `67b630e6`）。

## 结论

**零样本 Kronos-small 没有通过预注册方向门槛，不进入 live 概率筛选或入场。** 已接入为独立研究影子，Web 与 iPhone 可见；V22 继续负责模拟入场，V23 继续仅诊断，旧账本和风控不变。

| 期间 | n | Kronos 命中 | 冻结基线命中 | Kronos Brier | 基线 Brier | Δacc（日块 95%） | ΔBrier（日块 95%） |
|---|---:|---:|---:|---:|---:|---|---|
| 开发 2026-12-01..24 | 377 | 50.93% | 49.87% | 0.3506 | 0.2490 | +1.06pp [−3.43, +5.84] | +0.1016 [+0.0703, +0.1335] |
| 最终未见 2026-10-01..11-30 | 961 | 49.74% | 49.32% | 0.3602 | 0.2506 | +0.42pp [−3.95, +4.90] | +0.1096 [+0.0879, +0.1309] |

- 命中率相对冻结 `spot-index-20261201` 基线只有 +0.4～+1.1pp，两个期间日块 95% 区间均跨 0，不能认为有方向优势。
- 概率 Brier 显著更差（约 0.35～0.36 对 0.25）；5 条采样路径的比例过于极端/自信，不能直接当概率用。
- 30 分钟极值子集也没有优势：最终未见 Kronos 50.42% vs 基线 53.39%（n=236）；开发 49.23% vs 53.85%（n=65）。
- 完整协议：[Binance-Kronos-protocol.md](Binance-Kronos-protocol.md)；指标与抽样：[Binance-Kronos-study.json](Binance-Kronos-study.json) / [study.md](Binance-Kronos-study.md)。

## 已完成的接入

1. **推理代码与权重**：Kronos 推理类 vendored 到 `btc_event_bot/kronos_model/`（含 MIT LICENSE；仅推理，不改上游模型逻辑）；`Kronos-small` 与 `Kronos-Tokenizer-base` 权重下载到 `~/Library/Application Support/BTCSignal/models/`，不提交仓库。依赖见 `requirements-kronos.txt`（需 `einops==0.8.1`）。
2. **离线验证**：`validate_binance_kronos.py` 从已校验的 2026-06..12-25 现货/指数分钟档案构造 512 根已收盘现货 1m 输入，预测 11 根未来 1m 最终收盘方向；5 个独立采样路径；900 秒整分钟子集、避开美股开盘；对比冻结基线并做日块 bootstrap。2026-10-01..11-30 在协议锁定后才读取。
3. **实时研究影子**：`binance_kronos_shadow.py` 每个 10 分钟整点前用 Binance 公共 1m 现货线（`data-api.binance.vision`）形成 512 根输入，在 MPS 上运行 Kronos-small，记录 5 条采样路径的方向概率、预测收盘/收益、推理耗时与结果；结果从现有指数 `rounds` 账本核对。单独数据库 `~/Library/Application Support/BTCSignal/data/btc-index.kronos.sqlite3`；不写 live 入场、提醒、暂停、V21/V23 或旧账本。
4. **监控台/iPhone**：事件信号页新增「Kronos 方向研究 · 影子中」卡片，显示 0/200 进度、命中率/Brier、最新预测（方向、概率、预测收益、实际/待到期、推理耗时）与模型/设备状态；`sequence` 接口在 `/api/gate/walk-forward` 和 `/api/binance/contracts` 的 `kronos_shadow` 字段返回。iPhone 2.5（build 18）增加对应卡片。未达 200 个已判定预测或命中率不足前不自动放行；即使达到也仅研究。
5. **启动与核对**：dashboard 的 `binance-kronos-shadow` 线程首次加载模型约 2 秒；实测 2026-12-27 17:40 北京产生首条预测（5 条采样，p=0.60，推理 2.09s），17:50 通过 `rounds` 核对为命中（实际 up，hit=1，Brier 0.16），17:50 产生第二条预测（p=0.60，推理 1.58s）；运行状态 `release=false`、`shadow_only=true`。

## 口径差异与限制

- 历史验证用 900 秒整分钟子集（每 6 个取 1）避开美股开盘；实时影子按 10 分钟整点（每 10 分钟一个）运行，且不排除美股开盘，因此影子样本与历史验证网格不完全相同，影子只作前瞻研究，不直接替代预注册结论。
- 零样本、未微调；样本为 377/961，单日块 bootstrap 区间约 ±4～6pp；未测试 Kronos-base/large 或微调版本。
- 5 条采样概率只能取 0、0.2、0.4、0.6、0.8、1，且 Brier 明显差于基线；当前结果不支持把 Kronos 概率当校准概率使用。
- 首轮 `Binance-Kronos-study.json` 的 `high_confidence` 使用 0.6/0.4 阈值，在 5 样本下等价于全部样本，不能作为高置信度证据；脚本已改为 0.8/0.2 供后续运行，本报告结论未使用该字段。
- 无历史盘口/深度/新闻/资金费/真实成交；历史模拟不构成收益承诺。
- 2026-10..11 是相对 Kronos 评估的最终未见段，但 V23 已将其用于策略回放；全网数据均已见，不能宣称对整个人类历史未见。

## 后续可做（未执行）

- 在 BTC 1m 数据上对 Kronos 做小规模微调（需要额外算力与独立时间切分），或把 Kronos 仅作为波动/区间特征而非方向概率。
- 先让研究影子累计至少 200 个已判定预测，观察实时命中率与 Brier；任何进入 live 的改动仍需独立预注册、完整风控保持和回退路径。
