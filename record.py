"""Price path recorder. Read-only market data for offline research.

No wallet, no orders, no transactions. Writes only data/pathlog.db (see recorder.toml).

  python record.py --plan                 offline credit estimate, no network
  python record.py --pilot                15-minute pilot, then the integrity report
  python record.py --hours 168            one week of collection
  python record.py --report [--run N]     report of the last (or given) run, no network
"""
import argparse
import asyncio
from contextlib import closing
import logging
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parent


def open_store(cfg):
    from src.recorder.store import Store, connect
    path = ROOT / cfg['recorder']['database']
    path.parent.mkdir(parents=True, exist_ok=True)
    return connect(path)


def report(cfg, run=None):
    from src.recorder.report import analyze, latest_run, render
    with closing(open_store(cfg)) as db:
        run = run or latest_run(db)
        if not run:
            print('No recorder runs yet.')
            return 1
        out = analyze(db, run)
        print(render(out))
        return 0 if all(s != 'FAIL' for _, s, _ in out['checks']) else 1


async def collect(cfg, mode, duration):
    from src.recorder.discovery import Discovery
    from src.recorder.providers import Ledger, Providers
    from src.recorder.store import Store
    from src.recorder.tracker import Recorder
    from src.risk.config import api_key
    from src.utils.runtime import InstanceLock

    helius, jupiter = api_key(ROOT), api_key(ROOT, 'JUPITER_API_KEY')
    if not helius or not jupiter:
        print('Missing HELIUS_API_KEY or JUPITER_API_KEY in .env.')
        raise SystemExit(2)
    # One recorder per database: the credit ledger and run ids assume a single writer.
    with InstanceLock((ROOT / cfg['recorder']['database']).with_suffix('.lock')):
        with closing(open_store(cfg)) as db:
            store = Store(db)
            store.start(mode, cfg)
            ledger = Ledger(store, cfg['budget'])
            providers = Providers(ledger, helius, jupiter)
            recorder = Recorder(cfg, store, ledger, providers)
            discovery = Discovery(store, ledger, helius, recorder.on_events, cfg['recorder']['stall_seconds'])
            print(f'Recording run {store.run} ({mode}). Read-only. Ctrl+C stops cleanly.')
            try:
                reason = await recorder.run(discovery, duration)
            finally:
                await providers.close()
            print('Stopped:', reason)
            return store.run


def main():
    from src.recorder.config import load, pilot
    parser = argparse.ArgumentParser(description='Read-only price path recorder.')
    group = parser.add_mutually_exclusive_group()
    group.add_argument('--plan', action='store_true', help='offline credit estimate')
    group.add_argument('--pilot', action='store_true', help='15-minute pilot with short tracks')
    group.add_argument('--report', action='store_true', help='report of a run')
    parser.add_argument('--hours', type=float, help='collection length; default until Ctrl+C')
    parser.add_argument('--run', type=int, help='run id for --report')
    parser.add_argument('--config', default=str(ROOT / 'recorder.toml'))
    args = parser.parse_args()
    cfg = load(args.config)
    if args.plan:
        from src.recorder.report import plan, render_plan
        print('Full configuration:')
        print(render_plan(plan(cfg), cfg))
        print('\nPilot configuration:')
        print(render_plan(plan(pilot(cfg)), pilot(cfg)))
        return 0
    if args.report:
        return report(cfg, args.run)
    if args.hours is not None and not 0 < args.hours <= 24 * 14:
        parser.error('--hours must be between 0 and 336')
    logging.disable(logging.CRITICAL)
    if args.pilot:
        cfg = pilot(cfg)
        duration = cfg['pilot']['duration_seconds']
    else:
        duration = args.hours * 3600 if args.hours else None
    try:
        run = asyncio.run(collect(cfg, 'pilot' if args.pilot else 'collect', duration))
    except KeyboardInterrupt:
        run = None
        print('Stopped by operator.')
    except RuntimeError as exc:
        print(exc)  # another instance holds the lock
        return 2
    print()
    return report(cfg, run if isinstance(run, int) else None)


if __name__ == '__main__':
    sys.exit(main())
