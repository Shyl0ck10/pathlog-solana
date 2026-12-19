"""Creation and migration discovery over the existing parsed transaction stream.

Reuses the observer's subscription filter and decoder. A disconnect is recorded as a gap
with the last and next observed slots; events inside a gap are not reconstructed.
"""
import asyncio
import json
import time

import websockets

from src.realtime.events import decode, subscription
from .providers import BudgetStop
from .safety import protect_logs

WSS = 'wss://beta.helius-rpc.com/'
PRIORITY = {'MIGRATION': 0, 'POOL_CREATED': 1, 'CURVE_CREATED': 2, 'TOKEN_CREATED': 3}


def parse(msg, subscription_id):
    """Decoded events of one notification, migration first. None for an unrelated message."""
    if msg.get('method') != 'parsedTransactionNotification':
        return None
    params = msg['params']
    if params['subscription'] != subscription_id:
        raise ValueError('Unknown subscription')
    value = params['result']['value']
    slot = value['transaction']['slot']
    if type(slot) is not int or slot != params['result']['context']['slot']:
        raise ValueError('Slot mismatch')
    events = [e for e in decode(value) if e['kind'] in PRIORITY]
    return slot, sorted(events, key=lambda e: PRIORITY[e['kind']])


class Discovery:
    def __init__(self, store, ledger, key, on_events, stall_seconds, connect=None):
        protect_logs()
        self.store, self.ledger, self.key = store, ledger, key
        self.on_events, self.stall = on_events, stall_seconds
        self.connect = connect or (lambda: websockets.connect(
            WSS, open_timeout=8, additional_headers={'x-api-key': key}, proxy=None, close_timeout=2,
            ping_interval=15, ping_timeout=10, max_size=4 * 1024 * 1024, max_queue=256))
        self.slot, self.slot_at = None, None
        self.gap = None
        self.messages = 0
        self.connected = False

    def open_gap(self, detail):
        if self.gap is None:
            self.gap = self.store.execute('INSERT INTO gaps(run,kind,start,start_slot,detail) VALUES(?,?,?,?,?)',
                (self.store.run, 'DISCOVERY', self.slot_at or time.time(), self.slot, detail)).lastrowid

    def close_gap(self, slot):
        if self.gap is not None:
            self.store.execute('UPDATE gaps SET end=?, end_slot=? WHERE id=?', (time.time(), slot, self.gap))
            self.gap = None

    async def session(self):
        async with self.connect() as ws:
            await ws.send(json.dumps(dict(jsonrpc='2.0', id=1, method='parsedTransactionSubscribe',
                                          params=[subscription()])))
            ack = json.loads(await asyncio.wait_for(ws.recv(), 8))
            if ack.get('id') != 1 or type(ack.get('result')) is not int:
                raise ConnectionError('Subscription rejected')
            sub = ack['result']
            self.connected = True
            self.store.connection('CONNECTED', self.slot)
            first = True
            while True:
                raw = await asyncio.wait_for(ws.recv(), self.stall)
                received = time.time()
                msg = json.loads(raw)
                if msg.get('method') == 'parsedTransactionNotification':
                    self.ledger.charge('helius', 'parsed', 'DELIVERED')
                    self.messages += 1
                try:
                    parsed = parse(msg, sub)
                except (KeyError, TypeError, ValueError, AttributeError, OverflowError):
                    self.store.connection('UNPARSED', self.slot)
                    continue
                if parsed is None:
                    continue
                slot, events = parsed
                if first:
                    # The gap ends at the first slot delivered by the new subscription.
                    self.close_gap(slot)
                    first = False
                self.slot, self.slot_at = max(self.slot or 0, slot), received
                if events:
                    self.on_events(events, slot, received)

    async def run(self, stop):
        attempt = 0
        self.open_gap('Not yet connected')
        while not stop.is_set():
            before = self.messages
            try:
                self.store.connection('CONNECTING', self.slot)
                await self.session()
            except BudgetStop:
                raise
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # recorded by type only; never the provider text
                self.store.connection('DISCONNECTED', self.slot, type(exc).__name__)
            finally:
                if self.connected:
                    self.connected = False
                    if not stop.is_set():  # a planned stop is the end of the run, not a gap
                        self.open_gap('Disconnected')
            attempt = 1 if self.messages > before else attempt + 1
            delay = min(30, 2 ** min(attempt, 5))
            try:
                await asyncio.wait_for(stop.wait(), delay)
            except asyncio.TimeoutError:
                pass
