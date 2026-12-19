"""Recorder settings with bounds. Invalid settings stop the recorder before any network use."""
import copy
import tomllib
from pathlib import Path

METHODS = ('reserves', 'screen', 'quotes')
KINDS = ('TOKEN_CREATED', 'MIGRATION', 'POOL_CREATED', 'CURVE_CREATED')
PROTOCOLS = ('Pump.fun', 'PumpSwap', 'Raydium CPMM', 'Raydium CLMM', 'Meteora DBC', 'Meteora DAMM v2')
# Venues whose reserves are decoded from account data. Others are priced by Jupiter only.
RESERVE_PROTOCOLS = {'Pump.fun', 'PumpSwap', 'Raydium CPMM'}


def _num(section, key, low, high):
    value = section[key]
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not low <= value <= high:
        raise ValueError(f'Invalid recorder setting: {key}')
    return value


def validate(cfg):
    r, b, q, m = cfg['recorder'], cfg['budget'], cfg['quotes'], cfg['model']
    for key, low, high in [('tick_seconds', .05, 2), ('fast_seconds', .2, 10), ('idle_seconds', .5, 60),
                           ('idle_after_seconds', 1, 600), ('slow_seconds', 1, 120), ('screen_seconds', 1, 120),
                           ('batch_size', 1, 100), ('max_tracks', 1, 1000), ('max_parallel_polls', 1, 10),
                           ('holders', 0, 20), ('sol_price_seconds', 5, 600), ('priority_fee_seconds', 10, 3600),
                           ('stall_seconds', 10, 600)]:
        _num(r, key, low, high)
    if r['idle_seconds'] < r['fast_seconds']:
        raise ValueError('idle_seconds must not be shorter than fast_seconds')
    _num(b, 'helius_rps', 1, 50)
    _num(b, 'jupiter_rps', .1, 10)
    _num(b, 'helius_day_credits', 1, 10_000_000)
    _num(b, 'jupiter_day_credits', 1, 25_000_000)
    _num(b, 'soft_percent', 10, 100)
    _num(q, 'position_usdc', 1, 10_000)
    for size in q['entry_sizes_usdc']:
        if isinstance(size, bool) or not isinstance(size, (int, float)) or not 1 <= size <= 100_000:
            raise ValueError('Invalid entry size')
    if q['position_usdc'] not in q['entry_sizes_usdc']:
        raise ValueError('position_usdc must be one of entry_sizes_usdc')
    for key, low, high in [('path_seconds', 1, 600), ('calibration_seconds', 5, 3600), ('late_seconds', 1, 120),
                           ('entry_retries', 0, 20), ('entry_retry_seconds', 1, 300),
                           ('new_token_delay_seconds', 0, 60), ('failing_sell_after', 1, 100),
                           ('failing_sell_seconds', 5, 3600)]:
        _num(q, key, low, high)
    for key in ('pump_curve_fee_bps', 'pumpswap_fee_bps', 'pumpswap_graduated_fee_bps', 'cpmm_fee_bps'):
        _num(m, key, 0, 1000)
    names = set()
    for c in cfg['cohort']:
        if c['name'] in names or not c['name'].isidentifier():
            raise ValueError('Cohort names must be unique identifiers')
        names.add(c['name'])
        if c['method'] not in METHODS or not c['kinds'] or not c['protocols']:
            raise ValueError(f'Invalid cohort {c["name"]}')
        if set(c['kinds']) - set(KINDS) or set(c['protocols']) - set(PROTOCOLS):
            raise ValueError(f'Unknown kind or protocol in cohort {c["name"]}')
        if c['method'] in ('reserves', 'screen') and set(c['protocols']) - RESERVE_PROTOCOLS:
            raise ValueError(f'Cohort {c["name"]}: reserve decoding is not available for these protocols')
        if c['method'] == 'screen' and c['protocols'] != ['Pump.fun']:
            raise ValueError('Screening supports Pump.fun curves only')
        _num(c, 'sample', 0, 1)
        _num(c, 'seconds', 10, 86400)
        _num(c, 'max', 1, 5000)
        if 'calibration_seconds' in c:
            _num(c, 'calibration_seconds', 5, 3600)
        if c['method'] == 'screen':
            _num(c, 'promote_sol', .01, 1000)
            _num(c, 'promoted_seconds', 10, 86400)
            _num(c, 'max_promoted', 1, 1000)
    return cfg


def load(path):
    with Path(path).open('rb') as f:
        return validate(tomllib.load(f))


def pilot(cfg):
    """Short tracks and smaller caps; the cohort order and sampling stay unchanged."""
    p = cfg['pilot']
    out = copy.deepcopy(cfg)
    for c in out['cohort']:
        c['seconds'] = p['screen_seconds'] if c['method'] == 'screen' else p['track_seconds']
        if c['method'] == 'screen':
            c['promoted_seconds'] = p['track_seconds']
            c['max_promoted'] = max(1, int(c['max_promoted'] * p['max_scale']))
        c['max'] = max(1, int(c['max'] * p['max_scale']))
    out['recorder']['max_tracks'] = max(1, int(cfg['recorder']['max_tracks'] * p['max_scale']))
    out['budget']['helius_day_credits'] = p['helius_day_credits']
    out['budget']['jupiter_day_credits'] = p['jupiter_day_credits']
    return validate(out)
