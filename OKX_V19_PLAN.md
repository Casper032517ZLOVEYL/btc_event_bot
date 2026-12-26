# V19 · V16 reversal in a confirmed downtrend

Registered locally before acquiring test candles, executions or returns. Baseline commit e9086a7.
Development is the original 42-day V16 panel in three chronological 14-day blocks. Its
outcomes and signed feature groups were inspected to form this hypothesis. They are
in-sample. Do not count them toward the required 300 independent-history fills.

Test once on 2026-12-21 08:00 through 2026-12-25 08:00 UTC (exclusive), three separate
32-hour replays and one continuous replay. V17/V18 ended Dec 21 at 00:00. Eight hours
of separation exceed the longest holding time. Six days of prehistory for indicators
only. This is a historical holdout for this research, not a prospective trial. No
parameter grid, refit, symbol exclusions, changing dates or tuning on test outcomes.
The stopped 5m simulator may have observed these dates. Do not use its trades as labels.

Keep all 12 crypto swaps, quarter-hour V16 raw short triggers, flow, L2, size, order
timing and exits. Compare V11 hourly and original V16 on identical data. Replace the
V16 distance-to-low heuristic with a requirement that the latest 12 completed hourly
bars have a negative net move, the asset and BTC each declined in the last 60 minutes,
and estimated round-trip cost at confirmation and submission is at most 0.25 initial
stop distances (the existing V14 entry bound). All features precede any fill.
Keep the 30-minute net review, early funding exit, 4h maximum, original stops, cooldowns,
position and risk caps. Require at least the stricter current paper maintenance margin
and no higher leverage on each simulated position. Use actual OKX archives, confirmed
marks and funding calendars. Missing data invalidate a comparison. Reconcile exact V16
development results before testing. Rematch and resize at 1x, 2x and 3x costs.

Keep V16 release gates against V11, including 60 trades and 40 clusters in development,
300 holdout trades, win rate >=50%, PF >1.3, payoff >=1.5, drawdown <8%, no flags,
profit after doubling costs and removing the best day. Also require improvement over
V16 net on both panels, no worse development checkpoint loss per entry, positive test
net excluding the best symbol, no symbol above 40% of test profit, at least 40 distinct
short signal batches and positive 5% daily bootstrap quantile (5000, seed 19).
Report both panels even if development fails, fail closed for any unmet condition.
Nine separate new forward days and three subsequent blind days remain mandatory.
No wallet writes or account endpoints in the research runner.
