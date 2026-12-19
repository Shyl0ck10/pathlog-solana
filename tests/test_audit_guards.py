"""Audit regressions using synthetic files only. No transport or credential lookup."""
from contextlib import closing
import hashlib
import json
import logging
from pathlib import Path
import sqlite3

import httpx
import pytest

import backtest
import lp_test
import wallet_probe as probe
from src.backtest import data, engine
from test_backtest import Builder, SOL, T0, TOKENS, cfg, flat
from test_wallet_probe import POOL, tx


def local(path, count=1):
    b = Builder(path)
    with closing(b.db):
        for i in range(count):
            b.pool(i + 1, flat(), admitted=T0 + i * 10)
        b.db.commit()
    return path


def test_csv_and_archive_reject_inputs_aliases_and_existing_outputs(tmp_path, monkeypatch):
    source = local(tmp_path / 'raw_portfolio.db')
    alt = tmp_path / 'alias.db'
    try:
        alt.hardlink_to(source)
    except PermissionError:
        # Some restricted Windows filesystems forbid hard links. Exercise the samefile check.
        alt.write_bytes(b'archive')
        original = Path.samefile
        monkeypatch.setattr(Path, 'samefile', lambda p, q: (p == alt and q == source) or original(p, q))
    before = source.read_bytes()
    for out in (source, alt):
        with pytest.raises(SystemExit):
            probe.main(['--stage', '1', '--source', str(source), '--out', str(out)])
    # The second, derived CSV collides with the input.
    for out in (tmp_path / 'raw.db', alt):
        with pytest.raises(SystemExit):
            backtest.main(['--db', str(source), '--trades', str(out)])
    prior = tmp_path / 'old.csv'
    prior.write_bytes(b'keep')
    with pytest.raises(SystemExit):
        backtest.main(['--db', str(source), '--trades', str(prior)])
    assert prior.read_bytes() == b'keep' and source.read_bytes() == before
    assert not (tmp_path / 'raw.db').exists()


def test_report_only_requires_real_snapshot_and_never_writes(tmp_path, capsys):
    src = local(tmp_path / 'market.db')
    out = tmp_path / 'archive.db'
    args = ['--source', str(src), '--out', str(out), '--report-only', '--stage', '0']
    with pytest.raises(SystemExit):
        probe.main(args)
    assert not out.exists()
    with closing(sqlite3.connect(out)) as db:
        db.executescript(probe.SCHEMA)
        db.execute("""INSERT INTO pools VALUES(1,'pool1','mint1',?,?,?,'token_vault1','quote_vault1',
                      'RPC -32601: reflected-do-not-print',0,0,0)""", (T0, T0 - 120, T0 + 330))
        db.commit()
        assert probe.report(db, src, T0 + 330) == []
    before = [(x.read_bytes(), x.stat().st_mtime_ns) for x in (src, out)]
    assert probe.main(args) == 0
    output = capsys.readouterr().out
    assert 'reflected-do-not-print' not in output and 'PROVIDER_ERROR' in output
    assert [(x.read_bytes(), x.stat().st_mtime_ns) for x in (src, out)] == before


@pytest.mark.parametrize('count', [0, 1, 2, 3, 4])
def test_stage_zero_has_no_duplicate_or_out_of_period_work(tmp_path, count):
    src = local(tmp_path / 'market.db', count)
    selected = probe.select(src, T0 + 5000, 0)
    assert len(selected) == len({p['track'] for p in selected}) == min(count, 3)
    assert not probe.select(src, T0 + 330, 1)
    if count:
        with closing(sqlite3.connect(src)) as db:
            db.execute('UPDATE runs SET id=1 WHERE id=3')
            db.execute('UPDATE tracks SET run=1')
            db.execute('UPDATE polls SET run=1')
            db.commit()
        assert len(probe.select(src, T0 + 5000, 1, first_run=1, last_run=1)) == count


def test_probe_guards_cutoff_locally_and_filters_rpc_error_text(caplog):
    with closing(sqlite3.connect(':memory:')) as db:
        db.executescript(probe.SCHEMA)
        budget = probe.Budget(db, 10_000)
        with pytest.raises(ValueError):
            probe.probe(dict(POOL, cutoff=T0 + 330), db, None, 'fake', budget, 0)
        caplog.set_level(logging.DEBUG)
        bad = 'reflected-do-not-print'
        responses = [dict(error=dict(code=-32601, message=bad)),
                     dict(result=dict(data=[tx('off', 1, t=T0 + 331)]))]
        with httpx.Client(transport=httpx.MockTransport(
                lambda req: httpx.Response(200, json=responses.pop(0)))) as http:
            assert probe.probe(POOL, db, http, bad, budget, 0) == 'RPC -32601'
            assert probe.probe(POOL, db, http, bad, budget, 0) == 'WINDOW_MISMATCH'
        assert bad not in caplog.text and bad not in '\n'.join(db.iterdump())
        assert db.execute('SELECT COUNT(*) FROM flows').fetchone()[0] == 0


def test_both_validation_commands_trace_identity_and_completion(tmp_path, monkeypatch):
    path = local(tmp_path / 'simulation.db')
    journal = tmp_path / 'looks.log'
    for tool in (backtest, lp_test):
        monkeypatch.setattr(tool, 'HOLDOUT_LOG', journal)
    args = ['--db', str(path), '--holdout']
    since = '2026-12-13T00:00:00+03:00'
    backtest.main(args + ['--since', since, '--strategy', 'K1', '--scenario', 'base'])
    lp_test.main(args)
    def fail(*args, **kwargs):
        raise RuntimeError('private-error')
    monkeypatch.setattr(data, 'load', fail)
    with pytest.raises(RuntimeError):
        lp_test.main(args)
    text = journal.read_text()
    events = [json.loads(s) for s in text.splitlines()]
    assert 'private-error' not in text and len(events) == 6
    assert [x['event'] for x in events[1::2]] == ['completed', 'completed', 'failed']
    assert events[0]['options']['since'] == since and events[2]['options']['tool'] == 'lp'
    for start, end in zip(events[::2], events[1::2]):
        assert start['run'] == end['run']
        assert len(start['code_sha256']) == len(start['config_sha256']) == 64
        assert end['data_sha256']['database'] == hashlib.sha256(path.read_bytes()).hexdigest()


@pytest.mark.parametrize('at', [60, 62, 362])
def test_lp_never_deposits_or_sells_against_zero_real_reserves(tmp_path, at):
    path = tmp_path / 'lp.db'
    b = Builder(path)
    with closing(b.db):
        b.pool(1, flat(at=(2,)) + [(at, TOKENS, 0)])
        m = b.market(path)
    c = cfg()
    ex = engine.Executor(m, c['costs'], c['scenario']['base'], 125)
    tr = lp_test.lp_trade(ex, m.pools[0], (T0 + 60, T0 + 360), 2.5)
    assert tr['status'] != 'sold'
    assert tr['ret'] is None and tr['reason'] == 'zero SOL reserve'


def test_missing_exit_fee_is_not_a_free_lp_withdrawal(tmp_path):
    path = tmp_path / 'lp.db'
    b = Builder(path)
    with closing(b.db):
        b.pool(1, flat())
        m = b.market(path)
    m.priority = data.Series([T0, T0 + 350], [{'high': 3}, {}])
    r = lp_test.run(m, cfg(), 'LP5', 'base')
    assert r['rejected']['no priority fee'] == 1 and not r['lp'] and not r['c0']
