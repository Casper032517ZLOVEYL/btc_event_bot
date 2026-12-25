# Skill sources and licenses

The skills in this directory are research references for coding agents; they are not imported by the live signal service and do not place orders. Each vendored skill directory is copied from the source below at the listed commit.

| Skill dirs | Source repository | Commit | License | Local license |
|---|---|---|---|---|
| backtest-overfitting, cost-model, data-leakage, lookahead-bias, position-sizing, stress-test, transaction-costs, walk-forward-cv | [ml4t/skills](https://github.com/ml4t/skills) | `649077d417345d1cb4ce22f32c8e45b96eec131b` | see file | `LICENSE-ml4t` |
| crypto-fundamental-analysis, market-signal-triage, trade-thesis-challenger, portfolio-risk-analysis | [robinritter/ai-agent-skills](https://github.com/robinritter/ai-agent-skills) | `2c649ad3cb0e7e5bf6c91cbc2010080c799dd808` | see file | `LICENSE-robinritter` |
| cointegration-analysis, mean-reversion, regime-detection, feature-engineering, strategy-framework | [agiprolabs/claude-trading-skills](https://github.com/agiprolabs/claude-trading-skills) | `981e1d7` (2026-09-02) | MIT | `LICENSE-agiprolabs` |
| crypto-derivatives, carry-strategies, relative-value | [brainbytes-dev/everything-claude-trading](https://github.com/brainbytes-dev/everything-claude-trading) | `9a8fcfc` (2026-03-15) | MIT | `LICENSE-everything-claude-trading` |
| crypto-regime-analyzer | [tradermonty/claude-trading-skills](https://github.com/tradermonty/claude-trading-skills) | `3c75788` (2026-12-24) | MIT | `LICENSE-tradermonty` |

The original license texts are retained at the root; individual skill directories may also carry their own reference files. When redistributing or changing these skills, keep the upstream copyright and permission notices, and verify the upstream license at the time of reuse.

## Added 2026-12-25

Chosen because they fill gaps in the existing 12-skill library:

- **Relative value / mean reversion**: cointegration-analysis, mean-reversion, relative-value, carry-strategies, crypto-derivatives.
- **Regime and features**: regime-detection, feature-engineering, crypto-regime-analyzer.
- **Strategy structure**: strategy-framework.

Reviewed but not vendored: `Senpi-ai/senpi-skills` (Hyperliquid-specific, relies on open-interest/leaderboard data unavailable in the OKX cache), `Jakeschincariol/day-trader-skill` (US-equity intraday), `MobiusQuant/OpenMobius-skill` (large ICT/SMC knowledge base; not needed for the next hypothesis), `tradermonty`'s equity screeners (US market only). See `output/GITHUB-SKILLS-REVIEW.md` for the full review and rejected hypotheses.

`crypto-regime-analyzer` uses public CoinGecko/Binance endpoints in live mode and requires network; the live signal service never executes skills automatically. The screener scripts in these directories are references only and were not run against the live service.
