# Newly graduated Pump.fun pools and the cost of trading

December 2026 · Historical research results · All times UTC+03:00

## Summary

- Estimated costs exceeded the typical gross move in this sample. The control gained 1.9% on average before costs in the exploratory price study. A separate cost calculation put a 2.5 USDC round trip at about 3% even before added slippage.
- The two first-minute filters looked better than the control in exploration and worse in the interim check. Only C0, H1 and H2 went through that check.
- Trailing stops reduced the frequency of large losses. The peak-entry rules and liquidity provision both had negative mean returns after modelled costs in exploration.
- Addresses that sold without buying during the observation window accounted for substantial SOL withdrawals. Several interpretations fit those flows. The copy simulation also lost money, but it cannot isolate the effect of delay.
- **No independent holdout result is presented.** These data do not establish a profitable trading rule.

## Which data and which version?

The tables reproduce historical summaries. The original snapshots and ad hoc research scripts are outside this release. Later changes to order timing, interrupted observations, archive recovery and risk accounting can change the sample and results. Do not use the tables as expected outputs of the current engine.

- The reserve study used standard SOL-quoted PumpSwap graduations. The principal exploration snapshot was frozen on 16 December at 06:19 before run 6, with eligible runs 3–5. Different analyses imposed different observation windows. The short price study had 512 pools with at least 330 seconds of data. The transaction study covered 516 pools.
- The recorder targeted one-second active reserve reads, with slower idle polling. Earlier runs could poll a new pool every five seconds during its first 30 seconds. Jupiter quotes and reference prices were sampled separately.
- The independent period starts on 18 December at 00:00. None of the numbers below use that period. The block study used a separate sample detailed in section 6.

## 1. Model calibration and indicative costs

- In 19,946 Jupiter route comparisons with unchanged observed state within one second on either side, the implied pool fee was about 117–128 bps in the 400–1,000 SOL market-cap band. The engine assumes 125 bps.
- An earlier aggregate comparison with 21,912 Jupiter sell quotes had a signed median error of −0.07%. The 90th percentile of absolute error using past observations was 5–8%. Aggregate medians can hide systematic errors in falling pools.
- In the 16 December snapshot, 50–330 seconds after admission, the unadjusted model's median overestimate was 2.8% below 200 SOL market cap (588 quotes) and 1.3% at 200–400 SOL (1,012 quotes). The later model cuts sales and marks by 275 and 130 bps respectively. Timing differences remain.

The following eight estimates use a pool fee of 125 bps, a 10 bps platform fee and a 5 bps conversion fee on each side, impact at an effective reserve of about 90 SOL, and fixed fees. They exclude the scenario slippage and market-cap adjustment. The numbers illustrate how trade size affects costs.

| Priority fee | 2.5 USDC | 10 USDC | 25 USDC | 50 USDC |
|---|---:|---:|---:|---:|
| high | 3.0% | 3.2% | 3.8% | 4.8% |
| veryHigh | 9.9% | 5.0% | 4.5% | 5.1% |

The proportional fees alone sum to about 2.8% before compounding. The base execution scenario adds another 50 bps of slippage on each side. The effect of fixed fees is largest for small sizes.

## 2. Exit timing and large losses

In the 512-pool price study, the gross price change from admission +62 s to +300 s averaged +1.9%, with a median of +2.3%. Of these pools, 19.5% fell at least 30% and 8.4% rose at least 50%. Among measured declines from 90% to 70% of the reference price, 21% took at most one second. Median time was 28 s. A two-second reaction can arrive after such a decline.

The 16 December exploratory comparison used two chronological groups of 256 pools and two-second latency. The original summary does not give separate counts for the longer windows. Entries in paired columns show the first and second halves. Return columns are **gross percentages** before fees, impact, additional slippage or sale adjustments.

| Rule | Mean | Mean without best 2% | Share falling ≥30% | Median hold |
|---|---|---|---|---:|
| Fixed 238 s | +1.7 / +2.2 | −4.0 / −1.0 | 23% / 16% | 238 s |
| Trailing stop 15% | +1.9 / +1.7 | −1.1 / −0.5 | 5% / 4% | 102 s |
| Trailing stop 10% | +1.6 / +1.2 | −1.0 / −0.4 | 4% / 3% | 42 s |
| Stop loss at 0.9 | +0.9 / +1.4 | −3.0 / −1.2 | 7% / 4% | 168 s |
| Take profit at 1.2 | +1.2 / +0.7 | −0.2 / −0.6 | 16% / 13% | 238 s |
| Fixed 600 s | −0.9 / −8.4 | −9.0 / −15.6 | 42% / 41% | 600 s |
| Fixed 1,200 s | −3.5 / −18.3 | −15.9 / −28.8 | 57% / 58% | 1,200 s |

Relative to holding for 238 s, the two trailing stops reduced the share of losses of 30% or more from 23% / 16% to 4–5% / 3–4%. Their mean returns were within one percentage point of the 238 s control in both halves. Longer holds differed substantially. In the second half the 1,200 s mean was 20.5 points lower than the 238 s mean.

## 3. Historical simulations

Each row gives the number of eligible candidates and mean net return at 2.5 USDC per candidate. These averages apply the [scenario costs](BACKTEST.md) including fees, latency, slippage, failure and rent assumptions. They do not describe compounded account returns. Intervals, where shown, are 90% hour-block bootstrap intervals for the base mean.

**Exploration after the 15 December engine corrections.** Snapshot at 07:30 on 15 December, runs 3–4, with C0/H1/H2 fixed on 15 December. This table uses the corrected 264-pool control sample. The first calculation used 265. The market-cap adjustment was introduced after both this calculation and the interim check.

| Rule | Candidates | Base | Adverse | Crisis |
|---|---:|---:|---:|---:|
| C0, enter every pool at 60 s and exit at 300 s | 264 | −4.6% | −14.0% | −20.5% |
| H1, require at least 97.5% of the first observed price | 167 | −2.1% | −11.4% | −18.9% |
| H2, H1 with at most 19 recorded creator launches in 24 h | 158 | −1.4% | −10.7% | −18.2% |

**Interim check, same rules and costs.** Run 5 from 15 December 07:43:34 in the 16 December 06:19 snapshot. Eligible admissions span 07:44–23:24 on 15 December. The single check ran at 06:30 on 16 December. It was out of sample for those three rules at that time. This window subsequently joined the exploration set.

| Rule | Candidates | Base (90% CI) | Adverse | Crisis |
|---|---:|---:|---:|---:|
| C0 | 239 | −3.2% (−6.8 .. +1.3) | −19.2% | −23.8% |
| H1 | 146 | −6.4% (−9.9 .. −2.5) | −23.3% | −28.7% |
| H2 | 139 | −5.4% (−8.8 .. −1.8) | −22.0% | −27.2% |

**Exploratory selection, 16 December.** The 512-pool study screened ten features using both halves. K1 requires the 60 s price to be at least 97% of the observed first-minute peak. K2 adds a 15% trailing stop. K3 adds that stop to C0. The rules were fixed on 16 December for future validation. These in-sample estimates use the new market-cap adjustment for every row, including the controls.

| Rule | Candidates | Base (90% CI) | Adverse | Crisis |
|---|---:|---:|---:|---:|
| C0 | 512 | −4.3% (−7.6 .. −0.9) | −16.8% | −22.4% |
| H2 | 302 | −3.5% (−6.8 .. −0.3) | −16.3% | −22.7% |
| K1 | 169 | −1.4% (−5.3 .. +2.0) | −14.0% | −19.8% |
| K2 | 169 | −1.0% (−3.0 .. +0.8) | −13.5% | −19.8% |
| K3 | 512 | −3.1% (−4.9 .. −1.3) | −15.2% | −22.0% |

The pending holdout protocol requires at least 600 eligible universe pools. For a K rule to pass, the lower end of its base 95% confidence interval must exceed zero. C0/H1/H2 are comparisons.

## 4. Wallet activity and copy tests

The 17 December analysis used the exploration snapshot of 16 December. The archive contained 3,449,933 transactions across 516 pools, including 1,062,624 observations classified as swaps from token-vault movements. The query window ran from 120 s before the integer admission second through 330 s after it.

In the original check, 100% of the recorder's observed **SOL vault** balances from +5 to +300 s appeared among that pool's post-transaction balances. That check tested membership in a set. It did not require the same slot, order or token balance. Fourteen pools had breaks in SOL balance continuity. The later paired-vault checks used for [archive recovery](BACKTEST.md) are a separate procedure.

The attribution rule matched the first account key's token balance change to the opposite change in the pool token vault in 93.1% of swaps. The first key can be a fee payer or intermediary. A match cannot establish beneficial ownership.

### Descriptive observations

Position P&L combines SOL flow with remaining tokens marked at the +330 s price, less network fees. The analysis excluded 194 positions associated with initialisation, liquidity changes or pool creators. Marks on large positions can exceed sale proceeds.

- Roughly 38,000 positions sold without an observed purchase and withdrew about 38,000 SOL in total, or 74 SOL per pool. Earlier purchases or transfers could explain the inventory. Acquisition cost, insider status and the causal contribution to falling prices are unknown.
- The top 50 addresses bought a median 6.5 SOL in value. Much of their measured gain came from unsold balances.
- **498 addresses** had positive marked P&L in both halves, about 15% of addresses active in both. They entered a median 21 seconds after the first swap versus 61 seconds overall. Median holding time was 26 seconds and 12% entered within two slots. Priority fees were 2.5 times higher. Median marked profit was 8 mSOL per position. Selection on both halves makes this a retrospective association.
- Across active addresses, median position P&L was −1.1 mSOL. Win rates varied from 29% to 40% by entry time.

### Tests specified on 17 December

The wallet tests used two groups of 256 eligible pools. Passing required at least 30 signal pools and a gross advantage of at least three percentage points over C0 in both halves or directions. W3 also required positive net means in both directions. None passed. Testing the earlier half with wallets selected later is a retrospective robustness check.

- **W1.** The upper and lower thirds (85 pools each per half) of five order-flow measures did not yield a consistent qualifying signal. For example, the gross return difference for net buying changed from +10.1 to −10.2 points.
- **W2.** About 9,000–10,000 addresses traded at least three pools in a selection half. Roughly 3,000 had positive P&L including marked inventory. At least one such address bought within 60 s in 98–99% of pools in the other half. Gross differences from C0 were +0.2 and +0.3 points.
- **W3.** Copying the **W2 group from one half** with a five-second delay gave −0.1% gross and −4.3% net in the later half. Reversing the split gave +0.6% gross and −3.5% net. The corresponding gross C0 values were +2.2% and +1.6%. The historical summary lacks exact copy counts and an itemised cost breakdown. Some two-second copies could not be priced because the first recorder observation came too late.

W3 used a different population from the 498 addresses identified using both halves. It had no matched zero-delay control. The net losses cannot be attributed to delay alone.

## 5. Providing liquidity

The invariant calculation covered roughly 1.04 million swaps. In the 400–1,000 SOL band (about 758,000 swaps), the estimated median share retained by the pool was 0.21% of swap value (IQR 0.11–0.47%). The calculation used token reserve × (SOL reserve + virtual reserve). Multiple movements within a transaction can distort this estimate.

The LP rules were fixed and screened on 17 December using the 16 December exploration snapshot. The [LP model](BACKTEST.md) starts at 60 s with 2.5 USDC, applies scenario costs including the sale adjustment, and treats the SOL claim as recoverable. The halves column gives the first and second base means in percent. The final column is the matching base control.

| Test | Pools | base mean (95% CI) | Median | Halves | adverse | crisis | C0 in the same window |
|---|---:|---|---:|---|---:|---:|---:|
| LP5 (exit at 360 s) | 511 | −8.1% (−11.5 .. −4.5) | −1.1% | −7.5 / −8.6 | −26.9% | −36.7% | −4.5% |
| LP28 (exit at 1,740 s) | 501 | −34.3% (−39.4 .. −28.7) | −69.3% | −32.1 / −36.5 | −52.0% | −61.0% | −19.0% |

Both rules failed their prerequisite of positive base means in each half. Neither advanced to holdout testing. Modelled fee income did not offset the losses in this sample.

## 6. Atomic arbitrage on Solana (block sample)

The separate block study targeted eight consecutive blocks in each of 168 windows, or 1,344 blocks. The sample contained **1,340 full blocks** and 520,147 transactions spanning 13–17 December 2026. The notes do not identify why four targeted blocks are absent. They list 1,345 block requests plus five test calls. Requests and complete blocks have different denominators. The sampled chain time totalled about 4.8 minutes over 3.8 days. The daily multiplier of 297 makes rare-event estimates sensitive to individual observations.

A profitable closed loop required a successful transaction where only one quote asset changed for the first signer, all other tokens netted to zero, and at least two other tokens moved. The proxy deducts network fees and in-transaction tips. The analysis kept addresses with at least five profitable loops (88 suspected bots) and profits under $50 per transaction. Dollar values use a single SOL price of $55.87.

- About 1.1 million profitable loops per day (estimate, ×297).
- Profitable loops earned a median of **$0.0003**, with p90 of $0.008 and p99 of $0.42.
- 32% of all transactions in the sample failed. Bots' failure rates ranged from 34% to 99%.
- The top five suspected bots took 75% of positive net profit. The median daily estimate of $2.60 per bot was extrapolated from only 5–30 sample trades.

The closed-loop filter can include activities other than arbitrage and miss profits retained by program accounts. It does not establish achievable trading profit or reliably measure liquidation and keeper rewards.
