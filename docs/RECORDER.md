# Recorder

The recorder observes reserve balances and indicative quotes for later, offline simulation. It writes to a local SQLite database (default `data/pathlog.db`). It never connects a wallet or sends a transaction. Prices at actual execution can differ from these observations.

```bash
python record.py --plan          # offline credit estimate, no network
python record.py --pilot         # 15-minute pilot, then the integrity report
python record.py --hours 168     # one week of collection
python record.py --report        # report of the last run (or --run N), no network
```

## How it works

| Layer | Source and default schedule | Local cost assumption |
|---|---|---|
| Discovery | Helius `parsedTransactionSubscribe`, decoded in `src/realtime/events.py` | 1 Helius credit per delivered `parsedTransactionNotification`, including messages yielding zero or multiple events |
| Reserves | `getMultipleAccounts` for Pump.fun curves, PumpSwap and Raydium CPMM, targeting 1 s while active and 5 s after 30 s without change | 1 Helius credit per batch of up to 100 accounts |
| Sell pressure | Creator account when known, plus up to five large token accounts for eligible vault-based pools, polled every 10 s | 1 additional Helius credit for the initial largest-account list, then normal batches |
| Entry and exit | Jupiter `/swap/v2/order`, targeting 10, 50 and 250 USDC entries, immediate return quotes and later exits for the 10 USDC size | 1 Jupiter request per call |
| References | SOL/USD every 30 s and priority-fee levels every 60 s | 1 Jupiter request per price call and 1 Helius credit per fee call |

The shared grid can pack multiple accounts into one call. More active accounts can require more batches. Admissions and promotions add reads and quotes. The recorder stores raw integers and timestamps. Price and fee models run later. See `src/recorder/store.py` for the schema.

## Cohorts

The recorder matches decoded events against cohorts in order, using a deterministic hash of the mint, seed and cohort. It records a decision in `discoveries` for each event reaching this step. The first applicable decision can suppress later events from the same transaction. A matching sample can still hit a capacity or budget limit.

| Cohort | Scope | Sample | Duration |
|---|---|---:|---|
| graduated | Pump.fun → PumpSwap migrations | 100% | 30 min |
| curve_sample | Random sample of all new Pump.fun tokens (base rate) | 2% | 30 min |
| curve_screen | Remaining new curves, read every 10 s. Promotion requires token-side progress equivalent to 20 SOL on a standard curve and available capacity and budget. A promoted curve switches to fast polling. | Remaining ~98% | Up to 30 min screening, then 30 min from promotion |
| cpmm | New Raydium CPMM pools | 100% | 30 min |
| pumpswap_other | Non-migration PumpSwap pools | 10% | 30 min |
| meteora_sample | Meteora DBC migrations and DAMM v2 pools, priced by Jupiter only | 5% | 30 min |

The sampling percentages are targets among eligible events. Use realised counts when comparing cohorts. Screening and full-rate tracking have different coverage.

## Budget guards

The ledger counts recorder use across runs sharing the same database. The default rolling 24-hour thresholds are 500,000 Helius credits and 450,000 Jupiter requests. At or above 90% of either limit the recorder stops admitting new tracks and defers promotions. A charge exceeding a cap stops the run. Requests are counted before sending, including failures. Discovery is charged on delivery. HTTP pacing and backoff operate separately from credit totals.

After a restart, each stored minute is charged through the end of that minute plus 24 hours. This conservative rounding can retain a charge for up to one extra minute. A recorder ledger cannot enforce a provider-wide budget. Other databases, other applications and the separate wallet probe can use the same provider account. Unflushed charges can be lost in a crash.

`record.py --plan` is an offline **load estimate**. It combines configured arrival rates, cohort sampling and capacity, track duration, promotion share, a 40% active fraction for fast accounts, batching and quote intervals. It allows for a largest-account lookup on eligible pool admissions when enabled. Without an explicit `rates.notify_per_day` the sum of event rates is only a proxy for deliveries. Bursts, entry retries, missing routes and early endings can change usage. Compare projected usage with the recorder ledger and provider totals before choosing a run length.

With the supplied rates, the estimate uses 64,040 notifications, three full or partial batches per second, roughly 1,386 largest-account lookups and 1,440 priority-fee observations per day. This gives about **326,066 Helius credits and 193,600 Jupiter requests per day**. A daily limit alone cannot enforce a monthly plan.

## Data integrity and selection bias

The report separates four counts in its coverage summary. Events can share a mint. A selected track can expire without a single confirmed price.

1. **Decoded events** are rows reaching discovery. One notification may generate several events. During a disconnection, missing events are unknown. Connection gaps have time and slot bounds where available.
2. **Selected tracks** are admitted records, including screening. An event with `CAPACITY`, `BUDGET` or `NOT_SAMPLED` has no new price path from that decision.
3. **Observed tracks** have at least one confirmed account read or requested quote. A request can fail. A poll includes due, request and receipt times, slot, status and confirmed account IDs. The recorder writes a state only when its decoded value changes. Unchanged reads still count as confirmations.
4. **Completed tracks** have `end_reason=COMPLETE`. Reaching the time limit alone does not guarantee usable prices. Other endings include `SCREEN_EXPIRED`, `CURVE_COMPLETE`, `DECODE_FAILED`, `NO_ROUTE` for quote-only paths and `RUN_STOPPED`. A missing recurring account has flag −1. One-time account failures may instead be recorded in track metadata.

The quote table measures attempts and selected missed jobs. `MISSED_LATE` applies only to active path or calibration jobs starting **more than five seconds** after their due time by default. Inactive jobs can be discarded. A failed entry buy stops the larger-size loop. Without a quoted position there is no scheduled sell path. Repeated sell failures can slow sampling to once every 300 seconds. A low missed-job rate therefore cannot establish complete exit coverage.

A filter can be replayed only where its required inputs and outcomes were recorded. Report missing and interrupted paths separately. Compare promotion rules on the random curve sample and timestamp decisions at or after observable promotion. Disconnections may coincide with peak load. Coverage also varies by venue. CLMM pools and DBC curves lack reserve paths here, and the Meteora cohort uses sampled Jupiter quotes.

Fixture tests cover known layouts and failure cases. They cannot guarantee detection of future provider schema or on-chain layout changes. Monitor decoding errors, apparent coverage and model discrepancies together.

## Costs

The database records route and platform fees when available, round-trip quotes for sizes that reached both requests, priority-fee levels and SOL/USD reference prices.

Simulations need separate assumptions for the following costs.

- Compute units per transaction (roughly 100k–250k CU, unverified).
- Jito tips, failed and resubmitted transactions.
- Sandwich (MEV) losses.
- Token-account rent (about 0.002 SOL, refundable on account closure).

Quotes are requested without a taker wallet. A real transaction may get a different route.

## Model notes from the original study

- **Graduated PumpSwap pools.** The model uses the signed 128-bit field at byte offset 245 of the pool account as virtual quote reserve, about 17.5 SOL in the initial observations. This interpretation is empirical. The median same-pool leg error in the original calibration was about 0.3% with that reserve versus about 22% without it. Virtual reserves cannot fund a sale.
- **Pools with byte 243 equal to 1.** The report lists these separately. The standard price model excludes them.
- **Curve quote currency.** With account lamports in `states.e`, `sol_quoted` accepts a state as consistent with SOL if `lamports + 1_000_000 >= real_sol`. This allows 0.001 SOL tolerance. Without lamports, the legacy heuristic accepts a 30 SOL virtual offset or virtual SOL below 1,000 SOL. An empty real reserve alone cannot distinguish currencies.
- **Curve calibration.** The original comparison with more than 6,000 Jupiter quotes gave a rounded median error of 0.00% and implied fee of 125 bps. This diagnostic can use the closer of two states bracketing a quote. Such a later state is unavailable for a trading decision.

## Pilot checks

The 15-minute pilot shortens tracks and reduces caps. The report applies the following checks. A missing measurement should be investigated even when a check is advisory.

| Check | Pass condition | Otherwise |
|---|---|---|
| Discovery uptime | At least 95% of run time outside recorded gaps | FAIL |
| Discovery events | At least one decoded event | FAIL |
| Account polls | At least 98% successful and at least one attempt | FAIL |
| Poll latency | p95 of receipt minus request for successful polls ≤ 1.5 s | FAIL including missing |
| Poll start lag | p95 of request minus due across polls ≤ 1 s | FAIL including missing |
| Slot regressions | Zero successful polls more than 20 slots below the running highest slot, in request order | FAIL for regressions, WARN without samples |
| Fast-account coverage | At least 98% of eligible account lifetime covered | FAIL including missing |
| Tracks resolved | At least 95% of selected tracks and at least one track | FAIL |
| Capacity drops | Zero `CAPACITY` decisions | WARN |
| Deferred promotions | Zero tracks with a recorded deferral and no promotion by report time | WARN |
| Late path jobs | `MISSED_LATE` at most 5% of stored `PATH_SELL` and `CAL_SELL` rows | FAIL above 5%, WARN without samples |
| Reserve comparison | Median absolute error ≤ 3% for each measured modelled venue | WARN above threshold or without measurements |
| Failed sale quotes | No classified failures outside drained pools or sales exceeding real reserve | WARN for other failures |
| Weekly Helius projection | Run consumption scaled to 168 hours ≤ 30% of the 10M plan | FAIL including missing |

Coverage uses curve and vault accounts outside the screen class. An account with no confirmations contributes zero covered time. Otherwise it subtracts the excess over `2 × idle_seconds + fast_seconds` for each confirmation gap including lifetime edges (11 s by default). A track counts as resolved if its method does not require reserve decoding or it has a curve or token-vault account. This check alone cannot establish a valid price path. The model comparison uses the closer bracketing state for same-pool legs when available. Otherwise it uses the median absolute error on stable observations if there are at least five, or on all available observations. The drained-pool category uses a real reserve below 10,000,000 atomic units. An absence of classified sell failures may reflect a lack of sell quotes.

Investigate FAIL results before a long recording and review WARN results against the relevant sample counts.
