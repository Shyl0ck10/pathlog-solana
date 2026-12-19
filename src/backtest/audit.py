"""File identity guards and a local, append-only-by-convention validation journal."""
from contextlib import contextmanager
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import uuid

ROOT = Path(__file__).resolve().parents[2]


def aliases(path, sources):
    dst = Path(path)
    return any(dst.resolve() == src.resolve() or
               (dst.exists() and src.exists() and dst.samefile(src)) for src in map(Path, sources))


def check_target(parser, dest, inputs, *, fresh=False):
    """Protect database files, SQLite sidecars and aliases, including hard links."""
    dest = Path(dest)
    protected = [Path(str(p) + ext) for p in inputs for ext in ('', '-wal', '-shm', '-journal')]
    if dest.is_symlink() or aliases(dest, protected):
        parser.error('output conflicts with an input or symbolic link')
    if fresh and dest.exists():
        parser.error('output exists, choose a new file name')


def digest(path):
    with path.open('rb') as source:
        return hashlib.file_digest(source, 'sha256').hexdigest()


def code_id():
    paths = [ROOT / p for p in ('backtest.py', 'lp_test.py', 'src/recorder/layouts.py',
                                'src/risk/binary.py', 'src/risk/vaults.py')]
    paths.extend((ROOT / 'src/backtest').glob('*.py'))
    manifest = {p.relative_to(ROOT).as_posix(): digest(p) for p in paths}
    return hashlib.sha256(json.dumps(manifest, sort_keys=True).encode()).hexdigest()


def stamps(files):
    result = {}
    for key, path in files.items():
        try:
            s = path.stat()
            # SQLite can create an empty WAL on a read-only connection.
            result[key] = (s.st_dev, s.st_ino, s.st_size, s.st_mtime_ns) if s.st_size or key == 'database' else None
        except FileNotFoundError:
            result[key] = None
    return result


@contextmanager
def validation(enabled, journal, path, config_bytes, **options):
    """Log both successful and interrupted looks. Only enabled by explicit --holdout."""
    if not enabled:
        yield
        return
    journal = Path(journal)
    journal.parent.mkdir(parents=True, exist_ok=True)
    run = uuid.uuid4().hex
    prior = 0
    if journal.exists():
        with journal.open(encoding='utf-8') as f:
            for line in f:
                try:
                    row = json.loads(line)
                except ValueError:  # v0.1 legacy entries were one text line per look
                    prior += bool(line.strip())
                else:
                    prior += row.get('event') == 'started'

    def append(event, **extra):
        record = dict(event=event, run=run, utc=datetime.now(timezone.utc).isoformat(), **extra)
        with journal.open('a', encoding='utf-8') as f:
            f.write(json.dumps(record, sort_keys=True) + '\n')
            f.flush()
            os.fsync(f.fileno())

    db = Path(path).resolve()
    files = {'database': db, 'wal': Path(str(db) + '-wal'), 'journal': Path(str(db) + '-journal')}
    before = stamps(files)
    append('started', config_sha256=hashlib.sha256(config_bytes).hexdigest(),
           code_sha256=code_id(), options=options)
    print(f'HOLDOUT evaluation #{prior + 1}. Local journal: {journal}')
    identity = {}
    try:
        for kind, file in files.items():
            if before[kind] is not None:
                identity[kind] = digest(file)
        if before != stamps(files):
            raise RuntimeError('database changed while hashing. Use a stable snapshot.')
        yield
        if before != stamps(files):
            raise RuntimeError('database changed during validation. Result is not reproducible.')
    except BaseException as exc:
        append('failed', data_sha256=identity, failure=type(exc).__name__)
        raise
    else:
        append('completed', data_sha256=identity)
