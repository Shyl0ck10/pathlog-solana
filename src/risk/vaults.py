"""Raydium AMM v4 vault identity from the official 752-byte pool layout.
Other layouts remain UNKNOWN; a DEX label is never sufficient proof.
"""
import base64
from hashlib import sha256
from src.risk.binary import address

AMM_V4='675kPX9MHTjS2zt1qfr1NYHuzeLXfQM9H24wFSUt1Mp8'
PUMP='6EF8rrecthR5Dkzon8Nwu78hRvfCKubJ14M5uBEwF6P'
PUMP_SWAP='pAMMBay6oceH9fJKBRHGP5D4bD4sWpmSwMn52FMfXEA'
CPMM='CPMMoo8L3F4NbTegBCKVNunggL7H1ZpdTHKxQB5qKP1C'
CLMM='CAMMCzo5YL8w4VFF8KVHrK22GGUsp5VTaW7grrKgrWqK'
DBC='dbcij3LWUppWqq96dh6gJWwBifmcGfLSB5D4DuSMaqN'
DAMM='cpamdpZCGKUy5JxQXB4dcpGPiikHawvSWAd6mEn1sGG'


def pubkey_bytes(key):
    from src.risk.binary import ALPHABET
    if not isinstance(key,str) or not 32 <= len(key) <= 44:
        raise ValueError('Invalid public address')
    n=0
    for digit in key:
        n=n*58+ALPHABET.index(digit)
    raw=b'\0'*(len(key)-len(key.lstrip('1')))+n.to_bytes((n.bit_length()+7)//8,'big')
    if len(raw)!=32:
        raise ValueError('Invalid public address length')
    return raw


def pda(seeds, program, with_bump=False):
    # Solana rejects compressed Edwards points when selecting a PDA bump.
    modulus=2**255-19
    d=-121665*pow(121666,-1,modulus)%modulus
    program_bytes=pubkey_bytes(program)
    for bump in range(255,-1,-1):
        raw=sha256(b''.join(seeds)+bytes([bump])+program_bytes+b'ProgramDerivedAddress').digest()
        y=int.from_bytes(raw,'little') & (2**255-1)
        numerator=(y*y-1)%modulus
        denominator=(d*y*y+1)%modulus
        if y>=modulus or denominator==0 or pow(numerator*denominator%modulus,(modulus-1)//2,modulus)==modulus-1:
            return (address(raw),bump) if with_bump else address(raw)
    raise ValueError('PDA unavailable')


def discriminator(name):
    return sha256(('account:'+name).encode()).digest()[:8]


def identify(account, pool, mint, token_program):
    if not isinstance(account,dict) or account.get('executable') is not False:
        return {'type':'UNKNOWN','reason':'Pool account unavailable'}
    program=account.get('owner')
    try:
        encoded=account['data']
        if not isinstance(encoded,list) or encoded[1]!='base64':
            raise ValueError()
        raw=base64.b64decode(encoded[0],validate=True)
        if program==PUMP and len(raw)>=49 and raw[:8]==discriminator('BondingCurve'):
            if pda([b'bonding-curve',pubkey_bytes(mint)],PUMP)!=pool or raw[48] not in (0,1):
                raise ValueError()
            vault=pda([pubkey_bytes(pool),pubkey_bytes(token_program),pubkey_bytes(mint)],'ATokenGPvbdGVxr1b2hvZbsiqW5xWH25efTNsLJA8knL')
            return {'type':'Pump.fun bonding curve','program':program,'vaults':[vault],
                    'complete':bool(raw[48]),'creator_role':address(raw[49:81]) if len(raw)>=81 and any(raw[49:81]) else None,
                    'real_token_reserve':str(int.from_bytes(raw[24:32],'little')),
                    'real_quote_reserve':str(int.from_bytes(raw[32:40],'little')),'lp_model':'curve'}
        layout={PUMP_SWAP:('PumpSwap','Pool',211,((43,139),(75,171)),107),
                CPMM:('Raydium CPMM','PoolState',333,((168,72),(200,104)),136),
                CLMM:('Raydium CLMM','PoolState',390,((73,137),(105,169)),None),
                DBC:('Meteora DBC','VirtualPool',424,((136,168),),None),
                DAMM:('Meteora DAMM v2','Pool',1112,((168,232),(200,264)),None)}.get(program)
        if program==AMM_V4:
            vaults=verified_vaults([account],mint)
            if not vaults:raise ValueError()
            return {'type':'Raydium AMM v4','program':program,'vaults':sorted(vaults),
                    'lp_mint':address(raw[464:496]),'lp_model':'fungible'}
        if layout:
            name,kind,minimum,pairs,lp=layout
            if len(raw)<minimum or raw[:8]!=discriminator(kind):raise ValueError()
            vaults=[address(raw[v:v+32]) for m,v in pairs if address(raw[m:m+32])==mint and any(raw[v:v+32])]
            if not vaults:raise ValueError()
            result={'type':name,'program':program,'vaults':vaults,'lp_model':'fungible' if lp else 'positions' if program in (CLMM,DAMM) else 'curve'}
            if lp:result['lp_mint']=address(raw[lp:lp+32])
            if program==CPMM:
                result.update(withdraw_enabled=not bool(raw[329]&2),swaps_disabled=bool(raw[329]&4))
            if program==CLMM:
                result.update(withdraw_enabled=not bool(raw[389]&2),swaps_disabled=bool(raw[389]&16))
            if program==DAMM:
                result.update(swaps_disabled=raw[481]==1,
                              permanent_lock_liquidity=str(int.from_bytes(raw[552:568],'little')),
                              pool_liquidity=str(int.from_bytes(raw[360:376],'little')))
            if program==DBC:
                result.update(creator_role=address(raw[104:136]) if any(raw[104:136]) else None,
                              migration_progress=raw[308],complete=bool(raw[305]))
            return result
    except (KeyError,ValueError,TypeError,IndexError):
        return {'type':'UNKNOWN','program':program,'reason':'Invalid or mint-mismatched pool layout'}
    return {'type':'UNKNOWN','program':program,'reason':'Unsupported pool program or layout'}
def verified_vaults(pool_accounts,mint):
    found=set()
    for account in pool_accounts:
        if not isinstance(account,dict) or account.get('owner')!=AMM_V4 or account.get('executable') is not False:continue
        try:
            data=account['data']
            if not isinstance(data,list) or data[1]!='base64':continue
            raw=base64.b64decode(data[0],validate=True)
            if len(raw)!=752 or int.from_bytes(raw[:8],'little') not in (1,2,3,4,5,6,7):continue
            for vault_offset,mint_offset in ((336,400),(368,432)):
                if address(raw[mint_offset:mint_offset+32])==mint:found.add(address(raw[vault_offset:vault_offset+32]))
        except (KeyError,ValueError,TypeError,IndexError):continue
    return found
