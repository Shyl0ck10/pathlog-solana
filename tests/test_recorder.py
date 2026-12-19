"""Offline tests for the price path recorder. No network, no keys, no existing databases."""
import asyncio
import base64
import copy
import json
import os
import time
from contextlib import closing
from pathlib import Path

import httpx
import pytest

from src.recorder import layouts as L
from src.recorder.config import load, pilot, validate
from src.recorder.discovery import Discovery, parse
from src.recorder.providers import BudgetStop, Ledger, Providers
from src.recorder.report import analyze, plan, render, render_plan
from src.recorder.store import Store, connect, unpack
from src.recorder.tracker import Recorder
from src.risk.binary import address
from src.risk.vaults import PUMP, PUMP_SWAP, DAMM, discriminator

ROOT = Path(__file__).resolve().parents[1]
USDC = 'EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v'


def key(n):
    return address(bytes([n]) * 31 + b'\x07')


def u64(n):
    return n.to_bytes(8, 'little')


def b64(data, owner='11111111111111111111111111111111', lamports=2_000_000):
    return {'data': [base64.b64encode(data).decode(), 'base64'], 'owner': owner, 'executable': False,
            'lamports': lamports}


def std_curve(real_sol_lamports):
    """A standard SOL curve holding the given real SOL (lamports equal real SOL plus rent)."""
    vs = L.CURVE_VIRTUAL_SOL + real_sol_lamports
    vt = L.CURVE_VIRTUAL_TOKEN * L.CURVE_VIRTUAL_SOL // vs
    return b64(curve_bytes(vt, vs, vt - (L.CURVE_VIRTUAL_TOKEN - L.CURVE_REAL_TOKEN), real_sol_lamports),
               PUMP, real_sol_lamports + 1_500_000)


def curve_bytes(vtok, vsol, rtok, rsol, complete=False, creator=None):
    return (L.CURVE + u64(vtok) + u64(vsol) + u64(rtok) + u64(rsol) + u64(10**15) + bytes([int(complete)])
            + (L.pubkey_bytes(creator) if creator else bytes(32)))


def token_bytes(mint, owner, amount):
    return L.pubkey_bytes(mint) + L.pubkey_bytes(owner) + u64(amount) + bytes(165 - 72)


def mint_bytes(supply=10**15, decimals=6):
    return bytes(4) + bytes(32) + u64(supply) + bytes([decimals, 1]) + bytes(4) + bytes(32)


def pool_bytes(base, quote, base_vault, quote_vault, virtual=0):
    raw = bytearray(discriminator('Pool') + bytes(279))
    for offset, k in ((43, base), (75, quote), (139, base_vault), (171, quote_vault)):
        raw[offset:offset+32] = L.pubkey_bytes(k)
    raw[245:261] = virtual.to_bytes(16, 'little', signed=True)
    return bytes(raw)


# ---------- layouts ----------
def test_decoders_and_pricing():
    creator = key(9)
    c = L.curve(curve_bytes(10**15, 30 * 10**9, 8 * 10**14, 10**9, creator=creator))
    assert (c['virtual_sol'], c['complete'], c['creator']) == (30 * 10**9, False, creator)
    with pytest.raises(ValueError):
        L.curve(b'\0' * 81)
    t = L.token_account(token_bytes(key(1), key(2), 123))
    assert t == dict(mint=key(1), owner=key(2), amount=123)
    m = L.mint_account(mint_bytes(), L.SPL_TOKEN)
    assert (m['decimals'], m['mint_authority'], m['freeze_authority']) == (6, False, False)
    p = L.pool(pool_bytes(key(1), L.WSOL, key(3), key(4)), PUMP_SWAP, key(1))
    assert p == dict(token_vault=key(3), quote_vault=key(4), quote_mint=L.WSOL)
    # Reversed sides: the tracked mint is the quote side.
    assert L.pool(pool_bytes(L.WSOL, key(1), key(4), key(3)), PUMP_SWAP, key(1))['token_vault'] == key(3)
    with pytest.raises(ValueError):
        L.pool(pool_bytes(key(5), L.WSOL, key(3), key(4)), PUMP_SWAP, key(1))
    assert L.cp_out(1000, 1000, 100, 0) == 90
    assert L.cp_out(10**9, 10**9, 10**8, 30) < L.cp_out(10**9, 10**9, 10**8, 0) == 90909090
    state = dict(virtual_token=10**15, virtual_sol=30 * 10**9, real_token=8 * 10**14, real_sol=10**9)
    sold = L.curve_sell(state, 10**12, 0)
    assert sold == 30 * 10**9 * 10**12 // (10**15 + 10**12)
    assert L.curve_sell(dict(state, real_sol=5), 10**12, 0) == 5  # never more than the real reserve
    assert L.store_int(2**64 - 1) == str(2**64 - 1) and L.store_int(5) == 5


def test_sampling_is_deterministic_and_proportional():
    picks = [L.sample('s', 'c', key(i % 250) + str(i), .1) for i in range(20000)]
    assert 0.08 < sum(picks) / len(picks) < 0.12
    assert L.sample('s', 'c', 'mint', .5) == L.sample('s', 'c', 'mint', .5)
    assert L.sample('s', 'c', 'x', 1.0)


def test_config_bounds_and_pilot():
    cfg = load(ROOT / 'recorder.toml')
    p = pilot(cfg)
    assert all(c['seconds'] <= cfg['pilot']['track_seconds'] for c in p['cohort'])
    assert cfg['cohort'][0]['seconds'] == 1800  # pilot does not modify the original
    bad = copy.deepcopy(cfg)
    bad['cohort'][-1]['method'] = 'reserves'  # Meteora reserves are not decoded
    with pytest.raises(ValueError):
        validate(bad)
    bad = copy.deepcopy(cfg)
    bad['quotes']['position_usdc'] = 7
    with pytest.raises(ValueError):
        validate(bad)


def test_plan_estimate_within_plan():
    cfg = load(ROOT / 'recorder.toml')
    p = plan(cfg)
    assert p['helius']['day'] < cfg['budget']['helius_day_credits'] * cfg['budget']['soft_percent'] / 100
    assert p['jupiter']['rps'] < cfg['budget']['jupiter_rps']
    assert p['tracks'] < cfg['recorder']['max_tracks']
    assert 'Helius/day' in render_plan(p, cfg)


# ---------- ledger and HTTP parsing ----------
@pytest.fixture
def store():
    with closing(connect(':memory:')) as db:
        s = Store(db)
        s.start('test', {})
        yield s


def test_ledger_caps_and_rolling_window(store):
    ledger = Ledger(store, dict(helius_rps=50, jupiter_rps=10, helius_day_credits=3, jupiter_day_credits=10,
                                soft_percent=50))
    ledger.charge('helius', 'getMultipleAccounts', 'SENT')
    assert ledger.soft()
    ledger.charge('helius', 'parsed', 'DELIVERED')
    assert not ledger.soft()
    ledger.charge('helius', 'parsed', 'DELIVERED')
    with pytest.raises(BudgetStop):
        ledger.charge('helius', 'parsed', 'DELIVERED')
    # A new ledger on the same database sees the same 24-hour usage.
    again = Ledger(store, ledger.cfg)
    assert again.used('helius') == 3
    rows = store.execute('SELECT provider,method,sum(calls),sum(credits) FROM usage GROUP BY 1,2').fetchall()
    assert {(r[0], r[1]): r[3] for r in rows} == {('helius', 'getMultipleAccounts'): 1, ('helius', 'parsed'): 2}


def test_providers_parse_and_never_store_keys(store):
    seen = []

    def handler(request):
        seen.append(request)
        if request.url.host == 'mainnet.helius-rpc.com':
            body = json.loads(request.content)
            if body['method'] == 'getMultipleAccounts':
                return httpx.Response(200, json={'jsonrpc': '2.0', 'id': 1, 'result': {'context': {'slot': 77},
                    'value': [None, b64(mint_bytes(), L.SPL_TOKEN)]}})
            return httpx.Response(429, headers={'retry-after': '2'})
        if request.url.path.endswith('/order'):
            if request.url.params['inputMint'] == USDC and request.url.params['amount'] == '10':
                return httpx.Response(400, json={'code': 'NO_ROUTES_FOUND'})
            if request.url.params['inputMint'] == USDC:
                return httpx.Response(400, json={'errorCode': 'TOKEN_NOT_TRADABLE', 'error': 'Token <x> not tradable\n'})
            return httpx.Response(200, json={'inputMint': key(1), 'outputMint': USDC, 'inAmount': '1000',
                'outAmount': '9000000', 'otherAmountThreshold': '8900000', 'swapMode': 'ExactIn',
                'routePlan': [{'percent': 100, 'bps': 10000, 'swapInfo': {'label': 'Pump.fun Amm', 'ammKey': key(2),
                    'inputMint': key(1), 'outputMint': L.WSOL, 'inAmount': '1000', 'outAmount': '60000000'}}],
                'priceImpact': '-0.5', 'feeBps': 10})
        return httpx.Response(200, json={L.WSOL: {'usdPrice': 150.5, 'blockId': 5}})

    ledger = Ledger(store, dict(helius_rps=50, jupiter_rps=10, helius_day_credits=100, jupiter_day_credits=100,
                                soft_percent=90))
    p = Providers(ledger, 'HKEY', 'JKEY', transport=httpx.MockTransport(handler))

    async def go():
        status, slot, values = await p.accounts([key(1), key(2)])
        assert (status, slot, values[0]) == ('OK', 77, None)
        assert (await p.largest(key(1)))[0] == 'HTTP 429'
        assert ledger.pace['helius'].next > 0
        assert (await p.order(USDC, key(1), 10))[0]['status'] == 'NO_ROUTE'
        failed, http = await p.order(USDC, key(1), 11)
        assert (failed['status'], http, failed['error']) == ('HTTP 400', 'HTTP 400', 'TOKEN_NOT_TRADABLE')
        q, _ = await p.order(key(1), USDC, 1000)
        assert (q['status'], q['output_atomic'], q['route']) == ('QUOTED', 9000000, ['Pump.fun Amm'])
        assert q['steps'] == [dict(label='Pump.fun Amm', amm=key(2), input=key(1), output=L.WSOL, in_amount='1000',
                                   out_amount='60000000', percent=100, bps=10000)]
        assert (await p.sol_price())[:2] == ('OK', 150.5)
        await p.close()
    asyncio.run(go())
    assert seen[0].headers.get('x-api-key') is None and seen[2].headers['x-api-key'] == 'JKEY'
    dump = '\n'.join(str(tuple(r)) for t in ('usage', 'connections', 'quotes') for r in store.execute(f'SELECT * FROM {t}'))
    assert 'HKEY' not in dump and 'JKEY' not in dump
    # Each request is charged once before sending, including the failed ones.
    assert ledger.used('helius') == 2 and ledger.used('jupiter') == 4


# ---------- discovery ----------
def notification(sub, slot, events):
    instructions = []
    for i, (program, name, roles) in enumerate(events):
        instructions.append(dict(programId=program, instructionName=name, instructionIndex=i, innerInstructionIndex=None,
            decoded=dict(accounts=[dict(name=k, pubkey=v) for k, v in roles.items()], args={})))
    tx = dict(signature='5' * 88, status='ok', slot=slot, blockTime=1797000000, feePayer=key(30))
    return {'jsonrpc': '2.0', 'method': 'parsedTransactionNotification',
            'params': {'subscription': sub, 'result': {'context': {'slot': slot},
                                                       'value': {'transaction': tx, 'instructions': instructions}}}}


def test_parse_orders_migration_first():
    mint, pool = key(1), key(2)
    msg = notification(9, 100, [(PUMP_SWAP, 'create_pool', dict(base_mint=mint, quote_mint=L.WSOL, pool=pool)),
                                (PUMP, 'migrate', dict(mint=mint, pool=pool))])
    slot, events = parse(msg, 9)
    assert slot == 100 and [e['kind'] for e in events] == ['MIGRATION', 'POOL_CREATED']
    with pytest.raises(ValueError):
        parse(msg, 8)
    msg['params']['result']['context']['slot'] = 101
    with pytest.raises(ValueError):
        parse(msg, 9)


class FakeSocket:
    def __init__(self, messages, fail_after=None):
        self.messages, self.fail_after = list(messages), fail_after
        self.sent = []

    async def __aenter__(self):
        return self

    async def __aexit__(self, *a):
        return False

    async def send(self, data):
        self.sent.append(json.loads(data))

    async def recv(self):
        if not self.messages:
            await asyncio.sleep(10)
        item = self.messages.pop(0)
        if isinstance(item, Exception):
            raise item
        return json.dumps(item)


def test_discovery_records_gap_across_reconnect(store):
    mint = key(1)
    created = (PUMP, 'create', dict(mint=mint, bonding_curve=key(2), user=key(3)))
    sockets = [FakeSocket([{'id': 1, 'result': 9}, notification(9, 100, [created]), ConnectionError()]),
               FakeSocket([{'id': 1, 'result': 11}, notification(11, 140, [created])])]
    got = []
    ledger = Ledger(store, dict(helius_rps=50, jupiter_rps=10, helius_day_credits=100, jupiter_day_credits=100,
                                soft_percent=90))
    stop = asyncio.Event()

    def on_events(events, slot, received):
        got.append(slot)
        if slot == 140:
            stop.set()
    d = Discovery(store, ledger, 'K', on_events, 5, connect=lambda: sockets.pop(0))

    async def go():
        task = asyncio.create_task(d.run(stop))
        await asyncio.wait_for(stop.wait(), 10)
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
    asyncio.run(go())
    assert got == [100, 140]
    gaps = store.execute('SELECT start_slot,end_slot,detail FROM gaps ORDER BY id').fetchall()
    assert [tuple(g) for g in gaps] == [(None, 100, 'Not yet connected'), (100, 140, 'Disconnected')]
    assert ledger.used('helius') == 2


# ---------- end to end with a simulated chain ----------
class Chain:
    """Fake Helius and Jupiter. Jupiter sells are priced with the same reserve model and fees."""
    def __init__(self, ledger, model):
        self.ledger, self.model = ledger, model
        self.data, self.slot, self.sol = {}, 1000, 150.0
        self.calls = 0
        self.curves = {}
        self.pools = {}
        self.legs = {}
        self.fail_next = 0

    async def accounts(self, addresses):
        self.ledger.charge('helius', 'getMultipleAccounts', 'SENT')
        self.calls += 1
        self.slot += 3
        if self.fail_next:
            self.fail_next -= 1
            return 'HTTP 503', None, None
        return 'OK', self.slot, [self.data.get(a) for a in addresses]


    async def largest(self, mint):
        self.ledger.charge('helius', 'getTokenLargestAccounts', 'SENT')
        return 'OK', [(v, 10**12) for v in self.pools.get(mint, {}).get('vaults', [])[:1]] + [(key(60), 5 * 10**11)]

    async def priority_fees(self):
        self.ledger.charge('helius', 'getPriorityFeeEstimate', 'SENT')
        return 'OK', {'priorityFeeLevels': {'medium': 1000, 'high': 5000, 'veryHigh': 20000}}

    async def sol_price(self):
        self.ledger.charge('jupiter', 'price', 'SENT')
        return 'OK', self.sol, self.slot

    def lamports(self, mint, tokens):
        if mint in self.curves:
            c = L.curve(base64.b64decode(self.data[self.curves[mint]]['data'][0]))
            return L.curve_sell(c, tokens, self.model['pump_curve_fee_bps'])
        p = self.pools[mint]
        t = L.token_account(base64.b64decode(self.data[p['vaults'][0]]['data'][0]))['amount']
        q = L.token_account(base64.b64decode(self.data[p['vaults'][1]]['data'][0]))['amount']
        if p.get('virtual'):  # graduated pool: priced with its virtual quote reserve
            return L.cp_out(t, q + p['virtual'], tokens, self.model['pumpswap_graduated_fee_bps'])
        return L.cp_out(t, q, tokens, self.model['pumpswap_fee_bps'])

    def value(self, mint, tokens):
        return int(self.lamports(mint, tokens) / 1e9 * self.sol * 1e6)

    async def order(self, source, target, amount):
        self.ledger.charge('jupiter', 'order', 'SENT')
        if source == USDC:
            if target == key(40):  # Meteora token that never routes
                return {'status': 'NO_ROUTE'}, 'HTTP 400'
            out = amount * 1000
        else:
            out = self.value(source, amount) if (source in self.curves or source in self.pools) else amount // 1000
        steps = None
        if source in self.legs:  # the leg on the tracked venue, in lamports
            lamports = self.lamports(source, amount)
            steps = [dict(label='Fake', amm=self.legs[source], input=source, output=L.WSOL, in_amount=str(amount),
                          out_amount=str(lamports))]
        return {'status': 'QUOTED', 'output_atomic': out, 'route': ['Fake'], 'steps': steps,
                'price_impact_percent': '0', 'fees': {'feeBps': 10}}, 'OK'


def fast_config():
    cfg = load(ROOT / 'recorder.toml')
    cfg['recorder'].update(tick_seconds=.02, fast_seconds=.1, idle_seconds=.3, idle_after_seconds=.3,
                           slow_seconds=.3, screen_seconds=.2, sol_price_seconds=.2, priority_fee_seconds=.5)
    cfg['quotes'].update(path_seconds=.2, calibration_seconds=.2, late_seconds=1, entry_retries=1,
                         entry_retry_seconds=.1, new_token_delay_seconds=.1)
    by = {c['name']: c for c in cfg['cohort']}
    by['graduated'].update(seconds=1.5, calibration_seconds=.2)
    by['curve_sample'].update(sample=0.0)
    by['curve_screen'].update(seconds=3, promoted_seconds=1.2, max=2)
    by['meteora_sample'].update(sample=1.0, seconds=1)
    return cfg


def test_end_to_end_recording_and_report(store):
    cfg = fast_config()
    ledger = Ledger(store, cfg['budget'])
    chain = Chain(ledger, cfg['model'])
    rec = Recorder(cfg, store, ledger, chain)
    store.execute('UPDATE runs SET config=? WHERE id=?', (json.dumps(cfg), store.run))
    creator = key(20)
    grad, pool, tvault, qvault = key(1), key(2), key(3), key(4)
    curve_mint, curve_pool = key(10), key(11)
    other_mint = key(12)
    # Graduated token: pool, vaults, mint, bonding curve with the creator, creator token account.
    chain.data[pool] = b64(pool_bytes(grad, L.WSOL, tvault, qvault, 17_500_000_000), PUMP_SWAP)
    chain.data[tvault] = b64(token_bytes(grad, key(5), 2 * 10**14))
    chain.data[qvault] = b64(token_bytes(L.WSOL, key(5), 80 * 10**9))
    chain.data[grad] = b64(mint_bytes(), L.SPL_TOKEN)
    chain.data[L.curve_address(grad)] = b64(curve_bytes(0, 0, 0, 0, True, creator))
    chain.data[L.ata(creator, grad, L.SPL_TOKEN)] = b64(token_bytes(grad, creator, 10**12))
    chain.data[key(60)] = b64(token_bytes(grad, key(61), 5 * 10**11))
    chain.pools[grad] = dict(vaults=[tvault, qvault], virtual=17_500_000_000)
    # Screened curve that crosses the promotion threshold.
    chain.data[curve_pool] = std_curve(10**9)
    chain.data[curve_mint] = b64(mint_bytes(), L.TOKEN_2022)
    chain.curves[curve_mint] = curve_pool
    chain.legs[curve_mint] = curve_pool
    # A curve quoted in another token: the quote reserve is not held as lamports.
    chain.data[key(13)] = b64(curve_bytes(282067781148420, 1172872982023492, 2167781148420, 864550820226385), PUMP)

    def ev(kind, protocol, mint, pool, slot, sig, creator=None):
        return dict(event_key=sig, signature=sig, slot=slot, chain=None, protocol=protocol, kind=kind,
                    mint=mint, pool=pool, creator=creator)

    class Feed:
        async def run(self, stop):
            rec.on_events([ev('MIGRATION', 'Pump.fun', grad, pool, 1, 'a'),
                           ev('POOL_CREATED', 'PumpSwap', grad, pool, 1, 'a')], 1, rec.clock())
            rec.on_events([ev('TOKEN_CREATED', 'Pump.fun', curve_mint, curve_pool, 2, 'b', creator)], 2, rec.clock())
            rec.on_events([ev('TOKEN_CREATED', 'Pump.fun', other_mint, key(13), 2, 'c')], 2, rec.clock())
            rec.on_events([ev('TOKEN_CREATED', 'Pump.fun', key(14), key(15), 2, 'd')], 2, rec.clock())  # capacity
            rec.on_events([ev('POOL_CREATED', 'Meteora DAMM v2', key(40), key(41), 3, 'e')], 3, rec.clock())
            rec.on_events([ev('POOL_CREATED', 'Raydium CLMM', key(42), key(43), 3, 'f')], 3, rec.clock())
            await asyncio.sleep(.5)
            # Price moves and crosses the promotion threshold (20 SOL real reserves).
            chain.data[curve_pool] = std_curve(22 * 10**9)
            chain.data[qvault] = b64(token_bytes(L.WSOL, key(5), 90 * 10**9))
            chain.fail_next = 1
            await asyncio.sleep(1)
            chain.data[curve_pool] = std_curve(30 * 10**9)
            await stop.wait()

    reason = asyncio.run(rec.run(Feed(), duration=4))
    assert reason == 'Duration reached', rec.trace
    db = store.db
    decisions = dict(db.execute("SELECT mint||'/'||decision,cohort FROM discoveries").fetchall())
    assert decisions[grad + '/ADMITTED'] == 'graduated'
    assert decisions[grad + '/SAME_TRANSACTION'] is None
    assert decisions[curve_mint + '/ADMITTED'] == 'curve_screen'
    assert decisions[key(14) + '/CAPACITY'] == 'curve_screen'
    assert decisions[key(42) + '/NO_COHORT'] is None
    tracks = {t['mint']: t for t in db.execute('SELECT * FROM tracks')}
    g = tracks[grad]
    assert g['end_reason'] == 'COMPLETE' and g['quote_mint'] == L.WSOL and g['creator'] == creator
    roles = {r[0] for r in db.execute('SELECT role FROM accounts WHERE track=?', (g['id'],))}
    assert roles == {'pool', 'mint', 'curve_info', 'token_vault', 'quote_vault', 'creator_ata', 'holder'}
    c = tracks[curve_mint]
    assert c['promoted'] is not None and c['token_program'] == L.TOKEN_2022 and c['position_atomic']
    assert json.loads(c['info'])['trigger_real_sol'] == 22 * 10**9
    # Already 99% sold on the token side: promoted although its quote token is not SOL.
    assert tracks[other_mint]['promoted'] is not None
    assert tracks[key(40)]['end_reason'] == 'NO_ROUTE'
    # Reserve changes are stored once per change, with the confirming poll's slot.
    vals = db.execute("""SELECT s.d FROM states s JOIN accounts a ON a.id=s.account
        WHERE a.address=? ORDER BY s.poll""", (curve_pool,)).fetchall()
    assert [v[0] for v in vals] == [10**9, 22 * 10**9, 30 * 10**9]
    assert db.execute("SELECT e FROM states s JOIN accounts a ON a.id=s.account WHERE a.address=? ORDER BY poll",
                      (curve_pool,)).fetchone()[0] == 10**9 + 1_500_000
    assert db.execute("SELECT count(*) FROM polls WHERE status='HTTP 503'").fetchone()[0] == 1
    assert all(len(unpack(p[0])) <= 100 for p in db.execute('SELECT members FROM polls'))
    out = analyze(db, store.run)
    text = render(out)
    assert 'Checks' in text
    cal = out['calibration']['venues']
    graduated = cal['PumpSwap graduated (virtual reserve) (USD, legacy)']  # decoded from the raw pool account
    assert graduated['n'] > 0 and graduated['median_abs_pct'] < .01
    curve = cal['Pump.fun curve']  # same-pool legs in lamports
    assert curve['n'] > 0 and curve['median_abs_pct'] < .01
    assert abs(curve['implied_fee_bps'] - cfg['model']['pump_curve_fee_bps']) < 2
    assert out['calibration']['excluded'].get('non-SOL curve', 0) > 0
    assert out['coverage'] > .9
    assert out['priority_fee_median']['high'] == 5000
    assert out['credits']['helius']['getMultipleAccounts'] == chain.calls
    status = {n: s for n, s, _ in out['checks']}
    assert status['No capacity drops'] == 'WARN'
    assert status['Account polls succeed >= 98%'] in ('PASS', 'FAIL')


def test_budget_stop_halts_run(store):
    cfg = fast_config()
    cfg['budget']['helius_day_credits'] = 5
    ledger = Ledger(store, cfg['budget'])
    chain = Chain(ledger, cfg['model'])
    rec = Recorder(cfg, store, ledger, chain)
    chain.data[key(11)] = b64(curve_bytes(10**15, 30 * 10**9, 8 * 10**14, 10**9))

    class Feed:
        async def run(self, stop):
            rec.on_events([dict(event_key='x', signature='x', slot=1, chain=None, protocol='Pump.fun',
                                kind='TOKEN_CREATED', mint=key(10), pool=key(11), creator=None)], 1, rec.clock())
            await stop.wait()
    reason = asyncio.run(rec.run(Feed(), duration=5))
    assert reason == 'helius daily credit cap'
    assert store.execute('SELECT reason FROM runs').fetchone()[0] == reason
    assert store.execute("SELECT count(*) FROM tracks WHERE end_reason='RUN_STOPPED'").fetchone()[0] == 1


def test_recorder_never_touches_bot_databases():
    sources = '\n'.join(p.read_text(encoding='utf-8') for p in (ROOT / 'src/recorder').glob('*.py'))
    sources += (ROOT / 'record.py').read_text(encoding='utf-8')
    for name in ('scanner.db', 'intelligence.db', 'sendTransaction', 'swap/v2/execute', 'Keypair', 'private'):
        assert name not in sources


def test_curve_quote_and_progress_rules():
    std = L.curve(base64.b64decode(std_curve(22 * 10**9)['data'][0]))
    assert L.sol_quoted(std) and L.sol_quoted(std, 22 * 10**9 + 1_500_000)
    assert not L.sol_quoted(std, 1_500_000)  # lamports do not hold the reserve: another quote token
    assert L.sol_quoted(std, 23 * 10**9)  # stray lamports above the reserve still mean SOL
    route = [dict(amm=key(5), input=key(6), output=L.USDC), dict(amm=key(7), input=L.USDC, output=L.WSOL)]
    assert L.leg_quote_mint(route, key(5), key(6)) == L.USDC and L.leg_quote_mint(route, key(9), key(6)) is None
    odd = dict(virtual_token=282067781148420, virtual_sol=1172872982023492, real_token=2167781148420,
               real_sol=864550820226385)
    assert not L.sol_quoted(odd)
    # 20 SOL on the standard curve equals 429.2M tokens bought out; 19.9 SOL is below it.
    assert L.sold_for_sol(20) == 429_200_000_000_000
    below = L.curve(base64.b64decode(std_curve(int(19.9e9))['data'][0]))
    assert L.curve_progress(below) < L.sold_for_sol(20) <= L.curve_progress(std)


def test_old_database_is_extended_in_place(tmp_path):
    import sqlite3
    path = tmp_path / 'old.db'
    old = sqlite3.connect(path)
    old.executescript("""CREATE TABLE states(poll INTEGER NOT NULL, account INTEGER NOT NULL, a, b, c, d, flag INTEGER);
        INSERT INTO states VALUES(1,1,5,NULL,NULL,NULL,0);""")
    old.commit()
    old.close()
    with closing(connect(path)) as db:
        assert tuple(db.execute('SELECT a,e FROM states').fetchone()) == (5, None)
        assert 'error' in {r[1] for r in db.execute('PRAGMA table_info(quotes)')}




def test_open_tracks_keep_raw_pool_data_at_stop(store):
    cfg = fast_config()
    {c['name']: c for c in cfg['cohort']}['graduated'].update(seconds=60)
    ledger = Ledger(store, cfg['budget'])
    chain = Chain(ledger, cfg['model'])
    rec = Recorder(cfg, store, ledger, chain)
    grad, pool, tvault, qvault = key(1), key(2), key(3), key(4)
    raw = pool_bytes(grad, L.WSOL, tvault, qvault)
    chain.data[pool] = b64(raw, PUMP_SWAP)
    chain.data[tvault] = b64(token_bytes(grad, key(5), 2 * 10**14))
    chain.data[qvault] = b64(token_bytes(L.WSOL, key(5), 80 * 10**9))
    chain.data[grad] = b64(mint_bytes(), L.SPL_TOKEN)
    chain.pools[grad] = dict(vaults=[tvault, qvault])

    class Feed:
        async def run(self, stop):
            rec.on_events([dict(event_key='a', signature='a', slot=1, chain=None, protocol='Pump.fun', kind='MIGRATION',
                                mint=grad, pool=pool)], 1, rec.clock())
            await stop.wait()

    assert asyncio.run(rec.run(Feed(), duration=1)) == 'Duration reached', rec.trace
    end, info = store.db.execute('SELECT end_reason, info FROM tracks').fetchone()
    info = json.loads(info)
    assert end == 'RUN_STOPPED' and base64.b64decode(info['pool_data']) == raw
    assert info['pool_lamports'] == 2_000_000 and 'entry_quoted_at' in info


def test_failing_sell_quotes_back_off(store):
    from src.recorder.tracker import Track
    cfg = fast_config()
    ledger = Ledger(store, cfg['budget'])
    chain = Chain(ledger, cfg['model'])
    rec = Recorder(cfg, store, ledger, chain)
    cohort = {c['name']: c for c in cfg['cohort']}['graduated']
    t = Track(1, cohort, dict(mint=key(1), pool=key(2), protocol='Pump.fun', kind='MIGRATION'), rec.clock())
    t.position = 10**9
    answers = []

    async def order(source, target, amount):
        return answers.pop(0)

    chain.order = order
    normal = rec.path_interval(t)
    rejected = ({'status': 'HTTP 400', 'error': 'Failed to get quotes'}, 'HTTP 400')
    answers[:] = [rejected, rejected, ({'status': 'INVALID'}, 'OK'), rejected]
    for _ in range(4):
        asyncio.run(rec.path(t, rec.clock()))
    # A malformed answer neither counts as a rejection nor resets the run of rejections.
    assert t.sell_failures == 3 and rec.path_interval(t) == cfg['quotes']['failing_sell_seconds']
    answers[:] = [({'status': 'QUOTED', 'output_atomic': 5, 'route': ['Fake']}, 'OK')]
    asyncio.run(rec.path(t, rec.clock()))
    assert t.sell_failures == 0 and rec.path_interval(t) == normal


def test_pumpswap_virtual_reserve_field():
    from src.recorder.report import pool_virtual
    base = bytearray(287)
    assert L.pumpswap_virtual(bytes(211)) is None  # older layout
    base[245:261] = (17_524_600_000).to_bytes(16, 'little', signed=True)
    assert L.pumpswap_virtual(bytes(base)) == (0, 17_524_600_000)
    base[243] = 1
    base[245:261] = (-592_557).to_bytes(16, 'little', signed=True)
    assert L.pumpswap_virtual(bytes(base)) == (1, -592_557)
    track = {'info': json.dumps({'pool_data': base64.b64encode(bytes(base)).decode()})}
    assert pool_virtual(track) == (1, -592_557) and pool_virtual({'info': None}) is None


def test_new_fast_accounts_start_hot(store):
    from src.recorder.tracker import Track
    cfg = fast_config()
    cfg['recorder'].update(idle_after_seconds=30, fast_seconds=1, idle_seconds=5, screen_seconds=10)
    ledger = Ledger(store, cfg['budget'])
    rec = Recorder(cfg, store, ledger, Chain(ledger, cfg['model']))
    by = {c['name']: c for c in cfg['cohort']}
    now = rec.clock()
    t = Track(1, by['graduated'], dict(mint=key(1), pool=key(2), protocol='Pump.fun', kind='MIGRATION'), now)
    vault = rec.add(t, key(3), 'quote_vault', 'fast')
    assert rec.interval(vault, now + 1) == 1  # not the idle interval before the first change
    assert rec.interval(vault, now + 31) == 5
    screen = Track(2, by['curve_screen'], dict(mint=key(4), pool=key(5), protocol='Pump.fun', kind='TOKEN_CREATED'), now)
    store.execute("INSERT INTO tracks(id,run,cohort,method,mint,pool,protocol,kind,discovered,admitted,ends) "
                  "VALUES(2,1,'curve_screen','screen',?,?,'Pump.fun','TOKEN_CREATED',?,?,?)", (key(4), key(5), now, now, now + 60))
    curve = rec.add(screen, key(5), 'curve', 'screen')
    curve.next_due = now + 10
    rec.promote(screen, 25 * 10**9)
    assert screen.promoted, screen.info
    assert curve.cls == 'fast' and curve.next_due <= rec.grid(rec.clock()) and rec.interval(curve, rec.clock() + 1) == 1
