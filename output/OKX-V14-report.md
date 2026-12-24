# V11 short strategy · 30-minute exit review

**Keep the existing simulated ledger.** No release. All amounts are modeled USDT. All dates are UTC in 2026.

The combined change differed from V11 by -1.453 in development and -0.123 on the independent historical check. Development used 33 non-overlapping exposure periods. The original admission screen requires 60 fills and 40 such periods.

## Independent check · May 1–28

Only the original and the combined rule were tested. The period predates development and was held out from selection. Forward testing is still outstanding.

| Rule | Signals | Wins/fills | Win rate | Gross | Net | PF | 2× net (fills) | 3× net (fills) | Worst DD |
|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| V11 · 30 min | 33 | 2/11 | 18.2% | +4.23 | +0.98 | 1.41 | -2.72 (6) | -2.99 (5) | 0.40% |
| V14 · combined | 31 | 2/11 | 18.2% | +4.10 | +0.86 | 1.34 | -2.72 (6) | -2.99 (5) | 0.40% |

| Rule | May 1–14 net | May 15–28 net | Net excluding best day |
|---|---:|---:|---:|
| V11 · 30 min | -1.930 | +2.912 | -1.919 |
| V14 · combined | -2.016 | +2.875 | -2.042 |

Across 12 contracts there were 174 hourly short setups, 82 after the trade-flow check and 33 after depth and update confirmation. The audit matched 30,240 five-minute volume buckets across 106 contract-days of trades and verified 66 contract-days of actual order books for the relevant opportunities. All funding calendars and mark ranges were checked. No bar prices were used as fills.

V11 exited 7 trades at the 30-minute profit check. V14 extended 2 of them. Their paired net difference was -0.123 USDT. Small sample sizes limit interpretation.

## Development · August 13 to December 16

Each of the three 42-day blocks starts independently at 1,000 USDT. Totals sum the blocks. Drawdown is the worst within a single block. The 15-, 45- and 60-minute rules are diagnostics only.

| Rule | Signals | Wins/fills | Win rate | Gross | Net | PF | 2× net (fills) | 3× net (fills) | Worst DD |
|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| V11 · 30 min | 96 | 14/38 | 36.8% | +21.25 | +12.88 | 2.22 | +0.72 (26) | -1.64 (21) | 0.68% |
| Entry only | 92 | 13/37 | 35.1% | +20.47 | +12.38 | 2.18 | +0.72 (26) | -1.64 (21) | 0.68% |
| Grace only | 96 | 14/38 | 36.8% | +20.29 | +11.92 | 2.04 | +0.39 (26) | -1.82 (21) | 0.68% |
| V14 · combined | 92 | 13/37 | 35.1% | +19.51 | +11.42 | 2.00 | +0.39 (26) | -1.82 (21) | 0.68% |
| 15 min | 96 | 12/38 | 31.6% | +19.87 | +11.51 | 2.23 | +4.26 (26) | +0.90 (21) | 0.48% |
| 45 min | 96 | 14/38 | 36.8% | +23.52 | +15.13 | 2.13 | +10.45 (26) | -2.06 (21) | 0.68% |
| 60 min | 96 | 17/38 | 44.7% | +25.41 | +17.02 | 2.34 | +5.86 (26) | +2.26 (21) | 0.60% |

| Rule | Aug 13–Sep 23 | Sep 24–Nov 4 | Nov 5–Dec 16 | Without best block |
|---|---:|---:|---:|---:|
| V11 · 30 min | -1.303 | -4.125 | +18.304 | -5.429 |
| Entry only | -1.303 | -4.125 | +17.810 | -5.429 |
| Grace only | -1.571 | -4.125 | +17.612 | -5.696 |
| V14 · combined | -1.571 | -4.125 | +17.119 | -5.696 |
| 15 min | -0.428 | -3.171 | +15.106 | -3.599 |
| 45 min | -2.970 | -4.351 | +22.447 | -7.321 |
| 60 min | -1.523 | -4.145 | +22.690 | -5.668 |

## What happened at the 30-minute check

V11 closed 19 trades for insufficient net profit at minute 30. The grace rule extended 3 of these and changed their combined result by -0.960. The entry screen alone removed 1 V11 trade(s) worth +0.490.

The table follows the same baseline entries using symbol and signal time. This group was selected by V11 exit outcome and cannot itself be used as an entry rule.

| Rule | Matched | Closed later than minute 30 | Profitable at exit | Net |
|---|---:|---:|---:|---:|
| V11 · 30 min | 19 | 0 | 0 | -8.705 |
| Entry only | 19 | 0 | 0 | -8.705 |
| Grace only | 19 | 3 | 0 | -9.665 |
| V14 · combined | 19 | 3 | 0 | -9.665 |
| 15 min | 19 | 4 | 2 | -6.223 |
| 45 min | 19 | 19 | 2 | -5.738 |
| 60 min | 19 | 19 | 4 | -4.597 |

| V11 cohort | Median favorable move | Median adverse move |
|---|---:|---:|
| 30-minute exits | 0.148 R | 0.220 R |
| Other exits | 0.597 R | 0.099 R |

These moves use executable asks through the earlier of exit or minute 30, relative to the entry fill, before closing costs. One R is the original stop distance times quantity.

## Method and controls

Skip entries if the quoted round-trip cost exceeds 0.25 R. At signal minute 30, a nonpositive position within 0.10 R of flat can continue if the ask is below the minute-25 ask. During grace, check each available second and exit if modeled net falls below −0.10 R. At minute 45 close unless profitable. Gaps and execution costs can cause worse realized exits. Existing stops, trailing protection, risk budgets, cooling periods, position caps and funding cutoffs still apply.

Gross uses contemporaneous midpoints at matched entry and exit times. Net accounts for bid/ask, simulated limit execution, fees, slippage and rounding. Higher costs trigger a fresh simulation and can change fills. The existing contract specifications and costs are modeling assumptions. Queue position, actual network delay and realized account fees are unknown.

The 7-rule development run took 4.74 seconds with cached inputs, excluding process startup and fresh archive collection. All 38 V11 development fills reproduced the prior ledger.

No wallet reset. The historical screen failed. The 300 out-of-sample fills, separate nine-day forward evaluation and three-day blind test remain unverified.

Sources include [OKX historical data](https://www.okx.com/historical-data) and the [frozen plan](../btc_event_bot/OKX_V14_PLAN.md).
