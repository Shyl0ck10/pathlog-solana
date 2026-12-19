"""Point-in-time market data from the recorder database, opened read-only.

Local reserve states use receive time. An optional archive suffix uses modelled availability time.
A View refuses price queries beyond its clock. Static track metadata is not versioned.
"""
import base64
import bisect
from array import array
from collections import Counter, defaultdict
from datetime import datetime
import json
from pathlib import Path
import sqlite3

from src.recorder import layouts as L

DAY = 86_400
INF = float('inf')


def connect(path):
    db = sqlite3.connect(Path(path).resolve(strict=True).as_uri() + '?mode=ro', uri=True)
    db.row_factory = sqlite3.Row
    return db


def timestamp(text):
    return datetime.fromisoformat(text).timestamp()


class Series:
    """Values in the order they were received; `at(t)` is the last value received by time t."""

    def __init__(self, times=(), values=(), flags=()):
        self.times, self.values = list(times), list(values)
        self.flags = list(flags)

    def absent(self, t):
        i = bisect.bisect_right(self.times, t) - 1
        return 0 <= i < len(self.flags) and self.flags[i] == -1

    def at(self, t):
        i = bisect.bisect_right(self.times, t) - 1
        return self.values[i] if i >= 0 else None

    def first(self):
        return self.times[0] if self.times else None


class Pool:
    """A graduated PumpSwap pool: vault balances over time plus the constant virtual quote reserve."""

    def __init__(self, track, virtual, token_vault, quote_vault, quotes=(), mint_supply=None):
        self.mint_supply = mint_supply
        self.metadata_issue = 'unverified boundary metadata' if virtual is None else None
        self.id, self.run, self.mint, self.address = track['id'], track['run'], track['mint'], track['pool']
        self.creator, self.admitted, self.end = track['creator'], track['admitted'], track['ended']
        self.end_reason = track['end_reason']
        self.recorded_end = self.end  # stays fixed when an archive supplies a separate suffix
        self.virtual, self.token_vault, self.quote_vault = virtual, token_vault, quote_vault
        self.quotes = list(quotes)  # (received, tokens in, USDC atomic out) of Jupiter sell quotes
        info = track['info'] if 'info' in track.keys() else None
        self.supply = int(json.loads(info or '{}').get('supply') or 10**15)  # atomic units; 1B tokens, 6 decimals

    def source_at(self, t):
        """Provenance of the price path, not a claim that a swap was executed."""
        if (t is None or t > self.end or self.metadata_issue or self.known_from() is None
                or t < self.known_from() or self.token_vault.at(t) is None or self.quote_vault.at(t) is None):
            return 'UNRESOLVED'
        return 'RECORDED' if t <= self.recorded_end else 'RECONSTRUCTED'

    def known_from(self):
        a, b = self.token_vault.first(), self.quote_vault.first()
        return None if a is None or b is None else max(a, b)

    def reserve_issue(self, t):
        """A missing read, a missing account and a known balance of zero are distinct."""
        if self.metadata_issue:
            return self.metadata_issue
        if self.token_vault.absent(t) or self.quote_vault.absent(t):
            return 'absent vault account'
        x, q = self.token_vault.at(t), self.quote_vault.at(t)
        if x is None or q is None or x < 0 or q < 0:
            return 'missing vault'
        if not x:
            return 'zero token reserve'
        if not q:
            return 'zero SOL reserve'
        return None

    def reserves(self, t):
        t = min(t, self.end)
        tokens, quote = self.token_vault.at(t), self.quote_vault.at(t)
        if self.metadata_issue or not tokens or tokens < 0 or quote is None or quote < 0:
            return None
        return tokens, quote + self.virtual

    def real_quote(self, t):
        """Lamports actually in the quote vault: the most a sale can pay out."""
        return self.quote_vault.at(min(t, self.end))

    def price(self, t):
        """Lamports per atomic token, before fees."""
        r = self.reserves(t)
        return None if r is None or r[0] <= 0 else r[1] / r[0]

    def observations(self, a, b):
        """Times in (a, b] at which either vault was observed."""
        out = set()
        for s in (self.token_vault, self.quote_vault):
            out.update(s.times[bisect.bisect_right(s.times, a):bisect.bisect_right(s.times, b)])
        return sorted(out)

    def prices(self, a, b):
        """Prices at a and at every observation in (a, b], where known."""
        return [p for p in map(self.price, [a] + self.observations(a, b)) if p]

    def mcap_sol(self, t):
        p = self.price(t)
        supply = self.mint_supply.at(t) if self.mint_supply is not None else self.supply
        return None if p is None or not supply else p * supply / 1e9

    def buy(self, t, lamports, fee_bps):
        r = self.reserves(t)
        return 0 if r is None else L.cp_out(r[1], r[0], int(lamports), fee_bps)

    def sell(self, t, tokens, fee_bps):
        r = self.reserves(t)
        return 0 if r is None else L.cp_out(r[0], r[1], int(tokens), fee_bps)

    def view(self, now):
        return View(self, now)


class View:
    """What a strategy may know about a pool at `now`."""

    def __init__(self, pool, now):
        self._pool, self.now = pool, now
        self.id, self.mint, self.creator, self.admitted = pool.id, pool.mint, pool.creator, pool.admitted

    def _check(self, t):
        if t > self.now + 1e-9:
            raise LookupError(f'pool {self._pool.id}: asked about {t:.3f}, only {self.now:.3f} is known')

    def known_from(self):
        t = self._pool.known_from()
        return t if t is not None and t <= self.now else None

    def price(self, t):
        self._check(t)
        return self._pool.price(t)

    def prices(self, a, b):
        self._check(a)
        self._check(b)
        if a > b:
            raise ValueError('reversed price interval')
        return self._pool.prices(a, b)


class Launches:
    """Token launches per creator, as the recorder saw them."""

    def __init__(self, rows):
        self.by = defaultdict(list)
        for creator, t in rows:
            if creator:
                self.by[creator].append(t)
        for times in self.by.values():
            times.sort()
        self.since = min((t for _, t in rows), default=None)

    def count(self, creator, now, window=DAY):
        times = self.by.get(creator, ())
        return bisect.bisect_left(times, now) - bisect.bisect_left(times, now - window)


class Market:
    def __init__(self, pools, sol_usd, priority, launches, skipped, holdout_start):
        self.recovery = None
        self.pools, self.sol_usd, self.priority, self.launches = pools, sol_usd, priority, launches
        self.skipped, self.holdout_start = skipped, holdout_start


def states(db, account, before=INF):
    rows = db.execute("SELECT p.received, s.a, s.flag FROM states s JOIN polls p ON p.id = s.poll "
                      "WHERE s.account=? AND p.status='OK' AND p.received < ? ORDER BY p.received, p.id",
                      (account, before)).fetchall()
    values = [int(a) if a is not None and flag != -1 else None for _, a, flag in rows]
    return Series([r[0] for r in rows], values, [r[2] for r in rows])


def _last_confirmations(db, rows, hi):
    """Unchanged balances have no states row. Successful poll membership confirms a read."""
    starts = {}
    for row in rows:
        if row['ended'] is None:
            starts.setdefault(row['run'], row['admitted'])  # rows ordered by admission
    last = {}
    for run, start in starts.items():
        polls = db.execute("SELECT received, members FROM polls WHERE run=? AND status='OK' "
                           "AND received>=? AND received<? ORDER BY received", (run, start, hi))
        for received, members in polls:
            for account in array('I', members or b''):
                last[account] = received
    return last


def _levels(payload):
    try:
        record = json.loads(payload or '{}')
    except (TypeError, ValueError):
        return None
    return record.get('priorityFeeLevels') if isinstance(record, dict) else None


def load(db, first_run, holdout_start, period='explore', since=None):
    """Universe pools of one period: 'explore' (before holdout_start) or 'holdout' (from it on).

    Only project mutable metadata for tracks confined to the period. An ambiguous boundary
    track keeps its dated observations for coverage counts but cannot generate a signal.
    Holdout uses the prior day for creator history and reference prices."""
    if period not in ('explore', 'holdout'):
        raise ValueError(period)
    lo, hi = (-INF, holdout_start) if period == 'explore' else (holdout_start - DAY, INF)
    skipped = Counter()
    pools = []
    start = max(holdout_start if period == 'holdout' else -INF, since if since is not None else -INF)
    # The legacy recorder updates creator, quote_mint and info in place. Never materialize
    # those fields across a split, even if a later update only changes a JSON key.
    rows = db.execute("""
        WITH eligible AS (
          SELECT id, run, mint, pool, admitted, ends, ended, end_reason, creator, quote_mint, info,
                 COALESCE(ended, ends) < :hi AS confined
          FROM tracks WHERE run >= :first AND cohort='graduated' AND admitted >= :start AND admitted < :hi
        )
        SELECT id, run, mint, pool, admitted, MIN(ends,:hi) AS ends, confined,
               CASE WHEN confined THEN creator END AS creator,
               CASE WHEN confined THEN quote_mint END AS quote_mint,
               CASE WHEN confined THEN info END AS info,
               CASE WHEN ended < :hi THEN ended END AS ended,
               CASE WHEN ended < :hi THEN end_reason END AS end_reason
        FROM eligible ORDER BY admitted,id""", dict(first=first_run, start=start, hi=hi)).fetchall()
    last = _last_confirmations(db, rows, hi)
    for t in rows:
        virtual = None
        if t['confined']:
            if t['quote_mint'] != L.WSOL:
                skipped['not SOL quoted'] += 1
                continue
            data = json.loads(t['info'] or '{}').get('pool_data')
            field = L.pumpswap_virtual(base64.b64decode(data)) if data else None
            if field is None:
                skipped['no raw pool data'] += 1
                continue
            flag, virtual = field
            if flag != 0 or virtual <= 0:
                skipped['flag 1 or no virtual reserve'] += 1
                continue
        roles = dict(db.execute('SELECT role, id FROM accounts WHERE track = ? AND added < ?',
                                (t['id'], hi)).fetchall())
        if 'token_vault' not in roles or 'quote_vault' not in roles:
            skipped['vaults unresolved'] += 1
            continue
        tokens = states(db, roles['token_vault'], hi)
        sol_vault = states(db, roles['quote_vault'], hi)
        if t['ended'] is None:
            # Neither the planned end nor the last change in one vault proves joint coverage.
            end = min(t['ends'], last.get(roles['token_vault'], -INF), last.get(roles['quote_vault'], -INF))
            if not t['confined']:
                # The label describes the period limit only. Without a joint confirmation this
                # remains a non-tradable diagnostic record, even after the track is finalized.
                t = dict(t, ended=end if end >= t['admitted'] else hi, end_reason='HOLDOUT_BOUNDARY')
            elif end < t['admitted'] or tokens.at(end) is None or sol_vault.at(end) is None:
                skipped['unconfirmed vaults'] += 1
                continue
            else:
                t = dict(t, ended=end, end_reason='OBSERVATION_END')
        # On interruption the final info JSON may lack supply. Use only mint observations known at t.
        mint = states(db, roles['mint'], hi) if 'mint' in roles else None
        quotes = [(q['received'], int(q['in_atomic']), int(q['out_atomic'])) for q in db.execute(
            "SELECT received, in_atomic, out_atomic FROM quotes WHERE track = ? AND kind = 'CAL_SELL' "
            "AND status = 'QUOTED' AND output_mint = ? AND received < ? ORDER BY received", (t['id'], L.USDC, hi))]
        pools.append(Pool(t, virtual, tokens, sol_vault, quotes, mint))
    # A failed or malformed refresh invalidates the old reference until the next valid sample.
    sol = db.execute("SELECT at, CASE WHEN status='OK' THEN value END FROM references_ WHERE kind='SOL_USD' "
                     "AND at >= ? AND at < ? ORDER BY at,id", (lo, hi)).fetchall()
    fees = db.execute("SELECT at, CASE WHEN status='OK' THEN payload END FROM references_ WHERE kind='PRIORITY_FEE' "
                      "AND at >= ? AND at < ? ORDER BY at,id", (lo, hi)).fetchall()
    priority = Series([r[0] for r in fees], [_levels(r[1]) for r in fees])
    launches = Launches(db.execute("SELECT creator, received FROM discoveries WHERE kind = 'TOKEN_CREATED' "
                                   "AND received >= ? AND received < ?", (lo, hi)).fetchall())
    return Market(pools, Series([r[0] for r in sol], [r[1] for r in sol]), priority, launches, skipped, holdout_start)
