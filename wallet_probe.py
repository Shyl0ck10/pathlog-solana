"""Wallet-flow feasibility probe (docs/FINDINGS.md, section 4). Exploration pools only; read-only market data.

Downloads the successful transactions that touched a graduated pool from its migration until 330 s after
admission, with Helius getTransactionsForAddress (oldest first, blockTime window), and stores per wallet
token and SOL changes in a separate database. No wallet, no signing, no transactions sent.

    python wallet_probe.py --source <read-only pathlog copy> --stage 0          3 pools, 10,000 credits
    python wallet_probe.py --source <copy> --stage 1                           all exploration pools

Use a closed recorder snapshot. Only complete exploration windows in the configured run range qualify.
The report-only path opens both files read-only without reading API credentials.
"""
import argparse
from contextlib import closing
import json
import math
from pathlib import Path
import sqlite3
import time
import tomllib
import zlib

import httpx

from src.backtest import data as D
from src.backtest.audit import check_target
from src.backtest.recovery import snapshot
from src.recorder.layouts import WSOL
from src.recorder.safety import protect_logs, safe_rpc_error, safe_status

ROOT = Path(__file__).resolve().parent
RPC = 'https://mainnet.helius-rpc.com/'
DEFAULT_CUTOFF = D.timestamp('2026-12-18T00:00:00+03:00')
MAX_RUN = 5                      # runs 3-5: the frozen exploration copy
WINDOW = (-120, 330)             # seconds around admission (migration happens just before admission)
STAGES = {0: dict(pools=3, credits=10_000), 1: dict(pools=None, credits=800_000)}
PAGE = 1000

SCHEMA = """
CREATE TABLE IF NOT EXISTS pools(track INTEGER PRIMARY KEY, pool TEXT, mint TEXT, admitted REAL, lo INTEGER,
    hi INTEGER, token_vault TEXT, quote_vault TEXT, status TEXT, n_tx INTEGER, pages INTEGER, credits INTEGER);
CREATE TABLE IF NOT EXISTS txs(track INTEGER, signature TEXT, slot INTEGER, idx INTEGER, block_time INTEGER,
    raw BLOB, PRIMARY KEY(track, signature));
CREATE TABLE IF NOT EXISTS flows(track INTEGER, signature TEXT, slot INTEGER, idx INTEGER, block_time INTEGER,
    wallet TEXT, token_delta INTEGER, sol_delta INTEGER, fee INTEGER, vault_token_pre INTEGER,
    vault_token_post INTEGER, vault_sol_pre INTEGER, vault_sol_post INTEGER, PRIMARY KEY(track, signature));
CREATE TABLE IF NOT EXISTS usage(at REAL, method TEXT, status TEXT, credits INTEGER, items INTEGER);
"""


def credits_for(n):
    """Full transactions: 10 credits per 100 returned, rounded up; 10 minimum (Helius docs, Dec 2026)."""
    return max(10, 10 * math.ceil(n / 100))


# ---------- pool selection ----------
def select(source, holdout_start, stage, first_run=3, last_run=MAX_RUN):
    """Stage 0 samples up to three distinct tracks by recorded activity."""
    with closing(snapshot(source)) as db:
        m = D.load(db, first_run, holdout_start, 'explore')
        rows = []
        skipped = 0
        for p in m.pools:
            if p.run > last_run:
                continue
            if p.admitted + WINDOW[1] >= holdout_start:
                skipped += 1
                continue
            if getattr(p, 'metadata_issue', None):
                continue
            roles = dict(db.execute('SELECT role, address FROM accounts WHERE track=? AND added<?',
                                    (p.id, holdout_start)))
            if not all(roles.get(k) for k in ('token_vault', 'quote_vault')):
                continue
            busy = sum(1 for t in p.quote_vault.times if p.admitted <= t <= p.admitted + WINDOW[1])
            rows.append(dict(track=p.id, pool=p.address, mint=p.mint, admitted=p.admitted,
                             token_vault=roles['token_vault'], quote_vault=roles['quote_vault'],
                             busy=busy, cutoff=holdout_start))
    print(f'Excluded incomplete exploration windows: {skipped}')
    if stage == 0:
        by = sorted(rows, key=lambda r: (r['busy'], r['track']))
        if len(by) <= 3:
            return by
        rows = [by[round(q * (len(by) - 1))] for q in (0.1, 0.5, 0.9)]
    return rows


# ---------- parsing ----------
def keys_of(tx):
    keys = tx['transaction']['message']['accountKeys']
    keys = [k['pubkey'] if isinstance(k, dict) else k for k in keys]
    loaded = (tx.get('meta') or {}).get('loadedAddresses') or {}
    return keys + list(loaded.get('writable', [])) + list(loaded.get('readonly', []))


def token_amounts(meta, side):
    """{(account index): (mint, owner, amount)} from pre/postTokenBalances."""
    out = {}
    for b in meta.get(f'{side}TokenBalances') or []:
        out[b['accountIndex']] = (b['mint'], b.get('owner'), int(b['uiTokenAmount']['amount']))
    return out


def flow(tx, mint, token_vault, quote_vault):
    """Signer's token and SOL change in one transaction, plus the pool vault balances before and after."""
    meta = tx['meta']
    keys = keys_of(tx)
    wallet = keys[0]
    pre, post = token_amounts(meta, 'pre'), token_amounts(meta, 'post')

    def owned(m, owner):
        return sum(v[2] for k, v in post.items() if v[0] == m and v[1] == owner) - \
               sum(v[2] for k, v in pre.items() if v[0] == m and v[1] == owner)

    def vault(addr):
        if addr not in keys:
            return None, None
        i = keys.index(addr)
        a, b = pre.get(i), post.get(i)
        return (a[2] if a else 0), (b[2] if b else 0)

    fee = int(meta.get('fee') or 0)
    lamports = int(meta['postBalances'][0]) - int(meta['preBalances'][0]) + fee  # fee shown separately
    vt, vq = vault(token_vault), vault(quote_vault)
    return dict(wallet=wallet, token_delta=owned(mint, wallet), sol_delta=lamports + owned(WSOL, wallet), fee=fee,
                vault_token_pre=vt[0], vault_token_post=vt[1], vault_sol_pre=vq[0], vault_sol_post=vq[1])


def continuity(rows):
    """Breaks in the quote vault chain: a transaction whose pre balance differs from the previous post."""
    last, breaks, seen = None, 0, 0
    for r in rows:
        if r['vault_sol_pre'] is None:
            continue
        if last is not None and r['vault_sol_pre'] != last:
            breaks += 1
        last, seen = r['vault_sol_post'], seen + 1
    return breaks, seen


# ---------- fetching ----------
class Budget:
    def __init__(self, db, cap):
        self.db, self.cap = db, cap
        self.used = db.execute('SELECT COALESCE(SUM(credits), 0) FROM usage').fetchone()[0]

    def room(self):
        return self.used + credits_for(PAGE) <= self.cap

    def charge(self, method, status, n):
        c = credits_for(n) if status == 'OK' else 0  # failed responses are free (Helius docs)
        self.used += c
        self.db.execute('INSERT INTO usage VALUES(?, ?, ?, ?, ?)', (time.time(), method, status, c, n))
        self.db.commit()


RETRIES, RETRY_SECONDS = 3, 5


def transient(status):
    """Timeouts, connection errors, rate limits and server errors are retried; the same page is asked again."""
    return status.endswith('Timeout') or status.endswith('Error') or status in ('HTTP 429', 'INVALID') \
        or status.startswith('HTTP 5')


def fetch_page(http, key, address, lo, hi, token):
    protect_logs()
    opts = dict(transactionDetails='full', encoding='jsonParsed', maxSupportedTransactionVersion=1, sortOrder='asc',
                limit=PAGE, filters=dict(status='succeeded', blockTime=dict(gte=lo, lte=hi)))
    if token:
        opts['paginationToken'] = token
    try:
        resp = http.post(RPC, params={'api-key': key}, json=dict(jsonrpc='2.0', id=1,
                                                                 method='getTransactionsForAddress',
                                                                 params=[address, opts]))
    except httpx.HTTPError as exc:  # never print the exception: its text may contain the request URL
        return safe_status(type(exc).__name__), None
    if resp.status_code != 200:
        return safe_status(f'HTTP {resp.status_code}'), None
    try:
        body = resp.json()
    except ValueError:
        return 'INVALID', None
    if not isinstance(body, dict):
        return 'INVALID', None
    if 'error' in body:
        return safe_rpc_error(body['error']), None
    result = body.get('result')
    if not isinstance(result, dict) or not isinstance(result.get('data'), list):
        return 'INVALID', None
    return 'OK', result


def probe(pool, out, http, key, budget, pause):
    lo, hi = int(pool['admitted']) + WINDOW[0], int(pool['admitted']) + WINDOW[1]
    if pool['admitted'] + WINDOW[1] >= pool.get('cutoff', DEFAULT_CUTOFF):
        raise ValueError('requested window overlaps the reserved period')
    out.execute('INSERT OR REPLACE INTO pools VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, NULL, NULL)',
                (pool['track'], pool['pool'], pool['mint'], pool['admitted'], lo, hi, pool['token_vault'],
                 pool['quote_vault'], 'STARTED'))
    token, pages, n, spent = None, 0, 0, budget.used
    while True:
        if not budget.room():
            status = 'BUDGET'
            break
        for attempt in range(RETRIES + 1):
            time.sleep(pause if attempt == 0 else RETRY_SECONDS * attempt)
            status, result = fetch_page(http, key, pool['pool'], lo, hi, token)
            items = (result or {}).get('data') or []
            budget.charge('getTransactionsForAddress', status, len(items))
            if status == 'OK' or not transient(status):
                break
        if status != 'OK':
            break
        if any(not isinstance(tx, dict) or type(tx.get('blockTime')) is not int
               or not lo <= tx['blockTime'] <= hi for tx in items):
            status = 'WINDOW_MISMATCH'
            break
        pages += 1
        for tx in items:
            sig = tx['transaction']['signatures'][0]
            try:
                f = flow(tx, pool['mint'], pool['token_vault'], pool['quote_vault'])
            except (KeyError, TypeError, ValueError, IndexError):
                f = dict(wallet=None, token_delta=None, sol_delta=None, fee=None, vault_token_pre=None,
                         vault_token_post=None, vault_sol_pre=None, vault_sol_post=None)  # kept as unparsed
            if f['wallet'] is None or f['vault_token_pre'] != f['vault_token_post']:
                # raw copies only of swaps and of what could not be parsed; every transaction keeps its flow row
                out.execute('INSERT OR IGNORE INTO txs VALUES(?, ?, ?, ?, ?, ?)',
                            (pool['track'], sig, tx['slot'], tx.get('transactionIndex'), tx.get('blockTime'),
                             zlib.compress(json.dumps(tx, separators=(',', ':')).encode())))
            out.execute('INSERT OR IGNORE INTO flows VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)',
                        (pool['track'], sig, tx['slot'], tx.get('transactionIndex'), tx.get('blockTime'), f['wallet'],
                         f['token_delta'], f['sol_delta'], f['fee'], f['vault_token_pre'], f['vault_token_post'],
                         f['vault_sol_pre'], f['vault_sol_post']))
        n += len(items)
        out.commit()
        token = (result or {}).get('paginationToken')
        if not token or not items:
            status = 'DONE'
            break
    out.execute('UPDATE pools SET status=?, n_tx=?, pages=?, credits=? WHERE track=?',
                (status, n, pages, budget.used - spent, pool['track']))
    out.commit()
    return status


def report(out, source, cutoff=DEFAULT_CUTOFF, first_run=3, last_run=MAX_RUN):
    """Per pool: transactions, credits, vault chain continuity, recorder balances matched, attribution."""
    lines = []
    with closing(snapshot(source)) as src:
        for p in out.execute('SELECT * FROM pools WHERE admitted + ? < ? AND hi < ? ORDER BY admitted',
                             (WINDOW[1], cutoff, cutoff)):
            match = src.execute("""SELECT a.id FROM accounts a JOIN tracks t ON t.id=a.track
                                   WHERE t.id=? AND t.pool=? AND t.mint=? AND t.admitted=? AND t.admitted<?
                                   AND t.run BETWEEN ? AND ? AND a.role='quote_vault' AND a.address=?
                                   AND a.added<?""", (p[0], p[1], p[2], p[3], cutoff, first_run, last_run,
                                                      p[7], cutoff)).fetchone()
            if not match:
                continue
            cur = out.execute('SELECT * FROM flows WHERE track=? AND block_time BETWEEN ? AND ? '
                              'AND block_time<? ORDER BY slot, idx', (p[0], p[4], p[5], cutoff))
            columns = [c[0] for c in cur.description]
            rows = [dict(zip(columns, r)) for r in cur]
            breaks, seen = continuity(rows)
            posts = {r['vault_sol_post'] for r in rows if r['vault_sol_post'] is not None}
            states = src.execute('SELECT s.a FROM states s JOIN polls q ON q.id = s.poll WHERE s.account=? '
                                 'AND q.received BETWEEN ? AND ? AND q.received<? AND s.a IS NOT NULL',
                                 (match[0], p[3] + 5, p[3] + 300, cutoff)).fetchall()
            matched = sum(1 for (a,) in states if int(a) in posts)
            moved = [r for r in rows if r['vault_token_pre'] is not None and r['vault_token_post'] != r['vault_token_pre']]
            attributed = sum(1 for r in moved if r['token_delta'] == -(r['vault_token_post'] - r['vault_token_pre']))
            first = [r for r in moved if r['block_time'] is not None and r['block_time'] <= p[3] + 60]
            lines.append(dict(track=p[0], status=safe_status(p[8]), tx=p[9], pages=p[10], credits=p[11],
                              vault_tx=seen, chain_breaks=breaks, recorder_states=len(states),
                              recorder_matched=matched, swaps=len(moved), signer_attributed=attributed,
                              wallets=len({r['wallet'] for r in moved}), swaps_first_60s=len(first),
                              buys_first_60s=sum(1 for r in first if (r['token_delta'] or 0) > 0)))
    return lines


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument('--source', required=True, help='read-only copy of the recorder database')
    ap.add_argument('--out', default=str(ROOT / 'data' / 'wallet_probe.db'))
    ap.add_argument('--stage', type=int, choices=sorted(STAGES), required=True)
    ap.add_argument('--rps', type=float, default=2.0, help='requests per second (recorder uses 10 of 50)')
    ap.add_argument('--report-only', action='store_true')
    ap.add_argument('--config', default=str(ROOT / 'backtest.toml'))
    args = ap.parse_args(argv)
    dest = Path(args.out)
    check_target(ap, dest, [args.source, args.config])
    with Path(args.config).open('rb') as f:
        data = tomllib.load(f)['data']
    holdout = D.timestamp(data['holdout_start'])
    first, last = data['first_run'], data.get('probe_last_run', MAX_RUN)
    if first < 1 or last < first:
        ap.error('check first_run and probe_last_run in the selected configuration')
    if args.report_only:
        if not dest.is_file():
            ap.error('--report-only needs an existing archive')
        with closing(snapshot(dest)) as out:
            for line in report(out, args.source, holdout, first, last):
                print(line)
        return 0
    if not math.isfinite(args.rps) or args.rps <= 0:
        ap.error('--rps must be positive')
    pools = select(args.source, holdout, args.stage, first, last)
    if not pools:
        print('No eligible pools. Check the run range, time boundary and recorded cohorts.')
        return 0
    if dest.exists():
        # Resume only a compatible archive. Never run schema creation on an unrelated file.
        with closing(snapshot(dest)) as old:
            tables = {r[0] for r in old.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            if tables != {'pools', 'flows', 'usage', 'txs'}:
                ap.error('output is not a compatible probe archive')
            for p in pools:
                identity = old.execute('SELECT pool,mint,admitted,token_vault,quote_vault FROM pools WHERE track=?',
                                       (p['track'],)).fetchone()
                if identity and tuple(identity) != tuple(p[k] for k in
                                                       ('pool', 'mint', 'admitted', 'token_vault', 'quote_vault')):
                    ap.error('track conflicts with an existing archive, choose a new output')
    from src.risk.config import api_key
    key = api_key(ROOT)
    if not key:
        print('Missing HELIUS_API_KEY.')
        return 2
    stage = STAGES[args.stage]
    with closing(sqlite3.connect(dest)) as out:
        out.executescript(SCHEMA)
        done = {r[0] for r in out.execute("SELECT track FROM pools WHERE status='DONE' AND hi<?", (holdout,))}
        pools = [p for p in pools if p['track'] not in done][:stage['pools'] or None]
        budget = Budget(out, stage['credits'])
        print(f'stage {args.stage}: {len(pools)} pools, credit cap {stage["credits"]:,}, used so far {budget.used:,}')
        with httpx.Client(timeout=120, trust_env=False, follow_redirects=False) as http:
            for p in pools:
                status = probe(p, out, http, key, budget, 1 / args.rps)
                print(f"  pool {p['track']}: {status}, credits used {budget.used:,}")
                if status != 'DONE':
                    break
        for line in report(out, args.source, holdout, first, last):
            print(line)
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
