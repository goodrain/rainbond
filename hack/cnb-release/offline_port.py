"""C caller compatibility with legacy and tagged settings; no Secret persistence."""
import re
import ssh_auth

KEY='CNB_TRANSFER_SSH_PORT'


def normalize(value):
    checked=getattr(ssh_auth,'normalize_port',None)
    if checked is not None:return checked(value)
    if not isinstance(value,str)or not 0<len(value)<=32:raise ValueError('invalid effective SSH port setting')
    prefix='ssh-port-v1:';port=value[len(prefix):]if value.startswith(prefix)else value
    if not re.fullmatch('[1-9][0-9]{0,4}',port)or not 1<=int(port)<=65535:raise ValueError('invalid effective SSH port setting')
    return port


def effective_environment(environment):
    result=dict(environment)
    if KEY in result:result[KEY]=normalize(result[KEY])
    return result


def trusted_server(environment):
    """Read an independent Action Secrets configuration; no default destination."""
    import ipaddress
    host=environment.get('CNB_TRANSFER_SSH_HOST','')
    if not isinstance(host,str) or not host or len(host)>253 or any(c.isspace() or c in '[]%@/\\\x00' for c in host):
        raise ValueError('trusted delivery host setting missing or invalid')
    try:host=str(ipaddress.ip_address(host))
    except ValueError:
        host=host.lower()
        if not all(re.fullmatch(r'[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?',label) for label in host.split('.')):
            raise ValueError('trusted delivery host setting missing or invalid')
    try:port=int(normalize(environment.get(KEY,'')))
    except ValueError:raise ValueError('trusted delivery port setting missing or invalid') from None
    return {'host':host,'port':port}
