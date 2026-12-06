#!/usr/bin/env python3
"""Validate only secret-provided SSH settings and the official public client URL."""
import argparse
import base64
import ipaddress
import json
import os
from pathlib import Path
import re
import struct
import subprocess
import tempfile
from urllib.parse import urlsplit

NAMES=('HOST','PORT','USER','PASSWORD','HOST_KEY')
PREFIX='CNB_TRANSFER_SSH_'
LIMIT=1024*1024
PUBLIC_STATES={'ok','range_unsupported','http_error','curl_failed','curl_unavailable','python_unavailable','metrics_unavailable'}


def require(ok):
    if not ok:raise ValueError('probe input rejected')

class ProbeDiagnostic(ValueError):
    """Only fixed diagnostic labels may cross the exception/output boundary."""
    def __init__(self,stage,field=None):
        if stage not in ('credential_field','dependency_url','hostkey_lookup','json_schema','internal_error')or(field is not None and(stage!='credential_field'or field not in NAMES)):
            stage,field='internal_error',None
        self.stage,self.field=stage,field
        super().__init__(stage)

    def record(self):
        value={'stage':self.stage,'exit_code':2}
        if self.field is not None:value['field']=self.field
        return value


def field_require(ok,field):
    if not ok:raise ProbeDiagnostic('credential_field',field)


def normalize_port(value):
    """Accept the same port from legacy decimal or a tagged Secret value."""
    field_require(isinstance(value,str) and 0<len(value)<=32,'PORT')
    prefix='ssh-port-v1:'
    port=value[len(prefix):] if value.startswith(prefix) else value
    field_require(re.fullmatch(r'[1-9][0-9]{0,4}',port) and 1<=int(port)<=65535,'PORT')
    return port


def validate_url(value):
    valid=False
    try:
        parts=urlsplit(value)
        official_host=(parts.hostname is not None and (re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9.-]*[.]volces[.]com',parts.hostname)or parts.hostname=='tos-tools.tos-ap-southeast-1.bytepluses.com'))
        valid=(parts.scheme=='https'and official_host and parts.port in(None,443)and not parts.username and not parts.password and not parts.query and not parts.fragment
               and re.fullmatch(r'/[A-Za-z0-9_./-]+',parts.path)and'..'not in parts.path.split('/'))
    except Exception:
        pass
    if not valid:raise ProbeDiagnostic('dependency_url')
    return value


def credentials(environment):
    value={n:environment.get(PREFIX+n,'')for n in NAMES}
    for name in NAMES:field_require(isinstance(value[name],str)and value[name]and'\x00'not in value[name],name)
    field_require(not any(c.isspace()for c in value['HOST'])and not any(c in value['HOST']for c in'[]%@/'),'HOST')
    host=None
    try:host=str(ipaddress.ip_address(value['HOST']))
    except ValueError:pass
    if host is None:
        host=value['HOST'].lower()
        field_require(len(host)<=253 and all(re.fullmatch(r'[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?',label)for label in host.split('.')),'HOST')
    value['PORT']=normalize_port(value['PORT'])
    field_require(re.fullmatch(r'[A-Za-z_][A-Za-z0-9_.-]{0,63}[$]?',value['USER']),'USER')
    field_require(len(value['PASSWORD'])<=4096 and not any(c in value['PASSWORD']for c in'\r\n'),'PASSWORD')
    fields=value['HOST_KEY'].split()
    field_require(len(fields)==2 and fields[0]=='ssh-ed25519','HOST_KEY')
    wire=None
    try:wire=base64.b64decode(fields[1],validate=True)
    except Exception:pass
    field_require(wire is not None and len(wire)==51 and struct.unpack('>I',wire[:4])[0]==11 and wire[4:15]==b'ssh-ed25519'and struct.unpack('>I',wire[15:19])[0]==32,'HOST_KEY')
    value['HOST']=host
    return value,'['+host+']:'+value['PORT'],fields[0]+' '+fields[1]

