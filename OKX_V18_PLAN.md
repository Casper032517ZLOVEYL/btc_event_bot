# V18 · Low-frequency candidates adapted from high-star GitHub projects

Status: **pre-registered; implemented and evaluated 2026-12-25; no candidate passed; no live switch.** Written 2026-12-24 after the 5m baseline was placed in observe-only mode.

> Result: [OKX-V18-report.md](output/OKX-V18-report.md). All three fixed candidates failed the pre-registered gates (no tuning or rule changes after seeing results). This plan is retained unchanged as the pre-registration boundary.

## Purpose

The 5m EMA baseline had negative gross expectancy and high fee drag. V18 moves to 1-hour signals, holds for hours, and uses only a small set of fixed, well-known components borrowed at the idea level from:

- QuantDinger `library/strategies/015_quantdinger_turtle_system.py` (Apache-2.0);
- freqtrade-strategies `futures/VolatilitySystem.py` and `Supertrend.py` / `FAdxSmaStrategy.py` (GPL-3.0: ideas only, no code copied);
- ML4T (MIT) validation discipline: costs, regime blocks, DSR/RAS-style checks.

No external strategy has been shown to be profitable on our data; this is a test plan, not a profit promise.

## Data and split

- Start with **12 crypto USDT perpetuals** only (BTC, ETH, SOL, XRP, BNB, DOGE, ADA, LINK, AVAX, SUI, LTC, TRX). Stocks wait until the SNDK 8:1 reset and zero-volume K-line issue is repaired.
- 5m cache from 2026-09-17 00:00 through 2026-12-20 23:55 UTC, aggregated to 1h UTC bars; no forward fill. Funding from cached 8h rates.
- Development: 2026-09-17 → 2026-11-16 UTC (60 days). Validation: 2026-11-16 → 2026-12-21 UTC (35 days). No parameter selection on validation.
- No trades while warm-up bars are incomplete; any signal at bar close enters at the next 1h bar open. Last bar close exits at next available bar.

## Fixed candidates (no tuning)

All candidates: 1× gross notional, maximum 6 concurrent positions, 1/6 current equity per position, one position per symbol, no pyramiding; hard protective stop = 2× ATR14(1h) from entry; 2× ATR(1h) trailing stop from the high/low after +1 ATR; exit at next bar open after a close-based exit signal. Funding charged at 8h timestamps while held. Costs: 5 bp fee + 1 bp adverse slippage per side; stress 10 bp + 2 bp per side.

1. **V18-Turtle-1h** (QuantDinger Turtle concept): at each 1h close, if close > prior 55-bar high → long; if close < prior 55-bar low → short; exit long when close < prior 20-bar low, exit short when close > prior 20-bar high; stop/trailing as above.
2. **V18-Vol-1h** (freqtrade VolatilitySystem concept): use 3h-resampled ATR14 × 2; if the 3h close-to-close change exceeds the prior 3h ATR threshold → long; if below its negative → short; opposite signal exits/reverses; stop/trailing as above. No discretionary parameter tuning.
3. **V18-Supertrend-ADX-1h** (freqtrade Supertrend/FAdxSma idea, independently implemented): standard Supertrend(10,3); long only while Supertrend is up and ADX14 > 20, short while down and ADX14 > 20; exit when Supertrend flips or ADX falls below 20.

A same-period **observe-only V11/4h control** is optional; no new control is needed to decide pass/fail.

## Acceptance gates (frozen before first run)

1. Development and validation both have **positive net PnL at 2× costs** (2× net is primary; base-cost net must also be positive).
2. Validation has ≥ **300 fills**, and at least **40 independent entry batches per direction**; no symbol contributes >40% of validation net.
3. Remove the best validation day and the best symbol: net must remain positive. At least two validation time blocks (e.g., first/second half or rolling 7-day blocks) must be positive.
4. Validation maximum drawdown ≤ **15%** (project hard limit; 8% is the default live pause and is recorded). Bootstrap 5% quantile of validation daily net > 0 (5,000 resamples, fixed seed).
5. Deflated Sharpe / multiple-testing check and 2× cost stress must not flag the result as likely noise; report all candidates, not just the best.
6. Any candidate passing only on crypto is still shadow-only for at least **6–8 weeks** forward, with frozen code and no threshold changes. If none passes, stop; do not add more parameter grids.

## What is explicitly out of scope

- No grid, martingale, DCA, market making, high leverage or stop loosening.
- No copying GPL code; no code reuse without checking license/NOTICE.
- No real orders, no main wallet switch, no re-opening the stopped 5m baseline.

## Reproduction

Implemented as `v18_lowfreq.py` with `test_v18_lowfreq.py`; results are in [OKX-V18-report.md](output/OKX-V18-report.md). All candidates failed, so the plan stops here: no parameter grid, no live dashboard change, no wallet change. A future candidate would need a new pre-registered plan.
