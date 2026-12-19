"""Integrity report for a recorder run and an offline credit plan. No network access."""
from bisect import bisect_right
from collections import Counter, defaultdict
import base64
import json
import math
import statistics

from . import layouts as L
from .store import unpack
from .safety import public_cohort, safe_status

PLAN = {'helius': 10_000_000, 'jupiter': 25_000_000}  # Developer plans, credits per month
FAST_ROLES = ('curve', 'token_vault', 'quote_vault')


def pct(values, p):
    v = sorted(values)
    return v[min(len(v) - 1, math.ceil(p / 100 * len(v)) - 1)] if v else None


def fmt(x, digits=2):
    return '-' if x is None else (f'{x:,.{digits}f}' if isinstance(x, float) else f'{x:,}')


def latest_run(db):
    row = db.execute('SELECT max(id) FROM runs').fetchone()
    return row[0]


def analyze(db, run):
    r = db.execute('SELECT * FROM runs WHERE id=?', (run,)).fetchone()
    if not r:
        raise ValueError('Unknown run')
    cfg = json.loads(r['config'])
    rc = cfg['recorder']
    end = r['ended'] or db.execute('SELECT max(requested) FROM polls WHERE run=?', (run,)).fetchone()[0] or r['started']
    hours = max(1e-9, (end - r['started']) / 3600)
    out = dict(run=run, mode=r['mode'], reason=r['reason'], hours=hours, checks=[])

    # Discovery
    gaps = db.execute('SELECT start,coalesce(end,?) e,start_slot,end_slot,detail FROM gaps WHERE run=?', (end, run)).fetchall()
    gap_seconds = sum(max(0, g['e'] - g['start']) for g in gaps)
    out['discovery_uptime'] = 1 - gap_seconds / (hours * 3600)
    out['gaps'] = [dict(seconds=round(g['e'] - g['start'], 1), start_slot=g['start_slot'], end_slot=g['end_slot'],
                        detail=g['detail']) for g in gaps]
    out['connections'] = dict(Counter(x[0] for x in db.execute('SELECT state FROM connections WHERE run=?', (run,))))
    out['events'] = {f'{k}/{p}': n for k, p, n in db.execute(
        'SELECT kind,protocol,count(*) FROM discoveries WHERE run=? GROUP BY 1,2', (run,))}
    out['decisions'] = defaultdict(dict)
    for cohort, decision, n in db.execute(
            "SELECT coalesce(cohort,'-'),decision,count(*) FROM discoveries WHERE run=? GROUP BY 1,2", (run,)):
        out['decisions'][cohort][decision] = n

    # Tracks
    tracks = {t['id']: t for t in db.execute('SELECT * FROM tracks WHERE run=?', (run,))}
    accounts = defaultdict(list)
    for a in db.execute('SELECT a.* FROM accounts a JOIN tracks t ON t.id=a.track WHERE t.run=?', (run,)):
        accounts[a['track']].append(a)
    by = defaultdict(lambda: dict(n=0, ends=Counter(), resolved=0, position=0, promoted=0))
    for t in tracks.values():
        s = by[t['cohort']]
        s['n'] += 1
        s['ends'][t['end_reason'] or 'OPEN'] += 1
        roles = {a['role'] for a in accounts[t['id']]}
        if t['method'] != 'reserves' or 'curve' in roles or 'token_vault' in roles:
            s['resolved'] += 1
        s['position'] += t['position_atomic'] is not None
        s['promoted'] += t['promoted'] is not None
    out['tracks'] = {k: dict(v, ends=dict(v['ends'])) for k, v in by.items()}

    # Polls
    polls = db.execute('SELECT id,due,requested,received,slot,status,members FROM polls WHERE run=? ORDER BY requested',
                       (run,)).fetchall()
    ok = [p for p in polls if p['status'] == 'OK']
    errors = Counter(safe_status(p['status']) for p in polls if p['status'] != 'OK')
    out['polls'] = dict(n=len(polls), ok=len(ok), errors=dict(errors),
                        latency_p50=pct([p['received'] - p['requested'] for p in ok], 50),
                        latency_p95=pct([p['received'] - p['requested'] for p in ok], 95),
                        lag_p95=pct([p['requested'] - p['due'] for p in polls], 95),
                        accounts_per_call=statistics.mean(len(p['members']) // 4 for p in ok) if ok else None)
    top, regressions = 0, 0
    for p in ok:
        if p['slot'] < top - 20:
            regressions += 1
        top = max(top, p['slot'])
    out['polls']['slot_regressions'] = regressions

    # Coverage: share of each fast account's life with confirmations no further apart than 2x its slowest interval.
    seen = defaultdict(list)
    for p in ok:
        for aid in unpack(p['members']):
            seen[aid].append(p['received'])
    limit = 2 * rc['idle_seconds'] + rc['fast_seconds']
    covered = total = 0.0
    worst = []
    for tid, rows in accounts.items():
        for a in rows:
            if a['role'] not in FAST_ROLES or a['class'] == 'screen':
                continue
            start, stop = a['added'], a['removed'] or end
            times = [x for x in seen.get(a['id'], []) if start <= x <= stop]
            life = max(1e-9, stop - start)
            edges = [start] + times + [stop]
            excess = sum(max(0, b - x - limit) for x, b in zip(edges, edges[1:]))
            covered += life - excess if times else 0
            total += life
            if times:
                worst.append(max(b - x for x, b in zip(edges, edges[1:])))
    out['coverage'] = covered / total if total else None
    out['max_confirmation_gap_p95'] = pct(worst, 95)

    # Quotes
    q = db.execute('SELECT q.kind,q.status,count(*) n FROM quotes q JOIN tracks t ON t.id=q.track WHERE t.run=? '
                   'GROUP BY 1,2', (run,)).fetchall()
    out['quotes'] = defaultdict(dict)
    for row in q:
        totals = out['quotes'][row['kind']]
        label = safe_status(row['status'])
        totals[label] = totals.get(label, 0) + row['n']
    # Account membership is only known for successful polls. Selection and completion
    # count tracks, not unique mints, submissions or continuous seconds of data.
    observed = {tid for tid, rows in accounts.items() if any(a['id'] in seen for a in rows)}
    observed.update(row[0] for row in db.execute(
        'SELECT DISTINCT q.track FROM quotes q JOIN tracks t ON t.id=q.track '
        'WHERE t.run=? AND q.requested IS NOT NULL', (run,)))
    out['funnel'] = dict(decoded_events=sum(out['events'].values()), selected_tracks=len(tracks),
                         observed_tracks=len(observed),
                         full_tracks=sum(t['end_reason'] == 'COMPLETE' for t in tracks.values()))
    path = [v for k, d in out['quotes'].items() if k in ('PATH_SELL', 'CAL_SELL') for v in [d]]
    sched = sum(sum(d.values()) for d in path)
    missed = sum(d.get('MISSED_LATE', 0) for d in path)
    out['quote_missed_share'] = missed / sched if sched else None
    out['calibration'] = calibrate(db, run, cfg, tracks, accounts, polls)
    out['promotions_lost'] = db.execute("""SELECT COUNT(*) FROM tracks WHERE run=? AND promoted IS NULL
        AND json_extract(info, '$.promotion_deferred') IS NOT NULL""", (run,)).fetchone()[0]

    # References
    out['references'] = {f'{k}/{s}': n for k, s, n in db.execute(
        'SELECT kind,status,count(*) FROM references_ WHERE run=? GROUP BY 1,2', (run,))}
    fees = [json.loads(x[0]) for x in db.execute(
        "SELECT payload FROM references_ WHERE run=? AND kind='PRIORITY_FEE' AND status='OK' AND payload IS NOT NULL", (run,))]
    levels = [f.get('priorityFeeLevels') or {} for f in fees]
    out['priority_fee_median'] = {k: statistics.median(l[k] for l in levels if k in l)
                                  for k in ('medium', 'high', 'veryHigh') if any(k in l for l in levels)}

    # Credits
    use = defaultdict(lambda: defaultdict(int))
    for prov, method, credits in db.execute('SELECT provider,method,sum(credits) FROM usage WHERE run=? GROUP BY 1,2', (run,)):
        use[prov][method] = credits
    out['credits'] = {p: dict(m) for p, m in use.items()}
    out['projection'] = {p: dict(per_hour=sum(m.values()) / hours, week=sum(m.values()) / hours * 168,
                                 plan_share_week=sum(m.values()) / hours * 168 / PLAN[p]) for p, m in use.items()}
    checks(out, rc)
    return out


VIRTUAL_FIT = 5


def pool_virtual(track):
    """(flag, virtual quote reserve) from the raw pool account in tracks.info, if it was recorded."""
    try:
        raw = json.loads(track['info'] or '{}').get('pool_data')
    except (ValueError, TypeError):
        return None
    return L.pumpswap_virtual(base64.b64decode(raw)) if raw else None


def virtual_reserves(db, run, fee_bps):
    """Per graduated PumpSwap pool: virtual quote reserve (atomic) implied by Jupiter's legs on that pool,
    median over stable windows. For backtests: model price = cp_out(token, quote + virtual, amount, fee)."""
    polls = {r[0]: r[1] for r in db.execute('SELECT id, received FROM polls WHERE run=?', (run,))}
    out = {}
    for t in db.execute("""SELECT id, mint, pool FROM tracks WHERE run=? AND kind='MIGRATION' AND quote_mint=?""",
                        (run, L.WSOL)).fetchall():
        roles = dict(db.execute('SELECT role, id FROM accounts WHERE track=?', (t[0],)).fetchall())
        if 'token_vault' not in roles or 'quote_vault' not in roles:
            continue
        series = {}
        for role in ('token_vault', 'quote_vault'):
            rows = db.execute('SELECT poll, a FROM states WHERE account=? ORDER BY poll', (roles[role],)).fetchall()
            series[role] = ([polls.get(r[0], 0) for r in rows], [r[1] for r in rows])
        values = []
        for requested, received, route in db.execute("""SELECT requested, received, route FROM quotes
                WHERE track=? AND status='QUOTED' AND route LIKE '[{%'""", (t[0],)):
            legs = [x for x in json.loads(route) if x.get('amm') == t[2] and x.get('input') == t[1]]
            state = []
            for role in ('token_vault', 'quote_vault'):
                times, vals = series[role]
                i = bisect_right(times, requested) - 1
                if i < 0 or vals[i] is None or times[i] > requested - 1 or (
                        i + 1 < len(times) and times[i + 1] <= (received or requested) + 1):
                    break
                state.append(int(vals[i]))
            if not legs or len(state) < 2 or state[1] <= 0:
                continue
            leg_in = sum(int(x['in_amount']) for x in legs)
            net = leg_in * (10_000 - fee_bps) // 10_000
            if net > 0:
                values.append(sum(int(x['out_amount']) for x in legs) * (state[0] + net) / net - state[1])
        if len(values) >= VIRTUAL_FIT:
            out[t[0]] = int(statistics.median(values))
    return out


def calibrate(db, run, cfg, tracks, accounts, polls):
    """Reserve model vs Jupiter.

    Primary: the route leg that trades on the tracked pool itself, in quote atomic units (no USD
    conversion, no other venues). Fallback for routes without legs: USD value of the whole route.
    Only windows in which the pool state did not change within 1 s of the quote count as stable.
    """
    model = cfg['model']
    when = {p['id']: p['received'] for p in polls}
    sol = [(x[0], x[1]) for x in db.execute(
        "SELECT at,value FROM references_ WHERE run=? AND kind='SOL_USD' AND status='OK' ORDER BY at", (run,))]
    sol_t = [x[0] for x in sol]
    hist = {}

    def history(aid):
        if aid not in hist:
            rows = db.execute('SELECT * FROM states WHERE account=? ORDER BY poll', (aid,)).fetchall()
            hist[aid] = ([when.get(r['poll'], 0) for r in rows], rows)
        return hist[aid]

    def at(aid, t0, t1):
        """State at t0 and whether it was unchanged from t0-1 to t1+1."""
        times, rows = history(aid)
        i = bisect_right(times, t0) - 1
        if i < 0:
            return None, False
        stable = times[i] <= t0 - 1 and (i + 1 >= len(times) or times[i + 1] > t1 + 1)
        return rows[i], stable

    def after(aid, t0, t1):
        """The first state confirmed after t0, if it came within 2 s of the quote's response."""
        times, rows = history(aid)
        i = bisect_right(times, t0)
        return rows[i] if i < len(times) and times[i] <= t1 + 2 else None

    # Quote currency per curve track over its whole history: the Jupiter leg on the curve is decisive;
    # otherwise any state whose real reserve is not held as lamports marks it as priced in another token.
    currency = {}
    for t in tracks.values():
        if t['kind'] != 'TOKEN_CREATED':
            continue
        roles = {a['role']: a['id'] for a in accounts[t['id']]}
        if 'curve' not in roles:
            continue
        found = None
        for (route,) in db.execute("SELECT route FROM quotes WHERE track=? AND status='QUOTED' AND route LIKE '[{%'",
                                   (t['id'],)):
            found = L.leg_quote_mint(json.loads(route), t['pool'], t['mint'])
            if found:
                break
        if not found:
            in_sol = all(L.sol_quoted(dict(virtual_sol=int(x['b']), real_sol=int(x['d'])), x['e'])
                         for x in history(roles['curve'])[1] if x['flag'] == 0)
            found = L.WSOL if in_sol else 'other'
        currency[t['id']] = found

    groups = defaultdict(lambda: dict(err=[], stable=[], fee=[], bracket=[], elsewhere=0))
    # Graduated PumpSwap pools price with a virtual quote reserve on top of the vault (run 2: ~17.5 SOL,
    # constant per pool). It is fitted on a pool's first stable legs and tested on its later ones.
    fitted = defaultdict(list)
    excluded = Counter()
    failed = Counter()
    for row in db.execute("""SELECT q.* FROM quotes q JOIN tracks t ON t.id=q.track WHERE t.run=?
            AND q.kind IN ('CAL_SELL','ENTRY_SELL','PATH_SELL') AND q.requested IS NOT NULL
            ORDER BY q.track, q.requested""", (run,)):
        t = tracks[row['track']]
        roles = {a['role']: a['id'] for a in accounts[t['id']]}
        t0, t1 = row['requested'], row['received'] or row['requested']
        if 'curve' in roles:
            s, stable = at(roles['curve'], t0, t1)
            if not s or s['flag'] != 0:
                continue
            state = dict(virtual_token=int(s['a']), virtual_sol=int(s['b']), real_token=int(s['c']), real_sol=int(s['d']))
            if currency.get(t['id']) != L.WSOL:
                excluded['non-SOL curve'] += 1
                continue
            venue, fee, reserve = 'Pump.fun curve', model['pump_curve_fee_bps'], state['real_sol']
            price = lambda tokens, f: L.curve_sell(state, tokens, f)
            n = after(roles['curve'], t0, t1)
            later = None
            if n is not None and n['flag'] == 0:
                ns = dict(virtual_token=int(n['a']), virtual_sol=int(n['b']), real_token=int(n['c']), real_sol=int(n['d']))
                later = lambda tokens, f: L.curve_sell(ns, tokens, f)
            # Jupiter prices curves on virtual reserves. When the real SOL reserve caps a sale of a
            # position that was never bought into the curve, neither side is executable: not comparable.
            uncapped = lambda tokens: state['virtual_sol'] * tokens // (state['virtual_token'] + tokens)
        elif 'token_vault' in roles and 'quote_vault' in roles:
            (a, sa), (b, sb) = at(roles['token_vault'], t0, t1), at(roles['quote_vault'], t0, t1)
            if not a or not b or a['flag'] or b['flag']:
                continue
            stable = sa and sb
            tok, quo = int(a['a']), int(b['a'])
            venue = 'PumpSwap ' + ('graduated' if t['kind'] == 'MIGRATION' else 'other') if t['protocol'] in (
                'Pump.fun', 'PumpSwap') else t['protocol']
            fee = model['pumpswap_fee_bps'] if venue.startswith('PumpSwap') else model['cpmm_fee_bps']
            # Raw pool account (recorded from run 3): graduated pools add a virtual quote reserve.
            decoded = pool_virtual(t) if venue.startswith('PumpSwap') else None
            virtual = 0
            if decoded is not None and venue == 'PumpSwap graduated':
                flag, field = decoded
                fee = model.get('pumpswap_graduated_fee_bps', 125)  # runs before run 4 did not store it
                if flag:
                    venue = 'PumpSwap graduated, flag 1 (not modelled)'
                else:
                    virtual = max(field, 0)
                    venue = 'PumpSwap graduated (virtual reserve)'
            reserve = quo  # real quote reserve: what a sale can actually take out
            price = lambda tokens, f: L.cp_out(tok, quo + virtual, tokens, f)
            na, nb = after(roles['token_vault'], t0, t1), after(roles['quote_vault'], t0, t1)
            later = None
            if (na is not None or nb is not None) and not (na and na['flag']) and not (nb and nb['flag']):
                ntok, nquo = int((na or a)['a']), int((nb or b)['a'])
                later = lambda tokens, f: L.cp_out(ntok, nquo + virtual, tokens, f)
            uncapped = lambda tokens: 0
        else:
            continue
        if row['status'] != 'QUOTED':
            if row['status'] != 'MISSED_LATE':
                if reserve < 10_000_000:  # under 0.01 SOL: no exit liquidity on the pool
                    reason = 'drained pool'
                elif row['in_atomic'] and uncapped(int(row['in_atomic'])) > reserve:
                    reason = 'sale exceeds real reserve'
                else:
                    reason = safe_status(row['error'] or row['status'])
                failed[(venue, reason)] += 1
            continue
        g = groups[venue]
        route = json.loads(row['route']) if row['route'] else []
        if route and isinstance(route[0], dict):
            legs = [x for x in route if x.get('amm') == t['pool'] and x.get('input') == t['mint']]
            if not legs:
                g['elsewhere'] += 1
                continue
            leg_in = sum(int(x['in_amount']) for x in legs)
            leg_out = sum(int(x['out_amount']) for x in legs)
            if leg_out <= 0:
                continue
            if uncapped(leg_in) > reserve:
                excluded['curve reserve cap'] += 1
                continue
            err = (price(leg_in, fee) - leg_out) / leg_out * 100
            # Jupiter may already see the next confirmed state. The closer of the two bracketing states
            # measures the model itself; the gap to the earlier one is the cost of the poll interval.
            best, gross = err, price(leg_in, 0)
            if later is not None:
                err_later = (later(leg_in, fee) - leg_out) / leg_out * 100
                if abs(err_later) < abs(best):
                    best, gross = err_later, later(leg_in, 0)
            g['bracket'].append(best)
            if venue == 'PumpSwap graduated' and decoded is None and t['quote_mint'] == L.WSOL:
                net = leg_in * (10_000 - fee) // 10_000
                sample = fitted[t['id']]
                if len(sample) >= VIRTUAL_FIT:
                    v = statistics.median(sample)
                    errs = [(L.cp_out(tok, quo + int(v), leg_in, fee) - leg_out) / leg_out * 100]
                    if later is not None:
                        errs.append((L.cp_out(ntok, nquo + int(v), leg_in, fee) - leg_out) / leg_out * 100)
                    groups['PumpSwap graduated + fitted reserve']['bracket'].append(min(errs, key=abs))
                    groups['PumpSwap graduated + fitted reserve']['err'].append(errs[0])
                    if stable:
                        groups['PumpSwap graduated + fitted reserve']['stable'].append(errs[0])
                elif stable and net > 0 and quo > 0:
                    sample.append(leg_out * (tok + net) / net - quo)
            if gross > 0:  # one pool, the bracketing state: the fee Jupiter applied
                g['fee'].append((1 - leg_out / gross) * 10_000)
        else:
            if t['quote_mint'] not in (L.WSOL, None) and 'curve' not in roles:
                continue
            i = bisect_right(sol_t, t0) - 1
            actual = int(row['out_atomic']) / 1e6
            if i < 0 or actual <= 0:
                continue
            if uncapped(int(row['in_atomic'])) > reserve:
                excluded['curve reserve cap'] += 1
                continue
            err = (price(int(row['in_atomic']), fee) / 1e9 * sol[i][1] - actual) / actual * 100
            venue_usd = groups[venue + ' (USD, legacy)']
            venue_usd['err'].append(err)
            if stable:
                venue_usd['stable'].append(err)
            continue
        g['err'].append(err)
        if stable:
            g['stable'].append(err)
    out = {}
    for venue, g in groups.items():
        use = g['stable'] if len(g['stable']) >= 5 else g['err']
        if not use and not g['elsewhere']:
            continue
        out[venue] = dict(n=len(g['err']), stable=len(g['stable']), routed_elsewhere=g['elsewhere'],
                          model_abs_pct=statistics.median(map(abs, g['bracket'])) if g['bracket'] else None,
                          model_p90_abs_pct=pct(list(map(abs, g['bracket'])), 90) if g['bracket'] else None,
                          median_error_pct=statistics.median(use) if use else None,
                          median_abs_pct=statistics.median(map(abs, use)) if use else None,
                          p90_abs_pct=pct(list(map(abs, use)), 90) if use else None,
                          implied_fee_bps=statistics.median(g['fee']) if g['fee'] else None)
    virtual = [statistics.median(v) / 1e9 for v in fitted.values() if len(v) >= VIRTUAL_FIT]
    quoted = Counter('SOL' if m == L.WSOL else 'USDC' if m == L.USDC else 'other' for m in currency.values())
    return dict(venues=out, excluded=dict(excluded), curve_quote=dict(quoted),
                virtual_reserve_sol=dict(pools=len(virtual), median=statistics.median(virtual), p10=pct(virtual, 10),
                                         p90=pct(virtual, 90)) if virtual else None,
                failed_sells={f'{v}: {r}': n for (v, r), n in failed.items()})


def checks(out, rc):
    def add(name, ok, value, warn_only=False):
        out['checks'].append((name, 'PASS' if ok else ('WARN' if warn_only else 'FAIL'), value))
    add('Discovery stream uptime >= 95%', out['discovery_uptime'] >= .95, f"{out['discovery_uptime']:.1%}")
    add('Discovery events received', sum(out['events'].values()) > 0, sum(out['events'].values()))
    p = out['polls']
    add('Account polls succeed >= 98%', p['n'] and p['ok'] / p['n'] >= .98, f"{p['ok']}/{p['n']}")
    add('Poll latency p95 <= 1.5 s', p['latency_p95'] is not None and p['latency_p95'] <= 1.5, fmt(p['latency_p95']))
    add('Poll start lag p95 <= 1 s', p['lag_p95'] is not None and p['lag_p95'] <= 1, fmt(p['lag_p95']))
    add('No slot regressions >20', p['ok'] and p['slot_regressions'] == 0,
        p['slot_regressions'] if p['ok'] else 'no samples', warn_only=not p['ok'])
    add('Fast account coverage >= 98%', out['coverage'] is not None and out['coverage'] >= .98,
        '-' if out['coverage'] is None else f"{out['coverage']:.2%}")
    resolved = [(s['resolved'], s['n']) for s in out['tracks'].values()]
    n = sum(x[1] for x in resolved)
    add('Tracks resolved >= 95%', n and sum(x[0] for x in resolved) / n >= .95, f'{sum(x[0] for x in resolved)}/{n}')
    capacity = sum(d.get('CAPACITY', 0) for d in out['decisions'].values())
    add('No capacity drops', capacity == 0, capacity, warn_only=True)
    lost = out.get('promotions_lost', 0)
    add('No promotions lost to capacity', lost == 0, lost, warn_only=True)
    late = out['quote_missed_share']
    add('Late misses <= 5% of logged path quotes', late is not None and late <= .05,
        'no samples' if late is None else f"{late:.1%}", warn_only=late is None)
    cal = out['calibration']['venues']
    measured = {k: (c['model_abs_pct'] if c['model_abs_pct'] is not None else c['median_abs_pct'], c['n'])
                for k, c in cal.items() if 'not modelled' not in k
                and (c['median_abs_pct'] is not None or c['model_abs_pct'] is not None)}
    add('Reserve model within 3% of Jupiter (median; same-pool leg, bracketing state)',
        bool(measured) and all(v <= 3 for v, _ in measured.values()),
        ', '.join(f'{k}: {v:.2f}% (n={n})' for k, (v, n) in measured.items()) or 'no samples', warn_only=True)
    other = {k: n for k, n in out['calibration']['failed_sells'].items()
             if 'drained pool' not in k and 'exceeds real reserve' not in k}
    add('Sell quotes fail only where the pool cannot pay', not other, ', '.join(f'{k}={n}' for k, n in other.items()) or 0,
        warn_only=True)
    proj = out['projection']
    add('Weekly Helius projection <= 30% of monthly plan', 'helius' in proj and proj['helius']['plan_share_week'] <= .3,
        f"{proj['helius']['week']:,.0f}" if 'helius' in proj else '-')


def render(out):
    lines = [f"Run {out['run']} ({out['mode']}), {out['hours'] * 60:.1f} min, stop: {out['reason']}", '']
    lines += ['Checks'] + [f'  [{s}] {n}: {v}' for n, s, v in out['checks']] + ['']
    lines.append(f"Discovery uptime {out['discovery_uptime']:.2%}; gaps {len(out['gaps'])}; connections {out['connections']}")
    lines.append('Events: ' + ', '.join(f'{k}={v}' for k, v in sorted(out['events'].items())))
    lines.append('Coverage counts: ' + ', '.join(f'{k}={v}' for k, v in out['funnel'].items()))
    lines.append('Decisions:')
    for cohort, d in sorted(out['decisions'].items()):
        lines.append(f'  {cohort}: ' + ', '.join(f'{k}={v}' for k, v in sorted(d.items())))
    lines.append('Tracks:')
    for cohort, s in sorted(out['tracks'].items()):
        lines.append(f"  {cohort}: n={s['n']} resolved={s['resolved']} quoted={s['position']} promoted={s['promoted']} ends={s['ends']}")
    p = out['polls']
    lines.append(f"Polls: {p['ok']}/{p['n']} ok, errors {p['errors']}, latency p50/p95 {fmt(p['latency_p50'])}/"
                 f"{fmt(p['latency_p95'])} s, accounts/call {fmt(p['accounts_per_call'], 1)}")
    lines.append('Coverage: ' + ('-' if out['coverage'] is None else f"{out['coverage']:.2%}") +
                 f", p95 longest confirmation gap {fmt(out['max_confirmation_gap_p95'])} s")
    lines.append('Quotes: ' + '; '.join(f'{k} {dict(v)}' for k, v in sorted(out['quotes'].items())))
    lines.append('Calibration (reserve model vs Jupiter):')
    for k, v in sorted(out['calibration']['venues'].items()):
        lines.append(f'  {k}: ' + ', '.join(f'{m}={round(x, 3) if isinstance(x, float) else x}' for m, x in v.items()))
    if out['calibration'].get('virtual_reserve_sol'):
        v = out['calibration']['virtual_reserve_sol']
        lines.append(f"  graduated PumpSwap virtual quote reserve: {v['pools']} pools, median {v['median']:.2f} SOL "
                     f"(p10 {v['p10']:.2f}, p90 {v['p90']:.2f})")
    lines.append(f"  curve quote currency: {out['calibration']['curve_quote']}; excluded: {out['calibration']['excluded']}; "
                 f"failed sells: {out['calibration']['failed_sells']}")
    lines.append(f"Priority fee median (micro-lamports/CU): {out['priority_fee_median']}")
    lines.append('Credits: ' + json.dumps(out['credits']))
    for prov, x in out['projection'].items():
        lines.append(f"  {prov}: {x['per_hour']:,.0f}/hour -> {x['week']:,.0f}/week "
                     f"({x['plan_share_week']:.1%} of the monthly plan)")
    return '\n'.join(lines)


def plan(cfg):
    """Offline estimate from measured arrival rates; assumes 40% of fast accounts active at any time."""
    r, q, rates = cfg['recorder'], cfg['quotes'], dict(cfg['rates'])
    share = rates.pop('promote_share')
    # Deliveries and decoded events do not have a one-to-one relationship.
    deliveries = rates.pop('notify_per_day', None)
    remaining = {k: 1.0 for k in rates}
    # A Pump.fun migration also emits PumpSwap create_pool in the same transaction.
    creations = rates.get('POOL_CREATED/PumpSwap', 0)
    if creations:
        remaining['POOL_CREATED/PumpSwap'] = max(0, 1 - rates.get('MIGRATION/Pump.fun', 0) / creations)
    holders = 0.0
    rows, fast, slow, screen, tracks = [], 0.0, 0.0, 0.0, 0.0
    jup = 86400 / r['sol_price_seconds']
    for c in cfg['cohort']:
        keys = [f'{k}/{p}' for k in c['kinds'] for p in c['protocols'] if f'{k}/{p}' in rates]
        per_day = 0.0
        for k in keys:
            per_day += rates[k] * remaining[k] * c['sample']
            remaining[k] *= 1 - c['sample']
        conc = min(c['max'], per_day / 86400 * c['seconds'])
        admitted = conc * 86400 / c['seconds']
        if c['method'] == 'screen':
            screen += conc
            promoted_day = admitted * share
            pconc = min(c['max_promoted'], promoted_day / 86400 * c['promoted_seconds'])
            fast += pconc
            slow += pconc
            tracks += pconc
            jup += pconc * 86400 / c['promoted_seconds'] * (2 * len(q['entry_sizes_usdc']) +
                                                            c['promoted_seconds'] / c.get('calibration_seconds', q['calibration_seconds']))
            rows.append((public_cohort(c['name']) + ' (screen)', per_day, conc))
            rows.append((public_cohort(c['name']) + ' (promoted)', promoted_day, pconc))
            continue
        curve = 'TOKEN_CREATED' in c['kinds']
        if c['method'] == 'reserves':
            fast += conc * (1 if curve else 2)
            slow += conc * (1 if curve else 1 + r['holders'])
            if not curve and r['holders']:
                holders += admitted
            interval = c.get('calibration_seconds', q['calibration_seconds'])
        else:
            interval = q['path_seconds']
        tracks += conc
        jup += admitted * (2 * len(q['entry_sizes_usdc']) + c['seconds'] / interval)
        rows.append((public_cohort(c['name']), per_day, conc))
    hot = .4
    per_tick = fast * (hot + (1 - hot) * r['fast_seconds'] / r['idle_seconds']) + \
        (slow / r['slow_seconds'] + screen / r['screen_seconds']) * r['fast_seconds']
    calls_per_tick = max(1, math.ceil(per_tick / r['batch_size']))
    polling = 86400 / r['fast_seconds'] * calls_per_tick
    discovery = sum(rates.values()) if deliveries is None else deliveries
    helius = polling + discovery + holders + 86400 / r['priority_fee_seconds']
    return dict(rows=rows, tracks=tracks, fast=fast, slow=slow, screen=screen, per_tick=per_tick,
                calls_per_tick=calls_per_tick, notification_proxy=deliveries is None, holder_requests=holders,
                helius=dict(polling=polling, discovery=discovery, other=helius - polling - discovery, day=helius, week=helius * 7),
                jupiter=dict(day=jup, week=jup * 7, rps=jup / 86400))


def render_plan(p, cfg):
    source = 'sum of event rates as a proxy' if p['notification_proxy'] else 'rates.notify_per_day'
    lines = ['Load estimate with 40% active fast accounts. Retries and bursts can change consumption.',
             f'Parsed notifications/day estimated from {source}. Holder lookups/day ~{p["holder_requests"]:,.0f}.',
             'Cohort                      arrivals/day  concurrent']
    lines += [f'  {n:<26}{d:>12,.0f}{c:>12.1f}' for n, d, c in p['rows']]
    lines.append(f"Tracked tokens ~{p['tracks']:.0f}; accounts fast {p['fast']:.0f}, slow {p['slow']:.0f}, "
                 f"screen {p['screen']:.0f}; ~{p['per_tick']:.0f} due per {cfg['recorder']['fast_seconds']} s tick "
                 f"-> {p['calls_per_tick']} call(s)")
    h, j = p['helius'], p['jupiter']
    lines.append(f"Helius/day: polling {h['polling']:,.0f} + discovery {h['discovery']:,.0f} + other {h['other']:,.0f} "
                 f"= {h['day']:,.0f}; week {h['week']:,.0f} ({h['week'] / PLAN['helius']:.0%} of 10M monthly)")
    lines.append(f"Jupiter/day: {j['day']:,.0f} ({j['rps']:.2f} req/s average); week {j['week']:,.0f} "
                 f"({j['week'] / PLAN['jupiter']:.1%} of 25M monthly)")
    lines.append(f"Rolling 24h caps for this recorder database only: Helius {cfg['budget']['helius_day_credits']:,}, "
                 f"Jupiter {cfg['budget']['jupiter_day_credits']:,}")
    return '\n'.join(lines)
