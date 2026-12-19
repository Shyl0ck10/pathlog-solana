"""Credit ledger, pacing and allowlisted reads. Keys, URLs and error text are never stored."""
import asyncio
import math
import time

import httpx

from src.providers.jupiter import URL as ORDER_URL, USDC, parse_order
from src.risk.vaults import PUMP, PUMP_SWAP
from .layouts import WSOL
from .safety import QUOTE_CODES, protect_logs, safe_rpc_error, safe_status

RPC = 'https://mainnet.helius-rpc.com/'
PRICE_URL = 'https://api.jup.ag/price/v3'
# Published credit costs (helius.dev/docs/billing/credits, developers.jup.ag plans, Dec 2026).
COSTS = {'helius': dict(getMultipleAccounts=1, getTokenLargestAccounts=1, getPriorityFeeEstimate=1,
                        getSlot=1, parsed=1),
         'jupiter': dict(order=1, price=1)}


SAFE = set('abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789 _.,:;()/%+-')


def clean(value, limit):
    return ''.join(c for c in str(value) if c in SAFE)[:limit] if value is not None else None


def provider_error(body):
    """Never use arbitrary error text, even when returned in a code field."""
    if not isinstance(body, dict):
        return 'PROVIDER_ERROR'
    code = body.get('errorCode', body.get('code'))
    return code if isinstance(code, str) and code in QUOTE_CODES else 'PROVIDER_ERROR'


def steps(body):
    """Route legs with pool address and amounts, to compare a single pool against the reserve model."""
    out = []
    for leg in body.get('routePlan') or []:
        info = leg.get('swapInfo') or {}
        out.append(dict(label=clean(info.get('label'), 40), amm=clean(info.get('ammKey'), 44),
                        input=clean(info.get('inputMint'), 44), output=clean(info.get('outputMint'), 44),
                        in_amount=clean(info.get('inAmount'), 30), out_amount=clean(info.get('outAmount'), 30),
                        percent=leg.get('percent') if isinstance(leg.get('percent'), (int, float)) else None,
                        bps=leg.get('bps') if isinstance(leg.get('bps'), (int, float)) else None))
    return out


class BudgetStop(Exception):
    pass


class Pace:
    """Evenly spaced requests; a 429 pushes the next slot out."""
    def __init__(self, rps, clock=time.monotonic):
        self.gap, self.next, self.clock = 1 / rps, 0.0, clock

    async def wait(self):
        now = self.clock()
        start = max(now, self.next)
        self.next = start + self.gap
        if start > now:
            await asyncio.sleep(start - now)

    def cool(self, seconds):
        self.next = max(self.next, self.clock() + seconds)


class Ledger:
    def __init__(self, store, budget, clock=time.time):
        self.store, self.cfg, self.clock = store, budget, clock
        self.caps = {'helius': budget['helius_day_credits'], 'jupiter': budget['jupiter_day_credits']}
        self.pace = {'helius': Pace(budget['helius_rps']), 'jupiter': Pace(budget['jupiter_rps'])}
        # Rolling 24 hours across earlier runs in the same database.
        since = int((clock() - 86400) // 60)
        self.window = {k: [] for k in self.caps}
        for row in store.execute('SELECT minute,provider,sum(credits) FROM usage WHERE minute>=? GROUP BY 1,2',
                                 (since,)):
            if row[1] in self.window:
                # The last call may have occurred just before the end of its bucket.
                self.window[row[1]].append(((row[0] + 1) * 60, row[2]))

    def used(self, provider):
        cutoff = self.clock() - 86400
        rows = self.window[provider] = [r for r in self.window[provider] if r[0] >= cutoff]
        return sum(r[1] for r in rows)

    def share(self, provider):
        return self.used(provider) / self.caps[provider]

    def soft(self):
        """New tokens are admitted only below the soft share of both daily caps."""
        return all(self.share(p) * 100 < self.cfg['soft_percent'] for p in self.caps)

    def charge(self, provider, method, status, count=1):
        credits = COSTS[provider][method] * count
        if self.used(provider) + credits > self.caps[provider]:
            raise BudgetStop(f'{provider} daily credit cap')
        now = self.clock()
        self.window[provider].append((now, credits))
        self.store.usage(provider, method, status, credits, count, at=now)


class Providers:
    def __init__(self, ledger, helius_key, jupiter_key, transport=None):
        protect_logs()
        self.ledger, self.h, self.j = ledger, helius_key, jupiter_key
        self.http = httpx.AsyncClient(timeout=6, trust_env=False, follow_redirects=False, transport=transport)

    async def close(self):
        await self.http.aclose()

    async def _send(self, provider, method, url, **kw):
        """Returns (status, payload). A request is charged before it is sent, failures included."""
        await self.ledger.pace[provider].wait()
        self.ledger.charge(provider, method, 'SENT')
        try:
            resp = await self.http.request('POST' if 'json' in kw else 'GET', url, **kw)
        except httpx.HTTPError as exc:
            status = safe_status(type(exc).__name__)
            self.ledger.store.usage(provider, method, status, 0)
            return status, None
        if resp.status_code == 429:
            retry = resp.headers.get('retry-after', '')
            self.ledger.pace[provider].cool(int(retry) if retry.isdigit() else 10)
        if resp.status_code != 200:
            self.ledger.store.usage(provider, method, f'HTTP {resp.status_code}', 0)
            try:
                return f'HTTP {resp.status_code}', resp.json()
            except ValueError:
                return f'HTTP {resp.status_code}', None
        try:
            return 'OK', resp.json()
        except ValueError:
            return 'INVALID', None

    async def rpc(self, method, params):
        status, body = await self._send('helius', method, RPC, params={'api-key': self.h},
                                        json=dict(jsonrpc='2.0', id=1, method=method, params=params))
        if status != 'OK':
            return status, None
        if isinstance(body, dict) and 'error' in body:
            return safe_rpc_error(body['error']), None
        if not isinstance(body, dict) or body.get('result') is None:
            return 'RPC_ERROR', None
        return 'OK', body['result']

    async def accounts(self, addresses):
        """(status, slot, values) for one batch; values align with addresses."""
        status, result = await self.rpc('getMultipleAccounts',
                                        [addresses, {'encoding': 'base64', 'commitment': 'confirmed'}])
        if status != 'OK':
            return status, None, None
        try:
            slot, values = result['context']['slot'], result['value']
        except (KeyError, TypeError):
            return 'INVALID', None, None
        if type(slot) is not int or not isinstance(values, list) or len(values) != len(addresses):
            return 'INVALID', None, None
        return 'OK', slot, values

    async def largest(self, mint):
        status, result = await self.rpc('getTokenLargestAccounts', [mint, {'commitment': 'confirmed'}])
        if status != 'OK':
            return status, []
        try:
            return 'OK', [(r['address'], int(r['amount'])) for r in result['value']]
        except (KeyError, TypeError, ValueError):
            return 'INVALID', []

    async def priority_fees(self):
        status, result = await self.rpc('getPriorityFeeEstimate', [{'accountKeys': [PUMP, PUMP_SWAP],
                                                                  'options': {'includeAllPriorityFeeLevels': True}}])
        if status != 'OK':
            return status, None
        levels = result.get('priorityFeeLevels') if isinstance(result, dict) else None
        if not isinstance(levels, dict):
            return 'INVALID', None
        clean_levels = {k: levels[k] for k in ('min', 'low', 'medium', 'high', 'veryHigh', 'unsafeMax')
                        if type(levels.get(k)) in (float, int) and 0 <= levels[k] < 2**64}
        return ('OK', {'priorityFeeLevels': clean_levels}) if clean_levels else ('INVALID', None)

    async def order(self, source, target, amount):
        observed = time.time()
        status, body = await self._send('jupiter', 'order', ORDER_URL, headers={'x-api-key': self.j},
            params=dict(inputMint=source, outputMint=target, amount=str(amount)))
        if status != 'OK':
            error = provider_error(body)
            no_route = isinstance(body, dict) and (
                body.get('code') in ('NO_ROUTES_FOUND', 'COULD_NOT_FIND_ANY_ROUTE')
                or body.get('error') in ('No routes found', 'Could not find any route'))
            return {'status': 'NO_ROUTE' if status.startswith('HTTP 4') and no_route else status, 'error': error}, status
        try:
            from datetime import datetime, timezone
            quote = parse_order(body, source, target, amount,
                                datetime.fromtimestamp(observed, timezone.utc).isoformat())
            if quote['status'] == 'QUOTED':
                quote['steps'] = steps(body)
        except (ValueError, KeyError, TypeError, ArithmeticError, AttributeError):
            return {'status': 'INVALID', 'error': provider_error(body)}, status
        return quote, status

    async def sol_price(self):
        status, body = await self._send('jupiter', 'price', PRICE_URL, params={'ids': WSOL},
                                        headers={'x-api-key': self.j})
        try:
            item = body[WSOL]
            value = float(item['usdPrice'])
            if status == 'OK' and math.isfinite(value) and value > 0:
                slot = item.get('blockId')
                return 'OK', value, slot if type(slot) is int else None
        except (KeyError, TypeError, ValueError):
            pass
        return status if status != 'OK' else 'INVALID', None, None


USDC_MINT = USDC
