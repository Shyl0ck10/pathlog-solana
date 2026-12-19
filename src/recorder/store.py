"""Separate recorder database for discovery decisions, polls and scheduled quote observations."""
from array import array
import json
import sqlite3
import time

from .safety import safe_status, stored_settings

SCHEMA = """
PRAGMA journal_mode=WAL;
PRAGMA synchronous=NORMAL;
CREATE TABLE IF NOT EXISTS runs(id INTEGER PRIMARY KEY, started REAL NOT NULL, ended REAL, mode TEXT NOT NULL,
    reason TEXT, config TEXT NOT NULL);
-- Every discovery event and the cohort decision, including tokens that were not tracked.
CREATE TABLE IF NOT EXISTS discoveries(id INTEGER PRIMARY KEY, run INTEGER NOT NULL, received REAL NOT NULL,
    slot INTEGER, chain REAL, signature TEXT, kind TEXT, protocol TEXT, mint TEXT, pool TEXT, creator TEXT,
    decision TEXT NOT NULL, cohort TEXT, track INTEGER, quote_mint TEXT);
CREATE INDEX IF NOT EXISTS discoveries_run ON discoveries(run, received);
CREATE INDEX IF NOT EXISTS discoveries_mint ON discoveries(mint);
CREATE TABLE IF NOT EXISTS tracks(id INTEGER PRIMARY KEY, run INTEGER NOT NULL, cohort TEXT NOT NULL,
    method TEXT NOT NULL, mint TEXT NOT NULL, pool TEXT NOT NULL, protocol TEXT NOT NULL, kind TEXT NOT NULL,
    discovered REAL NOT NULL, discovered_slot INTEGER, chain REAL, admitted REAL NOT NULL, ends REAL NOT NULL,
    promoted REAL, ended REAL, end_reason TEXT, creator TEXT, quote_mint TEXT, decimals INTEGER,
    token_program TEXT, position_atomic TEXT, info TEXT);
CREATE INDEX IF NOT EXISTS tracks_run ON tracks(run, cohort);
CREATE TABLE IF NOT EXISTS accounts(id INTEGER PRIMARY KEY, track INTEGER NOT NULL, address TEXT NOT NULL,
    role TEXT NOT NULL, class TEXT NOT NULL, added REAL NOT NULL, removed REAL, owner TEXT, UNIQUE(track, address));
-- One row per getMultipleAccounts call. members: uint32 account ids, the accounts confirmed at slot.
CREATE TABLE IF NOT EXISTS polls(id INTEGER PRIMARY KEY, run INTEGER NOT NULL, due REAL NOT NULL,
    requested REAL NOT NULL, received REAL, slot INTEGER, status TEXT NOT NULL, members BLOB NOT NULL);
CREATE INDEX IF NOT EXISTS polls_run ON polls(run, requested);
-- Written only when the decoded value changes. flag: -1 missing account, 1 curve complete.
-- e: account lamports for Pump.fun curves (SOL-quoted curves hold real_sol as lamports).
CREATE TABLE IF NOT EXISTS states(poll INTEGER NOT NULL, account INTEGER NOT NULL, a, b, c, d, flag INTEGER, e);
CREATE INDEX IF NOT EXISTS states_account ON states(account, poll);
CREATE TABLE IF NOT EXISTS quotes(id INTEGER PRIMARY KEY, track INTEGER NOT NULL, kind TEXT NOT NULL,
    size_usdc REAL, due REAL NOT NULL, requested REAL, received REAL, status TEXT NOT NULL, input_mint TEXT,
    output_mint TEXT, in_atomic TEXT, out_atomic TEXT, impact TEXT, route TEXT, fees TEXT, http INTEGER, error TEXT);
CREATE INDEX IF NOT EXISTS quotes_track ON quotes(track, due);
CREATE TABLE IF NOT EXISTS references_(id INTEGER PRIMARY KEY, run INTEGER NOT NULL, at REAL NOT NULL,
    kind TEXT NOT NULL, status TEXT NOT NULL, value REAL, slot INTEGER, payload TEXT);
CREATE TABLE IF NOT EXISTS connections(id INTEGER PRIMARY KEY, run INTEGER NOT NULL, at REAL NOT NULL,
    state TEXT NOT NULL, slot INTEGER, detail TEXT);
CREATE TABLE IF NOT EXISTS gaps(id INTEGER PRIMARY KEY, run INTEGER NOT NULL, kind TEXT NOT NULL,
    start REAL NOT NULL, end REAL, start_slot INTEGER, end_slot INTEGER, detail TEXT);
CREATE TABLE IF NOT EXISTS usage(run INTEGER NOT NULL, minute INTEGER NOT NULL, provider TEXT NOT NULL,
    method TEXT NOT NULL, status TEXT NOT NULL, calls INTEGER NOT NULL, credits INTEGER NOT NULL,
    PRIMARY KEY(run, minute, provider, method, status));
"""


# Columns added after the first pilot; older databases are extended in place.
ADDED = {'states': ['e'], 'quotes': ['error TEXT'], 'discoveries': ['quote_mint TEXT']}


def connect(path):
    db = sqlite3.connect(path, timeout=5)
    db.row_factory = sqlite3.Row
    db.executescript(SCHEMA)
    for table, columns in ADDED.items():
        have = {r[1] for r in db.execute(f'PRAGMA table_info({table})')}
        for column in columns:
            if column.split()[0] not in have:
                db.execute(f'ALTER TABLE {table} ADD COLUMN {column}')
    db.commit()
    return db


def members(ids):
    return array('I', ids).tobytes()


def unpack(blob):
    out = array('I')
    out.frombytes(blob)
    return out.tolist()


class Store:
    def __init__(self, db):
        self.db = db
        self.run = None
        self.last_commit = time.time()

    def start(self, mode, config):
        self.run = self.db.execute('INSERT INTO runs(started,mode,config) VALUES(?,?,?)',
                                   (time.time(), mode, json.dumps(stored_settings(config), sort_keys=True))).lastrowid
        self.db.commit()
        return self.run

    def finish(self, reason):
        now = time.time()
        self.db.execute("UPDATE tracks SET ended=?, end_reason='RUN_STOPPED' WHERE run=? AND ended IS NULL",
                        (now, self.run))
        self.db.execute('UPDATE accounts SET removed=? WHERE removed IS NULL AND track IN '
                        '(SELECT id FROM tracks WHERE run=?)', (now, self.run))
        self.db.execute('UPDATE gaps SET end=? WHERE run=? AND end IS NULL', (now, self.run))
        self.db.execute('UPDATE runs SET ended=?, reason=? WHERE id=?', (now, reason, self.run))
        self.db.commit()

    def flush(self, force=False):
        now = time.time()
        if force or now - self.last_commit >= 1:
            self.db.commit()
            self.last_commit = now

    def execute(self, sql, args=()):
        return self.db.execute(sql, args)

    def connection(self, state, slot=None, detail=''):
        self.db.execute('INSERT INTO connections(run,at,state,slot,detail) VALUES(?,?,?,?,?)',
                        (self.run, time.time(), state, slot, detail))

    def usage(self, provider, method, status, credits, calls=1, *, at=None):
        status = safe_status(status)
        minute = int((time.time() if at is None else at) // 60)
        self.db.execute("""INSERT INTO usage(run,minute,provider,method,status,calls,credits) VALUES(?,?,?,?,?,?,?)
            ON CONFLICT(run,minute,provider,method,status) DO UPDATE SET calls=calls+excluded.calls,
            credits=credits+excluded.credits""", (self.run, minute, provider, method, status, calls, credits))
