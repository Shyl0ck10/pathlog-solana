"""Synthetic backtest cases for decision-time cash, open slots and truncated recordings."""
import pytest

from src.backtest import data, engine
from test_backtest import SOL, SOL_USD, T0, TOKENS, VIRTUAL, cfg, ex_for, flat, free


def pool(i, offset=0, end=310, path=None):
    start = T0 + offset
    rows = path if path is not None else flat()
    track = dict(id=i, run=3, mint=f'm{i}', pool=f'p{i}', creator='c', admitted=start,
                 ended=start + end, end_reason='RUN_STOPPED')
    times = [start + t for t, _, _ in rows]
    return data.Pool(track, VIRTUAL, data.Series(times, [x for _, x, _ in rows]),
                     data.Series(times, [q for _, _, q in rows]))


def market(*pools, first_ref=0):
    times = [T0 + first_ref]
    return data.Market(pools, data.Series(times, [SOL_USD]), data.Series(times, [{'none': 0, 'high': 0}]),
                       data.Launches([]), {}, data.INF)


def test_failed_order_holds_slot_until_last_attempt_and_pays_each_fee_once():
    # Pool 1 will fail at 62, 64 and 66. Neither competing decision knows that in advance.
    m = market(pool(1), pool(2, 1), pool(3, 5), pool(4, 7))
    c = free(cfg())
    c['costs']['base_fee_lamports'] = 1_000_000  # 0.10 USDC per attempt
    ex = ex_for(m, c, 'free')
    ex.failed = lambda key, attempt: key == '1:buy'
    plans, _ = engine.candidates(m, c['strategy']['C0'], ex)
    out = engine.portfolio(ex, plans, dict(c['portfolio'], max_open=1))
    by_pool = {tr['pool']: tr for tr in out['executed']}
    assert set(by_pool) == {1, 4}
    assert out['skipped'] == {'max open': 2}
    assert out['buy_failures'] == 1 and out['trades'] == 1
    assert by_pool[1]['paid'] == pytest.approx(0.30)
    assert by_pool[4]['usd'] == pytest.approx((50 - 0.30) * 0.05)
    assert out['final'] == pytest.approx(50 - 0.30 - by_pool[4]['paid'] + by_pool[4]['received'])


def test_fee_spike_at_fill_does_not_reject_an_earlier_order():
    m = market(pool(1), pool(2, 1))
    c = free(cfg())
    ex = ex_for(m, c, 'free')
    plans, _ = engine.candidates(m, c['strategy']['C0'], ex)
    # Two 2.25 orders, each reserving 0.20 at the known rate. Charging 0.35 at t=60
    # for the t=62 fill instead would leave only 2.40 for the second order.
    settings = dict(c['portfolio'], start_usdc=5, position_share=0.45, max_open=2)
    ex.network = lambda t: 0.10 if t < T0 + 62 else (0.35 if t == T0 + 62 else 0.0)
    result = engine.portfolio(ex, plans, settings)
    trades = {tr['pool']: tr for tr in result['executed']}
    assert set(trades) == {1, 2}
    assert trades[1]['paid'] == pytest.approx(2.60)
    assert trades[2]['usd'] == pytest.approx(2.25)


def test_references_first_seen_between_decision_and_fill_are_too_late():
    m = market(pool(1), first_ref=61)
    c = cfg()
    assert engine.candidates(m, c['strategy']['C0'], ex_for(m, c, 'base')) == ([], {'no reference price': 1})


@pytest.mark.parametrize('strategy', ['K2', 'K3'])
def test_short_track_requires_an_observed_stop_and_a_delayed_sale(strategy):
    drop = flat(at=(2, 60, 62)) + [(90, TOKENS * 2, SOL)]
    m = market(pool(1, end=93, path=drop), pool(2, end=91, path=drop),
               pool(3, end=93, path=flat(at=(2, 60, 62, 90))))
    c = cfg()
    ex = ex_for(m, c, 'base')
    plans, reasons = engine.candidates(m, c['strategy'][strategy], ex)
    assert [p.id for _, p in plans] == [1]
    assert reasons == {'censored': 2}
    plan, p = plans[0]
    tr = engine.trade(ex, p, plan, 2.50)
    assert tr['status'] == 'sold' and tr['exited'] == T0 + 92
    for name in ('C0', 'H1', 'H2', 'K1'):
        assert engine.candidates(m, c['strategy'][name], ex) == ([], {'censored': 3})


def test_stop_with_failed_sale_needs_time_for_the_retry():
    drop = flat(at=(2, 60, 62)) + [(90, TOKENS * 2, SOL)]
    m = market(pool(1, end=93, path=drop), pool(2, end=95, path=drop))
    c = cfg()
    ex = ex_for(m, c, 'base')
    ex.failed = lambda key, attempt: key.endswith(':sell') and attempt == 0
    plans, reasons = engine.candidates(m, c['strategy']['K3'], ex)
    assert [p.id for _, p in plans] == [2]
    assert reasons == {'censored': 1}
    plan, p = plans[0]
    tr = engine.trade(ex, p, plan, 2.50)
    assert tr['status'] == 'sold' and tr['exited'] == T0 + 94


def test_portfolio_checks_the_trail_only_as_observations_arrive():
    drop = flat(at=(2, 60, 62)) + [(90, TOKENS * 2, SOL)]
    first, second = pool(1, path=drop), pool(2, 3)
    m = market(first, second)
    c = cfg()
    ex = ex_for(m, c, 'base')
    plans, _ = engine.candidates(m, c['strategy']['K3'], ex)
    reads = []
    actual_price, actual_fee = first.price, ex.network

    def price(t):
        reads.append(('price', t))
        return actual_price(t)

    def fee(t):
        reads.append(('fee', t))
        return actual_fee(t)

    first.price, ex.network = price, fee
    result = engine.portfolio(ex, plans, c['portfolio'])
    assert reads.index(('fee', T0 + 63)) < reads.index(('price', T0 + 90))
    assert result['final'] == pytest.approx(50 + sum(t['received'] - t['paid'] for t in result['executed']))


def test_resampled_ties_keep_input_order_instead_of_earliest_future_exit():
    high = dict(decided=T0, entered=T0 + 2, exited=T0 + 80, usd=2.5, gross=3, fixed=0)
    low = dict(high, exited=T0 + 20, gross=0)
    settings = dict(cfg()['portfolio'], position_share=0.25, max_open=1, ruin_level=0.9)
    assert engine.ruin([high, low], settings, draws=1) == 0
    assert engine.ruin([low, high], settings, draws=1) == 1
