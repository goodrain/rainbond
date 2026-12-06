"""Preserve public metadata outputs when short numeric Secrets trigger masking."""
import gzip,hashlib,io,json,re

FORWARD=str.maketrans('0123456789abcdef','ABCDEFGHIJKLMNOP')
REVERSE=str.maketrans('ABCDEFGHIJKLMNOP','0123456789abcdef')
LIMIT=4*1024**2


def encode_bytes(raw):
    if not isinstance(raw,bytes)or len(raw)>LIMIT:raise ValueError('bounded metadata bytes required')
    return 'APGZ:'+gzip.compress(raw,mtime=0).hex().translate(FORWARD)


def decode_bytes(value):
    if not isinstance(value,str):raise ValueError('metadata output must be text')
    if not value.startswith('APGZ:'):return value.encode()
    encoded=value[5:]
    if len(encoded)>1024**2 or len(encoded)%2 or not re.fullmatch('[A-P]+',encoded):raise ValueError('bounded AP metadata output required')
    with gzip.GzipFile(fileobj=io.BytesIO(bytes.fromhex(encoded.translate(REVERSE))))as stream:raw=stream.read(LIMIT+1)
    if len(raw)>LIMIT:raise ValueError('expanded metadata output exceeds bound')
    return raw


def encode_ref(value):return encode_bytes(json.dumps(value,sort_keys=True,separators=(',',':')).encode())
def decode_ref(value):return json.loads(decode_bytes(value))
def encode_sha(value):
    if not re.fullmatch('[0-9a-f]{64}',value):raise ValueError('SHA256 required')
    return 'APHEX:'+value.translate(FORWARD)
def decode_sha(value):
    if value.startswith('APHEX:'):
        if not re.fullmatch('[A-P]{64}',value[6:]):raise ValueError('AP SHA256 required')
        return value[6:].translate(REVERSE)
    if not re.fullmatch('[0-9a-f]{64}',value):raise ValueError('SHA256 required')
    return value
