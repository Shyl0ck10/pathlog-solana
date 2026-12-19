"""Admission, account polling and quote scheduling for the path recorder.

Design rules:
- The universe is defined by discovery events and hash sampling, never by price outcomes.
- Decoded decisions are stored. A missed-late row counts an active, overdue path job only.
- Account state is stored on change; each poll stores the accounts it confirmed and its slot.
"""
import asyncio
import base64
import heapq
import itertools
import json
import math
import time

from src.risk.vaults import CPMM, PUMP_SWAP
from . import layouts as L
from .providers import BudgetStop, USDC_MINT
from .store import members
from .safety import public_cohort, safe_status

POOL_PROGRAMS = {'PumpSwap': PUMP_SWAP, 'Raydium CPMM': CPMM, 'Pump.fun': PUMP_SWAP}
CLASS_ORDER = {'once': 0, 'fast': 1, 'slow': 2, 'screen': 3}


class Account:
    __slots__ = ('id', 'address', 'role', 'cls', 'track', 'last', 'hot_until', 'next_due', 'busy', 'tries',
                 'expect_mint', 'owner_known')

    def __init__(self, id, address, role, cls, track, now, expect_mint=None):
        self.id, self.address, self.role, self.cls, self.track = id, address, role, cls, track
        self.last, self.hot_until, self.next_due = None, now, now
        self.busy, self.tries, self.expect_mint, self.owner_known = False, 0, expect_mint, False


class Track:
    def __init__(self, id, cohort, event, now):
        self.id, self.cohort, self.method = id, cohort, cohort['method']
        self.mint, self.pool, self.protocol, self.kind = event['mint'], event['pool'], event['protocol'], event['kind']
        self.admitted = now
        self.ends = now + cohort['seconds']
        self.promoted = None
        self.creator = event.get('creator')
        self.token_program = self.decimals = self.quote_mint = None
        self.position = None
        self.entry_tries = 0
        self.sell_failures = 0  # consecutive rejected path/calibration sells
        self.accounts = {}
        self.info = {}
        self.active = True

    @property
    def screening(self):
        return self.method == 'screen' and self.promoted is None


class Recorder:
    def __init__(self, cfg, store, ledger, providers, clock=time.time):
        self.cfg, self.store, self.ledger, self.p, self.clock = cfg, store, ledger, providers, clock
        self.r, self.q = cfg['recorder'], cfg['quotes']
        self.tracks = {}
        self.by_key = {}
        self.accounts = {}
        self.creators = {}
        self.jobs, self.seq = [], itertools.count()
        self.polls_inflight = 0
        self.stop = asyncio.Event()
        self.reason = None
        self.tasks = set()
        self.max_slot = 0
        self.trace = None

    # ---------- admission ----------
    def counts(self, cohort):
        live = [t for t in self.tracks.values() if t.cohort['name'] == cohort['name']]
        if cohort['method'] == 'screen':
            return sum(t.screening for t in live), sum(not t.screening for t in live)
        return len(live), 0

    def tracked(self):
        return sum(1 for t in self.tracks.values() if not t.screening)

    def decide(self, event):
        if (event['mint'], event['pool']) in self.by_key:
            return 'ALREADY_TRACKED', None
        sampled_out = None
        for c in self.cfg['cohort']:
            if event['kind'] not in c['kinds'] or event['protocol'] not in c['protocols']:
                continue
            if not L.sample(self.r['sample_seed'], c['name'], event['mint'], c['sample']):
                sampled_out = c['name']
                continue
            if not self.ledger.soft():
                return 'BUDGET', c['name']
            screening, _ = self.counts(c)
            if c['method'] == 'screen':
                if screening >= c['max']:
                    return 'CAPACITY', c['name']
            elif self.counts(c)[0] >= c['max'] or self.tracked() >= self.r['max_tracks']:
                return 'CAPACITY', c['name']
            return 'ADMITTED', c
        return ('NOT_SAMPLED', sampled_out) if sampled_out else ('NO_COHORT', None)

    def on_events(self, events, slot, received):
        self.max_slot = max(self.max_slot, slot)
        decided = False
        for e in events:
            if e['kind'] == 'TOKEN_CREATED' and e.get('creator'):
                self.creators[e['mint']] = e['creator']
                if len(self.creators) > 300_000:
                    self.creators.pop(next(iter(self.creators)))
            if decided:
                decision, cohort = 'SAME_TRANSACTION', None
            else:
                decision, cohort = self.decide(e)
                decided = decision != 'NO_COHORT'
            track = self.admit(e, cohort, received) if decision == 'ADMITTED' else None
            self.store.execute("""INSERT INTO discoveries(run,received,slot,chain,signature,kind,protocol,mint,pool,
                creator,decision,cohort,track,quote_mint) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (self.store.run, received, e['slot'], e.get('chain'), e['signature'], e['kind'], e['protocol'],
                 e['mint'], e['pool'], e.get('creator'), decision,
                 public_cohort(cohort['name'] if isinstance(cohort, dict) else cohort), track.id if track else None,
                 e.get('quote_mint')))

    def admit(self, e, c, received):
        now = self.clock()
        creator = e.get('creator') or self.creators.get(e['mint'])
        row = self.store.execute("""INSERT INTO tracks(run,cohort,method,mint,pool,protocol,kind,discovered,
            discovered_slot,chain,admitted,ends,creator) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (self.store.run, public_cohort(c['name']), c['method'], e['mint'], e['pool'], e['protocol'], e['kind'], received,
             e['slot'], e.get('chain'), now, now + c['seconds'], creator)).lastrowid
        t = Track(row, c, e, now)
        t.creator = creator
        if t.kind == 'TOKEN_CREATED' and e.get('quote_mint'):
            t.quote_mint = e['quote_mint']
            self.store.execute('UPDATE tracks SET quote_mint=? WHERE id=?', (t.quote_mint, row))
        self.tracks[row] = t
        self.by_key[(t.mint, t.pool)] = row
        if t.method == 'screen':
            self.add(t, t.pool, 'curve', 'screen')
            return t
        if t.method == 'reserves':
            if t.kind == 'TOKEN_CREATED':
                self.add(t, t.pool, 'curve', 'fast')
            else:
                self.add(t, t.pool, 'pool', 'once')
                if t.protocol == 'Pump.fun' and not t.creator:
                    self.add(t, L.curve_address(t.mint), 'curve_info', 'once')
            self.add(t, t.mint, 'mint', 'once')
        # Jupiter rejects most quotes in the first second after a token is created.
        delay = self.q['new_token_delay_seconds'] if t.kind == 'TOKEN_CREATED' else 0
        self.schedule(now + delay, 0, 'entry', t)
        return t

    def add(self, t, address, role, cls, expect_mint=None):
        if address in t.accounts:
            return t.accounts[address]
        now = self.clock()
        row = self.store.execute('INSERT INTO accounts(track,address,role,class,added) VALUES(?,?,?,?,?)',
                                 (t.id, address, role, cls, now)).lastrowid
        a = Account(row, address, role, cls, t, self.grid(now), expect_mint)
        if cls == 'fast':  # a new pool is busiest at its start: poll fast until it has been quiet a while
            a.hot_until = now + self.r['idle_after_seconds']
        t.accounts[address] = a
        self.accounts[row] = a
        return a

    def retire(self, a):
        self.accounts.pop(a.id, None)
        self.store.execute('UPDATE accounts SET removed=? WHERE id=?', (self.clock(), a.id))

    def end(self, t, reason):
        if not t.active:
            return
        t.active = False
        for a in t.accounts.values():
            if a.id in self.accounts:
                self.retire(a)
        self.tracks.pop(t.id, None)
        self.by_key.pop((t.mint, t.pool), None)
        self.store.execute('UPDATE tracks SET ended=?, end_reason=?, info=? WHERE id=?',
                           (self.clock(), reason, json.dumps(t.info, sort_keys=True), t.id))

    def promote(self, t, real_sol):
        c = t.cohort
        t.info.setdefault('trigger_at', self.clock())
        t.info.setdefault('trigger_real_sol', real_sol)
        _, promoted = self.counts(c)
        if promoted >= c['max_promoted'] or self.tracked() >= self.r['max_tracks'] or not self.ledger.soft():
            t.info['promotion_deferred'] = t.info.get('promotion_deferred', 0) + 1
            if t.info['promotion_deferred'] == 1:  # visible to the report and dashboard while the track is open
                self.store.execute('UPDATE tracks SET info=? WHERE id=?', (json.dumps(t.info, sort_keys=True), t.id))
            return
        now = self.clock()
        t.promoted, t.ends = now, now + c['promoted_seconds']
        curve = t.accounts[t.pool]
        curve.cls = 'fast'
        curve.hot_until, curve.next_due = now + self.r['idle_after_seconds'], min(curve.next_due, self.grid(now))
        self.store.execute("UPDATE accounts SET class='fast' WHERE id=?", (curve.id,))
        self.store.execute('UPDATE tracks SET promoted=?, ends=? WHERE id=?', (now, t.ends, t.id))
        self.add(t, t.mint, 'mint', 'once')
        self.schedule(now, 0, 'entry', t)

    # ---------- account polling ----------
    def interval(self, a, now):
        if a.cls == 'fast':
            return self.r['fast_seconds'] if now < a.hot_until else self.r['idle_seconds']
        return self.r['slow_seconds'] if a.cls == 'slow' else self.r['screen_seconds']

    def grid(self, t):
        # All schedules share one grid so due accounts are fetched together.
        step = self.r['fast_seconds']
        return math.ceil(t / step - 1e-6) * step

    def due(self, now):
        free = [a for a in self.accounts.values() if not a.busy]
        ready = sorted((a for a in free if a.next_due <= now), key=lambda a: (CLASS_ORDER[a.cls], a.next_due))
        if not ready:
            return []
        size = self.r['batch_size']
        # Spare room in the last batch is filled with the accounts due soonest: same credit, fresher data.
        spare = -len(ready) % size
        if spare:
            early = sorted((a for a in free if a.next_due > now), key=lambda a: a.next_due)[:spare]
            ready += early
        return [ready[i:i+size] for i in range(0, len(ready), size)]

    async def poller(self):
        while not self.stop.is_set():
            now = self.clock()
            for chunk in self.due(now):
                if self.polls_inflight >= self.r['max_parallel_polls']:
                    break
                for a in chunk:
                    a.busy = True
                self.polls_inflight += 1
                self.spawn(self.poll(chunk))
            await asyncio.sleep(self.r['tick_seconds'])

    async def poll(self, chunk):
        due = min(a.next_due for a in chunk)
        requested = self.clock()
        try:
            status, slot, values = await self.p.accounts([a.address for a in chunk])
        finally:
            self.polls_inflight -= 1
            for a in chunk:
                a.busy = False
        received = self.clock()
        ok = status == 'OK'
        poll = self.store.execute('INSERT INTO polls(run,due,requested,received,slot,status,members) VALUES(?,?,?,?,?,?,?)',
            (self.store.run, due, requested, received, slot, status, members([a.id for a in chunk] if ok else []))).lastrowid
        for i, a in enumerate(chunk):
            if a.id not in self.accounts:
                continue  # track ended while the request was in flight
            if not ok:
                a.tries += 1
                a.next_due = self.grid(received + self.r['fast_seconds'] / 2)
                if a.cls == 'once' and a.tries >= 5:
                    a.track.info.setdefault('unresolved', []).append(a.role)
                    self.retire(a)
                continue
            self.max_slot = max(self.max_slot, slot)
            self.observe(a, values[i], poll, received)
            if a.id in self.accounts:
                if a.cls == 'once':
                    self.retire(a)
                else:
                    a.next_due = self.grid(received + self.interval(a, received) - self.r['fast_seconds'] / 2)

    def record(self, a, poll, vals, now):
        if vals != a.last:
            self.store.execute('INSERT INTO states(poll,account,a,b,c,d,flag,e) VALUES(?,?,?,?,?,?,?,?)', (poll, a.id, *vals))
            if a.last is not None:
                a.hot_until = now + self.r['idle_after_seconds']
            a.last = vals

    def observe(self, a, value, poll, now):
        t = a.track
        try:
            data = L.raw(value)
        except ValueError:
            data = b''
        if data is None:
            if a.cls == 'once':
                t.info.setdefault('missing', []).append(a.role)
            else:
                self.record(a, poll, (None, None, None, None, -1, None), now)
            return
        try:
            if a.role == 'curve':
                c = L.curve(data)
                lamports = value.get('lamports')
                self.record(a, poll, (L.store_int(c['virtual_token']), L.store_int(c['virtual_sol']),
                                      L.store_int(c['real_token']), L.store_int(c['real_sol']), int(c['complete']),
                                      lamports if type(lamports) is int else None), now)
                if not t.creator and c['creator']:
                    self.set_creator(t, c['creator'])
                if c['complete']:
                    self.end(t, 'CURVE_COMPLETE')
                elif t.screening and L.curve_progress(c) >= L.sold_for_sol(t.cohort['promote_sol']):
                    # Token-side progress: the same rule for SOL- and non-SOL-quoted curves.
                    self.promote(t, c['real_sol'])
            elif a.role in ('token_vault', 'quote_vault', 'creator_ata', 'holder'):
                acc = L.token_account(data)
                if a.expect_mint and acc['mint'] != a.expect_mint:
                    raise ValueError('Vault mint mismatch')
                if not a.owner_known:
                    a.owner_known = True
                    self.store.execute('UPDATE accounts SET owner=? WHERE id=?', (acc['owner'], a.id))
                self.record(a, poll, (L.store_int(acc['amount']), None, None, None, 0, None), now)
            elif a.role == 'mint':
                m = L.mint_account(data, value.get('owner'))
                t.decimals, t.token_program = m['decimals'], m['program']
                t.info.update(mint_authority=m['mint_authority'], freeze_authority=m['freeze_authority'],
                              supply=str(m['supply']))
                self.record(a, poll, (L.store_int(m['supply']), m['decimals'], int(m['mint_authority']),
                                      int(m['freeze_authority']), 0, None), now)
                self.store.execute('UPDATE tracks SET decimals=?, token_program=? WHERE id=?',
                                   (t.decimals, t.token_program, t.id))
                if t.creator:
                    self.set_creator(t, t.creator)
            elif a.role == 'pool':
                program = value.get('owner')
                if program not in L.POOL_LAYOUTS:
                    raise ValueError('Unsupported pool program')
                p = L.pool(data, program, t.mint)
                t.quote_mint = p['quote_mint']
                # Raw pool account, read once at admission at no extra cost: graduated PumpSwap pools price
                # with more quote reserve than their vault holds; the field can be decoded offline.
                t.info['pool_data'] = base64.b64encode(data).decode()
                t.info['pool_lamports'] = value.get('lamports') if type(value.get('lamports')) is int else None
                self.store.execute('UPDATE tracks SET info=? WHERE id=?', (json.dumps(t.info, sort_keys=True), t.id))
                self.store.execute('UPDATE tracks SET quote_mint=? WHERE id=?', (t.quote_mint, t.id))
                self.add(t, p['token_vault'], 'token_vault', 'fast', t.mint)
                self.add(t, p['quote_vault'], 'quote_vault', 'fast', p['quote_mint'])
                if self.r['holders']:
                    self.spawn(self.holders(t, {p['token_vault']}))
            elif a.role == 'curve_info':
                c = L.curve(data)
                if c['creator']:
                    self.set_creator(t, c['creator'])
        except (ValueError, KeyError, TypeError, IndexError) as exc:
            t.info.setdefault('decode_errors', {}).setdefault(a.role, type(exc).__name__)
            if a.cls == 'once' or a.role in ('token_vault', 'quote_vault', 'curve'):
                self.end(t, 'DECODE_FAILED')

    def set_creator(self, t, creator):
        if t.creator != creator:
            t.creator = creator
            self.store.execute('UPDATE tracks SET creator=? WHERE id=?', (creator, t.id))
        if t.token_program and t.active:
            self.add(t, L.ata(creator, t.mint, t.token_program), 'creator_ata', 'slow', t.mint)

    async def holders(self, t, exclude):
        status, rows = await self.p.largest(t.mint)
        if not t.active:
            return
        t.info['holders_status'] = status
        picked = [(addr, amt) for addr, amt in rows if addr not in exclude][:self.r['holders']]
        t.info['holders_at_admission'] = [[addr, str(amt)] for addr, amt in picked]
        for addr, _ in picked:
            self.add(t, addr, 'holder', 'slow', t.mint)

    # ---------- quotes ----------
    def schedule(self, due, priority, kind, t):
        heapq.heappush(self.jobs, (due, priority, next(self.seq), kind, t))

    def quote_row(self, t, kind, size, due, requested, quote, http, source, target, amount):
        self.store.execute("""INSERT INTO quotes(track,kind,size_usdc,due,requested,received,status,input_mint,
            output_mint,in_atomic,out_atomic,impact,route,fees,http,error) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (t.id, kind, size, due, requested, self.clock(), safe_status(quote['status']), source, target, str(amount),
             str(quote['output_atomic']) if quote.get('output_atomic') is not None else None,
             quote.get('price_impact_percent'),
             json.dumps(quote.get('steps') or quote.get('route')) if quote.get('steps') or quote.get('route') else None,
             json.dumps(quote.get('fees'), sort_keys=True) if quote.get('fees') else None,
             None if http == 'OK' else safe_status(http),
             safe_status(quote['error']) if quote.get('error') else None))

    def missed(self, t, kind, due, reason):
        self.store.execute('INSERT INTO quotes(track,kind,due,status) VALUES(?,?,?,?)', (t.id, kind, due, reason))

    async def entry(self, t, due):
        position_ok = False
        for size in self.q['entry_sizes_usdc']:
            amount = int(round(size * 1e6))
            requested = self.clock()
            buy, http = await self.p.order(USDC_MINT, t.mint, amount)
            self.quote_row(t, 'ENTRY_BUY', size, due, requested, buy, http, USDC_MINT, t.mint, amount)
            if buy['status'] != 'QUOTED':
                break  # remaining sizes are untested for this attempt
            if size == self.q['position_usdc']:
                t.position, position_ok = buy['output_atomic'], True
                self.store.execute('UPDATE tracks SET position_atomic=? WHERE id=?', (str(t.position), t.id))
            requested = self.clock()
            sell, http = await self.p.order(t.mint, USDC_MINT, buy['output_atomic'])
            self.quote_row(t, 'ENTRY_SELL', size, due, requested, sell, http, t.mint, USDC_MINT, buy['output_atomic'])
        now = self.clock()
        if position_ok:
            t.info['entry_quoted_at'] = now
            self.schedule(now + self.path_interval(t), 1 if t.method == 'quotes' else 2, 'path', t)
        elif t.entry_tries < self.q['entry_retries']:
            t.entry_tries += 1
            self.schedule(now + self.q['entry_retry_seconds'], 0, 'entry', t)
        elif t.method == 'quotes':
            self.end(t, 'NO_ROUTE')
        else:
            t.info['entry_unquoted'] = True

    def path_interval(self, t):
        if t.sell_failures >= self.q['failing_sell_after']:
            return self.q['failing_sell_seconds']
        if t.method == 'quotes':
            return self.q['path_seconds']
        return t.cohort.get('calibration_seconds', self.q['calibration_seconds'])

    async def path(self, t, due):
        kind = 'PATH_SELL' if t.method == 'quotes' else 'CAL_SELL'
        requested = self.clock()
        quote, http = await self.p.order(t.mint, USDC_MINT, t.position)
        self.quote_row(t, kind, self.q['position_usdc'], due, requested, quote, http, t.mint, USDC_MINT, t.position)
        # Rejections are almost always drained pools that never recover; keep a sparse probe instead.
        t.sell_failures = 0 if quote['status'] == 'QUOTED' else t.sell_failures + (
            quote['status'] == 'NO_ROUTE' or quote['status'].startswith('HTTP 4'))

    async def quoter(self):
        while not self.stop.is_set():
            now = self.clock()
            if not self.jobs or self.jobs[0][0] > now:
                await asyncio.sleep(self.r['tick_seconds'])
                continue
            due, priority, _, kind, t = heapq.heappop(self.jobs)
            if not t.active:
                continue
            if kind == 'path':
                interval = self.path_interval(t)
                if due + interval < t.ends:
                    self.schedule(due + interval, priority, 'path', t)
                if now - due > self.q['late_seconds']:
                    self.missed(t, 'PATH_SELL' if t.method == 'quotes' else 'CAL_SELL', due, 'MISSED_LATE')
                    continue
                await self.path(t, due)
            else:
                await self.entry(t, due)

    # ---------- references ----------
    async def references(self):
        next_sol = next_fee = 0
        while not self.stop.is_set():
            now = self.clock()
            if now >= next_sol:
                next_sol = now + self.r['sol_price_seconds']
                status, price, block = await self.p.sol_price()
                self.store.execute('INSERT INTO references_(run,at,kind,status,value,slot) VALUES(?,?,?,?,?,?)',
                                   (self.store.run, self.clock(), 'SOL_USD', status, price, block))
            if now >= next_fee:
                next_fee = now + self.r['priority_fee_seconds']
                status, result = await self.p.priority_fees()
                self.store.execute('INSERT INTO references_(run,at,kind,status,slot,payload) VALUES(?,?,?,?,?,?)',
                                   (self.store.run, self.clock(), 'PRIORITY_FEE', status, self.max_slot or None,
                                    json.dumps(result, sort_keys=True) if result else None))
            await asyncio.sleep(1)

    # ---------- lifecycle ----------
    async def housekeeping(self):
        while not self.stop.is_set():
            now = self.clock()
            for t in list(self.tracks.values()):
                if t.ends <= now:
                    self.end(t, 'SCREEN_EXPIRED' if t.screening else 'COMPLETE')
            self.store.flush()
            await asyncio.sleep(.5)

    def spawn(self, coro):
        task = asyncio.create_task(self.guard(coro))
        self.tasks.add(task)
        def finished(done):
            self.tasks.discard(done)
            if done.cancelled():
                # Cancelling before guard() starts leaves the wrapped coroutine unawaited.
                coro.close()
        task.add_done_callback(finished)
        return task

    async def guard(self, coro):
        try:
            await coro
        except BudgetStop as exc:
            self.halt(str(exc))
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            # Kept in memory for tests and debugging only; provider errors can contain request URLs.
            import traceback
            self.trace = traceback.format_exc()
            self.halt('Internal error: ' + type(exc).__name__)

    def halt(self, reason):
        if not self.stop.is_set():
            self.reason = reason
            self.stop.set()

    async def run(self, discovery, duration=None):
        workers = [self.spawn(self.poller()), self.spawn(self.housekeeping()), self.spawn(self.references()),
                   self.spawn(discovery.run(self.stop))]
        workers += [self.spawn(self.quoter()) for _ in range(3)]
        try:
            await asyncio.wait_for(self.stop.wait(), duration)
        except asyncio.TimeoutError:
            self.reason = 'Duration reached'
        except asyncio.CancelledError:
            self.reason = 'Operator stop'
        finally:
            self.stop.set()
            for task in list(self.tasks):
                task.cancel()
            await asyncio.gather(*list(self.tasks), return_exceptions=True)
            for t in self.tracks.values():  # tracks still open keep what was learned about them
                self.store.execute('UPDATE tracks SET info=? WHERE id=?', (json.dumps(t.info, sort_keys=True), t.id))
            self.store.finish(self.reason or 'Operator stop')
        return self.reason
