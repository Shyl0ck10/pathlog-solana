"""Only successful confirmed transactions and program-specific named accounts."""
from collections import defaultdict
import re
from src.providers.jupiter import USDC
from src.risk.vaults import pda, PUMP, PUMP_SWAP, CPMM, DBC, DAMM, CLMM, pubkey_bytes

MAYHEM_AUTHORITY = pda([b'sol-vault'],'MAyhSmzXzV1pTf7LsNkrNwkWKTo4ougAJ1PPg47MD4e')
SOL = 'So11111111111111111111111111111111111111112'
UNITS = {SOL:9, USDC:6}
NAMES = {PUMP:'Pump.fun', PUMP_SWAP:'PumpSwap', CPMM:'Raydium CPMM',
         CLMM:'Raydium CLMM', DBC:'Meteora DBC', DAMM:'Meteora DAMM v2'}
CREATE = {
    PUMP: {'create':'TOKEN_CREATED','create_v2':'TOKEN_CREATED','migrate':'MIGRATION','migrate_v2':'MIGRATION'},
    PUMP_SWAP: {'create_pool':'POOL_CREATED'},
    CPMM: {'initialize':'POOL_CREATED','initialize_v2':'POOL_CREATED','initialize_with_permission':'POOL_CREATED'},
    CLMM: {'create_pool':'POOL_CREATED'},
    DBC: {'initialize_virtual_pool_with_spl_token':'CURVE_CREATED',
          'initialize_virtual_pool_with_token2022':'CURVE_CREATED',
          'initialize_virtual_pool_with_token2022_transfer_hook':'CURVE_CREATED',
          'migration_damm_v2':'MIGRATION'},
    DAMM: {k:'POOL_CREATED' for k in ('initialize_pool','initialize_customizable_pool','initialize_pool_with_dynamic_config')}
}
TRADES = {
    PUMP: 'buy sell buy_exact_sol_in buy_v2 buy_v3 buy_exact_quote_in_v2 buy_exact_quote_in_v3 sell_v2 sell_v3',
    PUMP_SWAP: 'buy sell buy_exact_quote_in buy_v2 sell_v2 buy_exact_quote_in_v2',
    CPMM: 'swap_base_input swap_base_output', CLMM:'swap swap_v2',
    DBC:'swap swap2 swap2_with_transfer_hook', DAMM:'swap swap2'
}


def norm(name):
    return name.replace('_','').lower()


def subscription(pools=(), programs=None):
    active = [k for k in CREATE if not programs or k in programs]
    if not active:
        raise ValueError('No supported programs')
    names = [TRADES[k] if pools else CREATE[k] for k in active]
    instructions = sorted({i for row in names for i in (row.split() if pools else row)})
    result = dict(programs=active,instructionNames=instructions)
    if pools:
        result['accounts'] = {'include':list(pools)}
    return result


def pair(roles):
    for a,b in [('mint','quote_mint'),('base_mint','quote_mint'),('token_0_mint','token_1_mint'),
                ('token_mint_0','token_mint_1'),('token_a_mint','token_b_mint'),
                ('input_token_mint','output_token_mint')]:
        if roles.get(a):
            x,y = roles[a],roles.get(b)
            if x in UNITS:
                return y,x
            return x,y
    return None,None


def decode(value):
    tx = value['transaction']
    if tx.get('status')!='ok' or tx.get('error') is not None:
        return
    sig, slot = tx['signature'], tx['slot']
    if tx.get('blockTime') is not None and type(tx['blockTime'])!=int:
        raise ValueError('Malformed block time')
    if type(slot)!=int or slot<=0 or not re.fullmatch('[1-9A-HJ-NP-Za-km-z]{64,90}',sig):
        raise ValueError('Invalid transaction')
    instructions = value['instructions']
    trades = sum(1 for i in instructions if i.get('programId') in TRADES and
                 norm(i.get('instructionName') or '') in {norm(n) for n in TRADES[i['programId']].split()})
    for ix in instructions:
        program = ix.get('programId')
        if program not in CREATE:
            continue
        name = norm(ix.get('instructionName') or '')
        kind = next((v for k,v in CREATE[program].items() if norm(k)==name),None)
        if name in {norm(x) for x in TRADES[program].split()}:
            kind = 'TRADE'
        if not kind:
            continue
        decoded = ix.get('decoded') or {}
        accounts = decoded.get('accounts') or []
        roles = {norm(a['name']):a['pubkey'] for a in accounts if a.get('name')}
        roles = {k:roles.get(norm(k)) for k in ('mint','base_mint','quote_mint','token_0_mint','token_1_mint',
            'token_mint_0','token_mint_1','token_a_mint','token_b_mint','input_token_mint','output_token_mint',
            'pool','pool_state','bonding_curve','user','payer','creator')}
        mint,quote = pair(roles)
        pool = roles['pool'] or roles['pool_state'] or roles['bonding_curve']
        if not mint or mint in UNITS or not pool or mint==pool:
            continue
        pubkey_bytes(mint)
        pubkey_bytes(pool)
        key = f"{sig}/{ix['instructionIndex']}/{ix.get('innerInstructionIndex')}/{program}"
        wallet = side = flow = price = creator = base_raw = places = None
        initial = None
        if kind=='TOKEN_CREATED':
            for emission in (decoded.get('events') or []):
                if not isinstance(emission,dict) or norm(emission.get('name',''))!='createevent':
                    continue
                fields = emission.get('data') or {}
                if fields.get('mint')==mint and fields.get('bonding_curve')==pool:
                    amount = str(fields.get('real_token_reserves',''))
                    if amount.isdigit() and 0<int(amount)<2**64:
                        initial = amount
        if kind in ('TOKEN_CREATED','CURVE_CREATED'):
            # A launch signer, fee payer and creator may be three different addresses.
            if roles['user'] and any(a.get('isSigner') is True and a.get('pubkey')==roles['user'] for a in accounts):
                wallet = roles['user']
            args = decoded.get('args') or {}
            creator = (args.get('creator') if isinstance(args,dict) else None) or (roles['creator'] if program==DBC else None)
            if not isinstance(creator,str):
                creator = None
        if kind=='TRADE':
            actor = roles['user'] if program in (PUMP,PUMP_SWAP) else roles['user'] or roles['payer']
            if program in (PUMP,PUMP_SWAP) and actor==MAYHEM_AUTHORITY:
                # A program PDA can sign an inner instruction without signing the outer tx.
                wallet = actor
            if any(a.get('isSigner') is True and a.get('pubkey')==actor for a in accounts):
                wallet = actor
            data = (ix.get('summary') or {}).get('parsedData') or {}
            if not data and trades==1:
                summary = (tx.get('summary') or {}).get('parsedData') or {}
                if summary.get('type')=='swap' and not summary.get('inner_swaps'):
                    data = summary
            src,dst = data.get('input_mint'),data.get('output_mint')
            if mint in (src,dst) and src!=dst:
                side = 'BUY' if dst==mint else 'SELL'
                other = src if side=='BUY' else dst
                if other in UNITS and quote in (None,other):
                    quote = other
                    try:
                        if not all(str(data[k]).isdecimal() for k in ('in_amount','actual_out_amount')):
                            raise ValueError('Invalid integer amount')
                        raw = int(data['in_amount'] if side=='BUY' else data['actual_out_amount'])
                        base = int(data['actual_out_amount'] if side=='BUY' else data['in_amount'])
                        decimals = {x['decimals'] for x in tx.get('tokenTransfers',[]) if x.get('mint')==mint and type(x.get('decimals'))==int}
                        if 0<raw<2**64 and 0<base<2**64:
                            flow = str(raw if side=='BUY' else -raw)
                            base_raw = str(base)
                            if len(decimals)==1 and 0<=min(decimals)<=18:
                                places = min(decimals)
                                price = raw/base * 10**(min(decimals)-UNITS[quote])
                    except (KeyError,TypeError,ValueError):
                        pass
            elif name.startswith(('buy','sell')):
                side = 'BUY' if name.startswith('buy') else 'SELL'
        yield dict(event_key=key,signature=sig,slot=slot,chain=tx.get('blockTime') or None,
            protocol=NAMES[program],kind=kind,mint=mint,pool=pool,wallet=wallet,side=side,
            quote_mint=quote,flow_raw=flow,price=price,creator=creator,payer=tx.get('feePayer'),base_raw=base_raw,places=places,initial=initial)


def activity(db, mint, pool, now, owners):
    rows = db.execute("""SELECT * FROM events WHERE mint=? AND pool=? AND received BETWEEN ? AND ?
        AND kind='TRADE' AND source='live' ORDER BY slot,id""",(mint,pool,now-120,now)).fetchall()
    creators = {r[0] for r in db.execute('SELECT creator FROM events WHERE mint=? AND creator IS NOT NULL AND received<=?',(mint,now))}
    signers, payers, flows = defaultdict(set),defaultdict(set),defaultdict(list)
    large, dev = [], []
    for r in rows:
        w = r['wallet']
        if w and r['side']:
            signers[r['side']].add(w)
            if r['payer']:
                payers[r['payer']].add(w)
            if w in owners:
                large.append(r['event_key'])
            if w in creators:
                dev.append(r['event_key'])
        if r['flow_raw'] is not None:
            flows[r['quote_mint']].append(int(r['flow_raw']))
    return dict(sample_trades=len(rows),signed_buyers=len(signers['BUY']) or None,
                signed_sellers=len(signers['SELL']) or None,
                same_signer_both_sides=sorted(signers['BUY'] & signers['SELL']) or None,
                shared_payers={k:sorted(v) for k,v in payers.items() if len(v)>1} or None,
                venue_net_atomic={k:str(sum(v)) for k,v in flows.items()} or None,
                flow_samples=sum(map(len,flows.values())),top_owner_trades=large or None,
                declared_creator_trades=dev or None,organic=None)
