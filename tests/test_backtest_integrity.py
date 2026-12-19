"""Isolation, execution-data integrity and path-based portfolio risk. Synthetic inputs only."""
from contextlib import closing

import pytest

from src.backtest import data, engine
from test_backtest import Builder, SOL, TOKENS, T0, cfg, ex_for, flat
from test_backtest_timing import market, pool


@pytest.fixture
def recorded(tmp_path):
    path = tmp_path / 'a #1.db'
    b = Builder(path)
    b.pool(1, flat())
    with closing(b.db):
        yield b, path


def test_mutable_crossing_track_has_no_prices_or_signal_from_later_metadata(recorded):
    b, path = recorded
    edge = T0 + 500
    b.db.commit()

    def read():
        with closing(data.connect(path)) as db:
            m = data.load(db, 3, edge)
        p, = m.pools
        assert p.creator is None and p.metadata_issue
        assert p.price(T0 + 60) is None and p.source_at(T0 + 60) == 'UNRESOLVED'
        assert engine.run(m, cfg(), 'C0', 'base')['portfolio']['trades'] == 0
        return p.end, p.end_reason, p.quote_vault.times

    before = read()
    # A later finalization could replace all of the unversioned columns, including invalid JSON.
    b.db.execute("UPDATE tracks SET ended=?,creator='changed',info='[bad',quote_mint='other'", (edge + 5,))
    b.db.execute("INSERT INTO accounts(track,address,role,class,added) VALUES(1,'extra','quote_vault','fast',?)",
                 (edge,))
    b.db.commit()
    assert read() == before


@pytest.mark.parametrize('tag,value,reason', [
    (-1, None, 'absent vault account'), (0, None, 'missing vault'), (0, 0, 'zero token reserve')])
def test_failed_entry_is_not_a_zero_token_sale(recorded, tag, value, reason):
    b, path = recorded
    b.db.execute('UPDATE states SET a=?,flag=? WHERE account=1 AND poll>=3', (value, tag))
    m = b.market(path)
    p, = m.pools
    assert p.reserve_issue(T0 + 62) == reason
    result = engine.run(m, cfg(), 'C0', 'base')
    a = result['portfolio']
    if value == 0:
        assert a['buy_failures'] == 1 and a['trades'] == 0
        assert a['executed'][0]['reason'] == reason
        assert a['executed'][0]['status'] == 'buy failed' and a['final'] < 50
    else:
        assert a['final'] is None and a['interrupted']['reason'] == reason
        assert result['summary']['n'] == 0
        assert result['uncertainty']['unknown_entries'][0]['ret'] is None


@pytest.mark.parametrize('kind,at,reason', [
    ('PRIORITY_FEE', 61, 'no priority fee'), ('PRIORITY_FEE', 301, 'no priority fee'),
    ('SOL_USD', 61, 'no reference price'), ('SOL_USD', 301, 'no reference price')])
def test_a_failed_refresh_invalidates_the_previous_sample_at_fill(recorded, kind, at, reason):
    b, path = recorded
    b.db.execute("INSERT INTO references_(run,at,kind,status,payload) VALUES(3,?,?,'INVALID','{bad')",
                 (T0 + at, kind))
    m = b.market(path)
    ex = ex_for(m, cfg(), 'base')
    assert ex.known(T0 + 60)
    with pytest.raises(ValueError, match=reason):
        ex.network(T0 + at + 1)
    result = engine.run(m, cfg(), 'C0', 'base')
    assert result['rejected'] == {reason: 1}
    assert result['portfolio']['final'] is None
    tr = result['portfolio']['interrupted']
    assert tr['reason'] == reason and tr['exited'] is tr['ret'] is None
    assert (tr['entered'] is not None) == (at > 62)
    assert len(tr['costs']) == (2 if at > 62 else 0)


def test_retry_requires_fee_for_selected_priority_not_just_a_payload():
    m = market(pool(1))
    c = cfg()
    m.priority = data.Series([T0, T0 + 63], [{'high': 5}, {'low': 100}])
    ex = ex_for(m, c, 'base')
    ex.failed = lambda key, n: True
    p = m.pools[0]
    result = engine.trade(ex, p, (T0 + 60, T0 + 300), 2.5)
    assert result['reason'] == 'no priority fee' and result['resolved'] == T0 + 64
    assert result['paid'] == ex.network(T0 + 62) and result['ret'] is None
    assert ex.buy(p, T0 + 60, 2.5)['reason'] == 'no priority fee'


def test_missing_reserve_during_valuation_cannot_trigger_a_loss_stop_as_zero():
    p = pool(1, path=flat(at=(2, 60, 62)) + [(70, TOKENS, None)] + flat(at=(110, 302)))
    m = market(p)
    result = engine.run(m, cfg(), 'C0', 'base')
    a = result['portfolio']
    assert a['final'] is None and a['interrupted']['reason'] == 'missing vault'
    assert a['interrupted']['resolved'] == T0 + 72
    assert a['max_drawdown'] < .05
    assert result['ruin'] is None


def test_real_reserve_depletion_can_be_valued_but_a_missing_read_cannot():
    p = pool(1, path=flat(at=(2, 60)) + [(70, TOKENS, 0), (80, TOKENS, None)])
    ex = ex_for(market(p), cfg(), 'base')
    assert p.reserve_issue(T0 + 70) == 'zero SOL reserve'
    assert ex.mark(p, T0 + 70, TOKENS) == 0
    assert ex.mark(p, T0 + 80, TOKENS) is None


def test_resampling_uses_intermediate_marks_even_if_exit_recovers():
    path = flat(at=(2, 60, 62)) + [(70, TOKENS, 0)] + flat(at=(160, 302))
    m = market(pool(1, path=path))
    c = cfg()
    c['portfolio'].update(position_share=.6)
    result = engine.run(m, c, 'C0', 'base')
    assert result['portfolio']['final'] > 45
    assert result['portfolio']['low'] < 25
    assert result['ruin'] == 1.0  # the only sampled hour has a >50% drawdown


def test_stress_covers_missing_market_exits_without_wallet_archive():
    m = market(pool(1, end=90))
    m.pools[0].end_reason = 'NO_ROUTE'
    result = engine.run(m, cfg(), 'C0', 'base')
    assert result['rejected'] == {'ended early (other)': 1}
    assert result['portfolio']['final'] is None
    assert result['uncertainty']['missing'][0]['reason'] == 'NO_ROUTE'
    assert result['uncertainty']['scenarios'][0]['final'] < 50
