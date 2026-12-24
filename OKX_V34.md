# OKX 永续 V3.4 复核

保留原模拟钱包。正式测试有 143 个候选，持续突破的校准斜率为零，回踩与反转分别只有 9 和 3 个校准样本。没有策略通过校准，无法计算正式胜率。

## 数据与口径

数据来自 [OKX 公开历史行情](https://www.okx.com/historical-data) 和 [OKX 行情接口](https://www.okx.com/docs-v5/en/)。选择 ADA、LINK、ORCL、INTC 做 28 天盘口回放，参考同组其他合约已收盘的走势。400 档盘口从快照和增量恢复为每秒末的买一卖一与五档总量。逐笔成交按主动方累加合约张数，使用时间戳拼接北京时间和 UTC 的不同日界。每五分钟成交张数与 OKX K 线核对。盘口仅使用决策边界前的更新，确认时点之后才接受新报价。

从 2026 年 11 月 19 日北京时间 08 时开始，按 13 天训练、3 天校准、3 天选型检查、9 天评估切分。跨段持仓剔除。用每个策略独立的 Ridge 模型估计含成本的风险倍数收益。校准斜率必须大于零，且校准样本数不少于 20。完整门槛见 OKX_V34_PLAN.md 和 v3_policy.accept。

历史回放无法还原实时标记价、当时预估的资金费率和网络到达顺序。按确认过的资金费日历避开结算，历史报价按秒取样，真实报价可能在秒内穿过止损。模拟时保留原止损、风险预算、同向仓位和冷却规则。实时额外要求标记价和资金费率检查。历史 K 线在开发中用过，评估不属于全新前瞻盲测。

## 如何阅读报告

OKX-V34-验证.csv 的正式验证和三个独立窗口均使用全部筛选。其余诊断行跳过收益模型，不会写入钱包。基础条件包括原有成交方向、价差、深度和持仓风控。新增确认分别为连续五秒的五档压力、最近三十秒的主动成交方向与活跃度。四组各自从 1000 USDT 开始，彼此的持仓与冷却会不同。逐笔对照只含双确认诊断的 100 笔。即便加回 13.08 USDT 手续费，该组仍亏损 12.80 USDT，已含买卖价差和滑点。

## 本机复现

依赖现有 okx-v3 目录内的两批 28 天 K 线、合约规格和资金费日历。原始压缩包和按秒汇总缓存位于 okx-v3/v34，占用约 5.8 GB。以下命令仅生成研究报告。

```sh
export PYTHONPATH=".:$HOME/Library/Application Support/BTCSignal/v3-libs"
export PATH="/opt/anaconda3/bin:$PATH"
python3 -m btc_event_bot.v34_data
python3 -m btc_event_bot.v34_books
python3 -m btc_event_bot.v34_flow
python3 -m btc_event_bot.v34_study
python3 -m btc_event_bot.v34_compare
python3 -m btc_event_bot.v34_export
python3 -m unittest discover -s btc_event_bot -t .
```
