"""Offline regression tests. Both databases are synthetic and local to each test."""
import csv
import sqlite3
from contextlib import closing

import pytest

import backtest
from src.backtest import engine, recovery
from src.recorder.store import members
from test_backtest import Builder, SOL, TOKENS, T0, cfg, ex_for, flat
from test_backtest_timing import market, pool
from wallet_probe import SCHEMA


@pytest.fixture
def snapshots(tmp_path):
    local = tmp_path / 'recorded.db'
    archive = tmp_path / 'flows.db'
    b = Builder(local)
    with closing(b.db):
        b.pool(1, flat(at=(2, 60, 62)), ended=63, reason='RUN_STOPPED')
        b.db.execute('UPDATE polls SET slot=100+id, members=?', (members([1, 2]),))
        market = b.market(local)
    with closing(sqlite3.connect(archive)) as w:
        w.executescript(SCHEMA)
        w.execute("""INSERT INTO pools VALUES(1,'pool1','mint1',?,?,?,
                     'token_vault1','quote_vault1','DONE',3,1,0)""", (T0, T0 - 120, T0 + 330))
        # The two transactions in the same slot are inserted out of order.
        w.executemany("""INSERT INTO flows(track,signature,slot,idx,block_time,wallet,
                          vault_token_pre,vault_token_post,vault_sol_pre,vault_sol_post)
                          VALUES(1,?,?,?,?, 'w',?,?,?,?)""", [
            ('a', 101, 0, T0 + 1, TOKENS, TOKENS, SOL, SOL),
            ('c', 104, 1, T0 + 80, TOKENS * 2, TOKENS * 3, SOL // 2, SOL // 3),
            ('b', 104, 0, T0 + 80, TOKENS, TOKENS * 2, SOL, SOL // 2)])
        w.commit()
    return market, local, archive


def recover(snapshots, lag=1):
    m, local, archive = snapshots
    with closing(recovery.snapshot(local)) as db, closing(recovery.snapshot(archive)) as w:
        return recovery.restore(m, db, w, 330, lag)


def change(path, sql):
    with closing(sqlite3.connect(path)) as db:
        db.execute(sql)
        db.commit()


def test_ordered_suffix_is_delayed_separate_and_does_not_reprice_the_entry(snapshots):
    original = snapshots[0]
    restored = recover(snapshots)
    meta = restored.recovery['restored'][1]
    assert (meta['matches'], meta['points']) == (3, 1)
    p, raw = restored.pools[0], original.pools[0]
    assert original.recovery is None and raw.end == T0 + 63
    assert p.quotes == raw.quotes == []
    assert p.price(T0 + 81.999) == raw.price(raw.end)
    assert p.token_vault.at(T0 + 82) == TOKENS * 3 and p.real_quote(T0 + 82) == SOL // 3
    assert p.source_at(T0 + 331) == 'UNRESOLVED'
    assert engine.trail_exit(p, T0 + 62, T0 + 300, .1) == T0 + 82
    slow = recover(snapshots, 3).pools[0]
    assert engine.trail_exit(slow, T0 + 62, T0 + 300, .1) == T0 + 84
    result = engine.run(restored, cfg(), 'C0', 'base')
    trade = result['trades'][0]
    assert trade['decision_source'] == trade['entry_source'] == 'RECORDED'
    assert trade['source'] == 'RECONSTRUCTED' and trade['exited'] == T0 + 302
    a = result['portfolio']
    assert a['final'] == pytest.approx(50 + trade['received'] - trade['paid'])
    assert not result['uncertainty']['scenarios']


@pytest.mark.parametrize('sql,reason', [
    ("UPDATE pools SET status='PENDING'", 'coverage'),
    ("UPDATE pools SET mint='other'", 'pool identity'),
    ("UPDATE pools SET quote_vault='other'", 'vault identity'),
    ("UPDATE pools SET n_tx=4", 'incomplete archive'),
    ("UPDATE flows SET idx=0 WHERE signature='c'", 'transaction order'),
    ("UPDATE flows SET wallet=NULL WHERE signature='a'", 'metadata'),
    ("UPDATE flows SET vault_sol_post=NULL WHERE signature='c'", 'incomplete vault'),
    ("UPDATE flows SET vault_token_pre=1 WHERE signature='b'", 'broken vault chain'),
    ("UPDATE flows SET vault_token_post=1 WHERE signature='a'", 'broken vault chain'),
    ("UPDATE flows SET slot=103 WHERE slot=104", 'disagree')])
def test_unverified_archive_never_supplies_a_price(snapshots, sql, reason):
    change(snapshots[2], sql)
    m = recover(snapshots)
    assert reason in m.recovery['unresolved'][1]
    assert m.pools[0] is snapshots[0].pools[0]


def test_exploration_boundary_and_closed_snapshot_required(snapshots):
    m, path, archive = snapshots
    m.holdout_start = T0 + 330
    assert not recover(snapshots).recovery['restored']
    with pytest.raises(ValueError):
        recover(snapshots, 0)
    with pytest.raises(SystemExit):
        backtest.main(['--archive', str(archive), '--db', str(path), '--holdout'])
    with pytest.raises(SystemExit):
        backtest.main(['--archive', str(archive)])
    archive.with_name(archive.name + '-wal').write_bytes(b'pending')
    with pytest.raises(ValueError, match='frozen'):
        recovery.snapshot(archive)


def test_stress_replays_only_capital_actually_at_risk(snapshots):
    change(snapshots[2], 'DELETE FROM pools')
    m = recover(snapshots)
    c = cfg()
    r = engine.run(m, c, 'C0', 'base')
    a, u = r['portfolio'], r['uncertainty']
    assert a['final'] is None and not a['executed'] and a['trades'] == 0
    assert r['summary']['n'] == 0 and u['missing'][0]['ret'] is None
    tr = a['interrupted']
    assert tr['source'] == 'UNRESOLVED' and tr['exited'] is tr['gross'] is tr['received'] is None
    assert tr['at_risk'] == tr['paid'] > tr['usd']
    assert [row['shock'] for row in u['scenarios']] == [-1, -.5, 0, .5]
    for row in u['scenarios']:
        assert row['adjusted'] == [1]
        assert row['final'] == pytest.approx(50 + tr['at_risk'] * row['shock'])
        assert row['fixed_mean'] == pytest.approx(row['shock'] * tr['at_risk'] / tr['usd'])
    c['portfolio']['max_open'] = 0
    skipped = engine.run(m, c, 'C0', 'base')
    assert all(v['final'] == 50 and not v['adjusted'] for v in skipped['uncertainty']['scenarios'])
    m.pools[0].end = T0 + 61
    pending = engine.run(m, cfg(), 'C0', 'base')
    assert all(v['final'] is None for v in pending['uncertainty']['scenarios'])


def test_last_retry_beyond_archive_preserves_failed_fees_but_has_no_sale(snapshots):
    change(snapshots[2], 'UPDATE pools SET hi=hi-1')
    m = recover(snapshots)
    c = cfg()
    ex = ex_for(m, c, 'crisis')
    ex.failed = lambda key, attempt: key.endswith(':sell') and attempt < 2
    plan = (T0 + 60, T0 + 300)
    tr = engine.trade(ex, m.pools[0], plan, 2.5)
    assert tr['status'] == 'censored' and tr['source'] == 'UNRESOLVED'
    assert tr['exit_decision'] == T0 + 300 and tr['exited'] is tr['ret'] is None
    assert tr['at_risk'] == pytest.approx(tr['paid'] + 2 * ex.network(T0 + 310))
    assert tr['resolved'] == T0 + 329


def test_concurrent_position_is_not_written_off_and_stress_reruns_limits():
    m = market(pool(1, end=70), pool(2, 1), pool(3, 12))
    c = cfg()
    ex = ex_for(m, c, 'base')
    signals, _ = engine._signals(m, c['strategy']['C0'], ex)
    settings = dict(c['portfolio'], daily_loss_stop=.04)
    primary = engine.portfolio(ex, signals, settings)
    assert primary['unresolved'] == [1, 2] and primary['interrupted']['pool'] == 1
    loss = engine.portfolio(ex, signals, settings, stress=-1)
    even = engine.portfolio(ex, signals, settings, stress=0)
    assert loss['adjusted'] == even['adjusted'] == [1]
    assert [tr['pool'] for tr in loss['executed']] == [2]
    assert loss['skipped'] == {'stopped: daily loss': 1}
    assert [tr['pool'] for tr in even['executed']] == [2, 3]
    assert primary['final'] is None and primary['adjusted'] == []


def test_cli_exports_provenance_and_keeps_both_inputs_intact(snapshots, tmp_path, capsys):
    _, local, archive = snapshots
    output = tmp_path / 'result.csv'
    args = ['--db', str(local), '--archive', str(archive), '--strategy', 'C0', '--scenario', 'base', '--trades']
    for path in (local, archive):
        with pytest.raises(SystemExit):
            backtest.main(args + [str(path)])
    before = [p.read_bytes() for p in (local, archive)]
    backtest.main(args + [str(output)])
    assert 'RECONSTRUCTED 1' in capsys.readouterr().out
    for path in (output, tmp_path / 'result_portfolio.csv'):
        with path.open(encoding='utf-8') as f:
            row, = csv.DictReader(f)
        assert row['source'] == 'RECONSTRUCTED' and row['entry_source'] == 'RECORDED'
    assert [p.read_bytes() for p in (local, archive)] == before
    change(archive, 'DELETE FROM pools')
    backtest.main(args + [str(tmp_path / 'missing.csv')])
    assert 'HYPOTHETICAL' in capsys.readouterr().out
    with (tmp_path / 'missing_portfolio.csv').open(encoding='utf-8') as f:
        row, = csv.DictReader(f)
    assert row['source'] == 'UNRESOLVED' and not row['ret'] and not row['exited']
