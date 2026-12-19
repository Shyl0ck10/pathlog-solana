from dataclasses import dataclass, field, asdict
from datetime import datetime, timezone
import math


def utcnow():
    return datetime.now(timezone.utc)


def stamp(value=None):
    return (value or utcnow()).isoformat()


def number(value):
    if value is None or isinstance(value, bool):
        return None
    try:
        result = float(value)
        return result if math.isfinite(result) else None
    except (ValueError, TypeError, OverflowError):
        return None


def timestamp(value, milliseconds=False):
    try:
        if value is None:
            return None
        dt = (datetime.fromtimestamp(float(value) / 1000, timezone.utc)
              if milliseconds else datetime.fromisoformat(value.replace('Z', '+00:00')))
        return dt.astimezone(timezone.utc).isoformat() if dt.tzinfo else None
    except (ValueError, TypeError, AttributeError, OverflowError, OSError):
        return None


@dataclass
class Snapshot:
    mint: str
    pool: str
    source: str
    observed_at: str
    name: str | None = None
    symbol: str | None = None
    dex: str | None = None
    price: float | None = None
    market_cap: float | None = None
    fdv: float | None = None
    liquidity: float | None = None
    created_at: str | None = None
    volumes: dict = field(default_factory=dict)
    buys: dict = field(default_factory=dict)
    sells: dict = field(default_factory=dict)
    changes: dict = field(default_factory=dict)
    websites: list | None = None
    socials: list | None = None
    upstream_cache_age_seconds: float | None = None

    def age(self, now):
        return ((now - datetime.fromisoformat(self.created_at)).total_seconds() / 60
                if self.created_at else None)

    def fresh(self, now, seconds):
        age = (now - datetime.fromisoformat(self.observed_at)).total_seconds()
        return age >= 0 and age + (self.upstream_cache_age_seconds or 0) <= seconds

    def to_dict(self):
        return asdict(self)
