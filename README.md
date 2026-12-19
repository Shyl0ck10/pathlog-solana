# Pathlog

**Recorded pool states and offline execution models for Solana AMMs.**

Pathlog records second-level on-chain pool state and real Jupiter quotes. It replays trading rules against that record with the costs that decide the outcome: latency, pool fees, aggregator fees, priority fees, failed transactions, token-account rent, and the SOL a pool can actually pay out.

Our exploratory tests found no reliable net edge. Only the early rules reached an interim check. The [findings report](docs/FINDINGS.md) separates the historical samples, assumptions and remaining uncertainty.

> **Research tool only.** No wallet, no signing, no order execution, no trading signals. It reads public on-chain data and simulates trades offline.

## What is included

| Component | Entry point | What it does |
|---|---|---|
| **Recorder** | `record.py`, `src/recorder/` | Discovers new pools from a Helius transaction stream. Reads pool vault reserves on a shared 1-second grid with `getMultipleAccounts`. Records Jupiter entry/exit quotes, SOL/USD and priority-fee levels into SQLite. Sampling, capacity and failed requests limit coverage. See the recorder report for observed denominators and local budget use. |
| **Backtest engine** | `backtest.py`, `src/backtest/` | Strategies see the market only through a `View` that refuses to answer about the future. Fills happen after a latency at the then-known reserve. Costs are modelled explicitly. Unobserved exits can leave the account unresolved. The engine reports sensitivity scenarios separately, resamples hour blocks and logs explicit validation runs locally. |
| **LP test** | `lp_test.py` | A pre-registered liquidity-provider test (fee share vs. price exposure) on the same engine and costs. |
| **Swap reconstruction** | `wallet_probe.py` | Queries successful transactions by pool in an exploration window. Stores first-signer balance deltas and vault balances where available. |

Supported venues: Pump.fun bonding curve, PumpSwap (including graduated pools with a virtual quote reserve), Raydium CPMM. A Meteora sample is priced via Jupiter only. See [docs/RECORDER.md](docs/RECORDER.md).

## Quick start

Requires Python 3.12.

```bash
python -m venv .venv
. .venv/bin/activate            # Windows: .venv\Scripts\activate
pip install -r requirements.txt
python -m pytest -q tests       # offline, no API keys needed

python record.py --plan         # offline credit estimate for the configured cohorts
```

Before collecting your own sample, copy `backtest.toml` to `study.toml`. In its `[data]` section set `first_run = 1` for a fresh recorder, set `probe_last_run` to your planned last exploration run ID and set `holdout_start` to a future timezone-aware split chosen in advance. Set it after the exploration window. Record long enough for graduated, SOL-quoted pools and their exits to be observed. Sampling can still yield an empty study. Keep a closed exploration snapshot. Use the same configuration and run IDs for both tools.

To record, copy `.env.example` to `.env` and add your own Helius and Jupiter API keys:

```bash
python record.py --pilot        # 15-minute pilot, then an integrity report (PASS/WARN/FAIL)
python record.py --hours 24     # a longer run; Ctrl+C stops cleanly
python record.py --report       # report of the last run, no network
```

Run the backtest offline with your configuration.

```bash
python backtest.py --config study.toml
python backtest.py --config study.toml --strategy C0 --scenario base --trades reports/c0.csv
```

**Credit use.** The default workload estimate is about 326,000 Helius credits and 194,000 Jupiter requests per day. Review `record.py --plan` and [recorder assumptions](docs/RECORDER.md) first. The recorder's rolling limits apply within its own database. Stream delivery rates, cohort mix, retries and other clients affect total account spending. The optional probe has a separate budget and requires its own allowance.

## Method in brief

- **Point-in-time only.** Fills use the last reserve known at fill time. A strategy asking about a later moment raises an error. Tests check that views refuse the future, decisions ignore it, and no reference price is taken from it.
- **Modelled costs.** Pool fee (125 bps on standard graduated PumpSwap pools, calibrated against Jupiter), Jupiter platform fee, USDC↔SOL leg, extra slippage per scenario, priority fee × compute units, base fee, token-account rent, deterministic failures and retries.
- **Real liquidity.** A sale cannot pay out more SOL than the vault actually holds, even if the virtual reserve would price it higher.
- **Pre-registration and holdout.** The example configuration belongs to the December 2026 study. The default mode restricts timestamped observations to exploration. Use a frozen copy for isolation. Explicit validation appends local start and outcome records. A single look is a research policy. Logs can be changed and reruns are technically possible.
- **Three scenarios.** `base`, `adverse` and `crisis` differ in latency, slippage, priority level, failure rate and rent handling.

Details: [docs/BACKTEST.md](docs/BACKTEST.md).

## Repository layout

```
record.py, recorder.toml      recorder CLI and configuration
backtest.py, backtest.toml    backtest CLI, costs, scenarios, pre-registered hypotheses
lp_test.py                    liquidity-provider test
wallet_probe.py               swap and wallet-flow reconstruction
src/recorder/                 discovery, account layouts, polling, quotes, storage, reports
src/backtest/                 data loading and the execution/portfolio engine
src/realtime/events.py        transaction-stream event decoder
src/risk/                     program ids, PDAs, base58 helpers, .env key loader
tests/                        offline tests (no network)
docs/                         recorder and backtest documentation, findings report
```

## Status and limitations

- v0.1 is a cleaned-up release of a working research codebase, not a polished library. Interfaces may change.
- The holdout date and pre-registered hypotheses in `backtest.toml` belong to the original study. Set your own before you test new ideas.
- Account layouts are decoded from observed data. The PumpSwap virtual-reserve field is our own decoding, not official documentation. Offline fixtures cover known layouts. Upstream changes may go undetected.
- Not modelled: Jito tips, sandwich (MEV) losses, real fill loss beyond the scenario assumptions.
- `wallet_probe.py` uses the run range and time split from `--config`. The historical example uses runs 3–5. The probe needs a frozen source. Stage 0 takes up to three distinct eligible pools. Use `--report-only` with a closed existing archive for an offline report. Other probe modes can consume credits.
- No dataset is bundled. A curated sample dataset is planned.

## License

MIT. See [LICENSE](LICENSE).
