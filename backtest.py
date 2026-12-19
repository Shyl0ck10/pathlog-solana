"""Offline backtest of the pre-registered hypotheses in backtest.toml over data/pathlog.db.

No network, no wallet, no orders. The database is opened read-only, so it can run while the recorder
records. By default only the exploration period (before holdout_start) is loaded.

  python backtest.py                                  all strategies, all scenarios, exploration period
  python backtest.py --strategy H1 --scenario base --trades reports/h1.csv
  python backtest.py --holdout                        the untouched validation period (logged; see docs/BACKTEST.md)
  python backtest.py --db frozen.db --archive wallet_probe.db   exploration with a local archive
"""
import argparse
import csv
from contextlib import closing
from datetime import datetime
from pathlib import Path
import sys
import tomllib

from src.backtest.audit import check_target, validation

ROOT = Path(__file__).resolve().parent
HOLDOUT_LOG = ROOT / 'reports' / 'backtest_holdout.log'


def pct(x, digits=2):
    return '-' if x is None else f'{x * 100:+.{digits}f}%'


def render(res, market, period):
    lines = []
    when = lambda t: datetime.fromtimestamp(t).strftime('%d.%m %H:%M')
    pools = market.pools
    span = f'{when(min(p.admitted for p in pools))} - {when(max(p.admitted for p in pools))}' if pools else 'none'
    lines.append(f'Period: {period} ({span}), universe pools: {len(pools)}, excluded: {dict(market.skipped)}')
    lines.append(f"Recovered open tracks with confirmed vault reads: "
                 f"{sum(p.end_reason == 'OBSERVATION_END' for p in pools)}")
    if market.recovery:
        archive = market.recovery
        lines.append(f"Archive: block second end + {archive['delay']}s. No reconstructed Jupiter quotes.")
        for tid, entry in archive['restored'].items():
            lines.append(f"  RECONSTRUCTED {tid}: {entry['matches']} matched, {entry['points']} extra observations")
        lines.append(f"  UNRESOLVED paths: {archive['unresolved']}")
    for r in res:
        s, p = r['summary'], r['portfolio']
        lines.append(f"\n{r['strategy']} / {r['scenario']}: candidates {s['n']}, rejected {r['rejected']}")
        if s['n']:
            lines.append(f"  per trade at {r['size']:.2f} USDC: mean {pct(s['mean'])}  median {pct(s['median'])}  "
                         f"win {s['win']:.0%}  loss>=50% {s['big_loss']:.0%}  without best 2% {pct(s['mean_without_top2pct'])}")
            lines.append(f"  mean, hour-block bootstrap: 90% {pct(s['ci90'][0])} .. {pct(s['ci90'][1])}  "
                         f"95% {pct(s['ci95'][0])} .. {pct(s['ci95'][1])}  tokens {s['tokens']}  status {s['status']}")
        full = r['full_window']
        if full['n'] != s['n']:
            lines.append(f"  includes {s['n'] - full['n']} short-window stop exits. "
                         f"Full window alone: n={full['n']}, mean {pct(full.get('mean'))}")
        final = f"{p['final']:.2f}" if p['final'] is not None else f"unknown (interrupted, pools {p['unresolved']})"
        lines.append(f"  chronological portfolio: final {final}  completed {p['trades']}  buy failures {p['buy_failures']}  "
                     f"max drawdown to last observation {p['max_drawdown']:.0%}  skipped {p['skipped']}")
        if r['uncertainty'] is not None:
            u = r['uncertainty']
            restored = [t['pool'] for t in r['trades'] if t['source'] == 'RECONSTRUCTED']
            lines.append(f"  fixed-size RECONSTRUCTED {restored}, UNRESOLVED exits {[t['pool'] for t in u['missing']]}")
            if u.get('unknown_entries'):
                lines.append(f"  UNRESOLVED buys {[t['pool'] for t in u['unknown_entries']]}")
            if p['interrupted']:
                tr = p['interrupted']
                lines.append(f"  account blocked at pool {tr['pool']}, cash committed {tr['at_risk']:.4f} USDC"
                             f" ({tr.get('reason') or 'interrupted'})")
            for row in u['scenarios']:
                value = 'unknown' if row['final'] is None else f"{row['final']:.4f}"
                lines.append(f"  HYPOTHETICAL {row['shock']:+.0%} on committed cash: "
                             f"mean {pct(row['fixed_mean'])}, account {value}, adjusted pools {row['adjusted']}")
        w = r['window_portfolio']
        if w is not p and w['final'] is not None:
            lines.append(f"  retrospective full-window subset only: final {w['final']:.2f}, trades {w['trades']}")
        lines.append(f"  approximate full-window ruin estimate (resampled hours): {pct(r['ruin'])}")
        mc = r['model_check']
        if mc:
            lines.append(f"  model vs Jupiter at exit: median {mc['median']:.2%}, p90 {mc['p90']:.2%} (n={mc['n']})")
    return '\n'.join(lines)


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument('--config', default=str(ROOT / 'backtest.toml'))
    ap.add_argument('--db', help='database path (default from the config)')
    ap.add_argument('--archive', help='local wallet_probe snapshot for --db, exploration only. '
                                     'Both files must be closed snapshots.')
    ap.add_argument('--strategy', help='comma separated, default all')
    ap.add_argument('--scenario', help='comma separated, default all')
    ap.add_argument('--holdout', action='store_true', help='evaluate the validation period instead (logged)')
    ap.add_argument('--since', help='only pools seen from this ISO time on, e.g. 2026-12-15T07:43:34+03:00')
    ap.add_argument('--trades', help='write the fixed-size candidate trades to this CSV file, and the portfolio '
                    'trades next to it (<name>_portfolio.csv)')
    a = ap.parse_args(argv)
    if a.archive and (a.holdout or not a.db):
        ap.error('--archive requires an explicit exploration --db and cannot use --holdout')
    raw = Path(a.config).read_bytes()
    cfg = tomllib.loads(raw.decode('utf-8'))
    strategies = a.strategy.split(',') if a.strategy else list(cfg['strategy'])
    scenarios = a.scenario.split(',') if a.scenario else list(cfg['scenario'])
    for name in strategies:
        if name not in cfg['strategy']:
            sys.exit(f'unknown strategy {name}')
    for name in scenarios:
        if name not in cfg['scenario']:
            sys.exit(f'unknown scenario {name}')
    path = Path(a.db) if a.db else ROOT / cfg['data']['database']
    inputs = [path, Path(a.config)] + ([Path(a.archive)] if a.archive else [])
    if a.holdout:
        check_target(ap, HOLDOUT_LOG, inputs)
    if a.trades:
        out = Path(a.trades)
        portfolio = out.with_name(out.stem + '_portfolio' + out.suffix)
        for dest in (out, portfolio):
            check_target(ap, dest, inputs + [HOLDOUT_LOG], fresh=True)
    with validation(a.holdout, HOLDOUT_LOG, path, raw, tool='backtest', strategies=strategies,
                    scenarios=scenarios, since=a.since, csv=bool(a.trades),
                    holdout_start=cfg['data']['holdout_start'], first_run=cfg['data']['first_run']):
        evaluate(a, cfg, strategies, scenarios, path, (out, portfolio) if a.trades else None)


def evaluate(a, cfg, strategies, scenarios, path, outputs):
    from src.backtest import data, engine, recovery
    period = 'holdout' if a.holdout else 'explore'
    open_db = recovery.snapshot if a.archive else data.connect
    with closing(open_db(path)) as db:
        market = data.load(db, cfg['data']['first_run'], data.timestamp(cfg['data']['holdout_start']), period,
                           data.timestamp(a.since) if a.since else None)
        if a.archive:
            horizon = (max(cfg['strategy'][s]['exit_after_seconds'] for s in strategies)
                       + engine.MAX_TRIES * max(cfg['scenario'][s]['latency_seconds'] for s in scenarios))
            with closing(recovery.snapshot(a.archive)) as archive:
                market = recovery.restore(market, db, archive, horizon)
    if not market.pools:
        print("No eligible pools. Check [data] first_run, holdout_start, --since and the recorded cohorts.")
    res = [engine.run(market, cfg, s, sc) for s in strategies for sc in scenarios]
    print(render(res, market, period))
    if outputs:
        out, portfolio = outputs
        out.parent.mkdir(parents=True, exist_ok=True)
        keys = ['strategy', 'scenario', 'pool', 'mint', 'creator', 'decided', 'entered', 'exited', 'usd', 'paid',
                'received', 'ret', 'status', 'resolved', 'exit_decision', 'short_window',
                'decision_source', 'entry_source', 'source', 'at_risk', 'reason']
        for path, field in ((out, 'trades'), (portfolio, 'portfolio')):
            with path.open('x', newline='', encoding='utf-8') as f:
                w = csv.DictWriter(f, keys, extrasaction='ignore')
                w.writeheader()
                for r in res:
                    if field == 'portfolio':
                        records = list(r['portfolio']['executed'])
                        if r['portfolio']['interrupted']:
                            records.append(r['portfolio']['interrupted'])
                    else:
                        records = list(r['trades'])
                        if r['uncertainty']:
                            records.extend(r['uncertainty']['missing'])
                            records.extend(r['uncertainty'].get('unknown_entries', []))
                    for t in sorted(records, key=lambda tr: tr['decided']):
                        w.writerow(dict(t, strategy=r['strategy'], scenario=r['scenario']))
        print(f'\nTrades written to {out} and {portfolio}')


if __name__ == '__main__':
    main()
