"""Offline tests for the backtest. Synthetic databases only; no network."""
import base64
import copy
import json
import tomllib
from contextlib import closing
from pathlib import Path

import pytest

import backtest
from src.backtest import data, engine
from src.recorder import layouts as L
from src.recorder.store import connect

ROOT = Path(__file__).resolve().parents[1]
T0 = 1_797_000_000.0
SOL_USD = 100.0
TOKENS, SOL = 200_000_000 * 10**6, 80 * 10**9   # vault balances
VIRTUAL = 17_500_000_000


def cfg():
    with (ROOT / 'backtest.toml').open('rb') as f:
        c = tomllib.load(f)
    c['data']['holdout_start'] = '2026-12-18T00:00:00+03:00'
    return c


def free(c):
    """A scenario without any cost beyond the pool fee."""
    c = copy.deepcopy(c)
    c['costs'].update(jupiter_fee_bps=0, usdc_sol_bps=0, base_fee_lamports=0, token_account_rent_lamports=0)
    c['scenario']['free'] = dict(latency_seconds=2, slippage_bps=0, priority_level='none', failure_rate=0.0,
                                 reclaim_rent=True)
    return c


def pool_raw(flag=0, virtual=VIRTUAL):
    raw = bytearray(287)
    raw[243] = flag
    raw[245:261] = virtual.to_bytes(16, 'little', signed=True)
    return base64.b64encode(bytes(raw)).decode()


class Builder:
    def __init__(self, path):
        self.db = connect(path)
        self.db.execute("INSERT INTO runs(id, started, mode, config) VALUES(3, ?, 'collect', '{}')", (T0,))
        self.poll = 0
        for i in range(0, 3600, 30):
            self.db.execute("INSERT INTO references_(run, at, kind, status, value) VALUES(3, ?, 'SOL_USD', 'OK', ?)",
                            (T0 + i, SOL_USD))
        self.db.execute("INSERT INTO references_(run, at, kind, status, payload) VALUES(3, ?, 'PRIORITY_FEE', 'OK', ?)",
                        (T0, json.dumps({'priorityFeeLevels': {'high': 100_000.0, 'veryHigh': 7_000_000.0}})))

    def pool(self, tid, path, admitted=T0, flag=0, creator='C1', quote=L.WSOL, ended=1800, reason='COMPLETE'):
        """path: [(seconds after admission, token vault, sol vault)]."""
        self.db.execute("INSERT INTO tracks(id, run, cohort, method, mint, pool, protocol, kind, discovered, admitted, "
                        "ends, ended, end_reason, creator, quote_mint, info) VALUES(?, 3, 'graduated', 'reserves', ?, ?, "
                        "'Pump.fun', 'MIGRATION', ?, ?, ?, ?, ?, ?, ?, ?)",
                        (tid, f'mint{tid}', f'pool{tid}', admitted, admitted, admitted + 1800, admitted + ended, reason,
                         creator, quote, json.dumps({'pool_data': pool_raw(flag)})))
        ids = {}
        for role in ('token_vault', 'quote_vault'):
            ids[role] = self.db.execute("INSERT INTO accounts(track, address, role, class, added) VALUES(?, ?, ?, "
                                        "'fast', ?)", (tid, f'{role}{tid}', role, admitted)).lastrowid
        for dt, tok, sol in path:
            self.poll += 1
            self.db.execute("INSERT INTO polls(id, run, due, requested, received, status, members) "
                            "VALUES(?, 3, ?, ?, ?, 'OK', x'')", (self.poll, admitted + dt, admitted + dt, admitted + dt))
            self.db.execute('INSERT INTO states(poll, account, a) VALUES(?, ?, ?)', (self.poll, ids['token_vault'], tok))
            self.db.execute('INSERT INTO states(poll, account, a) VALUES(?, ?, ?)', (self.poll, ids['quote_vault'], sol))

    def launches(self, creator, n, before=T0):
        for i in range(n):
            self.db.execute("INSERT INTO discoveries(run, received, kind, creator, decision) "
                            "VALUES(3, ?, 'TOKEN_CREATED', ?, 'ADMITTED')", (before - 60 * (i + 1), creator))

    def market(self, path, period='explore'):
        self.db.commit()
        with closing(data.connect(path)) as db:
            return data.load(db, 3, data.timestamp(cfg()['data']['holdout_start']), period)


def flat(sol=SOL, at=(2, 60, 62, 300, 302, 310)):
    return [(s, TOKENS, sol) for s in at]


@pytest.fixture
def build(tmp_path):
    path = tmp_path / 'pathlog.db'
    b = Builder(path)
    yield b, path
    b.db.close()


def test_universe_keeps_only_standard_sol_pools_of_the_period(build):
    b, path = build
    b.pool(1, flat())
    b.pool(2, flat(), flag=1)
    b.pool(3, flat(), quote=L.USDC)
    b.pool(4, flat(), admitted=data.timestamp('2026-12-18T00:00:00+03:00') + 10)
    m = b.market(path)
    assert [p.id for p in m.pools] == [1]
    assert m.skipped == {'flag 1 or no virtual reserve': 1, 'not SOL quoted': 1}
    assert [p.id for p in b.market(path, 'holdout').pools] == [4]


def test_views_refuse_the_future_and_decisions_ignore_it(build):
    b, path = build
    b.pool(1, flat() + [(400, TOKENS, SOL * 3)])
    m = b.market(path)
    p = m.pools[0]
    v = p.view(T0 + 60)
    assert v.price(T0 + 60) == pytest.approx((SOL + VIRTUAL) / TOKENS)
    with pytest.raises(LookupError):
        v.price(T0 + 61)
    rule = cfg()['strategy']['H1']
    before, _ = engine.decide(p.view, p, rule, m.launches)
    p.quote_vault.values[-1] = 1  # a crash after the decision changes nothing about it
    assert engine.decide(p.view, p, rule, m.launches)[0] == before == (T0 + 60, T0 + 300)


def test_first_minute_and_serial_creator_filters(build):
    b, path = build
    b.pool(1, [(2, TOKENS, SOL), (60, TOKENS, SOL * 9 // 10)])   # price fell 10%
    b.pool(2, flat(), creator='SPAM')
    b.pool(3, [(70, TOKENS, SOL)])                                # first price after the decision
    b.launches('SPAM', 25)
    m = b.market(path)
    c = cfg()
    plans, why = engine.candidates(m, c['strategy']['H2'], ex_for(m, c, 'base'))
    assert plans == [] and why == {'fell in the first minute': 1, 'serial creator': 1, 'no price before the decision': 1}
    plans, _ = engine.candidates(m, c['strategy']['C0'], ex_for(m, c, 'base'))
    assert [p.id for _, p in plans] == [1, 2]
    assert m.launches.count('SPAM', T0) == 25 and m.launches.count('SPAM', T0 - 600) == 15


def test_fills_charge_the_pool_fee_both_ways_and_latency(build):
    b, path = build
    b.pool(1, flat())
    m = b.market(path)
    c = free(cfg())
    ex = engine.Executor(m, c['costs'], c['scenario']['free'], c['universe']['pool_fee_bps'])
    tr = engine.trade(ex, m.pools[0], (T0 + 60, T0 + 300), 2.5)
    assert tr['entered'] == T0 + 62 and tr['exited'] == T0 + 302 and tr['status'] == 'sold'
    assert tr['ret'] == pytest.approx((1 - 0.0125) ** 2 - 1, abs=1e-3)  # small trade: fees, little impact
    base = cfg()
    ex = engine.Executor(m, base['costs'], base['scenario']['base'], base['universe']['pool_fee_bps'])
    costed = engine.trade(ex, m.pools[0], (T0 + 60, T0 + 300), 2.5)
    assert costed['ret'] < tr['ret'] - 2 * 0.0065  # Jupiter, USDC leg and slippage on both sides


def test_every_network_fee_is_charged_once(build):
    b, path = build
    b.pool(1, flat())
    m = b.market(path)
    c = free(cfg())
    c['costs']['base_fee_lamports'] = 1_000_000  # 0.1 USD per transaction at 100 USD/SOL
    c['costs']['token_account_rent_lamports'] = 2_000_000
    ex = ex_for(m, c, 'free')
    tr = engine.trade(ex, m.pools[0], (T0 + 60, T0 + 300), 2.5)
    no_fee = free(cfg())
    plain = engine.trade(ex_for(m, no_fee, 'free'), m.pools[0], (T0 + 60, T0 + 300), 2.5)
    # buy, sale and closing the account: three fees; the rent comes back in full
    assert (plain['received'] - plain['paid']) - (tr['received'] - tr['paid']) == pytest.approx(0.3, abs=1e-6)
    assert tr['fixed'] == pytest.approx(0.3, abs=1e-6)


def test_failed_attempts_pay_fees_and_retry_deterministically(build):
    b, path = build
    b.pool(1, flat())
    m = b.market(path)
    c = cfg()
    sc = dict(c['scenario']['adverse'], failure_rate=1.0)
    ex = engine.Executor(m, c['costs'], sc, c['universe']['pool_fee_bps'])
    tr = engine.trade(ex, m.pools[0], (T0 + 60, T0 + 300), 2.5)
    fee = (5000 + 7_000_000 * 200_000 / 1e6) / 1e9 * SOL_USD
    assert tr['status'] == 'buy failed' and tr['paid'] == pytest.approx(engine.MAX_TRIES * fee)
    sc['failure_rate'] = 0.5
    ex = engine.Executor(m, c['costs'], sc, c['universe']['pool_fee_bps'])
    assert engine.trade(ex, m.pools[0], (T0 + 60, T0 + 300), 2.5) == engine.trade(ex, m.pools[0], (T0 + 60, T0 + 300), 2.5)


def ex_for(m, c, name):
    return engine.Executor(m, c['costs'], c['scenario'][name], c['universe']['pool_fee_bps'])


def test_plans_cut_short_by_the_recorder_are_censored_not_sold_early(build):
    b, path = build
    b.pool(1, flat(), ended=250, reason='RUN_STOPPED')   # restart before the planned exit
    b.pool(2, flat(), ended=250, reason='SOMETHING_ELSE')
    b.pool(3, flat(), ended=303, reason='RUN_STOPPED')   # covers the exit, not the retries
    b.pool(4, flat())
    m = b.market(path)
    c = cfg()
    plans, why = engine.candidates(m, c['strategy']['C0'], ex_for(m, c, 'base'))
    assert [p.id for _, p in plans] == [4]
    assert why == {'censored': 2, 'ended early (other)': 1}


def test_exploration_reads_nothing_from_the_holdout_period(build):
    b, path = build
    edge = data.timestamp('2026-12-18T00:00:00+03:00')
    b.pool(1, flat(at=(2, 60, 62, 100)) + [(300, TOKENS, SOL * 2)], admitted=edge - 120)  # straddles the boundary
    b.db.execute("INSERT INTO references_(run, at, kind, status, value) VALUES(3, ?, 'SOL_USD', 'OK', 1)", (edge + 1,))
    b.launches('C1', 3, before=edge + 600)
    m = b.market(path)
    p = m.pools[0]
    assert p.end == edge and p.end_reason == 'HOLDOUT_BOUNDARY'
    assert max(p.quote_vault.times) < edge and max(m.sol_usd.times) < edge
    assert m.launches.count('C1', edge + 3600) == 0
    c = cfg()
    plans, why = engine.candidates(m, c['strategy']['C0'], ex_for(m, c, 'base'))
    assert plans == [] and why == {'censored': 1}


def test_sales_cannot_pay_more_than_the_real_reserve(build):
    b, path = build
    b.pool(1, [(2, TOKENS, SOL), (60, TOKENS, SOL), (100, TOKENS * 5, 0)])  # vault drained, price only virtual
    m = b.market(path)
    c = free(cfg())
    ex = ex_for(m, c, 'free')
    p = m.pools[0]
    assert p.sell(T0 + 302, 10**9, 125) > 0 and p.real_quote(T0 + 302) == 0
    tr = engine.trade(ex, p, (T0 + 60, T0 + 300), 2.5)
    assert tr['status'] == 'unsellable' and tr['exited'] == p.end and tr['ret'] == pytest.approx(-1, abs=1e-3)
    assert ex.mark(p, T0 + 302, tr['tokens']) == 0


def test_no_reference_price_is_taken_from_the_future(build):
    b, path = build
    b.pool(1, flat(), admitted=T0 - 3600)  # before the first SOL price
    m = b.market(path)
    c = cfg()
    ex = ex_for(m, c, 'base')
    assert ex.sol(T0 - 3000) is None and not ex.known(T0 - 3000)
    plans, why = engine.candidates(m, c['strategy']['C0'], ex)
    assert plans == [] and why == {'no reference price': 1}


def test_a_later_fill_never_sizes_an_earlier_decision(build):
    """Audit case: decisions at 60 s and 61 s, the first fills at 62 s. The pool state at 62 s must not
    change the second position."""
    sizes = []
    for crash in (False, True):
        path_ = build[1].with_name(f'p{crash}.db')
        b = Builder(path_)
        b.pool(1, [(2, TOKENS, SOL), (60, TOKENS, SOL), (62, TOKENS, SOL // 20 if crash else SOL), (310, TOKENS, SOL)])
        b.pool(2, flat(), admitted=T0 + 1)
        m = b.market(path_)
        c = free(cfg())
        plans, _ = engine.candidates(m, c['strategy']['C0'], ex_for(m, c, 'free'))
        out = engine.portfolio(ex_for(m, c, 'free'), plans, c['portfolio'])
        sizes.append([round(t['usd'], 9) for t in sorted(out['executed'], key=lambda t: t['decided'])])
        b.db.close()
    assert sizes[0][1] == sizes[1][1]


def test_drawdown_includes_open_positions(build):
    b, path = build
    b.pool(1, [(2, TOKENS, SOL), (60, TOKENS, SOL), (100, TOKENS, 10**9), (290, TOKENS, SOL)])  # dips, recovers
    m = b.market(path)
    c = free(cfg())
    plans, _ = engine.candidates(m, c['strategy']['C0'], ex_for(m, c, 'free'))
    out = engine.portfolio(ex_for(m, c, 'free'), plans, c['portfolio'])
    assert out['trades'] == 1 and out['max_drawdown'] > 0.03


def test_portfolio_respects_open_positions_and_cash(build):
    b, path = build
    for i in range(5):
        b.pool(i + 1, flat(), admitted=T0 + i)
    m = b.market(path)
    c = free(cfg())
    ex = engine.Executor(m, c['costs'], c['scenario']['free'], c['universe']['pool_fee_bps'])
    plans, _ = engine.candidates(m, c['strategy']['C0'], ex)
    out = engine.portfolio(ex, plans, c['portfolio'])
    assert out['trades'] == 3 and out['skipped'] == {'max open': 2} and out['buy_failures'] == 0
    assert out['final'] == pytest.approx(50 + sum(t['received'] - t['paid'] for t in out['executed']))
    assert out['final'] < 50 and all(t['usd'] == pytest.approx(2.5, abs=0.01) for t in out['executed'])
    poor = dict(c['portfolio'], start_usdc=0.5, min_position_usdc=1)
    assert engine.portfolio(ex, plans, poor)['skipped'] == {'no cash': 5}


def test_statistics_and_ruin():
    trades = [dict(ret=r, decided=T0 + 3600 * i, mint=f'm{i}', status='sold') for i, r in enumerate([-0.6, 0.1, 0.2, -0.1, 0.05])]
    s = engine.summary(trades, draws=200)
    assert s['n'] == 5 and s['big_loss'] == 0.2 and s['ci95'][0] <= s['mean'] <= s['ci95'][1]
    p = dict(cfg()['portfolio'], position_share=0.2, daily_loss_stop=1.0, drawdown_stop=1.0)
    lose = [dict(decided=T0 + 3600 * i, entered=T0 + 3600 * i + 2, exited=T0 + 3600 * i + 300, usd=2.5, gross=0.0,
                 fixed=0.0) for i in range(4)]  # 50 -> 40 -> 32 -> 25.6 -> 20.5
    win = [dict(t, gross=2.6) for t in lose]
    assert engine.ruin(lose, p, draws=50) == 1.0 and engine.ruin(win, p, draws=50) == 0.0
    # The entry stops are part of the replay: a drawdown stop at 20% keeps equity above half.
    assert engine.ruin(lose, dict(p, drawdown_stop=0.2), draws=50) == 0.0


def test_since_keeps_later_pools_and_earlier_history(build, tmp_path):
    b, path = build
    b.pool(1, flat(), creator='SPAM')
    b.pool(2, flat(), admitted=T0 + 3600, creator='SPAM')
    b.launches('SPAM', 25, before=T0 + 3000)
    b.db.commit()
    with closing(data.connect(path)) as db:
        m = data.load(db, 3, data.timestamp(cfg()['data']['holdout_start']), 'explore', since=T0 + 1)
    assert [p.id for p in m.pools] == [2] and m.launches.count('SPAM', T0 + 3660) == 25


def test_cli_runs_read_only_and_logs_every_holdout_look(build, tmp_path, monkeypatch, capsys):
    b, path = build
    b.pool(1, flat())
    b.db.commit()
    monkeypatch.setattr(backtest, 'HOLDOUT_LOG', tmp_path / 'holdout.log')
    before = path.stat().st_mtime_ns
    backtest.main(['--db', str(path), '--strategy', 'C0', '--scenario', 'base', '--trades', str(tmp_path / 't.csv')])
    out = capsys.readouterr().out
    assert 'C0 / base: candidates 1' in out and (tmp_path / 't.csv').read_text().count('\n') == 2
    assert not (tmp_path / 'holdout.log').exists()
    backtest.main(['--db', str(path), '--holdout', '--strategy', 'H1', '--scenario', 'base'])
    backtest.main(['--db', str(path), '--holdout', '--strategy', 'H1', '--scenario', 'base'])
    assert 'HOLDOUT evaluation #2' in capsys.readouterr().out
    events = [json.loads(line) for line in (tmp_path / 'holdout.log').read_text().splitlines()]
    assert [r['event'] for r in events] == ['started', 'completed'] * 2
    assert len({r['run'] for r in events}) == 2
    assert events[0]['run'] == events[1]['run'] and events[2]['run'] == events[3]['run']
    assert path.stat().st_mtime_ns == before
    with pytest.raises(SystemExit):
        backtest.main(['--db', str(path), '--strategy', 'X'])


def test_peak_filter_compares_with_the_first_minute_high_only(build):
    b, path = build
    b.pool(1, [(2, TOKENS, SOL), (30, TOKENS * 5 // 6, SOL), (60, TOKENS * 20 // 19 * 5 // 6, SOL)])  # 5% off its high
    b.pool(2, [(2, TOKENS, SOL), (30, TOKENS * 5 // 6, SOL), (60, TOKENS * 5 // 6, SOL), (90, TOKENS * 2, SOL)])
    m = b.market(path)
    c = cfg()
    plans, why = engine.candidates(m, c['strategy']['K1'], ex_for(m, c, 'base'))
    assert [p.id for _, p in plans] == [2] and why == {'below the first-minute peak': 1}
    assert plans[0][0] == (T0 + 60, T0 + 300)  # no trailing stop: a plain plan
    with pytest.raises(LookupError):
        m.pools[0].view(T0 + 60).prices(T0, T0 + 61)


def test_trailing_stop_exits_at_the_first_drop_from_the_high(build):
    b, path = build
    up, back = TOKENS * 5 // 6, TOKENS          # +20%, then -16.7% from that high
    b.pool(1, [(2, TOKENS, SOL), (60, TOKENS, SOL), (100, up, SOL), (150, back, SOL), (200, TOKENS * 10, SOL),
               (310, TOKENS, SOL)])
    b.pool(2, [(2, TOKENS, SOL), (60, TOKENS, SOL), (100, up, SOL), (150, up * 10 // 9, SOL),
               (310, up, SOL)])           # dips 10% below the high, never 15%
    m = b.market(path)
    c = free(cfg())
    ex = ex_for(m, c, 'free')
    plans, _ = engine.candidates(m, c['strategy']['K3'], ex)
    assert [p for p, _ in plans] == [(T0 + 60, T0 + 300, 0.15)] * 2
    first, second = (engine.trade(ex, pool, plan, 2.5) for plan, pool in plans)
    assert first['exited'] == T0 + 152 and first['status'] == 'sold'
    assert first['ret'] == pytest.approx((1 - 0.0125) ** 2 - 1, abs=2e-3)  # sold at the entry price
    assert second['exited'] == T0 + 302
    assert engine.trail_exit(m.pools[0], T0 + 62, T0 + 140, 0.15) == T0 + 140  # nothing seen yet at 140 s
    m.pools[0].token_vault.values[-2] = TOKENS * 100  # a deeper crash after the exit changes nothing about it
    assert engine.trade(ex, plans[0][1], plans[0][0], 2.5)['exited'] == T0 + 152


def test_sale_haircut_follows_the_market_cap(build):
    b, path = build
    b.pool(1, flat())                                                           # ~487 SOL market cap
    b.pool(2, flat(at=(2, 60, 62)) + [(250, TOKENS * 3, SOL), (310, TOKENS * 3, SOL)])  # ~162 SOL at the sale
    m = b.market(path)
    c = free(cfg())
    assert m.pools[0].mcap_sol(T0 + 302) == pytest.approx((SOL + VIRTUAL) / TOKENS * 1e6)
    with_cut, without = ex_for(m, c, 'free'), ex_for(m, dict(c, costs=dict(c['costs'], exit_haircut=[])), 'free')
    assert with_cut.haircut(m.pools[0], T0 + 302) == 0 and with_cut.haircut(m.pools[1], T0 + 302) == 0.0275
    a, z = (engine.trade(e, m.pools[1], (T0 + 60, T0 + 300), 2.5) for e in (with_cut, without))
    assert a['gross'] == pytest.approx(z['gross'] * (1 - 0.0275))
    assert with_cut.mark(m.pools[1], T0 + 302, a['tokens']) == pytest.approx(
        without.mark(m.pools[1], T0 + 302, a['tokens']) * (1 - 0.0275))


def test_unfinished_track_uses_both_confirmations_not_the_last_price_change(build):
    from src.recorder.store import members
    b, path = build
    b.pool(1, flat(at=(2, 60, 62)))
    b.pool(2, flat(at=(2, 60, 62)))
    b.db.execute("UPDATE tracks SET ended=NULL, end_reason=NULL")
    ids = [a[0] for a in b.db.execute("SELECT id FROM accounts WHERE track=1 ORDER BY id")]
    one = b.db.execute("SELECT id FROM accounts WHERE track=2 LIMIT 1").fetchone()[0]
    for dt, status, seen in [(315, 'OK', ids), (322, 'OK', [ids[0], one]), (340, 'ERROR', ids)]:
        b.db.execute('INSERT INTO polls(run,due,requested,received,status,members) VALUES(3,?,?,?,?,?)',
                     (T0 + dt, T0 + dt, T0 + dt, status, members(seen)))
    mint = b.db.execute("INSERT INTO accounts(track,address,role,class,added) VALUES(1,'supply','mint','once',?)",
                        (T0,)).lastrowid
    b.db.execute('INSERT INTO states(poll, account, a) VALUES(1, ?, ?)', (mint, 2 * 10**15))
    m = b.market(path)
    assert m.skipped == {'unconfirmed vaults': 1}
    p, = m.pools
    assert p.end == T0 + 315 and p.end_reason == 'OBSERVATION_END'
    assert p.mcap_sol(T0 + 60) == pytest.approx(p.price(T0 + 60) * 2e6)
    assert engine.run(m, cfg(), 'C0', 'base')['summary']['n'] == 1
    assert b.db.execute('SELECT COUNT(*) FROM tracks WHERE ended IS NULL').fetchone()[0] == 2


def test_confirmations_beyond_exploration_boundary_cannot_extend_a_track(build):
    from src.recorder.store import members
    b, path = build
    b.pool(1, flat(at=(2, 60, 62)))
    b.db.execute("UPDATE tracks SET ended=NULL, end_reason=NULL")
    ids = [a[0] for a in b.db.execute("SELECT id FROM accounts")]
    for dt in (150, 200, 320):
        b.db.execute("INSERT INTO polls(run,due,requested,received,status,members) VALUES(3,?,?,?,'OK',?)",
                     (T0 + dt, T0 + dt, T0 + dt, members(ids)))
    b.db.commit()
    with closing(data.connect(path)) as db:
        m = data.load(db, 3, T0 + 200)
    assert m.pools[0].end == T0 + 150
    with pytest.raises(LookupError):
        m.pools[0].view(T0 + 60).prices(T0 + 62, T0 + 60)
    assert engine.run(m, cfg(), 'C0', 'base')['rejected'] == {'censored': 1}


def test_short_record_cannot_free_capacity_before_the_interruption(build):
    b, path = build
    b.pool(1, flat(at=(2, 60, 62)), ended=80, reason='RUN_STOPPED')
    b.pool(2, flat(), admitted=T0 + 1)
    c = cfg()
    c['portfolio']['max_open'] = 1
    m = b.market(path)
    result = engine.run(m, c, 'C0', 'base')
    assert result['summary']['n'] == 1 and result['rejected'] == {'censored': 1}
    assert result['portfolio']['skipped'] == {'max open': 1}
    assert result['portfolio']['unresolved'] == [1] and result['portfolio']['final'] is None
    assert result['window_portfolio']['trades'] == 1
    assert 'unknown' in backtest.render([result], m, 'explore')


def test_short_stop_is_distinct_from_full_window_and_respects_real_cash(build):
    b, path = build
    b.pool(1, flat(at=(2, 60, 62)) + [(100, TOKENS * 2, SOL)], ended=103, reason='RUN_STOPPED')
    b.pool(2, flat(at=(2, 60, 62)) + [(100, TOKENS * 2, 0)], ended=103, reason='RUN_STOPPED')
    b.pool(3, flat(), admitted=T0 + 400)
    m = b.market(path)
    out = engine.run(m, cfg(), 'K3', 'base')
    assert out['summary']['n'] == 2 and out['full_window']['n'] == 1
    assert out['rejected'] == {'censored': 1}
    assert out['trades'][0]['short_window'] and out['trades'][0]['exit_decision'] == T0 + 100
    assert out['trades'][0]['exited'] == T0 + 102 and out['trades'][0]['ret'] < 0
    assert out['portfolio']['unresolved'] == [2]
    assert 'short-window stop exits' in backtest.render([out], m, 'explore')


def test_replay_keeps_failed_order_pending_and_releases_at_last_attempt():
    c = dict(cfg()['portfolio'], max_open=1)
    failed = dict(decided=T0, entered=None, resolved=T0 + 6, exited=None, fixed=0.3, reserve=0.2,
                  costs=[(T0 + t, 0.1) for t in (2, 4, 6)])
    loss = dict(decided=T0 + 1, entered=T0 + 3, exited=T0 + 30, usd=2.5, gross=0.0, fixed=0)
    assert engine.replay([(0, failed), (1, loss)], c) == pytest.approx(49.70)
    assert engine.replay([(0, failed), (6, loss)], c) == pytest.approx(49.70 * 0.95)
