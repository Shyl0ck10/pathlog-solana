import os
from pathlib import Path


def api_key(root=None, name='HELIUS_API_KEY'):
    # Minimal .env reader; no interpolation, execution, or secret logging.
    value = os.environ.get(name, '').strip()
    path = Path(root or Path(__file__).resolve().parents[2]) / '.env'
    if name not in os.environ and path.exists():
        for line in path.read_text(encoding='utf-8-sig').splitlines():
            key, sep, raw = line.strip().partition('=')
            if sep and key.strip() == name:
                value = raw.strip().strip('"').strip("'")
                break
    return value if value and value not in ('YOUR_API_KEY', 'your_api_key_here') else None
