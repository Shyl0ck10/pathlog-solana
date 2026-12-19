"""Only local status classes may reach recorder diagnostics. Never retain provider error text."""
import hashlib
import logging
import math
import re

RPC_CODES = {-32700, -32600, -32601, -32602, -32603, -32001, -32002, -32004, -32005, -32007, -32009}
QUOTE_CODES = frozenset({'TOKEN_NOT_TRADABLE', 'NO_ROUTES_FOUND', 'COULD_NOT_FIND_ANY_ROUTE',
                         'ROUTE_PLAN_DOES_NOT_CONSUME_ALL_THE_AMOUNT', 'NOT_SUPPORTED', 'INVALID_TOKEN'})
STATUS = QUOTE_CODES | {'RPC_ERROR', 'PROVIDER_ERROR', 'HTTP_ERROR', 'INVALID', 'OK', 'SENT', 'DELIVERED',
                         'NO_ROUTE', 'QUOTE_RESTRICTED', 'QUOTED', 'MISSED_LATE', 'STARTED', 'DONE', 'BUDGET',
                         'ReadTimeout', 'WriteTimeout', 'ConnectTimeout', 'PoolTimeout', 'TimeoutException',
                         'ReadError', 'WriteError', 'ConnectError', 'RemoteProtocolError', 'HTTPError',
                         'WINDOW_MISMATCH', 'WINDOW_REJECTED'}


def safe_rpc_error(err):
    code = err.get('code') if isinstance(err, dict) else None
    return f'RPC {code}' if type(code) is int and code in RPC_CODES else 'RPC_ERROR'


def safe_status(value):
    """Also safe on old records that contain arbitrary provider text."""
    if isinstance(value, str) and (value in STATUS or re.fullmatch(r'HTTP [1-5][0-9]{2}', value)
                                   or value in {f'RPC {n}' for n in RPC_CODES}):
        return value
    return 'PROVIDER_ERROR'


def _outside_transport(record):
    return record.name.partition('.')[0] not in ('httpx', 'httpcore', 'websockets')


def protect_logs():
    """Disable transport debug/access logs including headers, URLs and WebSocket frames.

    Existing child loggers can have independent handlers. A non-propagating namespace with
    a null handler also catches new child loggers created lazily by the transports.
    """
    roots = ('httpx', 'httpcore', 'websockets')
    for root in roots:
        logger = logging.getLogger(root)
        logger.propagate = False
        logger.disabled = True
        logger.setLevel(logging.CRITICAL + 1)
        if not any(isinstance(h, logging.NullHandler) for h in logger.handlers):
            logger.addHandler(logging.NullHandler())
    for name, logger in list(logging.root.manager.loggerDict.items()):
        if isinstance(logger, logging.Logger) and name.partition('.')[0] in roots:
            logger.disabled = True
            for handler in logger.handlers:
                handler.addFilter(_outside_transport)


PUBLIC_COHORTS = {'graduated', 'curve_sample', 'curve_screen', 'cpmm', 'pumpswap_other', 'meteora_sample'}


def public_cohort(name):
    if name is None or name in PUBLIC_COHORTS:
        return name
    return 'custom_' + hashlib.sha256(name.encode()).hexdigest()[:12]


# Persist numeric recorder settings and public cohort identifiers only. No free-form
# values, local paths, sample seeds, HTTP configuration or custom extension sections.
NUMERIC = {
    'recorder': 'tick_seconds fast_seconds idle_seconds idle_after_seconds slow_seconds screen_seconds '
                'batch_size max_tracks max_parallel_polls holders sol_price_seconds priority_fee_seconds stall_seconds',
    'budget': 'helius_rps jupiter_rps helius_day_credits jupiter_day_credits soft_percent',
    'quotes': 'position_usdc path_seconds calibration_seconds late_seconds entry_retries entry_retry_seconds '
              'new_token_delay_seconds failing_sell_after failing_sell_seconds',
    'model': 'pump_curve_fee_bps pumpswap_fee_bps pumpswap_graduated_fee_bps cpmm_fee_bps',
    'cohort': 'sample seconds max calibration_seconds promote_sol promoted_seconds max_promoted',
}


def stored_settings(config):
    def numeric(section, values):
        return {k: values[k] for k in NUMERIC[section].split()
                if type(values.get(k)) in (int, float) and math.isfinite(values[k])}

    out = {s: numeric(s, config[s]) for s in NUMERIC if s != 'cohort' and s in config}
    if 'quotes' in config:
        out['quotes']['entry_sizes_usdc'] = [x for x in config['quotes'].get('entry_sizes_usdc', ())
                                             if type(x) in (float, int) and math.isfinite(x)]
    if 'cohort' in config:
        out['cohort'] = [dict(numeric('cohort', c), name=public_cohort(c['name'])) for c in config['cohort']
                         if isinstance(c.get('name'), str) and c['name'].isidentifier()]
    return out
