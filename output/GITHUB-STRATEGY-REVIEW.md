# GitHub 高星交易策略调研（2026-12-24）

> 目的：为“低频、低成本、可验证”的下一版策略找可借鉴组件，不照搬现成机器人。
> 星数只是流行度，不是收益证据；本次没有把任何外部策略或参数直接用于实盘/主模拟。

## 0. 结论

- 阅读了 7 个高星项目的策略/研究相关内容（freqtrade、freqtrade-strategies、QuantDinger、Jesse、Qlib、Machine Learning for Trading、smart-money-concepts），并对照了 NautilusTrader、Hummingbot、MLFinLab 的定位。
- **没有发现可以直接复制、且已有独立前瞻证据的加密永续稳定盈利策略。** 多数高星项目的价值在框架、风控、研究方法和示例模板；很多策略参数是 hyperopt 在历史样本上生成的，不能当未来收益。
- 当前最值得借用的不是“某个神奇指标”，而是四类组件：
  1. **低频突破/趋势模板**：QuantDinger 的 Turtle / Donchian 1h 策略（可改写为预注册候选）。
  2. **风险控制原语**：Freqtrade 的 trailing stop、protections、ROI/止损分离（只借鉴机制，不照搬其 hyperopt 参数）。
  3. **严格验证方法**：ML4T 的 DSR / RAS / 成本敏感性、purged walk-forward（避免回测过拟合）。
  4. **少量横截面/微观结构特征**：Qlib Alpha158 的价量因子、smart-money-concepts 的 swing/BOS/FVG 结构特征（只做候选，不宣称有效）。

## 1. 仓库清单与许可证

星数为 2026-12-24 查询到的近似值；许可证以仓库根目录为准，使用前需再次核对。

| 仓库 | 星数（约） | 许可证 | 对本项目有用的部分 | 是否适合直接改主模拟 |
|---|---:|---|---|---|
| [freqtrade/freqtrade](https://github.com/freqtrade/freqtrade) | 46.7k+ | GPL-3.0 | 保护机制、trailing stop、ROI/止损、dry-run；成熟执行框架 | 只借鉴概念；GPL 代码不直接抄入无许可项目 |
| [freqtrade/freqtrade-strategies](https://github.com/freqtrade/freqtrade-strategies) | 5.7k | GPL-3.0 | VolatilitySystem、Supertrend、FAdxSma、TrendFollowing 等示例 | 不作为已验证 alpha；参数很多来自 hyperopt |
| [OpenByteInc/QuantDinger](https://github.com/OpenByteInc/QuantDinger) | 14.6k | Apache-2.0 | 206 个策略模板；Turtle、Donchian、三信号趋势，以及 walk-forward/参数约束/风控逻辑 | 可作候选模板；必须自行做成本/制度/OOS 验证 |
| [jesse-ai/jesse](https://github.com/jesse-ai/jesse) | 8.9k | MIT | 策略/回放框架结构、指标测试方式 | 不直接提供经审计的稳定 alpha |
| [microsoft/qlib](https://github.com/microsoft/qlib) | 50.7k | MIT | Alpha158 价量因子思路、point-in-time/分组回测设计 | 因子很多、数据要求高；只取少量，不做 158 因子扫参 |
| [stefan-jansen/machine-learning-for-trading](https://github.com/stefan-jansen/machine-learning-for-trading) | 22.6k | MIT | 策略模拟、交易成本、DSR、RAS、回测协议和 regime 分析 | 方法可借用；不是现成策略 |
| [joshyattridge/smart-money-concepts](https://github.com/joshyattridge/smart-money-concepts) | 2.4k | MIT | swing high/low、BOS/CHoCH、FVG、order block 等结构特征 | 仅作候选特征；缺乏本市场验证 |
| [nautechsystems/nautilus_trader](https://github.com/nautechsystems/nautilus_trader) | 32.7k | LGPL-3.0 | 事件驱动引擎/订单状态设计（已有 README 参考） | 适合作为架构参考；不用于 alpha |
| [hummingbot/hummingbot](https://github.com/hummingbot/hummingbot) | 21.9k | Apache-2.0 | 做市、库存、执行；高依赖/低延迟基础设施 | 不适合当前 1h 方向研究与 1,000 USDT 规模 |
| [hudson-and-thames/mlfinlab](https://github.com/hudson-and-thames/mlfinlab) | 5.0k | 自定义限制性许可 | meta-labeling / purged CV / fractional differentiation 的论文思想 | **不复制代码**；仅参考公开论文概念 |

## 2. 具体“能用”的组件

### 2.1 QuantDinger 015 · Turtle 1h

原始模板来自 QuantDinger `library/strategies/015_quantdinger_turtle_system.py`（Apache-2.0，社区模板）：
- 1h 收盘突破前 55 根高点/低点 → 下一步做多/做空；
- 只用前 20 根的相反通道退出；
- 无模型、无参数扫描，杠杆上限 1×，单一标的。

可借用之处：**低频、明确趋势/突破、规则简单、容易做严格回测**。
风险：默认参数不是为我们的 22 标的/成本/资金费验证过的；模板没有给出经审计的净收益。我们要先在 12 个加密标的上固定参数做验证，并加保护性止损和组合风险。

### 2.2 Freqtrade · VolatilitySystem / Supertrend / FAdxSma

- `futures/VolatilitySystem.py`：1h 信号、3h 重采样 ATR、3h 收盘变化超过 2× ATR 才入场；反向信号退出。
- `FSupertrendStrategy` / `Supertrend`：多个 Supertrend 同时同向确认；带 trailing stop。
- `FAdxSmaStrategy`：ADX 高于阈值过滤趋势，EMA 交叉触发。

可借用之处：**ATR 波动过滤、趋势确认、trailing stop**。
不要照抄：其注释显示大量参数由 freqtrade hyperopt 生成；`Supertrend.py` 自己也声明未验证。我们只用机制，参数重新冻结，并在独立时间段验证。

### 2.3 Qlib Alpha158 与 smart-money-concepts

- Alpha158 提供价量/时序收益、换手、波动等因子表达思路；本项目只有 22 标的、95 天缓存，**不适合整套 158 因子 + 复杂 ML**；适合选 5–10 个简单、可解释特征。
- SMC 的 swing/BOS/CHOCH/FVG 可作为离散结构特征，但属于未验证先验；只能作为独立候选，不能直接加进现有系统。

### 2.4 ML4T / MLFinLab 的研究纪律

- 先写假设、固定区间和候选，再跑回测；
- 报告每笔期望、2× 成本、分块稳定性、最大回撤、bootstrap/Deflated Sharpe；
- 必要时使用 purged/embargoed walk-forward，避免标签重叠泄漏；
- 成本/资金费/数据质量先于模型复杂度。

## 3. 不建议采用

- **网格/马丁格尔/DCA 类**（OctoBot、OpenTrader 等）：与“稳定、最大回撤 15%”冲突；单边行情下尾部风险大。
- **做市/高频类**（Hummingbot 等）：需要费率优势、低延迟与库存管理，当前 1,000 USDT 和本地环境不具备。
- **LLM/多智能体自动交易**（各类 TradingAgents）：Token 成本高、行为不稳定、难以冻结；不是本轮降本目标。
- **直接复制 GPL/限制性许可代码**：当前仓库没有明确 LICENSE，先只借鉴概念；若引入代码，必须单独处理许可证和 NOTICE。

## 4. 下一版（V18）建议预注册

细节见 [OKX_V18_PLAN.md](../OKX_V18_PLAN.md)。核心限制：

> 2026-12-25 结果：已按固定规则实现并回测，三个候选全部未通过预注册门槛，无候选上线。详见 [OKX-V18-report.md](OKX-V18-report.md)。

- 只做模拟；先只用 12 个加密永续（SNDK 8:1、零成交股票 K 线修复前不纳入）；
- 固定候选：Turtle 1h、VolatilitySystem 1h、Supertrend+ADX 1h；不调参数；
- 同样的 2× 成本、2% 日亏、8% 回撤、0.25% 单笔风险；
- 至少 300 笔、跨多个独立时段、扣除最佳时段后仍为正、bootstrap/DSR 通过；
- 先影子前瞻 6–8 周，绝不直接上实盘或主模拟钱包。

## 5. 来源与限制

- 仓库链接见上表；星数/许可为查询时点，可能变化。
- 本地只读审阅的仓库副本位于 `/tmp/gh-strategy-research`（不提交到本仓库）。
- 本文不包含任何外部策略的历史收益承诺；是否有效必须在我们的数据、成本和风险约束下重新验证。
