"""Decisions, fills, costs and a 50 USDC portfolio, replayed in time order.

A decision uses only what was known at its moment (data.View). The fill happens `latency_seconds`
later at the pool state of that moment; a failed attempt pays its network fee and is retried after
another latency. A sale can never pay more SOL than the quote vault really holds (the virtual reserve
only sets the price). A short, interrupted sale stays unresolved. The zero recovery convention
applies to unsellable trades with a full window. Pool fee, Jupiter fee, the USDC/SOL leg, slippage and
token account rent are charged; Jupiter quotes already contain the first three, so model checks
against Jupiter use the same deductions.

A plan may carry a trailing stop: from the fill on, the first observed state whose price is at least
`trail_stop` below the highest price observed since the fill becomes the exit decision; otherwise the
planned exit stands. Sale values in pools whose market cap has fallen get a haircut calibrated against
Jupiter (`costs.exit_haircut`): the recorded state lags the chain most when a pool is falling.

A short record contributes a fixed-size return only for a confirmed early stop and completed sale.
Portfolio admission never uses this filter. An interrupted open order leaves the account unresolved.
"""
from collections import defaultdict
from datetime import datetime, timezone
import hashlib
import heapq
import math
import random
import statistics

LAMPORTS = 1e9
MAX_TRIES = 3
TICK = 10.0  # seconds between portfolio valuations while positions are open
EXOGENOUS_END = {'RUN_STOPPED', 'HOLDOUT_BOUNDARY', 'COMPLETE', 'OBSERVATION_END'}


# ---------- strategies ----------
def decide(view_at, pool, rule, launches):
    """(decision time, exit decision time) for a pool, or (None, reason)."""
    t = pool.admitted + rule['decide_after_seconds']
    view = view_at(t)
    first = view.known_from()
    if first is None:
        return None, 'no price before the decision'
    if issue := pool.reserve_issue(t):
        return None, issue
    p0, p = view.price(first), view.price(t)
    if not p0 or not p:
        return None, 'no price before the decision'
    if p < rule['min_price_ratio'] * p0:
        return None, 'fell in the first minute'
    peak_ratio = rule.get('min_peak_ratio')
    if peak_ratio and p < peak_ratio * max(view.prices(first, t)):
        return None, 'below the first-minute peak'
    limit = rule.get('max_creator_launches_24h')
    if limit is not None and launches.count(pool.creator, t) > limit:
        return None, 'serial creator'
    plan = (t, pool.admitted + rule['exit_after_seconds'])
    if rule.get('trail_stop'):
        plan += (rule['trail_stop'],)
    return plan, None


class _Trail:
    """Schedule the next observation, but read its price only when the clock reaches it."""
    def __init__(self, pool, start, end, drop):
        self.pool, self.end, self.drop = pool, end, drop
        self.peak = pool.price(start)
        self.times = iter(pool.observations(start, min(end, pool.end)))
        self.when = next(self.times, end)

    def triggered(self):
        if self.when >= self.end:
            return True
        price = self.pool.price(self.when)
        if price:
            if self.peak and price <= self.peak * (1 - self.drop):
                return True
            self.peak = max(self.peak or price, price)
        self.when = next(self.times, self.end)
        return False


def trail_exit(pool, start, end, drop):
    """First observed stop from the running high, or the scheduled exit."""
    trail = _Trail(pool, start, end, drop)
    while not trail.triggered():
        pass
    return trail.when


# ---------- execution ----------
class Executor:
    def __init__(self, market, costs, scenario, fee_bps):
        self.m, self.c, self.s, self.fee = market, costs, scenario, fee_bps

    def sol(self, t):
        return self.m.sol_usd.at(t)

    def levels(self, t):
        return self.m.priority.at(t)

    def reference_issue(self, t, *, fee=True):
        price = self.sol(t)
        if type(price) not in (int, float) or not math.isfinite(price) or price <= 0:
            return 'no reference price'
        level = self.s['priority_level']
        if fee and level != 'none':
            levels = self.levels(t)
            value = levels.get(level) if isinstance(levels, dict) else None
            if type(value) not in (int, float) or not math.isfinite(value) or value < 0:
                return 'no priority fee'
        return None

    def known(self, t):
        return self.reference_issue(t) is None

    def network(self, t):
        """Only the explicit no-priority test scenario permits an unobserved fee."""
        if issue := self.reference_issue(t):
            raise ValueError(issue)
        level = self.s['priority_level']
        micro = 0 if level == 'none' else self.levels(t)[level]
        lamports = self.c['base_fee_lamports'] + micro * self.c['compute_units'] / 1e6
        return lamports / LAMPORTS * self.sol(t)

    def rent(self, t):
        return self.c['token_account_rent_lamports'] / LAMPORTS * self.sol(t)

    def failed(self, key, attempt):
        h = hashlib.sha256(f'{key}:{attempt}'.encode()).digest()
        return int.from_bytes(h[:8], 'big') / 2**64 < self.s['failure_rate']

    def side_cut(self):
        return (self.c['jupiter_fee_bps'] + self.c['usdc_sol_bps'] + self.s['slippage_bps']) / 10_000

    def haircut(self, pool, t):
        """Share of a sale's value Jupiter would not pay, by the pool's market cap in SOL at t."""
        mcap = pool.mcap_sol(min(t, pool.end))
        if mcap is None:
            return 0.0
        for below, bps in self.c.get('exit_haircut', ()):
            if mcap < below:
                return bps / 10_000
        return 0.0

    def margin(self):
        """Time after the exit decision the data must still cover for the plan to be observable."""
        return self.s['latency_seconds'] * MAX_TRIES

    def buy_attempt(self, pool, t, usd, attempt):
        if pool.reserve_issue(t) or self.failed(f'{pool.id}:buy', attempt):
            return 0
        lamports = usd * (1 - self.side_cut()) / self.sol(t) * LAMPORTS
        return pool.buy(t, lamports, self.fee)

    def buy(self, pool, t, usd):
        """Standalone buy used by the LP simulation."""
        costs = 0.0
        for attempt in range(MAX_TRIES):
            t += self.s['latency_seconds']
            issue = ('incomplete window' if t > pool.end else self.reference_issue(t) or pool.reserve_issue(t))
            if issue:
                return dict(time=None, tokens=0, costs=costs, status='censored', reason=issue)
            costs += self.network(t)
            tokens = self.buy_attempt(pool, t, usd, attempt)
            if tokens > 0:
                return dict(time=t, tokens=tokens, costs=costs + self.rent(t))
        return dict(time=None, tokens=0, costs=costs)

    def sell_attempt(self, pool, t, tokens, attempt):
        if self.failed(f'{pool.id}:sell', attempt):
            return None
        lamports = pool.sell(t, tokens, self.fee)
        if not 0 < lamports <= (pool.real_quote(t) or 0):
            return None
        return lamports / LAMPORTS * self.sol(t) * (1 - self.side_cut()) * (1 - self.haircut(pool, t))

    def sell(self, pool, t, tokens):
        """Standalone sale at the same terms as the event-driven portfolio."""
        costs, attempt = 0.0, 0
        while True:
            t += self.s['latency_seconds']
            if t > pool.end:
                return dict(time=pool.end, gross=0.0, proceeds=-costs, costs=costs, status='unsellable')
            issue = self.reference_issue(t) or self.mark_issue(pool, t)
            if issue:
                return dict(time=None, gross=None, proceeds=None, costs=costs, status='censored', reason=issue)
            costs += self.network(t)
            gross = self.sell_attempt(pool, t, tokens, attempt)
            attempt += 1
            if gross is not None:
                refund = self.rent(t) if self.s['reclaim_rent'] else 0.0
                if self.s['reclaim_rent']:
                    costs += self.network(t)
                return dict(time=t, gross=gross, proceeds=gross + refund - costs, costs=costs, status='sold')

    def mark_issue(self, pool, t):
        # A known empty reserve can be valued at zero. A missing read cannot.
        issue = pool.reserve_issue(t)
        if issue not in ('zero SOL reserve', 'zero token reserve') and issue:
            return issue
        return self.reference_issue(t, fee=False)

    def mark(self, pool, t, tokens):
        """Position value at t without trading costs, capped by the real reserve."""
        if self.mark_issue(pool, t):
            return None
        lamports = min(pool.sell(t, tokens, self.fee), pool.real_quote(t) or 0)
        return lamports / LAMPORTS * self.sol(t) * (1 - self.haircut(pool, t))


class _Order:
    """One pending order or position. Only advance it at its next event."""
    def __init__(self, ex, pool, plan, usd):
        self.pool, self.plan, self.usd = pool, plan, usd
        self.reason = ex.reference_issue(plan[0]) or pool.reserve_issue(plan[0])
        self.reserve = usd if self.reason else usd + 2 * ex.network(plan[0]) + ex.rent(plan[0])
        self.when = plan[0] if self.reason else plan[0] + ex.s['latency_seconds']
        self.attempt = self.tokens = 0
        self.status = 'censored' if self.reason else None
        self.entered = self.trigger = self.trail = None
        self.paid = self.received = self.gross = 0.0
        self.costs = []  # actual network and rent flows for the hour-block replay

    def pending_cash(self):
        """Fees already paid reduce cash, so only hold the unspent part of the fee reserve."""
        return max(self.usd, self.reserve - self.paid)

    def interrupt(self, t, reason):
        self.status, self.reason, self.when = 'censored', reason, t
        return 0.0

    def advance(self, ex, available=float('inf')):
        """Run one attempt and return its cash movement. No charge until the attempt."""
        t, pool = self.when, self.pool
        if t > pool.end or (pool.end_reason == 'HOLDOUT_BOUNDARY' and t >= pool.end):
            self.when = pool.end
            # An interrupted observation is not evidence of a total loss.
            short = pool.end < self.plan[1] + ex.margin()
            if short or self.entered is None:
                return self.interrupt(pool.end, pool.end_reason)
            self.status = 'unsellable'
            self.reason = pool.reserve_issue(pool.end) or 'sale attempts exhausted'
            return 0.0

        lag = ex.s['latency_seconds']
        # A failed transaction consumes a fee. Missing data are an unknown outcome.
        if issue := ex.mark_issue(pool, t):
            return self.interrupt(t, issue)
        if self.trail is not None:
            if self.trail.triggered():
                self.trail = None
                self.trigger = t
                self.when = t + lag
            else:
                self.when = self.trail.when
            return 0.0

        if issue := ex.reference_issue(t):
            return self.interrupt(t, issue)
        fee = ex.network(t)
        if self.entered is None:
            if issue := pool.reserve_issue(t):
                if issue.startswith('zero '):
                    self.reason = issue
                else:
                    return self.interrupt(t, issue)
            if fee > available:
                self.status = 'buy failed'
                return 0.0
            tokens = ex.buy_attempt(pool, t, self.usd, self.attempt)
            self.paid += fee
            self.costs.append((t, fee))
            affordable = self.usd + ex.rent(t) + fee <= available
            if tokens <= 0 or not affordable:
                self.attempt += 1
                if self.attempt >= MAX_TRIES or not affordable:
                    self.status = 'buy failed'
                else:
                    self.when = t + lag
                return -fee

            self.entered, self.tokens, self.attempt = t, tokens, 0
            rent = ex.rent(t)
            self.paid += self.usd + rent
            self.costs.append((t, rent))
            if len(self.plan) == 3 and self.plan[1] > t:
                self.trail = _Trail(pool, t, self.plan[1], self.plan[2])
                self.when = self.trail.when
            else:
                self.trigger = max(t, self.plan[1])
                self.when = self.trigger + lag
            return -(self.usd + rent + fee)

        gross = ex.sell_attempt(pool, t, self.tokens, self.attempt)
        self.attempt += 1
        if gross is None:
            self.received -= fee
            self.costs.append((t, fee))
            self.when = t + lag
            return -fee
        self.gross = gross
        if ex.s['reclaim_rent']:
            fee += ex.network(t) - ex.rent(t)
        self.costs.append((t, fee))
        self.received += gross - fee
        self.status = 'sold'
        return gross - fee

    def result(self):
        p = self.pool
        known = self.status != 'censored'
        return dict(pool=p.id, mint=p.mint, creator=p.creator, decided=self.plan[0], usd=self.usd,
                    decision_source=p.source_at(self.plan[0]), entry_source=p.source_at(self.entered),
                    source=p.source_at(self.when) if known else 'UNRESOLVED',
                    at_risk=self.paid - self.received if not known else None,
                    entered=self.entered, exited=self.when if self.entered is not None and known else None,
                    resolved=self.when, tokens=self.tokens, paid=self.paid, received=self.received if known else None,
                    gross=self.gross if known else None, ret=(self.received - self.paid) / self.usd if known else None,
                    status=self.status, reason=self.reason if self.status != 'sold' else None,
                    fixed=sum(f for _, f in self.costs), costs=self.costs,
                    reserve=self.reserve - self.usd,
                    exit_decision=self.trigger if self.trigger is not None and self.trigger <= self.when else None)


def trade(ex, pool, plan, usd):
    """A fixed-size trade uses exactly the same attempts and costs as the portfolio."""
    order = _Order(ex, pool, plan, usd)
    while order.status is None:
        order.advance(ex)
    return order.result()


def _signals(market, rule, ex):
    """Only checks knowable at the decision. Never select a portfolio entry by its later exit."""
    plans, reasons = [], defaultdict(int)
    for pool in market.pools:
        if pool.metadata_issue or pool.admitted + rule['decide_after_seconds'] > pool.end:
            reasons['censored'] += 1
            continue
        plan, why = decide(pool.view, pool, rule, market.launches)
        if plan is not None:
            why = ex.reference_issue(plan[0])
        if why:
            reasons[why] += 1
        else:
            plans.append((plan, pool))
    plans.sort(key=lambda x: x[0][0])
    return plans, reasons


def _observable(signals, reasons, ex, size):
    """Classify fixed-size outcomes, separately from chronological entry decisions."""
    plans = []
    for plan, pool in signals:
        if pool.end < plan[1] + ex.margin():
            if len(plan) == 3:
                tr = trade(ex, pool, plan, size)
                if tr['status'] == 'sold' and tr['exit_decision'] < plan[1]:
                    plans.append((plan, pool))
                    continue
            reasons['censored' if pool.end_reason in EXOGENOUS_END else 'ended early (other)'] += 1
        else:
            plans.append((plan, pool))
    return plans, dict(reasons)


def candidates(market, rule, ex, size=2.5):
    signals, reasons = _signals(market, rule, ex)
    return _observable(signals, reasons, ex, size)


# ---------- portfolio ----------
class Limits:
    """Entry stops: a daily loss stop for the rest of the (UTC) day, a drawdown stop for good."""

    def __init__(self, cfg, start):
        self.cfg, self.peak, self.day, self.day_open = cfg, start, None, start
        self.daily = self.drawdown = False
        self.max_drawdown = 0.0
        self.low = start

    def update(self, t, equity):
        today = datetime.fromtimestamp(t, timezone.utc).date()
        if today != self.day:
            self.day, self.day_open, self.daily = today, equity, False
        self.low = min(self.low, equity)
        self.peak = max(self.peak, equity)
        dd = (self.peak - equity) / self.peak if self.peak > 0 else 1.0
        self.max_drawdown = max(self.max_drawdown, dd)
        if dd >= self.cfg['drawdown_stop']:
            self.drawdown = True
        if equity <= self.day_open * (1 - self.cfg['daily_loss_stop']):
            self.daily = True

    def stopped(self):
        return 'drawdown' if self.drawdown else 'daily loss' if self.daily else None


def portfolio(ex, plans, cfg, *, stress=None, offsets=None):
    """Chronological execution. In a bootstrap, shift only the account clock.

    Each order retains its original source time for pricing, fee and retry lookups. This
    lets independent resampled blocks overlap while sharing the real cash and risk rules.
    """
    cash = float(cfg['start_usdc'])
    limits = Limits(cfg, cash)
    events, seq = [], 0
    active, done, skipped = {}, [], defaultdict(int)
    interrupted, adjusted = None, []
    tick = None

    def schedule(order):
        nonlocal seq
        seq += 1
        when = min(order.when, order.pool.end) + active[order]
        heapq.heappush(events, (when, 0, seq, order))

    def interrupted_order(order):
        nonlocal cash, interrupted, tick
        interrupted = order.result()
        if stress is None or order.entered is None:
            return False
        # Stress is a conditional recovery of committed cash, never a simulated sale.
        cash += interrupted['at_risk'] * (1 + stress)
        adjusted.append(order.pool.id)
        del active[order]
        if not any(o.entered is not None for o in active):
            tick = None
        return True

    def observe(t):
        value = 0.0
        for order, offset in tuple(active.items()):
            if order.entered is None:
                continue
            original = t - offset
            mark = ex.mark(order.pool, original, order.tokens)
            if mark is None:
                order.interrupt(original, ex.mark_issue(order.pool, original))
                if not interrupted_order(order):
                    return None
                continue
            value += mark
            if ex.s['reclaim_rent']:
                value += ex.rent(original)
        eq = cash + value
        limits.update(t, eq)
        return eq

    for i, (plan, pool) in enumerate(plans):
        offset = 0 if offsets is None else offsets[i]
        heapq.heappush(events, (plan[0] + offset, 1, i, (plan, pool, offset)))
    while events:
        t, decision, _, item = heapq.heappop(events)
        if not decision and item not in active:
            continue  # an earlier observation already resolved the scenario
        while tick is not None and tick < t:
            if observe(tick) is None:
                break
            if tick is not None:
                tick += TICK
        if interrupted and (stress is None or interrupted['entered'] is None):
            break
        if not decision:
            order = item
            if order not in active:
                continue
            observation = order.trail is not None
            # A transaction needs only the wallet's actual cash. Reservations gate new decisions,
            # so a fee spike on an earlier fill is paid from cash a later order has not spent yet.
            cash += order.advance(ex, cash)
            if order.status == 'censored':
                if not interrupted_order(order):
                    break
            elif order.status is None:
                schedule(order)
                if observation:  # price checks do not reset the fixed risk grid
                    continue
            else:
                del active[order]
                done.append(order.result())
            if observe(t) is None:
                break
            if not any(o.entered is not None for o in active):
                tick = None
            elif tick is None:
                tick = t + TICK
            continue

        plan, pool, offset = item
        if issue := ex.reference_issue(plan[0]) or pool.reserve_issue(plan[0]):
            skipped[issue] += 1
            continue
        eq = observe(t)
        if eq is None:
            break
        if limits.stopped():
            skipped[f'stopped: {limits.stopped()}'] += 1
            continue
        if len(active) >= cfg['max_open']:
            skipped['max open'] += 1
            continue
        usd = max(cfg['min_position_usdc'], eq * cfg['position_share'])
        order = _Order(ex, pool, plan, usd)
        if order.reserve > cash - sum(o.pending_cash() for o in active if o.entered is None):
            skipped['no cash'] += 1
            continue
        active[order] = offset
        schedule(order)

    failures = sum(tr['status'] == 'buy failed' for tr in done)
    return dict(final=None if active else cash, trades=len(done) - failures, buy_failures=failures,
                skipped=dict(skipped), max_drawdown=limits.max_drawdown, stopped=limits.stopped(),
                unresolved=sorted(o.pool.id for o in active), executed=done, low=limits.low,
                interrupted=interrupted, adjusted=adjusted)


# ---------- statistics ----------
def hour(t):
    return int(t // 3600)


def summary(trades, seed=7, draws=2000):
    rets = [t['ret'] for t in trades]
    if not rets:
        return dict(n=0)
    by = defaultdict(list)
    for t in trades:
        by[hour(t['decided'])].append(t['ret'])
    blocks = list(by.values())
    rng = random.Random(seed)
    means = []
    for _ in range(draws):
        pick = [r for _ in blocks for r in rng.choice(blocks)]
        means.append(statistics.fmean(pick))
    means.sort()
    cut = max(1, len(rets) // 50)
    trimmed = sorted(rets)[:-cut] if len(rets) > cut else []
    return dict(n=len(rets), tokens=len({t['mint'] for t in trades}), mean=statistics.fmean(rets),
                median=statistics.median(rets), win=sum(r > 0 for r in rets) / len(rets),
                big_loss=sum(r <= -0.5 for r in rets) / len(rets),
                mean_without_top2pct=statistics.fmean(trimmed) if trimmed else None,
                ci90=(means[int(0.05 * draws)], means[int(0.95 * draws)]),
                ci95=(means[int(0.025 * draws)], means[int(0.975 * draws)]),
                status={s: sum(t['status'] == s for t in trades) for s in {t['status'] for t in trades}})


def replay(items, cfg):
    """Compatibility for imported, cash-flow-only rows. Normal runs use portfolio with market paths."""
    equity = low = float(cfg['start_usdc'])
    limits = Limits(cfg, equity)
    events, active = [], {}

    def settle(until):
        nonlocal equity, low
        while events and events[0][0] <= until:
            t, index, _, fee, release, pnl = heapq.heappop(events)
            equity -= fee
            active[index] -= release
            if pnl is not None:
                equity += pnl
                del active[index]
            limits.update(t, equity)
            low = min(low, equity)

    for index, (start, tr) in enumerate(items):
        settle(start)
        limits.update(start, equity)
        if limits.stopped() or len(active) >= cfg['max_open']:
            continue
        size = max(cfg['min_position_usdc'], equity * cfg['position_share'])
        reserve = tr.get('reserve', 0.0)
        if size + reserve > equity - sum(active.values()):
            continue
        active[index] = size + reserve
        offset = start - tr['decided']
        end = tr.get('resolved') or tr['exited'] or tr['decided']
        failed = tr['entered'] is None
        costs = tr.get('costs', [(end, tr['fixed'])])
        # A fill and its fees settle atomically, so a sale cannot trip a stop on its fee alone.
        flows = defaultdict(float)
        for at, fee in costs:
            flows[at] += fee
        pnl = 0 if failed else size * (tr['gross'] / tr['usd'] - 1)
        flows[end] += 0
        if not failed:
            flows[tr['entered']] += 0
        for i, (at, fee) in enumerate(flows.items()):
            release = reserve if at == tr['entered'] else 0
            heapq.heappush(events, (offset + at, index, i, fee, release, pnl if at == end else None))
    settle(float('inf'))
    return low


def ruin(trades, cfg, seed=11, draws=500, *, executor=None, plans=None):
    """Resample complete decision hours. Market-backed runs replay the same marked account."""
    by = defaultdict(list)
    for i, tr in enumerate(trades):
        h = hour(tr['decided'])
        by[h].append((tr['decided'] - h * 3600, i))
    blocks = list(by.values())
    if not blocks:
        return None
    rng = random.Random(seed)
    level = cfg['ruin_level'] * cfg['start_usdc']
    hits = 0
    # Memoize only identical small samples, e.g. a single-hour experiment.
    cache = {}
    for _ in range(draws):
        sample = tuple(rng.randrange(len(blocks)) for _ in blocks)
        if sample not in cache:
            items = [(s + i * 3600, row) for i, j in enumerate(sample) for s, row in blocks[j]]
            items.sort(key=lambda item: item[0])
            if executor is None:
                low = replay([(t, trades[j]) for t, j in items], cfg)
            else:
                shifted = [plans[j] for _, j in items]
                offsets = [t - plans[j][0][0] for t, j in items]
                account = portfolio(executor, shifted, cfg, offsets=offsets)
                if account['final'] is None:
                    return None  # never restrict the estimate to favorable, measurable draws
                low = account['low']
            cache[sample] = low < level
        hits += cache[sample]
    return hits / draws


def model_check(ex, pools, trades):
    """Compare with the first recorded Jupiter quote in the [-1, +25] second exit window."""
    by = {p.id: p for p in pools}
    errs = []
    for tr in trades:
        p = by[tr['pool']]
        if tr['status'] != 'sold':
            continue
        q = next(((t, i, o) for t, i, o in p.quotes if tr['exited'] - 1 <= t <= tr['exited'] + 25), None)
        if q is None or q[2] <= 0 or ex.mark_issue(p, q[0]):
            continue
        t, tokens, out = q
        model = (p.sell(t, tokens, ex.fee) / LAMPORTS * ex.sol(t) * (1 - ex.haircut(p, t))
                 * (1 - (ex.c['jupiter_fee_bps'] + ex.c['usdc_sol_bps']) / 10_000))
        errs.append(abs(model / (out / 1e6) - 1))
    if not errs:
        return None
    errs.sort()
    return dict(n=len(errs), median=errs[len(errs) // 2], p90=errs[int(0.9 * len(errs))])


STRESS_RETURNS = (-1.0, -0.5, 0.0, 0.5)


def uncertainty(ex, signals, cfg, trades, account, size):
    """Stress only missing exits. These adjustments never become observed trades or prices."""
    included = {tr['pool'] for tr in trades}
    missing, unknown_entries = [], []
    for plan, pool in signals:
        if pool.id in included:
            continue
        tr = trade(ex, pool, plan, size)
        if tr['status'] == 'censored':
            (missing if tr['entered'] is not None else unknown_entries).append(tr)
    known_sum = sum(tr['ret'] for tr in trades)
    rows = []
    if missing or account['interrupted'] is not None:
        for change in STRESS_RETURNS:
            projected = (portfolio(ex, signals, cfg, stress=change)
                         if account['interrupted'] is not None else account)
            total = known_sum + sum(change * tr['at_risk'] / tr['usd'] for tr in missing)
            count = len(trades) + len(missing)
            rows.append(dict(shock=change, fixed_mean=total / count if count else None,
                             final=projected['final'], adjusted=projected['adjusted']))
    return dict(missing=missing, unknown_entries=unknown_entries, scenarios=rows)


def run(market, cfg, strategy, scenario):
    rule, costs = cfg['strategy'][strategy], cfg['costs']
    ex = Executor(market, costs, cfg['scenario'][scenario], cfg['universe']['pool_fee_bps'])
    size = cfg['portfolio']['start_usdc'] * cfg['portfolio']['position_share']
    signals, reasons = _signals(market, rule, ex)
    plans, rejected = _observable(signals, reasons, ex, size)
    trades, complete, full_plans = [], [], []
    for plan, pool in plans:
        tr = trade(ex, pool, plan, size)
        if tr['status'] == 'censored':
            reason = tr['reason'] or 'censored'
            rejected[reason] = rejected.get(reason, 0) + 1
            continue
        tr['short_window'] = pool.end < plan[1] + ex.margin()
        if not tr['short_window']:
            complete.append(tr)
            full_plans.append((plan, pool))
        trades.append(tr)
    result = summary(trades)
    account = portfolio(ex, signals, cfg['portfolio'])
    # A matched-window comparison is descriptive, never an admission rule for the actual account.
    window_account = account if len(full_plans) == len(signals) else portfolio(ex, full_plans, cfg['portfolio'])
    stress = uncertainty(ex, signals, cfg['portfolio'], trades, account, size)
    return dict(strategy=strategy, scenario=scenario, size=size, rejected=rejected, trades=trades,
                uncertainty=stress,
                summary=result, full_window=summary(complete) if len(complete) != len(trades) else result,
                portfolio=account, window_portfolio=window_account,
                ruin=ruin(complete, cfg['portfolio'], executor=ex, plans=full_plans),
                model_check=model_check(ex, market.pools, trades))
