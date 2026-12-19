"""Optional reconstruction from the local wallet_probe archive. No network or database writes."""
from array import array
from bisect import bisect_right
from copy import copy
from math import isfinite
from pathlib import Path
import sqlite3

from .data import Series

# Block times are integer seconds. Close the second first, then allow for publication.
ACCESS_LAG = 1.0


def snapshot(path):
    """Use only closed, consistent snapshots. Never create SQLite sidecars."""
    file = Path(path).resolve(strict=True)
    if any(Path(str(file) + suffix).exists() and Path(str(file) + suffix).stat().st_size
           for suffix in ('-wal', '-journal')):
        raise ValueError('recovery needs a frozen database without a pending journal')
    db = sqlite3.connect(file.as_uri() + '?mode=ro&immutable=1', uri=True)
    db.row_factory = sqlite3.Row
    db.execute('PRAGMA query_only=ON')
    db.execute('PRAGMA temp_store=MEMORY')
    return db


class Unverified(ValueError):
    """One bad or absent archive must not affect any other pool."""


def _movements(archive, row):
    """Read balances only. Validate the entire sequence before trusting any extension."""
    events = []
    previous = None
    count = 0
    query = """SELECT slot, idx, block_time, wallet IS NOT NULL AS parsed,
                      vault_token_pre, vault_token_post, vault_sol_pre, vault_sol_post
               FROM flows WHERE track=? AND block_time BETWEEN ? AND ? ORDER BY slot, idx"""
    for slot, idx, clock, parsed, x, y, q, z in archive.execute(query, (row['track'], row['lo'], row['hi'])):
        count += 1
        if not parsed or not all(type(n) is int for n in (slot, idx, clock)):
            raise Unverified('missing transaction metadata')
        if previous and ((slot, idx) <= previous[:2] or clock < previous[2]):
            raise Unverified('inconsistent transaction order')
        previous = slot, idx, clock
        if x is y is q is z is None:
            continue  # a parsed instruction touching neither vault
        if not all(type(v) is int and v >= 0 for v in (x, y, q, z)):
            raise Unverified('incomplete vault pair')
        if events and events[-1][2:] != (x, q):
            raise Unverified('broken vault chain')
        events.append((slot, clock, y, z))
    if count != row['n_tx'] or not events:
        raise Unverified('incomplete archive')
    return events


def _anchor(db, pool, row, events):
    """Match each joint local read against the last transaction through its slot."""
    roles = {role: (aid, address) for role, aid, address in db.execute(
        "SELECT role,id,address FROM accounts WHERE track=? AND added<=? "
        "AND role IN ('token_vault','quote_vault')", (pool.id, pool.recorded_end))}
    if len(roles) != 2 or any(row[k] != addr for k, (_, addr) in roles.items()):
        raise Unverified('vault identity mismatch')
    pair = {aid for aid, _ in roles.values()}
    slots = [e[0] for e in events]
    last_slot, checked = None, 0
    polls = db.execute("SELECT received,slot,members FROM polls WHERE run=? AND status='OK' "
                       "AND requested BETWEEN ? AND ? AND received BETWEEN ? AND ? ORDER BY received,id",
                       (pool.run, pool.admitted, pool.recorded_end, pool.admitted, pool.recorded_end))
    for t, slot, members in polls:
        if not pair.issubset(array('I', members)):
            continue
        if slot is None or (last_slot is not None and slot < last_slot):
            raise Unverified('invalid local slot')
        j = bisect_right(slots, slot)
        balances = pool.token_vault.at(t), pool.quote_vault.at(t)
        if not j or events[j - 1][2:] != balances:
            raise Unverified('local and archive balances disagree')
        checked += 1
        last_slot = slot
    if not checked or balances != (pool.token_vault.at(pool.recorded_end), pool.quote_vault.at(pool.recorded_end)):
        raise Unverified('missing final joint confirmation')
    return bisect_right(slots, last_slot), checked


def _extend(db, archive, pool, limit, lag):
    row = archive.execute('SELECT * FROM pools WHERE track=? AND admitted<? AND hi<?',
                          (pool.id, limit, limit)).fetchone()
    if row is None:
        raise Unverified('archive unavailable in exploration')
    if (row['pool'], row['mint'], row['admitted']) != (pool.address, pool.mint, pool.admitted):
        raise Unverified('pool identity mismatch')
    if (row['status'] != 'DONE' or type(row['lo']) is not int or type(row['hi']) is not int
            or row['lo'] > pool.admitted or row['hi'] <= pool.recorded_end):
        raise Unverified('insufficient archive coverage')
    events = _movements(archive, row)
    start, checked = _anchor(db, pool, row, events)
    # A slot recorded locally always wins. Collapse a second to its final paired state.
    # No interpolation or earlier timestamp, even if the block clock is behind.
    seconds = {}
    for _, clock, tokens, sol in events[start:]:
        available = max(clock + 1.0, pool.recorded_end) + lag
        if available <= row['hi']:
            seconds[available] = tokens, sol
    if not seconds:
        raise Unverified('no confirmed observations after interruption')
    restored = copy(pool)
    times = list(seconds)
    for name, col in (('token_vault', 0), ('quote_vault', 1)):
        series = getattr(pool, name)
        n = bisect_right(series.times, pool.recorded_end)
        setattr(restored, name, Series(series.times[:n] + times,
                                       series.values[:n] + [v[col] for v in seconds.values()],
                                       series.flags[:n]))
    # DONE covers the whole query, including seconds with no swaps. Do not extend its upper bound.
    restored.end = row['hi']
    return restored, checked, len(times)


def restore(market, db, archive, horizon, lag=ACCESS_LAG):
    """Return a separate exploration market. The original observations stay intact."""
    if not isfinite(lag) or lag <= 0 or market.recovery is not None:
        raise ValueError('needs a positive finite delay and the original market')
    limit = market.holdout_start
    if any(p.admitted >= limit for p in market.pools):
        raise ValueError('archive recovery is exploration-only')
    out = copy(market)
    out.pools = []
    out.recovery = dict(delay=lag, restored={}, unresolved={})
    for p in market.pools:
        if p.metadata_issue:
            out.recovery['unresolved'][p.id] = p.metadata_issue
        elif p.end_reason in ('RUN_STOPPED', 'OBSERVATION_END') and p.end < p.admitted + horizon:
            try:
                p, checks, points = _extend(db, archive, p, limit, lag)
            except Unverified as err:
                out.recovery['unresolved'][p.id] = str(err)
            else:
                out.recovery['restored'][p.id] = dict(matches=checks, points=points,
                                                       recorded_end=p.recorded_end, end=p.end)
        out.pools.append(p)
    return out
