"""Synthetic recorder safety checks. No network, key files or recorder databases."""
import asyncio
from contextlib import closing
from io import StringIO
import json
import logging
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest

from src.recorder.config import load
from src.recorder.providers import BudgetStop, Ledger, Providers, provider_error
from src.recorder.report import analyze, plan, render, render_plan
from src.recorder.safety import protect_logs, safe_rpc_error, safe_status
from src.recorder.store import Store, connect
from src.recorder.tracker import Recorder

FAKE = 'EchoedSecretForTest'


@pytest.fixture
def cfg():
    return load(Path(__file__).resolve().parents[1] / 'recorder.toml')


def test_stored_settings_retain_numeric_caps_and_exclude_paths_labels_and_extensions(cfg):
    cfg['recorder'].update(database=FAKE, sample_seed=FAKE, extension=FAKE)
    cfg['quotes']['unknown'] = {'api_key': FAKE}
    cfg['headers'] = {'x-api-key': FAKE}
    cfg['cohort'][-1].update(name=FAKE, token=FAKE)
    with closing(connect(':memory:')) as db:
        store = Store(db)
        store.start('pilot', cfg)
        raw = db.execute('SELECT config FROM runs').fetchone()[0]
        assert FAKE not in raw and FAKE not in render_plan(plan(cfg), cfg)
        saved = json.loads(raw)
        assert saved['budget'] == cfg['budget']
        assert saved['cohort'][0]['name'] == 'graduated'
        assert saved['cohort'][-1]['name'].startswith('custom_')


def test_unknown_codes_and_provider_echo_cannot_be_stored_or_printed(cfg):
    assert safe_rpc_error({'code': -32601, 'message': FAKE}) == 'RPC -32601'
    assert safe_rpc_error({'code': FAKE}) == safe_rpc_error(None) == 'RPC_ERROR'
    assert safe_status('RPC -32601: ' + FAKE) == 'PROVIDER_ERROR'
    assert provider_error({'code': [FAKE]}) == 'PROVIDER_ERROR'
    assert provider_error({'errorCode': 'TOKEN_NOT_TRADABLE', 'message': FAKE}) == 'TOKEN_NOT_TRADABLE'

    def handler(request):
        if request.method == 'POST':
            return httpx.Response(200, json={'error': {'code': -32005, 'message': str(request.url)}})
        return httpx.Response(400, json={'errorCode': FAKE, 'error': request.headers['x-api-key']})

    with closing(connect(':memory:')) as db:
        store = Store(db)
        store.start('pilot', cfg)
        ledger = Ledger(store, cfg['budget'])
        p = Providers(ledger, FAKE, FAKE, transport=httpx.MockTransport(handler))
        recorder = Recorder(cfg, store, ledger, p)

        async def run():
            try:
                assert await p.rpc('getSlot', []) == ('RPC -32005', None)
                rejected, status = await p.order('X', 'Y', 10)
                recorder.quote_row(SimpleNamespace(id=1), 'ENTRY_SELL', 10, 0, 1, rejected, status, 'X', 'Y', 10)
            finally:
                await p.close()

        asyncio.run(run())
        assert db.execute('SELECT error FROM quotes').fetchone()[0] == 'PROVIDER_ERROR'
        assert FAKE not in '\n'.join(db.iterdump())
        # An older database can contain free-form error fields.
        db.execute("""INSERT INTO tracks(id,run,cohort,method,mint,pool,protocol,kind,discovered,admitted,ends)
                      VALUES(1,1,'cpmm','reserves','X','Y','Raydium CPMM','POOL_CREATED',0,0,100)""")
        db.execute('UPDATE quotes SET status=?, error=?', (FAKE, FAKE))
        for role, amount in [('token_vault', 1000), ('quote_vault', 100_000_000)]:
            aid = db.execute("INSERT INTO accounts(track,address,role,class,added) VALUES(1,?,?,'fast',0)",
                             (role, role)).lastrowid
            db.execute('INSERT INTO states(poll,account,a,flag) VALUES(1,?,?,0)', (aid, amount))
        db.execute("INSERT INTO polls VALUES(1,1,0,0,0,1,'OK',x'')")
        a = analyze(db, 1)
        assert FAKE not in render(a)
        assert a['calibration']['failed_sells'] == {'Raydium CPMM: PROVIDER_ERROR': 1}


def test_external_http_and_websocket_debug_handlers_cannot_print_keys():
    buf = StringIO()
    handler = logging.StreamHandler(buf)
    loggers = [logging.getLogger(n) for n in ('httpx', 'httpcore.http11', 'websockets.client')]
    for logger in loggers:
        logger.addHandler(handler)
        logger.setLevel(logging.DEBUG)
        logger.disabled = False
    try:
        protect_logs()
        for logger in loggers:
            logger.warning('x-api-key: %s', FAKE)
        logging.getLogger('httpx.lazy_transport').error('URL api-key=%s', FAKE)
        assert FAKE not in buf.getvalue()
    finally:
        for logger in loggers:
            logger.removeHandler(handler)


def test_restart_cannot_expire_credits_at_the_start_of_a_minute(cfg):
    now = [59.99]
    with closing(connect(':memory:')) as db:
        store = Store(db)
        store.start('collect', cfg)
        budget = dict(cfg['budget'], helius_day_credits=1)
        Ledger(store, budget, lambda: now[0]).charge('helius', 'parsed', 'DELIVERED')
        now[0] = 86400 + 59
        restarted = Ledger(store, budget, lambda: now[0])
        assert restarted.used('helius') == 1
        with pytest.raises(BudgetStop):
            restarted.charge('helius', 'getSlot', 'SENT')
        now[0] = 86400 + 60.1
        assert restarted.used('helius') == 0


def test_estimate_tracks_batches_holders_and_notifications(cfg):
    initial = plan(cfg)
    cfg['rates']['notify_per_day'] = 1234
    cfg['recorder']['holders'] = 0
    cfg['recorder']['batch_size'] = 10
    changed = plan(cfg)
    assert changed['holder_requests'] == 0 < initial['holder_requests']
    assert changed['calls_per_tick'] > initial['calls_per_tick']
    assert initial['notification_proxy'] and not changed['notification_proxy']
    assert changed['helius']['discovery'] == 1234


def test_unobserved_short_tracks_get_no_coverage_and_missing_samples_warn(cfg):
    with closing(connect(':memory:')) as db:
        store = Store(db)
        store.start('pilot', cfg)
        db.execute("""INSERT INTO tracks(run,cohort,method,mint,pool,protocol,kind,discovered,admitted,ends,end_reason)
                      VALUES(1,'graduated','reserves','X','Y','Pump.fun','MIGRATION',0,0,5,'DECODE_FAILED')""")
        db.execute("INSERT INTO discoveries(run,received,decision) VALUES(1,0,'ADMITTED')")
        db.execute("INSERT INTO discoveries(run,received,decision) VALUES(1,0,'NOT_SAMPLED')")
        db.execute("""INSERT INTO accounts(track,address,role,class,added,removed)
                      VALUES(1,'vault','quote_vault','fast',0,1)""")
        a = analyze(db, 1)
        assert a['coverage'] == 0
        assert a['funnel'] == dict(decoded_events=2, selected_tracks=1, observed_tracks=0, full_tracks=0)
        statuses = {name: status for name, status, _ in a['checks']}
        assert statuses['Late misses <= 5% of logged path quotes'] == 'WARN'
        assert statuses['No slot regressions >20'] == 'WARN'
