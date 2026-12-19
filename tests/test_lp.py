"""Offline tests for lp_test.py on synthetic databases. No network."""
import pytest

import lp_test
from src.backtest import engine
from tests.test_backtest import Builder, SOL, T0, TOKENS, VIRTUAL, cfg, ex_for, free

TIMES = (2, 60, 62, 64, 300, 362, 370)
W = (SOL + VIRTUAL) / (2 * SOL + VIRTUAL)       # token side of the deposit by value
FLAT = W * ((1 - 0.0125) ** 2 - 1)              # pool fee in and out on the token side only


@pytest.fixture
def build(tmp_path):
    path = tmp_path / 'pathlog.db'
    b = Builder(path)
    yield b, path
    b.db.close()


def one(b, path, steps):
    b.pool(1, [(s, TOKENS, SOL) for s in TIMES[:4]] + steps)
    m = b.market(path)
    c = free(cfg())
    ex = ex_for(m, c, 'free')
    plans, _ = engine.candidates(m, lp_test.RULES['LP5'], ex)
    assert len(plans) == 1
    plan, pool = plans[0]
    return lp_test.lp_trade(ex, pool, plan, 2.5), engine.trade(ex, pool, plan, 2.5)


def test_flat_pool_costs_only_the_pool_fee_on_the_token_side(build):
    lp, _ = one(*build, [(s, TOKENS, SOL) for s in TIMES[4:]])
    assert lp['status'] == 'sold' and lp['events'] == 0
    assert lp['ret'] == pytest.approx(FLAT, abs=1e-3)


def test_fees_left_in_the_vaults_accrue_to_the_share(build):
    steps = [(70 + i, int(TOKENS * 1.003 ** (i + 1)), int((SOL + VIRTUAL) * 1.003 ** (i + 1) - VIRTUAL))
             for i in range(20)]  # small steps: price unchanged, every vault +0.3% at a time
    steps = [(t, x, q) for t, x, q in steps] + [(s, steps[-1][1], steps[-1][2]) for s in TIMES[4:]]
    lp, _ = one(*build, steps)
    assert lp['events'] == 0
    assert lp['ret'] > FLAT + 0.05


def test_someone_elses_deposit_leaves_our_claim_unchanged(build):
    lp, _ = one(*build, [(100, TOKENS * 2, SOL * 2 + VIRTUAL)] + [(s, TOKENS * 2, SOL * 2 + VIRTUAL) for s in TIMES[4:]])
    assert lp['events'] == 1
    assert lp['ret'] == pytest.approx(FLAT, abs=2e-3)


def test_a_price_fall_hurts_less_than_holding_the_token(build):
    x, q = int(TOKENS * 1.5), int((SOL + VIRTUAL) / 1.5 - VIRTUAL)   # one large sale, invariant kept
    lp, c0 = one(*build, [(100, x, q)] + [(s, x, q) for s in TIMES[4:]])
    assert lp['events'] == 0
    assert c0['ret'] < lp['ret'] < FLAT
