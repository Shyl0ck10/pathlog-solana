import time
from datetime import datetime
from decimal import Decimal, InvalidOperation

import httpx

from src.models import stamp, utcnow
from src.utils.http import Limiter, retry_after

USDC = 'EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v'
URL = 'https://api.jup.ag/swap/v2/order'


def atomic(value, decimals):
    units = Decimal(str(value)).scaleb(decimals)
    if not units.is_finite() or units != units.to_integral_value() or not 0 < units < 2**64:
        raise ValueError('Invalid atomic amount')
    return int(units)


def parse_order(data, source, target, amount, observed):
    if not isinstance(data, dict) or data.get('transaction') not in (None, ''):
        raise ValueError('Unexpected order response')
    if data.get('code') in ('NO_ROUTES_FOUND', 'COULD_NOT_FIND_ANY_ROUTE') or data.get('error') in ('No routes found', 'Could not find any route'):
        return {'status': 'NO_ROUTE', 'observed_at': observed}
    if data.get('inputMint') != source or data.get('outputMint') != target:
        raise ValueError('Unexpected quote mints')
    if data.get('swapMode') not in (None,'ExactIn'):
        raise ValueError('Unexpected quote swap mode')
    inputs = atomic(data['inAmount'], 0)
    if inputs != amount:
        raise ValueError('Unexpected quote amount')
    if str(data.get('outAmount')) == '0' and data.get('routePlan') == [] and not data.get('errorCode'):
        return {'status': 'NO_ROUTE', 'observed_at': observed}
    out = atomic(data['outAmount'], 0)
    minimum = int(data['otherAmountThreshold'])
    if not 0 <= minimum <= out or not isinstance(data.get('routePlan'), list) or not data['routePlan']:
        raise ValueError('Invalid quote route')
    if data.get('errorCode') or data.get('transaction')=='':
        return {'status':'QUOTE_RESTRICTED','observed_at':observed}
    impact = Decimal(str(data['priceImpact'])) if data.get('priceImpact') is not None else (
        Decimal(str(data['priceImpactPct']))*100 if data.get('priceImpactPct') is not None else None)
    if impact is not None and not impact.is_finite():
        raise ValueError('Invalid price impact')
    return {'status': 'QUOTED', 'input_atomic': inputs, 'output_atomic': out, 'minimum_atomic': minimum,
            'slippage_bps': data.get('slippageBps'), 'price_impact_percent': str(impact) if impact is not None else None,
            'router': data.get('router'), 'route': [step.get('swapInfo', {}).get('label') for step in data['routePlan']],
            'fees': {key: data[key] for key in ('feeBps','feeMint','platformFee','signatureFeeLamports',
                     'prioritizationFeeLamports','rentFeeLamports') if key in data},
            'observed_at': observed, 'expires_at': data.get('expireAt')}


def fresh(quote, seconds, now=None):
    now = now or utcnow()
    try:
        return (quote.get('status') == 'QUOTED' and
                0 <= (now-datetime.fromisoformat(quote['observed_at'])).total_seconds() <= seconds and
                (not quote.get('received_at') or datetime.fromisoformat(quote['observed_at']) <=
                 datetime.fromisoformat(quote['received_at']) <= now) and
                (not quote.get('expires_at') or now < datetime.fromisoformat(quote['expires_at'])))
    except (TypeError, ValueError, KeyError):
        return False


class Jupiter:
    def __init__(self, key, db, config, transport=None):
        self.key, self.db, self.config = key, db, config
        limit = min(60, int(config['jupiter_requests_per_minute']))
        self.limiter = Limiter(limit, limit)
        self.client = httpx.AsyncClient(transport=transport, timeout=10, follow_redirects=False)
        self.status = 'Ready' if key else 'Unavailable: no API key'

    async def quote(self, source, target, amount, *, slippage_bps=None):
        if not self.key:
            return {'status': 'NO_KEY'}
        await self.limiter.acquire('order')
        started = stamp()
        with self.db:
            row = self.db.execute('INSERT INTO jupiter_usage(requested_at,status) VALUES(?,?)', (started,'RESERVED')).lastrowid
        code = None
        try:
            response = await self.client.get(URL, params={'inputMint':source,'outputMint':target,'amount':str(amount),
                'slippageBps':self.config['slippage_bps'] if slippage_bps is None else slippage_bps}, headers={'x-api-key':self.key})
            code = response.status_code
            if code == 429:
                self.limiter.cooldown(max(1, retry_after(response.headers.get('Retry-After')),
                    retry_after(response.headers.get('x-ratelimit-reset'))-time.time()))
                result = {'status':'RATE_LIMIT'}
            elif code in (400,404,422):
                body = response.json()
                no_route = isinstance(body,dict) and (body.get('code') in ('NO_ROUTES_FOUND','COULD_NOT_FIND_ANY_ROUTE') or
                    body.get('error') in ('No routes found','Could not find any route'))
                result = {'status':'NO_ROUTE' if no_route else 'HTTP_ERROR'}
            elif code != 200:
                result = {'status':'AUTH_ERROR' if code in (401,403) else 'HTTP_ERROR'}
            else:
                result = parse_order(response.json(),source,target,amount,started)
        except httpx.RequestError:
            result = {'status':'CONNECTION_ERROR'}
        except (ValueError, KeyError, TypeError, AttributeError, InvalidOperation):
            result = {'status':'INVALID_RESPONSE'}
        if code is not None and result['status']!='QUOTED':
            result['http_status']=code
        result['requested_at']=started
        result['received_at']=stamp()
        result['usage_id']=row
        with self.db:
            self.db.execute('UPDATE jupiter_usage SET status=?,http_status=? WHERE id=?',(result['status'],code,row))
        self.status = result['status']
        return result

    async def round_trip(self, mint, decimals, amount=None):
        input_amount = atomic(self.config['amount_usdc'] if amount is None else amount,6)
        buy = await self.quote(USDC,mint,input_amount)
        sell = await self.quote(mint,USDC,buy['output_atomic']) if fresh(buy,self.config['quote_max_age_seconds']) else {'status':'SKIPPED'}
        result = {'buy':buy,'sell':sell,'amount_usdc':str(Decimal(input_amount).scaleb(-6))}
        if fresh(buy,self.config['quote_max_age_seconds']) and fresh(sell,self.config['quote_max_age_seconds']):
            result.update(token_amount=str(Decimal(buy['output_atomic']).scaleb(-decimals)),
                          estimated_cost_usdc=str(Decimal(input_amount-sell['output_atomic']).scaleb(-6)))
        return result
