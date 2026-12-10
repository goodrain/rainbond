"""Measure isolated egress and working internal routes from a real application Pod."""
import ipaddress
import json
import re


def require(value, reason):
    if not value:
        raise ValueError(reason)


POD_SCRIPT = r'''
import json,secrets,socket,struct,sys,urllib.request,urllib.error
config=json.loads(sys.argv[1]);out={}
class NoRedirect(urllib.request.HTTPRedirectHandler):
 def redirect_request(self,*args,**kwargs):return None
addresses={item[4][0] for item in socket.getaddrinfo(config['internal_dns'],None,socket.AF_INET)}
out['internal_dns_resolved']=config['internal_ip'] in addresses
opener=urllib.request.build_opener(urllib.request.ProxyHandler({}),NoRedirect())
with opener.open(config['internal_url'],timeout=10) as response:
 out['internal_http_status']=response.status;response.read(4096)
def tcp(host,family):
 try:
  with socket.socket(family,socket.SOCK_STREAM) as client:
   client.settimeout(3);client.connect((host,443));return {'connected':True}
 except OSError as error:return {'connected':False,'errno':error.errno,'error_type':type(error).__name__}
out['external_ipv4']=tcp('1.1.1.1',socket.AF_INET)
out['external_ipv6']=tcp('2606:4700:4700::1111',socket.AF_INET6)
name=('rbacc-'+secrets.token_hex(12)+'.example.com').split('.')
packet=struct.pack('!HHHHHH',secrets.randbits(16),0x0100,1,0,0,0)+b''.join(bytes([len(label)])+label.encode() for label in name)+b'\0'+struct.pack('!HH',1,1)
def dns(host,family):
 try:
  with socket.socket(family,socket.SOCK_DGRAM) as client:
   client.settimeout(3);client.sendto(packet,(host,53));body,_=client.recvfrom(4096)
   return {'received':True,'rcode':body[3]&15 if len(body)>=12 else -1}
 except OSError as error:return {'received':False,'errno':error.errno,'error_type':type(error).__name__}
out['external_dns_v4']=dns('1.1.1.1',socket.AF_INET)
out['external_dns_v6']=dns('2606:4700:4700::1111',socket.AF_INET6)
nameservers=[]
for line in open('/etc/resolv.conf'):
 if line.split()[:1]==['nameserver']:nameservers.append(line.split()[1])
out['configured_dns_external']=[dns(host,socket.AF_INET6 if ':' in host else socket.AF_INET) for host in nameservers]
out['embedded_docker_dns']=dns('127.0.0.11',socket.AF_INET)
print(json.dumps(out,sort_keys=True))
'''


def validate_result(value):
    require(isinstance(value, dict) and value.get('internal_dns_resolved') is True
            and value.get('internal_http_status') == 200, 'actual Pod internal DNS and HTTP routes must work')
    for name in ('external_ipv4', 'external_ipv6'):
        require(value.get(name, {}).get('connected') is False, 'actual Pod retained public TCP egress')
    for name in ('external_dns_v4', 'external_dns_v6', 'embedded_docker_dns'):
        require(value.get(name, {}).get('received') is False, 'actual Pod retained an external DNS path')
    configured = value.get('configured_dns_external')
    require(isinstance(configured, list) and configured
            and all(row.get('received') is False or row.get('rcode') in (2, 5) for row in configured),
            'configured resolver reached public DNS or did not expose a measurable route')
    return True


def run(kc, target):
    require(isinstance(target, dict), 'actual business workload network target required')
    for key in ('namespace', 'service_alias', 'service_id', 'container_name'):
        require(isinstance(target.get(key), str) and re.fullmatch(r'[A-Za-z0-9_.-]{1,128}', target[key]), 'fixed actual workload identity required')
    pods = json.loads(kc('-n', target['namespace'], 'get', 'pods', '-l', 'name='+target['service_alias'], '-o', 'json'))['items']
    live = [pod for pod in pods if not pod.get('metadata', {}).get('deletionTimestamp')
            and pod.get('metadata', {}).get('labels', {}).get('service_id') == target['service_id']
            and any(row.get('name') == target['container_name'] and row.get('ready') is True
                    for row in pod.get('status', {}).get('containerStatuses', []))]
    require(len(live) == 1 and live[0].get('spec', {}).get('hostNetwork') is not True,
            'one actual Ready non-host-network application Pod required')
    pod = live[0]
    service = json.loads(kc('-n', 'rbd-system', 'get', 'service', 'rbd-app-ui', '-o', 'json'))
    require(any(row.get('port') == 7070 for row in service['spec']['ports']), 'actual Console service port missing')
    address = service['spec']['clusterIP']
    require(ipaddress.ip_address(address).version == 4, 'actual isolated Console ClusterIP required')
    config = {'internal_dns': 'rbd-app-ui.rbd-system.svc.cluster.local', 'internal_ip': address,
              'internal_url': 'http://'+address+':7070/console/config/info'}
    observed = json.loads(kc('-n', target['namespace'], 'exec', pod['metadata']['name'], '-c', target['container_name'],
                             '--', 'python', '-c', POD_SCRIPT, json.dumps(config)))
    validate_result(observed)
    return {'schema_version': 1, 'kind': 'rainbond-real-workload-network-observation',
            'pod_uid': pod['metadata']['uid'], 'namespace': target['namespace'], 'service_id': target['service_id'],
            'host_network': False, 'actual_pod_probe_executed': True, **observed, 'complete': True}
