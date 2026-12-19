"""Bounded HTTP requests with per-provider and per-endpoint rolling budgets."""
import asyncio
from collections import defaultdict, deque
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
import logging
import time
import httpx
from src.models import stamp, number

log = logging.getLogger(__name__)


class ApiError(Exception):
    pass


class Limiter:
    def __init__(self, provider_limit, endpoint_limit, clock=time.monotonic, sleep=asyncio.sleep):
        self.provider_limit, self.endpoint_limit = provider_limit, endpoint_limit
        self.provider = deque()
        self.endpoints = defaultdict(deque)
        self.lock = asyncio.Lock()
        self.clock, self.sleep = clock, sleep
        self.cooldown_until = 0.0

    def cooldown(self, seconds):
        self.cooldown_until = max(self.cooldown_until, self.clock() + seconds)

    async def acquire(self, endpoint):
        async with self.lock:
            while True:
                now = self.clock()
                windows = ((self.provider, self.provider_limit),
                           (self.endpoints[endpoint], self.endpoint_limit))
                for queue, _ in windows:
                    while queue and queue[0] <= now - 60:
                        queue.popleft()
                waits = [max(0, self.cooldown_until - now)]
                waits.extend(queue[0] + 60 - now for queue, limit in windows if len(queue) >= limit)
                delay = max(waits)
                if delay <= 0:
                    for queue, _ in windows:
                        queue.append(now)
                    return
                await self.sleep(delay)


def retry_after(value):
    try:
        return max(0.0, float(value))
    except (ValueError, TypeError):
        try:
            dt = parsedate_to_datetime(value)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            return max(0.0, (dt - datetime.now(timezone.utc)).total_seconds())
        except (ValueError, TypeError, OverflowError):
            return 0.0


class ApiClient:
    def __init__(self, name, config, usage, semaphore, transport=None, sleep=asyncio.sleep):
        self.name, self.config, self.usage = name, config, usage
        self.semaphore, self.sleep = semaphore, sleep
        self.limiter = Limiter(config['requests_per_minute'], config['endpoint_requests_per_minute'])
        self.client = httpx.AsyncClient(timeout=httpx.Timeout(config['timeout_seconds']),
            transport=transport, headers={'Accept': 'application/json', 'User-Agent': 'SolanaScanner/0.1'})
        self.cache = {}
        self.status = 'Not connected'

    async def close(self):
        await self.client.aclose()

    async def get(self, url, endpoint, params=None):
        key = (url, tuple(sorted((params or {}).items())))
        cached = self.cache.get(key)
        if cached and time.monotonic() - cached[0] < self.config['cache_seconds']:
            self.usage(self.name, endpoint, None, None, 0, True)
            return cached[1], cached[2], cached[3]
        for attempt in range(self.config['retries'] + 1):
            started = time.monotonic()
            status, error, delay, retryable = None, None, 0.0, True
            try:
                async with self.semaphore:
                    await self.limiter.acquire(endpoint)
                    started = time.monotonic()
                    response = await self.client.get(url, params=params)
                status = response.status_code
                if status == 429 or status >= 500:
                    delay = retry_after(response.headers.get('Retry-After'))
                    self.limiter.cooldown(max(delay, 2 ** attempt))
                response.raise_for_status()
                payload = response.json()
                observed = stamp()
                cache_age = number(response.headers.get('Age'))
                if cache_age is not None and cache_age < 0:
                    cache_age = None
                self.cache[key] = (time.monotonic(), payload, observed, cache_age)
                # Bound memory for long-running discovery and changing token batches.
                if len(self.cache) > 512:
                    del self.cache[next(iter(self.cache))]
                self.status = 'Connected'
                self.usage(self.name, endpoint, status, None, time.monotonic() - started, False)
                return payload, observed, cache_age
            except httpx.HTTPStatusError as exc:
                error = f'HTTP {exc.response.status_code}'
                retryable = status == 429 or status >= 500
            except (httpx.RequestError, ValueError) as exc:
                error = f'{type(exc).__name__}: {exc}'
            self.status = f'Degraded: {error}'
            self.usage(self.name, endpoint, status, error, time.monotonic() - started, False)
            log.warning('%s %s attempt=%s error=%s', self.name, endpoint, attempt + 1, error)
            if not retryable or attempt == self.config['retries']:
                raise ApiError(f'{self.name}/{endpoint}: {error}')
            await self.sleep(max(delay, min(30, 2 ** attempt)))
