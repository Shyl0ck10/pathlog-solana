import base64

ALPHABET='123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz'
def address(raw):
    n=int.from_bytes(raw,'big');out=''
    while n:n,r=divmod(n,58);out=ALPHABET[r]+out
    return '1'*(len(raw)-len(raw.lstrip(b'\0')))+out

def decode_mint(result):
    value=result.get('value')
    if not isinstance(value,dict):return result
    raw=value.get('data')
    if not isinstance(raw,list) or len(raw)!=2 or raw[1]!='base64':raise ValueError('Expected base64 mint')
    data=base64.b64decode(raw[0],validate=True)
    if len(data)<82 or data[45]!=1:raise ValueError('Invalid initialized mint')
    def authority(offset):
        tag=int.from_bytes(data[offset:offset+4],'little')
        if tag not in (0,1):raise ValueError('Invalid COption')
        return address(data[offset+4:offset+36]) if tag else None
    info={'mintAuthority':authority(0),'freezeAuthority':authority(46),
          'supply':str(int.from_bytes(data[36:44],'little')),'decimals':data[44],'isInitialized':True}
    program=value.get('owner');extensions=[]
    if program=='TokenkegQfeZyiNwAJbNbGKPFXCWuBvf9Ss623VQ5DA' and len(data)!=82:raise ValueError('Invalid SPL mint size')
    if program=='TokenzQdBNbLqP5VEhdkAS6EPFLC1PHnBqCXEpPxuEb':
        if len(data)!=82:
            if len(data)<166 or any(data[82:165]) or data[165]!=1:raise ValueError('Invalid extended mint')
            offset=166;seen=set()
            names={1:'transferFeeConfig',3:'mintCloseAuthority',6:'defaultAccountState',9:'nonTransferable',
                   12:'permanentDelegate',14:'transferHook',18:'metadataPointer',19:'tokenMetadata',
                   20:'groupPointer',21:'tokenGroup',22:'groupMemberPointer',23:'tokenGroupMember',26:'pausableConfig'}
            sizes={1:108,3:32,6:1,9:0,12:32,14:64,18:64,20:64,21:80,22:64,23:72,26:33}
            while offset<len(data):
                if not any(data[offset:]):break
                if offset+4>len(data):raise ValueError('Truncated TLV')
                kind=int.from_bytes(data[offset:offset+2],'little');size=int.from_bytes(data[offset+2:offset+4],'little');offset+=4
                if kind==0 or kind in seen or offset+size>len(data):raise ValueError('Invalid TLV')
                seen.add(kind);body=data[offset:offset+size];offset+=size
                name=names.get(kind,'unknown_'+str(kind))
                if kind in sizes and size!=sizes[kind]:raise ValueError('Invalid extension size')
                extensions.append({'extension':name,'state':{'raw_hex':body.hex()}})
        info['extensions']=extensions;info['rawVerified']=True
    return {**result,'value':{**value,'data':{'parsed':{'type':'mint','info':info}}}}
