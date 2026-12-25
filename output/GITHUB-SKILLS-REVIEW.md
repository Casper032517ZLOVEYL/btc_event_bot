# GitHub Agent Skills 调研与策略更新（2026-12-25）

> 目标：为“低频、低成本、可验证”的下一版策略补充研究技能；不把 skill 文本当 alpha，不因星数直接上策略。
> 现有 12 个 skills 保留；新增 9 个已复制到 [.agents/skills](../.agents/skills/)，来源与许可证见 [SOURCES.md](../.agents/skills/SOURCES.md)。

## 1. 搜索到的相关 skills 仓库

星数为 2026-12-25 GitHub 搜索页的近似值；许可证以仓库根目录为准。

| 仓库 | 星数（约） | 许可证 | 定位 | 采用情况 |
|---|---:|---|---|---|
| [Jakeschincariol/day-trader-skill](https://github.com/Jakeschincariol/day-trader-skill) | 13.3k | MIT | 11 个日内交易 skills；免费美股公共数据（Yahoo、SEC、House Clerk），无 API key | **不安装**：美股日内，非加密永续；方法和数据都不匹配 |
| [tradermonty/claude-trading-skills](https://github.com/tradermonty/claude-trading-skills) | 11.3k | MIT | 个人投资/美股 swing + 量化研究流程；edge 管线、回测审计、regime、数据质量 | **选 1 个**：`crypto-regime-analyzer`（加密 regime，暂无本地快照） |
| [agiprolabs/claude-trading-skills](https://github.com/agiprolabs/claude-trading-skills) | 656 | MIT | 68 个 Crypto/DeFi/量化 skills；技术、统计、回测、组合风险 | **选 5 个**：`cointegration-analysis`、`mean-reversion`、`regime-detection`、`feature-engineering`、`strategy-framework` |
| [brainbytes-dev/everything-claude-trading](https://github.com/brainbytes-dev/everything-claude-trading) | 428 | MIT | 82 个交易/量化 skills + agents；覆盖 carry、相对价值、加密衍生品 | **选 3 个**：`crypto-derivatives`、`carry-strategies`、`relative-value`（文档型） |
| [MobiusQuant/OpenMobius-skill](https://github.com/MobiusQuant/OpenMobius-skill) | 757 | Apache-2.0 | ICT/SMC 知识库（BOS/CHoCH、FVG、order block） | 先不安装：知识库很大；无本市场验证；仅作为结构特征候选 |
| [Senpi-ai/senpi-skills](https://github.com/Senpi-ai/senpi-skills) | 154 | MIT | 147 个 Hyperliquid 策略模板 + 142 个 skill | **不安装**：依赖 Hyperliquid 的 OI/leaderboard/实时盘口，当前 OKX 缓存不可复现 |
| [ALAGENT-HKU/x2strategy](https://github.com/ALAGENT-HKU/x2strategy) | 288 | 未声明 | 从论文提取策略规格 | 先不使用：许可证未明确；不能直接复制 |
| [Carm1ne6/quant-strategies](https://github.com/Carm1ne6/quant-strategies) | 477 | MIT | 14 个基金公开策略（AQR trend/carry/BAB、WorldQuant 101、Turtle 等） | 作为 idea 目录；**未安装**（多数需要更长/跨市场数据） |
| [LLMQuant/awesome-trading-agents](https://github.com/LLMQuant/awesome-trading-agents) | 1.1k | CC0-1.0 | LLM 交易 agent/MCP/skill 索引 | 仅索引用，不作为策略依据 |

## 2. 已安装的新 skills（共 9 个）

来源：`agiprolabs/claude-trading-skills@981e1d7`、`brainbytes-dev/everything-claude-trading@9a8fcfc`、`tradermonty/claude-trading-skills@3c75788`，均为 MIT；许可证副本在 `.agents/skills/`。

| 新 skill | 用途 | 对我们缺口的补充 |
|---|---|---|
| `cointegration-analysis` | Engle-Granger/Johansen、滚动稳定性 | 市场中性配对候选 |
| `mean-reversion` | ADF、Hurst、半衰期、OU、z-score | 判断均值回归是否有依据 |
| `regime-detection` | ATR 分位、ADX、波动/趋势四象限 | 避免在错误 regime 使用趋势/回归 |
| `feature-engineering` | 特征构造与筛选方法 | 后续预测模型的特征纪律 |
| `strategy-framework` | 策略假设、规则、风控结构 | 新策略研究模板 |
| `crypto-derivatives` | 永续资金费、basis、资金费套利机制 | 理解可用的 carry 与真实对冲要求 |
| `carry-strategies` | 跨资产 carry 概念与尾部风险 | 判断 carry 是否适合 1,000 USDT |
| `relative-value` | 相对价值、收敛与对冲 | 配对/市场中性框架 |
| `crypto-regime-analyzer` | 免费 CoinGecko/Binance 数据的 0–100 regime 分 | 作为可选外部上下文；**需要网络**，不接入实时服务 |

**使用边界**：`.agents/skills` 仅作为 Codex/Agent 的研究参考；行情服务不会执行它们，也不会自动下单。带 scripts 的 skills 未对线上数据库或密钥运行。

## 3. 用新 skills 做的首次可行性筛查（只读、非预注册）

在写 V19 之前，先用现有 12 个加密永续 4h/1h+funding 缓存做粗略只读筛查，避免把 skill 文字直接变成策略：

- **4h 固定主流配对均值回归**（ETH/BTC、SOL/BTC、SOL/ETH、BNB/BTC、ETH/BNB、SOL/BNB；滚动 30d beta，z 入场 2、退出 0.5、最多 48h）：
  - 1× 成本：dev 37 笔合计 **-13.69%**，val 41 笔 **-24.44%**；
  - 2× 成本：dev **-31.45%**，val **-44.12%**。
- **周频资金费 carry**（12 标的按过去 7d 资金费排序，多低费/空高费，1× gross，周频换仓）：
  - k=3：1× 合计 **-7.87%**（12 周），2× **-10.75%**；
  - k=4：1× **-4.79%**，2× **-7.67%**。

结论：**这两类新方向在本数据上没有表现出正期望，不能作为 V19 候选上线。** 这是一次快速筛查（有实现简化，不是正式预注册回测），只用于拒绝，不能用来证明未来一定无效；若以后重新研究，必须重新写清规则并在独立数据上验证。更重要的是，真正的 spot+perp 资金费套利需要现货腿/借币成本，我们当前没有现货成交数据，不能把 perp-only 结果冒充市场中性 carry。

## 4. 对当前策略的实际更新

1. **主策略不换、继续观察模式**：V18 三候选全部失败；新 skill 筛查也未找到能替换的策略。观察账本继续只采集、不自动开仓。
2. **研究流程升级**：以后候选必须先从 `trade-thesis-challenger`、`cointegration-analysis`/`regime-detection` 这类 skill 形成明确假设，再经过 `walk-forward-cv`、`backtest-overfitting`、`cost-model`、`stress-test`；不允许“先跑结果、再找解释”。
3. **暂不做的方向**：
   - 纯技术指标/日内信号（当前没有证据；day-trader-skill 是美股日内）；
   - 高杠杆、网格、DCA、马丁；
   - perp-only 伪 carry（没有 spot 腿，不叫 basis 套利）；
   - Hyperliquid OI/leaderboard 类模板（数据不可复现）。
4. **下一个可接受的研究门槛**：若没有新的可解释假设，就不再写新策略；若写，必须先有单独的预注册文档，且先过 dev/val 两段、2×成本、300 笔、分块稳定性、bootstrap/DSR，再考虑影子。

## 5. 复现与文件

- 新 skills 与许可证：`.agents/skills/`；来源表：[SOURCES.md](../.agents/skills/SOURCES.md)
- V18 结果：[OKX-V18-report.md](OKX-V18-report.md)
- Gate shadow 复核：[GATE-MT-SHADOW-2026-12-25.md](GATE-MT-SHADOW-2026-12-25.md)
- V17 资金费勘误：[OKX-V17-FUNDING-ERRATUM.md](OKX-V17-FUNDING-ERRATUM.md)

快速筛查的数值来自临时只读脚本，未写入线上数据库；不构成 V19 回测记录。
