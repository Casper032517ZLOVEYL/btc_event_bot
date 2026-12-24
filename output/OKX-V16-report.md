# V16 · Short entries after a failed rebound

**Failed historical acceptance.** No simulated wallet replacement. Every portfolio uses an independent 1,000 USDT start. All results are simulations in USDT. Dates are UTC.

The signal checks every 15 minutes for a short-term rebound that turns down while price remains below its level four hours ago. It requires the existing liquidity and flow confirmations. It compares the smaller of available downside to the recent low and a typical half-hour range with three times estimated round-trip costs. It deducts any downward move before submission. Distance to a low is a measure of available space. It cannot establish that price will fall.

## Release decision

The 42-day development screen requires 60 fills, 40 separate exposure periods, two profitable blocks, profit without the best block, positive gross and net, positive double-cost net, higher net and no worse worst-block drawdown than V11. Compare realized gross per unit cost in both datasets. The development control reproduced the archived V11 metrics and fills exactly.

Independent requirements include positive gross, net, double-cost net and net without the best day, higher net than V11, two profitable subperiods, 300 out-of-sample fills, 50% wins, payoff of 1.5 or more, PF above 1.3, drawdown below 8%, and no integrity or liquidation flags. Separate nine-day forward and three-day blind checks are outstanding.

The earlier historical block was excluded from strategy development. Its monthly candle file was already stored locally, but V15 used dates from November 25 onward. Only endpoint availability was checked for November 12 before the rule was fixed. This is a historical replication, not forward performance.

## Independent history · November 8–16, 2025 · three 3-day blocks

The scanner covered all 12 contracts. The audit used 83 instrument-days of L2 and 101 instrument-days of trade data, reconciling 27,168 five-minute volume totals. Archives were required only for possible setups. The continuous run supplies the headline metrics. Block replays restart independently and add no new observations.

| Strategy | Signals | Wins / fills | Win % | Gross | Costs | Gross / costs | Net | Net / fill | 2× net (fills) | 3× net (fills) | Drawdown |
|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| V11 hourly | 5 | 1 / 2 | 50.0% | +1.052 | 0.359 | 2.93× | +0.693 | +0.347 | +0.386 (2) | +0.133 (2) | 0.21% |
| V16 rebound + cost filter | 58 | 5 / 21 | 23.8% | +6.739 | 2.969 | 2.27× | +3.770 | +0.180 | +1.243 (15) | -0.051 (13) | 0.46% |

| Strategy | First block | Second | Third | PF | Payoff | Non-overlapping periods | Net excluding best day |
|---|---:|---:|---:|---:|---:|---:|---:|
| V11 hourly | -0.261 | +0.000 | +0.954 | 3.66 | 3.66 | 2 | -0.261 |
| V16 rebound + cost filter | -2.697 | +5.706 | +0.767 | 1.61 | 5.15 | 14 | -2.432 |

| V16 exit | Fills | Net USDT |
|---|---:|---:|
| 30-minute net check | 12 | -4.441 |
| Pre-funding | 5 | +7.871 |
| Timeout | 2 | +0.059 |
| Stop | 1 | -1.161 |
| Trailing protection | 1 | +1.441 |

V16 costs comprise fees of 2.059, spread of 0.090, price shortfall of 0.278 and a signed limit adjustment of -0.542. The model adds the signed adjustment to gross and subtracts the other components.

## Development · November 5 to December 16, 2026 · three 14-day blocks

The scanner covered all 12 contracts. The audit used 403 instrument-days of L2 and 454 instrument-days of trade data, reconciling 127,776 five-minute volume totals. Archives were required only for possible setups. The continuous run supplies the headline metrics. Block replays restart independently and add no new observations.

| Strategy | Signals | Wins / fills | Win % | Gross | Costs | Gross / costs | Net | Net / fill | 2× net (fills) | 3× net (fills) | Drawdown |
|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| V11 hourly | 47 | 11 / 20 | 55.0% | +22.407 | 4.103 | 5.46× | +18.304 | +0.915 | +5.929 (13) | +3.681 (11) | 0.37% |
| Rebound without cost filter | 491 | 38 / 170 | 22.4% | +30.965 | 28.397 | 1.09× | +2.568 | +0.015 | -17.182 (141) | -27.440 (116) | 1.51% |
| V16 rebound + cost filter | 275 | 24 / 111 | 21.6% | +7.207 | 16.058 | 0.45× | -8.851 | -0.080 | -25.353 (94) | -27.322 (73) | 1.58% |

| Strategy | First block | Second | Third | PF | Payoff | Non-overlapping periods | Net excluding best day |
|---|---:|---:|---:|---:|---:|---:|---:|
| V11 hourly | +1.994 | +10.090 | +6.182 | 8.47 | 6.93 | 18 | +13.399 |
| Rebound without cost filter | +1.424 | +3.935 | -4.790 | 1.04 | 3.62 | 123 | -4.987 |
| V16 rebound + cost filter | -3.758 | +1.115 | -6.124 | 0.75 | 2.73 | 82 | -12.972 |

| V16 exit | Fills | Net USDT |
|---|---:|---:|
| 30-minute net check | 79 | -29.482 |
| Trailing protection | 12 | +15.510 |
| Pre-funding | 10 | +1.586 |
| Timeout | 9 | +4.755 |
| Stop | 1 | -1.221 |

V16 costs comprise fees of 10.892, spread of 0.825, price shortfall of 1.423 and a signed limit adjustment of -2.917. The model adds the signed adjustment to gross and subtracts the other components.

### Cost filter and checkpoint attribution

Among the 170 fills in the unfiltered replay, the 100 meeting the room threshold produced -11.043 USDT. The 70 below it produced +13.611 USDT. These are groups within one replay. Reapplying portfolio limits after removing entries changes the set of fills and their sizes.

Of 79 V16 positions closed at the 30-minute review, 34 never showed a positive modeled exit after costs. Median best modeled net through the review was +0.030 USDT. This is a retrospective mark using one-second asks, existing partial exits and exit fees. It makes no assumption that the best point was tradable or predictable.

## Reproduction and limitations

Market data comes from [OKX historical data](https://www.okx.com/historical-data) and public mark-price candles. The model uses frozen instrument specifications, leverage tiers, 0.05% fees per side and 0.01% adverse slippage before tick rounding. It checks actual depth and waits for a limit-price cross. Queue position and account-specific fees are unknown. Costs at 2× and 3× include rematching and resizing, so fills can differ.

V11 stop distance, portfolio risk limits, sizing, loss pauses, trailing protection, 30-minute net review, funding exit and four-hour maximum remain in force. The review clock starts at the signal. All fills use later quotes.

Use `python3 -B -m btc_event_bot.v16_report` to rebuild these tables from the locked outputs. The fills CSV excludes repeated subperiod results. The checkpoint CSV contains only development diagnostics.
