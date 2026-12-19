"""Offline tests for wallet_probe.py: synthetic transactions and a mocked HTTP transport only."""
import json
import sqlite3

import httpx
import pytest

import wallet_probe as W
from src.backtest import data as D
from test_backtest import Builder, SOL, T0, TOKENS, flat

MINT, WALLET, TV, QV = 'mint1', 'Trader111', 'tv1', 'qv1'


def tx(sig, slot, wallet=WALLET, tokens=1000, lamports=-50_000, vq=(100, 150), vt=(5000, 4000), t=T0):
    """A swap: the signer receives `tokens` and its lamports change by `lamports` (fee 5,000 included)."""
    return dict(slot=slot, transactionIndex=0, blockTime=int(t),
                transaction=dict(signatures=[sig], message=dict(accountKeys=[
                    dict(pubkey=wallet, signer=True), dict(pubkey='ata'), dict(pubkey=TV), dict(pubkey=QV)])),
                meta=dict(fee=5000, preBalances=[1_000_000, 0, 0, 0], postBalances=[1_000_000 + lamports, 0, 0, 0],
                          preTokenBalances=[dict(accountIndex=1, mint=MINT, owner=wallet, uiTokenAmount=dict(amount='0')),
                                            dict(accountIndex=2, mint=MINT, owner='pool', uiTokenAmount=dict(amount=str(vt[0]))),
                                            dict(accountIndex=3, mint=W.WSOL, owner='pool', uiTokenAmount=dict(amount=str(vq[0])))],
                          postTokenBalances=[dict(accountIndex=1, mint=MINT, owner=wallet, uiTokenAmount=dict(amount=str(tokens))),
                                             dict(accountIndex=2, mint=MINT, owner='pool', uiTokenAmount=dict(amount=str(vt[1]))),
                                             dict(accountIndex=3, mint=W.WSOL, owner='pool', uiTokenAmount=dict(amount=str(vq[1])))]))


def test_flow_reads_the_signer_and_the_vaults():
    f = W.flow(tx('s1', 1), MINT, TV, QV)
    assert f['wallet'] == WALLET and f['token_delta'] == 1000 and f['sol_delta'] == -45_000 and f['fee'] == 5000
    assert (f['vault_sol_pre'], f['vault_sol_post'], f['vault_token_pre'], f['vault_token_post']) == (100, 150, 5000, 4000)


def test_continuity_counts_missing_transactions():
    rows = [W.flow(t, MINT, TV, QV) for t in (tx('a', 1, vq=(100, 150)), tx('b', 2, vq=(150, 170)), tx('c', 3, vq=(200, 210)))]
    assert W.continuity(rows) == (1, 3)


def test_credits_follow_the_published_rule():
    assert [W.credits_for(n) for n in (0, 1, 100, 101, 1000)] == [10, 10, 10, 20, 100]


@pytest.fixture
def out(tmp_path):
    db = sqlite3.connect(tmp_path / 'probe.db')
    db.executescript(W.SCHEMA)
    yield db
    db.close()


POOL = dict(track=7, pool='pool7', mint=MINT, admitted=T0, token_vault=TV, quote_vault=QV)


def test_probe_pages_oldest_first_within_the_window_and_charges_per_page(out):
    sent = []
    pages = {None: dict(data=[tx('s1', 1), tx('s2', 2, vq=(150, 160))], paginationToken='2:0'),
             '2:0': dict(data=[tx('s3', 3, vq=(160, 120), tokens=-500)], paginationToken=None)}

    def handler(request):
        body = json.loads(request.content)
        sent.append((request.url.params.get('api-key'), body))
        return httpx.Response(200, json=dict(jsonrpc='2.0', id=1, result=pages[body['params'][1].get('paginationToken')]))

    with httpx.Client(transport=httpx.MockTransport(handler)) as http:
        status = W.probe(POOL, out, http, 'KEY', W.Budget(out, 10_000), 0)
    assert status == 'DONE' and len(sent) == 2
    opts = sent[0][1]['params'][1]
    assert sent[0][1]['method'] == 'getTransactionsForAddress' and sent[0][1]['params'][0] == 'pool7'
    assert opts['sortOrder'] == 'asc' and opts['filters']['status'] == 'succeeded'
    assert opts['filters']['blockTime'] == dict(gte=int(T0) - 120, lte=int(T0) + 330)
    assert out.execute('SELECT SUM(credits) FROM usage').fetchone()[0] == 20
    assert out.execute('SELECT n_tx, pages, credits, status FROM pools').fetchone() == (3, 2, 20, 'DONE')
    stored = b''.join(r[0] for r in out.execute('SELECT raw FROM txs'))
    assert b'KEY' not in stored and out.execute('SELECT COUNT(*) FROM flows').fetchone()[0] == 3
    assert out.execute('SELECT COUNT(*) FROM txs').fetchone()[0] == 3  # all three moved the token vault


def test_raw_copies_are_kept_only_for_swaps(out):
    idle = tx('idle', 1, vt=(5000, 5000), tokens=0)
    handler = lambda request: httpx.Response(200, json=dict(jsonrpc='2.0', id=1, result=dict(
        data=[idle, tx('swap', 2)], paginationToken=None)))
    with httpx.Client(transport=httpx.MockTransport(handler)) as http:
        assert W.probe(POOL, out, http, 'KEY', W.Budget(out, 10_000), 0) == 'DONE'
    assert [r[0] for r in out.execute('SELECT signature FROM txs')] == ['swap']
    assert out.execute('SELECT COUNT(*) FROM flows').fetchone()[0] == 2


def test_probe_stops_at_the_credit_cap_and_on_errors(out):
    calls = []

    def handler(request):
        calls.append(1)
        return httpx.Response(200, json=dict(jsonrpc='2.0', id=1, error=dict(code=-32601, message='not on this plan')))

    with httpx.Client(transport=httpx.MockTransport(handler)) as http:
        assert W.probe(POOL, out, http, 'KEY', W.Budget(out, 50), 0) == 'BUDGET' and not calls
        status = W.probe(POOL, out, http, 'KEY', W.Budget(out, 10_000), 0)
    assert status.startswith('RPC -32601') and len(calls) == 1
    assert out.execute('SELECT SUM(credits) FROM usage').fetchone()[0] == 0  # failed responses are free


def test_selection_never_takes_later_runs_or_holdout_pools(tmp_path):
    path = tmp_path / 'pathlog.db'
    b = Builder(path)
    for i in range(6):
        b.pool(i + 1, flat(), admitted=T0 + 60 * i)
    holdout = D.timestamp('2026-12-18T00:00:00+03:00')
    b.pool(20, flat(), admitted=holdout + 10)
    b.db.execute("INSERT INTO runs(id, started, mode, config) VALUES(6, ?, 'collect', '{}')", (T0,))
    b.db.execute("UPDATE tracks SET run = 6 WHERE id = 6")
    b.db.commit()
    b.db.close()
    rows = W.select(path, holdout, 1)
    assert [r['track'] for r in rows] == [1, 2, 3, 4, 5]
    assert rows[0]['token_vault'] == 'token_vault1' and rows[0]['quote_vault'] == 'quote_vault1'
    assert len(W.select(path, holdout, 0)) == 3


def test_transient_errors_are_retried_on_the_same_page(out, monkeypatch):
    monkeypatch.setattr(W, 'RETRY_SECONDS', 0)
    calls = []

    def handler(request):
        calls.append(json.loads(request.content)['params'][1].get('paginationToken'))
        if len(calls) == 2:
            raise httpx.ReadTimeout('slow')
        if len(calls) == 3:
            return httpx.Response(503)
        token = calls[-1]
        page = dict(data=[tx('s1', 1)], paginationToken='1:0') if token is None else dict(data=[tx('s2', 2)], paginationToken=None)
        return httpx.Response(200, json=dict(jsonrpc='2.0', id=1, result=page))

    with httpx.Client(transport=httpx.MockTransport(handler)) as http:
        assert W.probe(POOL, out, http, 'KEY', W.Budget(out, 10_000), 0) == 'DONE'
    assert calls == [None, '1:0', '1:0', '1:0']
    assert not W.transient('RPC -32601: not on this plan') and W.transient('ReadTimeout') and W.transient('HTTP 429')
