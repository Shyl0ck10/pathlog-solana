# Backtest engine

Replays pre-registered rules on recorded data with explicit cost assumptions. No network, wallet or orders. Use a closed, frozen recorder snapshot for reproducible analysis. Exploratory reads against an active database can change between runs.

```bash
python backtest.py
python backtest.py --strategy H1 --scenario base --trades reports/h1.csv
python backtest.py --db exploration.db --archive probe.db
# Explicit validation only, after rules are locked
python backtest.py --holdout
python backtest.py --since 2026-12-15T07:43:34+03:00
python lp_test.py [--holdout]
```

`--since` evaluates only pools seen after that moment. Earlier creator history and reference prices are still used.

## Exploration and holdout

`backtest.toml` → `[data] holdout_start` splits the data:

| Period | Use |
|---|---|
| Before `holdout_start` | Model checks, costs, hypothesis development |
| From `holdout_start` on | Looked at **once**, after the rules are fixed |

- Default exploration bounds admissions and timestamped observations in SQL. A legacy record that crosses the split can lack reliable admission metadata. Such records cannot supply a decision. Use a frozen exploration copy to isolate it physically.
- `backtest.py` and `lp_test.py` share `reports/backtest_holdout.log`. An explicit `--holdout` appends a JSON start event with a run ID, UTC time, configuration and code SHA-256, tool, split and options including `--since`. The outcome event identifies the database and any nonempty WAL/journal by SHA-256. A file changing during the run invalidates it. A start without an outcome is an interrupted look.
- Anyone with write access can change this local log. Multiple invocations are possible. The single-look rule is a research commitment.
- A rule changed after looking at holdout results is no longer validated by that period.

The shipped sample uses runs from 3, with a probe cap at run 5, and a split at 2026-12-18 00:00 UTC+03. C0/H1/H2 were fixed on December 15, K1–K3 on December 16 and LP on December 17. For a fresh study, set first_run to 1, set probe_last_run and preselect a new split in your own TOML. Supply that file with `--config` to all three tools.

## Universe

Pump.fun tokens graduated to PumpSwap, quoted in SOL, standard pools: byte 243 = 0 and virtual reserve > 0. Pools with byte 243 = 1 are excluded because the model is not reliable for them (median real reserve 0.23 SOL).

## How it computes

1. **Period boundary.** Timestamp filters cover vault states, account creation, quotes, reference data and creator events. The upper bound is exclusive. Legacy mutable metadata is withheld for ambiguous tracks. The validation loader can consult earlier reference and creator history.
2. **Decisions.** A strategy sees a pool only through a `View`. A `View` raises an error if asked about a moment after its own clock.
3. **Incomplete observations.** A full observation covers the scheduled exit plus three latency intervals. A shorter path contributes to the fixed-size results only when a trailing stop triggers early and a sale completes within the path. The report separates this subset. A track without an end time can use the last confirmed read of both vaults, capped at the scheduled end. Portfolio admission does not depend on a future record length.
4. **Fills.**
   - A trade fills `latency_seconds` later at the reserve known at that moment.
   - A failed attempt pays the network fee and retries after another latency. The deterministic key uses the track ID, direction and zero-based attempt number.
   - The decision needs a positive SOL price and the configured priority level. The engine checks them again at each attempt. A missing reference leaves the attempt unresolved. Missing and absent vaults are distinct from measured zeros.
5. **Price and real reserve.**
   - Price is constant-product: `cp_out(token, SOL + virtual reserve, amount, 125 bps)`.
   - A sale cannot pay out more than the real SOL in the vault. Such a sale fails and retries.
   - Exhausted sales in a full window use zero token recovery. Interrupted observations preserve unknown proceeds. A zero token output cannot fill. The real SOL cap also applies to marks.
6. **Costs.**
   - Pool fee.
   - Jupiter platform fee: 10 bps.
   - USDC/SOL leg: 5 bps.
   - Extra slippage per scenario.
   - Priority fee: recorded level × 200k CU, plus a 5,000-lamport base fee.
   - Token-account rent: 0.00207 SOL. With `reclaim_rent`, the account is closed, paying one more transaction fee and recovering the rent in full.
   - `exit_haircut`: sales and valuations are cut by market cap at the sale (275 bps below 200 SOL, 130 bps at 200–400 SOL). This is a model correction calibrated on Jupiter sell quotes, where the model was optimistic for falling pools.
7. **Return.** (received − paid) / position size. Refundable rent is not part of the position.
8. **Portfolio.** Event-ordered: decision, buy fill and sell fill are separate events.
   - Submission reserves a slot, principal and estimated costs. Fees settle on attempts. Filled positions are marked with refundable rent where applicable. Pending orders retain their slot until the outcome is observed. An unresolved order stops the account with unknown final cash.
   - With open positions, equity is valued every 10 s. Drawdown and stops use these values.
   - Stops: at a 10% daily loss, no new entries for the rest of that UTC day. At a 30% drawdown, no new entries for the rest of the run.
   - Position size is 5% of equity (minimum 1 USDC), at most 3 open positions. The cash check includes fees and rent.
   - Failed buys are counted separately.
9. **Statistics.** Confidence intervals for the mean come from an hour-block bootstrap.
   - The approximate ruin frequency resamples full-window decision hours. Each replay uses the account engine for slots, cash, costs, intratrade marks and risk limits. The account clock moves across sampled blocks while each order reads its original market path. An unresolved replay gives no estimate. This conditional sample can omit early market failures, and resampling cannot recreate their paths.
10. **Output.** `--trades x.csv` needs two fresh files. The fixed-size candidates and account records go to `x.csv` and `x_portfolio.csv` respectively. A censored record can describe an interruption, with empty return and proceeds. Only closed outcomes contribute to the main return sample.
11. **Model check.** Use the first recorded Jupiter sell quote from one second before through 25 seconds after exit. Compare at quote time using the same token amount. This retrospective diagnostic never supplies an entry or exit price.

## Optional local reconstruction

The probe selects full exploration windows only, from 120 seconds before admission through 330 seconds after admission. Its report compares quote-vault values in seconds 5–300. A balance match alone does not establish transaction timing, wallet identity or coverage.

Use `--archive` with an explicit closed `--db` snapshot during exploration. The recovery loader rejects pending journals, incomplete windows crossing the split, mismatched identities or vaults, inconsistent transaction counts and ordering, broken paired balances and disagreement with joint local reads by slot. Only interrupted tails are extended. Same-second changes collapse to the last ordered state. Availability is the later of the block second's end and the local cutoff, plus one assumed second. No quotes are reconstructed.

CSV fields `decision_source`, `entry_source` and `source` distinguish RECORDED, RECONSTRUCTED and UNRESOLVED. Net committed cash is `at_risk`. A sensitivity replay assumes −100%, −50%, 0% or +50% net change on that amount at interruption and frees the slot. All later account decisions are recalculated. Unknown buys stay unknown. These are conditional examples, with no assigned probabilities or simulated sales in the trade files.

## Scenarios (`[scenario.*]`)

| | Latency | Extra slippage per side | Priority | Failure rate | Rent |
|---|---:|---:|---|---:|---|
| base | 2 s | 0.5% | high | 0% | reclaimed |
| adverse | 5 s | 1.5% | veryHigh | 10% | reclaimed |
| crisis | 10 s | 3% | veryHigh | 25% | lost |

## Strategy options

Times count from the moment the graduation was seen (track admission).

- `decide_after_seconds`, `exit_after_seconds`: decision times.
- `min_price_ratio`: the price at decision must be at least this share of the first known price.
- `min_peak_ratio`: the price at decision must be at least this share of the highest price observed between the first known price and the decision.
- `max_creator_launches_24h`: maximum tokens by the same creator recorded in the previous 24 hours.
- `trail_stop`: after the fill, the first state at least this fraction below the running high becomes the exit decision; otherwise the planned exit applies. Each step looks only at states observed so far.

## LP test (`lp_test.py`)

A pre-registered liquidity-provider test on the same engine, costs and execution model. It uses the engine without changing it.

- **Entry.** 60 s after admission, 2.5 USDC. The token-side share (q+v)/(2q+v) is bought through the engine's buy (q = real SOL vault, v = virtual reserve). The rest is converted to SOL at 15 bps. The pool share is s = min(tokens / token vault, SOL / real SOL vault). The deposit pays one extra network fee and one more account rent.
- **Holding.** The share collects fees, because fees stay in the vaults. Other people's deposits or withdrawals (both vaults moving more than 0.5% in the same direction between two observations) rescale s by (2q_before+v)/(2q_after+v), so the claim's value at the pool price is unchanged.
- **Exit.** LP5 decides at 360 s and LP28 at 1,740 s after admission. The model charges two network fee units per withdrawal/sale attempt and a further one on successful rent recovery for the two accounts. It converts the SOL claim at 15 bps. If a sale fails throughout a full observed window, the model assumes collection of the SOL claim and zero token recovery. Actual recovery is uncertain. Missing inputs or an invalid deposit leave the matched LP/control pair out of performance statistics.
- **Assumptions to verify before any live use:** that third parties can add liquidity to graduated PumpSwap pools, that deposits are proportional to the real vaults, and that withdrawal is free.

## Known limits

- **Model accuracy.** A historical comparison over 21,912 Jupiter sell quotes had signed median error −0.07% and p90 error 5–8% using past observations. Bias can vary by market cap and execution model. See the model versions in [Findings](FINDINGS.md).
- **Buy side.** The model gives ~1% fewer tokens than Jupiter, which is conservative. The measurement is noisy because of timing differences.
- **Fills** use the last known reserve. Accounts are read every 1 s. In early recordings, new pools were read only every 5 s during their first 30 s.
- **Not measurable:** sandwich losses and real fill loss. Scenario assumptions are used instead.
- **Missing strategies:** curve strategies and curve-to-pool transitions. If added, our own buy must be added to the curve reserve.
