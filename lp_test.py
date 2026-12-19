"""Pre-registered liquidity-provider test (docs/BACKTEST.md, 17 December 2026). Offline and read-only: no network,
no wallet, no orders. Uses the backtest engine's data, costs and execution model without changing them.

A position of 2.5 USDC is split by value: (q+v)/(2q+v) is bought as tokens through the engine's buy, the
rest becomes SOL; both are deposited in proportion to the real vaults (q real SOL, v virtual reserve),
giving a share s of each vault. Fees stay in the vaults, so the share collects them. Withdrawal and the
token sale happen in one transaction through the engine's sale rules.

  python lp_test.py                 exploration period (before holdout_start)
  python lp_test.py --holdout       the validation period, logged in reports/backtest_holdout.log
"""
import argparse
from contextlib import closing
from pathlib import Path
import statistics
import tomllib

from src.backtest.audit import check_target, validation

ROOT = Path(__file__).resolve().parent
HOLDOUT_LOG = ROOT / 'reports' / 'backtest_holdout.log'
LAMPORTS = 1e9
RULES = {'LP5': dict(decide_after_seconds=60, exit_after_seconds=360, min_price_ratio=0),
         'LP28': dict(decide_after_seconds=60, exit_after_seconds=1740, min_price_ratio=0)}
LIQUIDITY_MOVE = 0.005      # both vaults moving the same way by more than this between observations


def sol_leg(ex):
    return (ex.c['jupiter_fee_bps'] + ex.c['usdc_sol_bps']) / 10_000


def claim_share(pool, start, end, s):
    """Share s carried from start to end; a deposit or withdrawal by someone else (both vaults moving the
    same way) rescales it so that the value of our claim, 2q+v per unit of share at the pool price, is
    unchanged: the exact share rule of a pool with a virtual reserve is not known. Returns (share, events)."""
    events = 0
    prev = pool.token_vault.at(start), pool.quote_vault.at(start)
    for t in pool.observations(start, end):
        cur = pool.token_vault.at(t), pool.quote_vault.at(t)
        if None in prev or None in cur or not prev[0] or not prev[1]:
            prev = cur
            continue
        dx, dq = cur[0] / prev[0] - 1, cur[1] / prev[1] - 1
        if (dx > LIQUIDITY_MOVE and dq > LIQUIDITY_MOVE) or (dx < -LIQUIDITY_MOVE and dq < -LIQUIDITY_MOVE):
            s *= (2 * prev[1] + pool.virtual) / (2 * cur[1] + pool.virtual)
            events += 1
        prev = cur
    return s, events


def lp_trade(ex, pool, plan, usd):
    t_dec, t_exit = plan[0], plan[1]
    base = dict(pool=pool.id, mint=pool.mint, creator=pool.creator, decided=t_dec, usd=usd, events=0)
    def unavailable(reason, entered=None, costs=0.0):
        return dict(base, entered=entered, exited=None, ret=None, gross=None, fixed=costs,
                    status='censored', reason=reason)

    issue = ex.reference_issue(t_dec) or pool.reserve_issue(t_dec)
    if issue:
        return unavailable(issue)
    q0, v = pool.real_quote(t_dec), pool.virtual
    token_usd = usd * (q0 + v) / (2 * q0 + v)
    buy = ex.buy(pool, t_dec, token_usd)
    if buy.get('status') == 'censored':
        return unavailable(buy.get('reason') or 'unobserved buy', costs=buy['costs'])
    if buy['time'] is None:
        return dict(base, entered=None, exited=None, ret=-buy['costs'] / usd, status='buy failed', gross=0.0,
                    fixed=buy['costs'])
    tf = buy['time']
    issue = ex.reference_issue(tf) or pool.reserve_issue(tf)
    if issue:
        return unavailable(issue, tf, buy['costs'])
    sol_lamports = (usd - token_usd) * (1 - sol_leg(ex)) / ex.sol(tf) * LAMPORTS
    x, q = pool.token_vault.at(tf), pool.quote_vault.at(tf)
    s = min(buy['tokens'] / x, sol_lamports / q)
    spare_tokens, spare_lamports = buy['tokens'] - s * x, sol_lamports - s * q
    entry_costs = buy['costs'] + ex.network(tf) + ex.rent(tf)       # deposit instruction, LP token account
    paid = usd + entry_costs

    costs, attempt, t = 0.0, 0, max(t_exit, tf)
    while True:
        t += ex.s['latency_seconds']
        boundary = pool.end_reason == 'HOLDOUT_BOUNDARY' and t >= pool.end
        if t > pool.end or boundary:
            if boundary or pool.end < t_exit + ex.margin():
                return unavailable('interrupted observation', tf, entry_costs + costs)
            issue = ex.reference_issue(pool.end) or pool.reserve_issue(pool.end)
            if issue:
                return unavailable(issue, tf, entry_costs + costs)
            share, events = claim_share(pool, tf, pool.end, s)
            sol_usd = (share * pool.quote_vault.at(pool.end) + spare_lamports) / LAMPORTS * ex.sol(pool.end) \
                * (1 - sol_leg(ex))
            received = sol_usd - costs
            return dict(base, entered=tf, exited=pool.end, events=events, paid=paid, received=received,
                        gross=sol_usd, ret=(received - paid) / usd, status='unsellable', fixed=entry_costs + costs)
        issue = ex.reference_issue(t) or pool.reserve_issue(t)
        if issue:
            return unavailable(issue, tf, entry_costs + costs)
        costs += ex.network(t) * 2  # two network fee units per withdrawal/sale attempt
        attempt += 1
        if ex.failed(f'{pool.id}:lpexit', attempt - 1):
            continue
        share, events = claim_share(pool, tf, t, s)
        tokens = share * pool.token_vault.at(t) + spare_tokens
        lamports_claim = share * pool.quote_vault.at(t)
        out = pool.sell(t, tokens, ex.fee)
        if not 0 < out <= (pool.real_quote(t) or 0) - lamports_claim:
            continue                                                # the vault cannot pay; the transaction fails
        token_usd_out = out / LAMPORTS * ex.sol(t) * (1 - ex.side_cut()) * (1 - ex.haircut(pool, t))
        sol_usd = (lamports_claim + spare_lamports) / LAMPORTS * ex.sol(t) * (1 - sol_leg(ex))
        gross = token_usd_out + sol_usd
        received = gross
        if ex.s['reclaim_rent']:                                    # token account and LP token account
            received += 2 * ex.rent(t)
            costs += ex.network(t)
        received -= costs
        return dict(base, entered=tf, exited=t, events=events, paid=paid, received=received, gross=gross,
                    ret=(received - paid) / usd, status='sold', fixed=entry_costs + costs)


def halves(trades):
    xs = sorted(trades, key=lambda t: t['decided'])
    h = len(xs) // 2
    return [statistics.fmean(t['ret'] for t in part) if part else None for part in (xs[:h], xs[h:])]


def run(market, cfg, name, scenario):
    from src.backtest import engine
    ex = engine.Executor(market, cfg['costs'], cfg['scenario'][scenario], cfg['universe']['pool_fee_bps'])
    rule = RULES[name]
    plans, reasons = engine.candidates(market, rule, ex)
    size = cfg['portfolio']['start_usdc'] * cfg['portfolio']['position_share']
    lp, c0 = [], []
    for plan, pool in plans:
        position = lp_trade(ex, pool, plan, size)
        control = engine.trade(ex, pool, plan, size)
        if position['ret'] is None or control['ret'] is None:
            reason = position.get('reason') or control.get('reason') or 'unresolved pair'
            reasons[reason] = reasons.get(reason, 0) + 1
            continue
        lp.append(position)
        c0.append(control)
    return dict(name=name, scenario=scenario, rejected=reasons, lp=lp, c0=c0, summary=engine.summary(lp),
                c0_summary=engine.summary(c0), halves=halves(lp), c0_halves=halves(c0),
                event_pools=sum(1 for t in lp if t['events']))


def pct(x):
    return '-' if x is None else f'{x * 100:+.2f}%'


def render(res, market, period):
    lines = [f'Period: {period}, universe pools: {len(market.pools)}, excluded: {dict(market.skipped)}']
    for r in res:
        s, c = r['summary'], r['c0_summary']
        lines.append(f"\n{r['name']} / {r['scenario']}: candidates {s.get('n', 0)}, rejected {r['rejected']}")
        if not s.get('n'):
            continue
        lines.append(f"  LP: mean {pct(s['mean'])}  median {pct(s['median'])}  win {s['win']:.0%}  "
                     f"90% {pct(s['ci90'][0])} .. {pct(s['ci90'][1])}  95% {pct(s['ci95'][0])} .. {pct(s['ci95'][1])}")
        lines.append(f"      halves {pct(r['halves'][0])} | {pct(r['halves'][1])}  loss>=50% {s['big_loss']:.0%}  "
                     f"status {s['status']}  pools with liquidity events {r['event_pools']}")
        lines.append(f"  C0 same window: mean {pct(c['mean'])}  median {pct(c['median'])}  "
                     f"halves {pct(r['c0_halves'][0])} | {pct(r['c0_halves'][1])}")
    return '\n'.join(lines)


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument('--config', default=str(ROOT / 'backtest.toml'))
    ap.add_argument('--db', help='database path (default from the config)')
    ap.add_argument('--holdout', action='store_true', help='evaluate the validation period (logged)')
    a = ap.parse_args(argv)
    from src.backtest import data
    raw = Path(a.config).read_bytes()
    cfg = tomllib.loads(raw.decode('utf-8'))
    period = 'holdout' if a.holdout else 'explore'
    path = Path(a.db) if a.db else ROOT / cfg['data']['database']
    if a.holdout:
        check_target(ap, HOLDOUT_LOG, [path, a.config])
    with validation(a.holdout, HOLDOUT_LOG, path, raw, tool='lp', strategies=list(RULES),
                    scenarios=list(cfg['scenario']), since=None, csv=False,
                    holdout_start=cfg['data']['holdout_start'], first_run=cfg['data']['first_run']):
        with closing(data.connect(path)) as db:
            market = data.load(db, cfg['data']['first_run'], data.timestamp(cfg['data']['holdout_start']), period)
        if not market.pools:
            print('No eligible pools. Check first_run, holdout_start and the recorded cohorts.')
        res = [run(market, cfg, n, sc) for n in RULES for sc in cfg['scenario']]
        print(render(res, market, period))


if __name__ == '__main__':
    main()
