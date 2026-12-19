import logging
from logging.handlers import RotatingFileHandler, TimedRotatingFileHandler
import os
from pathlib import Path
import time


class InstanceLock:
    """OS-owned advisory lock: released even if the process crashes."""
    def __init__(self, path):
        self.path, self.file = Path(path), None

    def __enter__(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.file = self.path.open('a+b')
        self.file.seek(0, 2)
        if self.file.tell() == 0:
            self.file.write(b'0')
            self.file.flush()
        self.file.seek(0)
        try:
            if os.name == 'nt':
                import msvcrt
                msvcrt.locking(self.file.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(self.file.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            self.file.close()
            self.file = None
            raise RuntimeError('Another scanner instance is already using this database.')
        return self

    def __exit__(self, *args):
        if self.file:
            self.file.seek(0)
            if os.name == 'nt':
                import msvcrt
                msvcrt.locking(self.file.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                import fcntl
                fcntl.flock(self.file.fileno(), fcntl.LOCK_UN)
            self.file.close()
            self.file = None


def setup_logging(root):
    folder = Path(root) / 'logs'
    folder.mkdir(exist_ok=True)
    handler = TimedRotatingFileHandler(folder / 'scanner.log', when='midnight',
                                       backupCount=14, encoding='utf-8', utc=True)
    formatter = logging.Formatter('%(asctime)sZ %(levelname)s %(name)s %(message)s')
    formatter.converter = time.gmtime
    handler.setFormatter(formatter)
    logging.basicConfig(level=logging.INFO, handlers=[handler], force=True)
    logging.getLogger('httpx').setLevel(logging.WARNING)
    diagnostic = logging.getLogger('scanner.market_diagnostics')
    for previous in diagnostic.handlers[:]:
        diagnostic.removeHandler(previous)
        previous.close()
    diagnostics_handler=RotatingFileHandler(folder/'market-diagnostics.log',maxBytes=256*1024,
                                             backupCount=2,encoding='utf-8')
    diagnostics_handler.setFormatter(formatter)
    diagnostic.addHandler(diagnostics_handler)
    diagnostic.setLevel(logging.INFO)
    diagnostic.propagate=False
