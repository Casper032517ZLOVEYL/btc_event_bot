# V15 · OKX short entry and profit check

**Rejected.** The simulated wallet remains unchanged. Amounts in USDT. UTC dates.

## Release checks

- Development produced 29 fills in 25 separate exposure periods. Required minimums are 60 and 40.
- Development — Under 60 development fills, Under 40 separate exposure periods, Fewer than two profitable blocks, Nonpositive without best block, Did not beat V11.
- Independent history — Net result is not positive, Double-cost result is not positive, No improvement over V11, Nonpositive without best day, Fewer than two profitable weeks, Fewer than 300 independent test fills, Win rate below 50% or unavailable, Payoff below 1.5 or unavailable, PF at most 1.3 or unavailable.
- The nine-day forward and subsequent three-day blind checks remain outstanding. The earlier archive cannot satisfy them.

The only release candidate combines the stronger entry with a fixed 60-minute profit check. All other rows are controls. V11 requires positive net at minute 30 to continue. The new entry filter requires at least 60% seller-initiated volume during the 30 seconds ending at confirmation, plus a strictly falling one-minute midpoint. The confirmation is ten seconds after the signal. The checks are timed from the hourly signal, so actual holding times are slightly shorter.

## Independent history · December 1–21, 2025

Scanned 12 perpetual contracts and 138 setups. 69 passed the flow screen and 26 qualified after book confirmation and a subsequent update. Verified 58 instrument-days of actual L2 and 96 instrument-days of trades against 25,632 in-range five-minute volume totals. The archive covers relevant opportunities selectively. All candidates use the same inputs.

Six days of warmup precede the replay. Before freezing the study, December 10 was checked only for endpoint availability. V10 used May 2026 hourly prices in its direction study, so the May V14 book replay is excluded from this test. This calendar block predates development and provides a historical replication. Chronological forward performance remains unknown.

| Rule | Signals | Wins/fills | Win % | Gross | Net | Payoff | PF | 2× net (fills) | 3× net (fills) | Worst DD |
|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| V11 · 30 min | 26 | 1/6 | 16.7% | +0.536 | -0.995 | 0.72 | 0.14 | -1.956 (6) | -1.460 (3) | 0.20% |
| 60 min only | 26 | 2/6 | 33.3% | +0.374 | -1.158 | 0.52 | 0.26 | -2.092 (6) | -1.851 (3) | 0.25% |
| Stronger entry · 30 min | 20 | 1/6 | 16.7% | +0.536 | -0.995 | 0.72 | 0.14 | -1.956 (6) | -1.460 (3) | 0.20% |
| V15 · stronger entry + 60 min | 20 | 2/6 | 33.3% | +0.374 | -1.158 | 0.52 | 0.26 | -2.092 (6) | -1.851 (3) | 0.25% |

The three weekly replays restart from 1,000 USDT each. Weekly rows do not add to the independent fill count.

| Rule | Period 1 | Period 2 | Period 3 | Total excluding best period | Full run excluding best day |
|---|---:|---:|---:|---:|
| V11 · 30 min | -0.263 | -0.396 | -0.336 | -0.732 | -1.118 |
| 60 min only | -0.294 | -1.100 | +0.236 | -1.394 | -1.394 |
| Stronger entry · 30 min | -0.263 | -0.396 | -0.336 | -0.732 | -1.118 |
| V15 · stronger entry + 60 min | -0.294 | -1.100 | +0.236 | -1.394 | -1.394 |

V11 closed 5 losing or flat positions at minute 30. Of 5 matched entries, 1 finished positive under the 60-minute check, 4 did worse and 0 exited ahead of funding. Paired net change was **-0.162 USDT**. Quantity matched on 5 pairs.

At the same 30-minute checkpoint, the stronger entry rule dropped 0 V11 fills worth +0.000 USDT in aggregate and added 0. Portfolio sizing and timing can affect other trades.

| Rule | Fill rate | Unfilled | Other skips | Fees | Spread | Price shortfall | Limit adjustment |
|---|---:|---:|---:|---:|---:|---:|---:|
| V11 · 30 min | 23.1% | 20 | 0 | 0.907 | 0.104 | 0.153 | -0.367 |
| 60 min only | 23.1% | 20 | 0 | 0.907 | 0.104 | 0.153 | -0.367 |
| Stronger entry · 30 min | 30.0% | 14 | 0 | 0.907 | 0.104 | 0.153 | -0.367 |
| V15 · stronger entry + 60 min | 30.0% | 14 | 0 | 0.907 | 0.104 | 0.153 | -0.367 |

## Development · August 13 through December 16, 2026

V11 and the 60-minute control reproduced the earlier records and metrics exactly. Each 42-day period starts with 1,000 USDT. Totals sum the three runs. Worst drawdown is the largest within one period.

| Rule | Signals | Wins/fills | Win % | Gross | Net | Payoff | PF | 2× net (fills) | 3× net (fills) | Worst DD |
|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| V11 · 30 min | 96 | 14/38 | 36.8% | +21.252 | +12.875 | 3.81 | 2.22 | +0.718 (26) | -1.643 (21) | 0.68% |
| 60 min only | 96 | 17/38 | 44.7% | +25.413 | +17.022 | 2.89 | 2.34 | +5.857 (26) | +2.257 (21) | 0.60% |
| Stronger entry · 30 min | 74 | 10/29 | 34.5% | +10.488 | +4.201 | 2.89 | 1.52 | -2.587 (19) | -4.214 (15) | 0.47% |
| V15 · stronger entry + 60 min | 74 | 12/29 | 41.4% | +14.500 | +8.203 | 2.61 | 1.84 | +3.065 (19) | -0.635 (15) | 0.44% |

The three periods begin on August 13, September 24 and November 5.

| Rule | Period 1 | Period 2 | Period 3 | Total excluding best period | Full run excluding best day |
|---|---:|---:|---:|---:|
| V11 · 30 min | -1.303 | -4.125 | +18.304 | -5.429 | +7.971 |
| 60 min only | -1.523 | -4.145 | +22.690 | -5.668 | +11.872 |
| Stronger entry · 30 min | -2.575 | -2.080 | +8.856 | -4.655 | -0.703 |
| V15 · stronger entry + 60 min | -2.575 | -2.512 | +13.290 | -5.087 | +3.053 |

V11 closed 19 losing or flat positions at minute 30. Of 19 matched entries, 4 finished positive under the 60-minute check, 13 did worse and 2 exited ahead of funding. Paired net change was **+4.108 USDT**. Quantity matched on 19 pairs.

At the same 30-minute checkpoint, the stronger entry rule dropped 9 V11 fills worth +8.673 USDT in aggregate and added 0. Portfolio sizing and timing can affect other trades.

| Rule | Fill rate | Unfilled | Other skips | Fees | Spread | Price shortfall | Limit adjustment |
|---|---:|---:|---:|---:|---:|---:|---:|
| V11 · 30 min | 39.6% | 57 | 1 | 5.503 | 0.502 | 0.840 | -1.531 |
| 60 min only | 39.6% | 57 | 1 | 5.504 | 0.507 | 0.849 | -1.531 |
| Stronger entry · 30 min | 39.2% | 45 | 0 | 4.149 | 0.401 | 0.598 | -1.139 |
| V15 · stronger entry + 60 min | 39.2% | 45 | 0 | 4.146 | 0.405 | 0.607 | -1.139 |

### Development order matching

The sell limit sits at the initial ask for up to 30 seconds. A touch alone cannot establish a fill. A bid must cross sufficiently after slippage and rounding. The last column includes risk and sizing checks.

| Entry | Costs | Bid never reached limit | Reached but insufficient | Entry filter | Missing quotes | Crossed | Filled |
|---|---:|---:|---:|---:|---:|---:|---:|
| V11 · 30 min | 1× | 35 | 22 | 0 | 0 | 39 | 38 |
| V11 · 30 min | 2× | 35 | 34 | 0 | 0 | 27 | 26 |
| V11 · 30 min | 3× | 35 | 39 | 0 | 0 | 22 | 21 |
| Stronger entry · 30 min | 1× | 30 | 15 | 0 | 0 | 29 | 29 |
| Stronger entry · 30 min | 2× | 30 | 25 | 0 | 0 | 19 | 19 |
| Stronger entry · 30 min | 3× | 30 | 29 | 0 | 0 | 15 | 15 |

## Execution and limits

Historical OKX updates are reduced to the last observed best quotes and five-level depth before each second boundary. V11 limit fills require price to cross the order and include the original depth limits. Fee assumption 0.050% per side, adverse slippage parameter 0.010% with tick rounding. Double and triple costs rerun the matching and sizing, so trade counts may change. Gross uses contemporaneous midpoints. Net subtracts fees, spread and shortfall, then adds the signed limit adjustment.

The stop, trailing protection, position limits, pauses, funding cut one minute before settlement, and mark-based liquidation checks stay in force. Instrument specifications and leverage tiers use the frozen research snapshots. Historical queue position and actual fee tier are unknown. All fills are simulated.

Development replay took 4.55 s. Independent reconstruction and replay took 3.94 s excluding downloads. Use `python3 -B -m btc_event_bot.v15_report` to refresh this report from saved results.

Run `python3 -B -m btc_event_bot.v15_fast` for development-only comparisons. It reuses results only when selected signals, source data, period, exit and engine match. The independent test remains locked.

The archive manifest, source hashes, full results, fill records and checkpoint pairs share the OKX-V15 prefix in this directory.
