import http.client
import hashlib
import ctypes
import ipaddress
import itertools
import json
import os
from pathlib import Path
import socket
import struct
import subprocess
import sys
import tempfile
import time


def run(*args):
    return subprocess.run(args, check=True, capture_output=True, text=True, timeout=10)


server = r"""
import http.server,selectors,socket,struct,threading
payload=bytes(range(256))*2048
class Download(http.server.BaseHTTPRequestHandler):
    protocol_version='HTTP/1.1'
    def do_GET(self):
        body=b'READY' if self.path=='/_ready' else payload
        self.send_response(200);self.send_header('Content-Length',str(len(body)));self.end_headers();self.wfile.write(body)
    def log_message(self,*args):pass
threading.Thread(target=http.server.ThreadingHTTPServer(('0.0.0.0',18080),Download).serve_forever,daemon=True).start()
selector=selectors.DefaultSelector()
for listener, address in [('192.0.2.2','203.0.113.80'), ('203.0.113.53','203.0.113.82')]:
    for kind in [socket.SOCK_DGRAM,socket.SOCK_STREAM]:
        s=socket.socket(type=kind);s.setsockopt(socket.SOL_SOCKET,socket.SO_REUSEADDR,1);s.bind((listener,53))
        if kind==socket.SOCK_STREAM:s.listen()
        selector.register(s,selectors.EVENT_READ,(listener,address))
echo=socket.socket(type=socket.SOCK_DGRAM)
echo.bind(('203.0.113.80',18081))
selector.register(echo,selectors.EVENT_READ)
print('READY',flush=True)
def answer(q,listener,address,protocol):
    offset=12
    while q[offset]!=0:
        offset+=q[offset]+1
    print(listener,protocol,int.from_bytes(q[:2],'big'),flush=True)
    return q[:2]+struct.pack('!HHHHH',0x8180,1,1,0,0)+q[12:offset+5]+bytes.fromhex('c00c000100010000003c0004')+socket.inet_aton(address)
while True:
    for key,_ in selector.select():
        s=key.fileobj
        if s is echo:
            message,peer=s.recvfrom(4096);s.sendto(b'echo:'+message,peer)
            continue
        listener,address=key.data
        if s.type==socket.SOCK_DGRAM:
            q,peer=s.recvfrom(4096);s.sendto(answer(q,listener,address,'udp'),peer)
        else:
            c,_=s.accept()
            with c,c.makefile('rb') as f:
                n=int.from_bytes(f.read(2),'big');q=f.read(n)
                if q:
                    out=answer(q,listener,address,'tcp');c.sendall(len(out).to_bytes(2,'big')+out)
"""

query_ids = itertools.count(12000)


def lookup(name, transport, destination, port):
    query_id = next(query_ids)
    query = struct.pack('!HHHHHH', query_id, 0x100, 1, 0, 0, 0)
    query += b''.join(bytes([len(label)])+label.encode() for label in name.split('.')) + bytes.fromhex('0000010001')
    with socket.socket(type=transport) as client:
        client.settimeout(3)
        client.connect((destination, port))
        if transport == socket.SOCK_STREAM:
            client.sendall(len(query).to_bytes(2, 'big')+query)
            with client.makefile('rb') as stream:
                size = int.from_bytes(stream.read(2), 'big')
                answer = stream.read(size)
        else:
            client.send(query)
            answer = client.recv(4096)
    assert answer[:2] == query[:2] and answer[3] & 15 == 0 and int.from_bytes(answer[6:8], 'big') == 1, answer.hex()
    return str(ipaddress.ip_address(answer[-4:])), query_id


def host_network_state():
    rules = {family: json.loads(run('ip', family, '-j', 'rule', 'show').stdout)
             for family in ['-4', '-6']}
    tables = sorted(run('nft', 'list', 'tables').stdout.splitlines())
    validation = {str(p): p.read_text().strip()
                  for setting in ['rp_filter', 'src_valid_mark']
                  for p in Path('/proc/sys/net/ipv4/conf').glob('*/' + setting)}
    return {'rules': rules, 'tables': tables, 'sourceValidation': validation}


processes = []
host_namespace = os.open('/proc/self/ns/net', os.O_RDONLY)
try:
    run('mount', '-t', 'tmpfs', 'tmpfs', '/run')
    Path('/run/netns').mkdir()
    run('ip', 'link', 'set', 'lo', 'up')
    run('ip', 'netns', 'add', 'dns-upstream')
    run('ip', 'link', 'add', 'wan0', 'type', 'veth', 'peer', 'name', 'eth0', 'netns', 'dns-upstream')
    for namespace, device, address in [('', 'wan0', '192.0.2.1'), ('dns-upstream', 'eth0', '192.0.2.2')]:
        prefix = ['ip'] + (['-n', namespace] if namespace else [])
        run(*prefix, 'addr', 'add', address+'/24', 'dev', device)
        run(*prefix, 'link', 'set', device, 'up')
    run('ip', 'route', 'add', 'default', 'via', '192.0.2.2')
    for address in ['203.0.113.53', '203.0.113.80', '203.0.113.81', '203.0.113.82', '203.0.113.83']:
        run('ip', '-n', 'dns-upstream', 'addr', 'add', address+'/32', 'dev', 'eth0')
    mode, client_kind = sys.argv[2:4]
    if client_kind != 'host':
        Path('/proc/sys/net/ipv4/ip_forward').write_text('1')
        run('ip', 'netns', 'add', 'lan-client')
        ingress = 'cali-client' if client_kind == 'workload' else 'lan0'
        run('ip', 'link', 'add', ingress, 'type', 'veth', 'peer', 'name', 'eth0', 'netns', 'lan-client')
        run('ip', 'addr', 'add', '198.51.100.1/24', 'dev', ingress)
        run('ip', 'link', 'set', ingress, 'up')
        run('ip', '-n', 'lan-client', 'addr', 'add', '198.51.100.2/24', 'dev', 'eth0')
        run('ip', '-n', 'lan-client', 'link', 'set', 'eth0', 'up')
        run('ip', '-n', 'lan-client', 'route', 'add', 'default', 'via', '198.51.100.1')
        run('ip', '-n', 'dns-upstream', 'route', 'add', '198.51.100.0/24', 'via', '192.0.2.1')
    with tempfile.TemporaryDirectory() as directory:
        path = Path(directory)
        upstream_log = path/'upstream.log'
        with upstream_log.open('w') as log:
            upstream = subprocess.Popen(['ip', 'netns', 'exec', 'dns-upstream', 'python3', '-u', '-c', server], stdout=log, stderr=log)
        processes.append(upstream)
        deadline = time.monotonic()+5
        while 'READY\n' not in upstream_log.read_text():
            assert upstream.poll() is None and time.monotonic() < deadline, upstream_log.read_text()
            time.sleep(0.03)
        before_tun = host_network_state()
        (path/'config.yaml').write_text('''mode: rule
log-level: debug
external-controller: 0.0.0.0:19090
proxies:
  - {name: DOMAIN-HIT, type: direct}
rules:
  - DOMAIN,configured.example.test,DOMAIN-HIT
  - IP-CIDR,203.0.113.81/32,DIRECT,no-resolve
  - IP-CIDR,203.0.113.53/32,DIRECT,no-resolve
  - MATCH,REJECT
tun:
  enable: true
  stack: mixed
  auto-route: true
  auto-redirect: %s
  auto-detect-interface: true
  dns-hijack: [any:53, "tcp://any:53"]
dns:
  enable: true
  listen: "0.0.0.0:15353"
  enhanced-mode: fake-ip
  fake-ip-filter: [native.example.test]
  nameserver: [192.0.2.2]
  default-nameserver: [192.0.2.2]
''' % ('false' if sys.argv[2] == 'false' else 'true') + ('' if sys.argv[2] != 'marked' else '''
rule-providers:
  integration-ipv4:
    type: inline
    behavior: ipcidr
    payload: [0.0.0.0/0]
'''))
        if sys.argv[2] == 'marked':
            config = (path/'config.yaml').read_text().replace('  auto-route: true', '  auto-route: true\n  route-address-set: [integration-ipv4]')
            (path/'config.yaml').write_text(config)
        with (path/'runtime.log').open('w') as log:
            environment = dict(os.environ)
            if sys.argv[2] == 'true-legacy':
                environment['DISABLE_NFTABLES'] = '1'
            mihomo = subprocess.Popen([sys.argv[1], '-d', directory], stdout=log, stderr=log, env=environment)
            processes.append(mihomo)
            deadline = time.monotonic()+10
            while True:
                assert mihomo.poll() is None, (path/'runtime.log').read_text()
                try:
                    connection = http.client.HTTPConnection('127.0.0.1', 19090, timeout=0.2)
                    connection.request('GET', '/version')
                    response = connection.getresponse()
                    response.read()
                    connection.close()
                    if response.status == 200 and 'Tun adapter listening at:' in (path/'runtime.log').read_text():
                        break
                except OSError:
                    pass
                assert time.monotonic() < deadline, (path/'runtime.log').read_text()
                time.sleep(0.03)
            if sys.argv[2] in ['true', 'marked']:
                run('nft', 'list', 'table', 'inet', 'mihomo')
            elif sys.argv[2] == 'true-legacy':
                assert 'legacy' in run('iptables', '--version').stdout
                assert 'mihomo-output' in run('iptables-save', '-t', 'nat').stdout
            # TUN and the controller can listen while ApplyConfig is still loading.
            # This separate IP never primes the DNS/domain path under test.
            deadline = time.monotonic()+10
            while True:
                assert mihomo.poll() is None, (path/'runtime.log').read_text()
                readiness = http.client.HTTPConnection('203.0.113.81', 18080, timeout=0.3)
                try:
                    readiness.request('GET', '/_ready')
                    response = readiness.getresponse()
                    assert response.status == 200 and response.read() == b'READY'
                    break
                except OSError:
                    pass
                finally:
                    readiness.close()
                assert time.monotonic() < deadline, (path/'runtime.log').read_text()
                time.sleep(0.03)
            config_digest = hashlib.sha256((path/'config.yaml').read_bytes()).hexdigest()
            controller_host = '127.0.0.1'
            if client_kind != 'host':
                descriptor = os.open('/run/netns/lan-client', os.O_RDONLY)
                try:
                    assert ctypes.CDLL(None, use_errno=True).setns(descriptor, 0x40000000) == 0, ctypes.get_errno()
                finally:
                    os.close(descriptor)
                controller_host = '198.51.100.1'
            name = 'configured.example.test'
            for transport in [socket.SOCK_DGRAM, socket.SOCK_STREAM]:
                address, query_id = lookup(name, transport, '203.0.113.53', 53)
                protocol = 'udp' if transport == socket.SOCK_DGRAM else 'tcp'
                original_query = f'203.0.113.53 {protocol} {query_id}'
                if mode == 'false':
                    assert address == '203.0.113.82' and original_query in upstream_log.read_text().splitlines(), (address, upstream_log.read_text())
                    print('ORIGINAL_DNS_TARGET_PASS', client_kind, protocol, address, flush=True)
                else:
                    assert ipaddress.ip_address(address) in ipaddress.ip_network('198.18.0.0/16'), (address, (path/'runtime.log').read_text())
                    assert original_query not in upstream_log.read_text().splitlines(), upstream_log.read_text()

                # Explicit listeners must retain fake-ip and filter semantics for every source.
                explicit, _ = lookup(name, transport, controller_host, 15353)
                assert ipaddress.ip_address(explicit) in ipaddress.ip_network('198.18.0.0/16'), explicit
                filtered, _ = lookup('native.example.test', transport, controller_host, 15353)
                assert filtered == '203.0.113.80', filtered
                if mode == 'false':
                    address, _ = lookup(name, transport, '198.18.0.2', 53)
                assert address == explicit, (address, explicit)
                if mode == 'false' and client_kind == 'gateway':
                    continue
                # The fallback rejects every unmatched connection: an actual download
                # therefore also proves restoration of the domain behind the fake IP.
                connection = http.client.HTTPConnection(str(address), 18080, timeout=5)
                try:
                    connection.request('GET', '/payload', headers={'Host': name})
                    response = connection.getresponse()
                    body = response.read()
                except OSError:
                    print((path/'runtime.log').read_text(), file=sys.stderr, flush=True)
                    raise
                source_port = str(connection.sock.getsockname()[1])
                assert response.status == 200 and len(body) == 524288
                digest = hashlib.sha256(body).hexdigest()
                assert digest == hashlib.sha256(bytes(range(256))*2048).hexdigest()
                controller = http.client.HTTPConnection(controller_host, 19090, timeout=2)
                controller.request('GET', '/connections')
                connections = json.loads(controller.getresponse().read())['connections']
                matched = [c for c in connections if c['metadata']['host'] == name and str(c['metadata']['sourcePort']) == source_port and c['rule'] == 'Domain' and c['rulePayload'] == name and 'DOMAIN-HIT' in c['chains']]
                assert matched, connections
                assert any(c['metadata']['type'] in ['Tun', 'Redir'] and c['download'] >= len(body) and c['upload'] > 0 for c in matched), matched
                controller.close()
                connection.close()
                print(json.dumps({'case': 'dns-domain-rule-download', 'client': client_kind, 'mode': mode, 'dns': transport.name, 'bytes': len(body), 'sha256': digest, 'configSHA256': config_digest, 'connections': [{'sourcePort': c['metadata']['sourcePort'], 'type': c['metadata']['type'], 'rule': c['rule'], 'rulePayload': c['rulePayload'], 'chains': c['chains'], 'upload': c['upload'], 'download': c['download']} for c in matched]}), flush=True)

            if mode != 'false' or client_kind != 'gateway':
                token = os.urandom(24)
                with socket.socket(type=socket.SOCK_DGRAM) as datagram:
                    datagram.settimeout(3)
                    datagram.connect((address, 18081))
                    datagram.send(token)
                    assert datagram.recv(4096) == b'echo:'+token
                    source_port = str(datagram.getsockname()[1])
                    controller = http.client.HTTPConnection(controller_host, 19090, timeout=2)
                    controller.request('GET', '/connections')
                    entries = json.loads(controller.getresponse().read())['connections']
                    controller.close()
                    assert any(c['metadata']['network'] == 'udp' and c['metadata']['host'] == name
                               and str(c['metadata']['sourcePort']) == source_port and c['rule'] == 'Domain'
                               and c['rulePayload'] == name and 'DOMAIN-HIT' in c['chains']
                               and c['upload'] >= len(token) and c['download'] >= len(token)+5
                               for c in entries), entries
                print('UDP_DOMAIN_RULE_PASS', client_kind, mode, flush=True)

            # The destination has no Mihomo rule. Only a native LAN route, or
            # a host socket explicitly bound to the uplink, can reach it.
            if mode == 'false' and client_kind in ['host', 'gateway']:
                source = ('192.0.2.1', 0) if client_kind == 'host' else None
                connection = http.client.HTTPConnection('203.0.113.83', 18080, timeout=3, source_address=source)
                connection.request('GET', '/_ready')
                response = connection.getresponse()
                assert response.status == 200 and response.read() == b'READY'
                connection.close()
                print('NATIVE_PATH_PASS', client_kind, flush=True)

            if client_kind != 'host':
                assert ctypes.CDLL(None, use_errno=True).setns(host_namespace, 0x40000000) == 0, ctypes.get_errno()
            controller = http.client.HTTPConnection('127.0.0.1', 19090, timeout=5)
            controller.request('PUT', '/configs?force=true', json.dumps({'path': str(path/'config.yaml')}),
                               {'Content-Type': 'application/json'})
            response = controller.getresponse()
            assert response.status == 204, (response.status, response.read())
            response.read()
            controller.close()
            if client_kind != 'host':
                descriptor = os.open('/run/netns/lan-client', os.O_RDONLY)
                try:
                    assert ctypes.CDLL(None, use_errno=True).setns(descriptor, 0x40000000) == 0, ctypes.get_errno()
                finally:
                    os.close(descriptor)
            reloaded, _ = lookup(name, socket.SOCK_DGRAM, controller_host, 15353)
            assert ipaddress.ip_address(reloaded) in ipaddress.ip_network('198.18.0.0/16'), reloaded
            reload_bytes = 0
            if mode != 'false' or client_kind != 'gateway':
                connection = http.client.HTTPConnection(reloaded, 18080, timeout=4)
                connection.request('GET', '/after-config-reload')
                response = connection.getresponse()
                body = response.read()
                assert response.status == 200 and hashlib.sha256(body).hexdigest() == hashlib.sha256(bytes(range(256))*2048).hexdigest()
                reload_bytes = len(body)
                connection.close()
            print(json.dumps({'case': 'config-reload', 'mode': mode, 'client': client_kind,
                              'explicitDNS': reloaded, 'downloadBytes': reload_bytes}), flush=True)
            if client_kind != 'host':
                assert ctypes.CDLL(None, use_errno=True).setns(host_namespace, 0x40000000) == 0, ctypes.get_errno()
            mihomo.terminate()
            assert mihomo.wait(timeout=8) == 0
            after_tun = host_network_state()
            assert after_tun == before_tun, {'before': before_tun, 'after': after_tun}
            print(json.dumps({'case': 'tun-shutdown', 'client': client_kind, 'mode': mode,
                              'rulesRestored': True, 'firewallTablesRestored': True,
                              'sourceValidationRestored': True}), flush=True)
finally:
    assert ctypes.CDLL(None, use_errno=True).setns(host_namespace, 0x40000000) == 0, ctypes.get_errno()
    os.close(host_namespace)
    for process in reversed(processes):
        if process.poll() is None:
            process.terminate()
            process.wait(timeout=8)
