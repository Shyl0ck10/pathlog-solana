"""Account decoding and reserve pricing. Raw integers are stored; prices are derived offline."""
import base64
import hashlib

from src.risk.binary import address
from src.risk.vaults import PUMP, PUMP_SWAP, CPMM, discriminator, pda, pubkey_bytes

SPL_TOKEN = 'TokenkegQfeZyiNwAJbNbGKPFXCWuBvf9Ss623VQ5DA'
TOKEN_2022 = 'TokenzQdBNbLqP5VEhdkAS6EPFLC1PHnBqCXEpPxuEb'
ATA_PROGRAM = 'ATokenGPvbdGVxr1b2hvZbsiqW5xWH25efTNsLJA8knL'
WSOL = 'So11111111111111111111111111111111111111112'
USDC = 'EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v'
CURVE = discriminator('BondingCurve')
POOL_LAYOUTS = {
    # program: (account name, minimum length, (mint, vault) offsets for both sides)
    PUMP_SWAP: ('Pool', 211, ((43, 139), (75, 171))),
    CPMM: ('PoolState', 333, ((168, 72), (200, 104))),
}
I64 = 2**63


def raw(value):
    """Base64 account data from a getMultipleAccounts entry; None for a missing account."""
    if value is None:
        return None
    data = value.get('data')
    if not isinstance(data, list) or len(data) != 2 or data[1] != 'base64':
        raise ValueError('Expected base64 account data')
    return base64.b64decode(data[0], validate=True)


def u64(data, offset):
    return int.from_bytes(data[offset:offset+8], 'little')


def store_int(n):
    # SQLite integers are signed 64-bit; larger u64 values are kept exactly as text.
    return n if n < I64 else str(n)


def token_account(data):
    if len(data) < 165:
        raise ValueError('Short token account')
    return dict(mint=address(data[0:32]), owner=address(data[32:64]), amount=u64(data, 64))


def mint_account(data, program):
    if program not in (SPL_TOKEN, TOKEN_2022) or len(data) < 82 or data[45] != 1:
        raise ValueError('Not an initialized mint')
    tag = lambda o: int.from_bytes(data[o:o+4], 'little')
    if tag(0) not in (0, 1) or tag(46) not in (0, 1):
        raise ValueError('Invalid mint option tag')
    return dict(supply=u64(data, 36), decimals=data[44], mint_authority=bool(tag(0)),
                freeze_authority=bool(tag(46)), program=program)


def curve(data):
    if len(data) < 49 or data[:8] != CURVE or data[48] not in (0, 1):
        raise ValueError('Not a Pump.fun bonding curve')
    return dict(virtual_token=u64(data, 8), virtual_sol=u64(data, 16), real_token=u64(data, 24),
                real_sol=u64(data, 32), supply=u64(data, 40), complete=bool(data[48]),
                creator=address(data[49:81]) if len(data) >= 81 and any(data[49:81]) else None)


def pool(data, program, mint):
    """Vaults of a constant-product pool. The tracked mint must be one of the two sides."""
    name, minimum, sides = POOL_LAYOUTS[program]
    if len(data) < minimum or data[:8] != discriminator(name):
        raise ValueError('Pool layout mismatch')
    pairs = [(address(data[m:m+32]), address(data[v:v+32])) for m, v in sides]
    mints = [p[0] for p in pairs]
    if mint not in mints or mints[0] == mints[1]:
        raise ValueError('Pool does not contain the tracked mint')
    token = next(p for p in pairs if p[0] == mint)
    quote = next(p for p in pairs if p[0] != mint)
    return dict(token_vault=token[1], quote_vault=quote[1], quote_mint=quote[0])


def curve_address(mint):
    return pda([b'bonding-curve', pubkey_bytes(mint)], PUMP)


def ata(owner, mint, token_program):
    return pda([pubkey_bytes(owner), pubkey_bytes(token_program), pubkey_bytes(mint)], ATA_PROGRAM)


def sample(seed, cohort, mint, share):
    """Deterministic, reproducible inclusion independent of any market property."""
    if share >= 1:
        return True
    digest = hashlib.sha256(f'{seed}|{cohort}|{mint}'.encode()).digest()
    return int.from_bytes(digest[:8], 'big') / 2**64 < share


# Standard Pump.fun curve start: 1,073,000,000 virtual and 793,100,000 real tokens (6 decimals),
# 30 virtual SOL. The token side holds on every curve observed in the pilot; the quote side does not.
CURVE_VIRTUAL_TOKEN, CURVE_REAL_TOKEN, CURVE_VIRTUAL_SOL = 1_073_000_000_000_000, 793_100_000_000_000, 30_000_000_000


def curve_progress(state):
    """Tokens bought out of the curve so far (quote-currency independent)."""
    return CURVE_REAL_TOKEN - state['real_token']


def sold_for_sol(sol):
    """Tokens bought out of a standard SOL curve once it holds `sol` real SOL."""
    vt = CURVE_VIRTUAL_TOKEN * CURVE_VIRTUAL_SOL // (CURVE_VIRTUAL_SOL + int(sol * 1e9))
    return CURVE_VIRTUAL_TOKEN - vt


def sol_quoted(state, lamports=None):
    """True if this curve state is consistent with SOL pricing. A SOL curve holds its real SOL reserve
    as lamports (plus rent, fees and stray transfers, so lamports may exceed it); a curve priced in
    another token holds only rent. Without lamports (pilot databases), the 30-SOL virtual offset or a
    plausible SOL reserve size is used. A state with no real reserve yet cannot tell them apart."""
    if lamports is not None:
        return lamports + 1_000_000 >= state['real_sol']
    return state['virtual_sol'] - state['real_sol'] == CURVE_VIRTUAL_SOL or state['virtual_sol'] < 10**12


def pumpswap_virtual(data):
    """(flag, virtual quote reserve) of a PumpSwap pool account, or None for older, shorter layouts.

    Found in run 3, not documented by us: a signed 128-bit value at offset 245 is added to the quote
    vault when the pool prices a swap (graduated Pump.fun pools: ~17.5 SOL). The byte at 243 is 1 on
    pools of tokens with a non-standard supply; those have no virtual reserve and are not modelled yet.
    """
    if len(data) < 261:
        return None
    return data[243], int.from_bytes(data[245:261], 'little', signed=True)


def leg_quote_mint(route, pool, mint):
    """Quote mint of a pool as Jupiter traded it: the other side of a route leg on that pool."""
    for leg in route or []:
        if isinstance(leg, dict) and leg.get('amm') == pool:
            if leg.get('input') == mint:
                return leg.get('output')
            if leg.get('output') == mint:
                return leg.get('input')
    return None


# Pricing for offline analysis. fee_bps is charged on the input side (constant product).
def cp_out(reserve_in, reserve_out, amount_in, fee_bps):
    if reserve_in <= 0 or reserve_out <= 0 or amount_in <= 0:
        return 0
    net = amount_in * (10_000 - fee_bps) // 10_000
    return reserve_out * net // (reserve_in + net)


def curve_sell(state, tokens, fee_bps):
    """Lamports received for selling tokens into a Pump.fun curve, fee on the SOL output."""
    if state['virtual_token'] <= 0 or tokens <= 0:
        return 0
    gross = state['virtual_sol'] * tokens // (state['virtual_token'] + tokens)
    return min(gross, state['real_sol']) * (10_000 - fee_bps) // 10_000


def curve_buy(state, lamports, fee_bps):
    net = lamports * 10_000 // (10_000 + fee_bps)
    if state['virtual_sol'] <= 0 or net <= 0:
        return 0
    return min(state['virtual_token'] * net // (state['virtual_sol'] + net), state['real_token'])
