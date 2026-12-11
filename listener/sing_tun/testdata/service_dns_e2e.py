"""Exercise Kubernetes DNS routing with a full Mihomo process in a private Linux namespace."""
import contextlib
import errno
import json
import os
from pathlib import Path
import selectors
import socket
import struct
import subprocess
import sys
import tempfile
import time


POD4, POD6 = '10.42.0.2', 'fd42::2'
DNS4, DNS6 = '203.0.113.53', '2001:db8:feed::53'
WAN_ANSWER, VPN_ANSWER = '203.0.113.101', '203.0.113.102'


def run(*args, **kwargs):
    return subprocess.run(args, check=True, capture_output=True, text=True, timeout=10, **kwargs).stdout


def wait_for(predicate, process, log):
    deadline = time.monotonic() + 8
    while not predicate():
        if process.poll() is not None or time.monotonic() >= deadline:
            raise RuntimeError(log.read_text())
        time.sleep(.03)


def link_peer(namespace, name, addresses):
    run('ip', 'netns', 'add', namespace)
    run('ip', 'link', 'add', name, 'type', 'veth', 'peer', 'name', 'eth0', 'netns', namespace)
    run('ip', '-n', namespace, 'link', 'set', 'lo', 'up')
    for index, (command, device) in enumerate([(['ip'], name), (['ip', '-n', namespace], 'eth0')]):
        run(*command, 'link', 'set', device, 'up')
        for pair in addresses:
            address = pair[index]
            run(*command, 'addr', 'add', address, 'dev', device, *(['nodad'] if ':' in address else []))


def kube_dns(frontend, vip, endpoint):
    run(frontend + '-restore', '--noflush', input=f'''*nat
:KUBE-SERVICES - [0:0]
:KUBE-SVC-DNS - [0:0]
:KUBE-SEP-DNS - [0:0]
-A OUTPUT -j KUBE-SERVICES
-A PREROUTING -j KUBE-SERVICES
-A KUBE-SERVICES -d {vip} -p udp --dport 53 -j KUBE-SVC-DNS
-A KUBE-SVC-DNS -j KUBE-SEP-DNS
-A KUBE-SEP-DNS -p udp -j DNAT --to-destination {endpoint}
COMMIT
''')


def serve(directory, answer, addresses):
    directory = Path(directory)
    with selectors.DefaultSelector() as events, contextlib.ExitStack() as stack:
        for address in addresses:
            sock = stack.enter_context(socket.socket(socket.AF_INET6 if ':' in address else socket.AF_INET,
                                                    socket.SOCK_DGRAM))
            sock.bind((address, 53))
            events.register(sock, selectors.EVENT_READ)
        (directory / 'ready').touch()
        while True:
            for event, _ in events.select():
                sock = event.fileobj
                wire, peer = sock.recvfrom(4096)
                end = 12
                while wire[end]:
                    end += 1 + wire[end]
                with (directory / 'received').open('a') as received:
                    print(wire[13:13 + wire[12]].decode(), file=received)
                header = wire[:2] + struct.pack('!HHHHH', 0x8180, 1, 1, 0, 0)
                record = bytes.fromhex('c00c000100010000003c0004') + socket.inet_aton(answer)
                sock.sendto(header + wire[12:end + 5] + record, peer)


def query(address, label):
    qname = bytes([len(label)]) + label.encode() + b'\x07example\x00'
    wire = struct.pack('!HHHHHH', 333, 256, 1, 0, 0, 0) + qname + struct.pack('!HH', 1, 1)
    with socket.socket(socket.AF_INET6 if ':' in address else socket.AF_INET, socket.SOCK_DGRAM) as sock:
        sock.settimeout(2)
        try:
            sock.connect((address, 53))
            sock.send(wire)
            reply = sock.recv(4096)
        except OSError as error:
            if not isinstance(error, socket.timeout) and error.errno not in (errno.ECONNREFUSED, errno.ENETUNREACH, errno.EHOSTUNREACH):
                raise
            return ''
        assert reply[:2] == wire[:2] and reply[3] & 15 == 0 and reply[6:8] == b'\x00\x01', reply.hex()
        return socket.inet_ntoa(reply[-4:])


def check(binary, case, directory, stack):
    run('mount', '-t', 'tmpfs', 'tmpfs', '/run')
    Path('/run/netns').mkdir()
    run('mount', '-t', 'bpf', 'bpf', '/sys/fs/bpf')
    run('ip', 'link', 'set', 'lo', 'up')
    Path('/proc/sys/net/ipv4/ip_forward').write_text('1')
    Path('/proc/sys/net/ipv6/conf/all/forwarding').write_text('1')
    link_peer('wan', 'wan0', [('192.0.2.1/24', '192.0.2.2/24'), ('fd00:1::1/64', 'fd00:1::2/64')])
    link_peer('pod', 'cali-test', [('10.42.0.1/24', POD4 + '/24'), ('fd42::1/64', POD6 + '/64')])
    for family, gateway, uplink, pod_gateway, source, dns in [
        ('-4', '192.0.2.2', '192.0.2.1', '10.42.0.1', '10.42.0.0/24', DNS4),
        ('-6', 'fd00:1::2', 'fd00:1::1', 'fd42::1', 'fd42::/64', DNS6),
    ]:
        run('ip', family, 'route', 'add', 'default', 'via', gateway)
        run('ip', '-n', 'wan', family, 'addr', 'add', dns, 'dev', 'eth0', *(['nodad'] if family == '-6' else []))
        run('ip', '-n', 'wan', family, 'route', 'add', source, 'via', uplink)
        run('ip', '-n', 'pod', family, 'route', 'add', 'default', 'via', pod_gateway)
    run('ip', '-n', 'wan', 'addr', 'add', '203.0.113.54/32', 'dev', 'eth0')
    if case == 'strict-v4':
        # These test links have no router advertisements.
        for ns, dev, near, far in [('wan', 'wan0', 'fd00:1::1', 'fd00:1::2'), ('pod', 'cali-test', 'fd42::1', POD6)]:
            for local, remote, address, device, other in [([], ['-n', ns], far, dev, 'eth0'),
                                                         (['-n', ns], [], near, 'eth0', dev)]:
                mac = json.loads(run('ip', *remote, '-j', 'link', 'show', other))[0]['address']
                run('ip', *local, '-6', 'neigh', 'replace', address, 'lladdr', mac, 'nud', 'permanent', 'dev', device)

    def start(args, log, ready, env=None):
        output = stack.enter_context(log.open('w'))
        process = subprocess.Popen(args, stdout=output, stderr=output, env=env)

        def stop():
            if process.poll() is None:
                process.terminate()
                try:
                    process.wait(timeout=4)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait(timeout=4)
        stack.callback(stop)
        wait_for(ready, process, log)
        return process

    def server(ns, answer, addresses):
        path = directory / ns
        path.mkdir()
        start(['ip', 'netns', 'exec', ns, sys.executable, __file__, 'serve', str(path), answer, *addresses],
              path / 'server.log', (path / 'ready').exists)
        return path / 'received'

    def ask(address, label, ns='pod'):
        prefix = ['ip', 'netns', 'exec', ns] if ns else []
        answer = run(*prefix, sys.executable, __file__, 'ask', address, label).strip()
        print(json.dumps({'client': ns or 'host', 'dns': address, 'query': label, 'answer': answer or None}), flush=True)
        return answer

    wan = server('wan', WAN_ANSWER, [DNS4, DNS6, '203.0.113.54'])
    assert ask(DNS4, 'control') == WAN_ANSWER
    disabled = case.startswith('dns-disabled')
    tun = {'enable': True, 'device': 'TestTun', 'stack': 'mixed', 'auto-route': True,
           'auto-detect-interface': True, 'auto-redirect': False, 'strict-route': case == 'strict-v4',
           'dns-hijack': ['any:53', 'tcp://any:53']}
    config = {'tun': tun, 'ipv6': False, 'mode': 'rule', 'dns': {'enable': True, 'enhanced-mode': 'fake-ip',
              'nameserver': [DNS4], 'default-nameserver': [DNS4]}, 'rules': ['IP-CIDR,' + DNS4 + '/32,REJECT,no-resolve', 'MATCH,DIRECT']}
    if disabled:
        config.pop('tun')
        config['listeners'] = [dict(tun, **{'name': 'test', 'type': 'tun', 'stack': 'gvisor', 'auto-redirect': True,
                                           'inet4-address': ['172.31.255.1/32'], 'dns-mode': 'disabled', 'dns-hijack': []})]
    else:
        kube_dns('iptables', '10.96.0.10/32', POD4 + ':53')
    if case == 'strict-v4':
        kube_dns('ip6tables', 'fd96::10/128', '[' + POD6 + ']:53')
        assert ask(DNS6, 'control-v6') == WAN_ANSWER
    if case == 'policy-route':
        link_peer('vpn', 'vpn0', [('192.0.3.1/24', '192.0.3.2/24')])
        run('ip', '-n', 'vpn', 'addr', 'add', DNS4, 'dev', 'eth0')
        run('ip', '-n', 'vpn', 'route', 'add', '10.42.0.0/24', 'via', '192.0.3.1')
        run('ip', 'route', 'add', 'table', '101', DNS4 + '/32', 'via', '192.0.3.2')
        run('ip', 'rule', 'add', 'pref', '15000', 'from', POD4, 'to', DNS4, 'lookup', '101')
        vpn = server('vpn', VPN_ANSWER, [DNS4])
        assert ask(DNS4, 'control-vpn') == VPN_ANSWER
        tun.update({'auto-redirect': True, 'dns-mode': 'disabled', 'dns-hijack': [],
                    'route-address-set': ['selected'], 'route-exclude-address': [DNS4 + '/32']})
        config['rule-providers'] = {'selected': {'type': 'inline', 'behavior': 'ipcidr', 'payload': ['198.18.0.0/15']}}
    if case == 'restart':
        run('ip', 'rule', 'add', 'pref', '8999', 'to', '192.0.2.254', 'lookup', 'main')

    (directory / 'config.yaml').write_text(json.dumps(config))
    def start_tun(index):
        log = directory / ('mihomo-' + str(index) + '.log')
        listener = 'Tun[test] proxy listening at:' if disabled else 'Tun adapter listening at:'
        env = dict(os.environ, DISABLE_NFTABLES='1' if case == 'dns-disabled-legacy' else '0')
        return start([binary, '-d', str(directory)], log, lambda: listener in log.read_text(), env)

    process = start_tun(1)
    if disabled:
        assert ask('203.0.113.54', 'allowed', ns=None) == WAN_ANSWER
        assert ask(DNS4, 'rejected', ns=None) == '' and 'rejected' not in wan.read_text().splitlines()
    elif case == 'strict-v4':
        ask(DNS6, 'after-strict')
        assert 'after-strict' not in wan.read_text().splitlines()
    elif case == 'policy-route':
        assert ask(DNS4, 'after-policy') == VPN_ANSWER
        assert 'after-policy' in vpn.read_text().splitlines() and 'after-policy' not in wan.read_text().splitlines()
    else:
        assert ask(DNS4, 'service') == WAN_ANSWER and 'service' in wan.read_text().splitlines()
        if case == 'iptables-only':
            assert not any(s.startswith(('TCP', 'UDP', 'FWM')) for s in run('ipvsadm', '-Ln').splitlines())
            assert not any(s.endswith('-ipvs') for s in run('nft', 'list', 'tables').splitlines())
        elif case == 'restart':
            process.kill()
            process.wait(timeout=5)
            run('iptables', '-t', 'nat', '-F', 'KUBE-SERVICES')
            start_tun(2)
            ask(DNS4, 'ordinary-pod')
            assert 'ordinary-pod' not in wan.read_text().splitlines()
            assert 'to 192.0.2.254 lookup main' in run('ip', '-4', 'rule', 'show')
        else:
            raise ValueError(case)
    print(json.dumps({'case': case, 'wanQueries': wan.read_text().splitlines()}))


if __name__ == '__main__':
    if sys.argv[1] == 'serve':
        serve(sys.argv[2], sys.argv[3], sys.argv[4:])
    elif sys.argv[1] == 'ask':
        print(query(*sys.argv[2:]))
    else:
        with tempfile.TemporaryDirectory() as directory, contextlib.ExitStack() as stack:
            check(sys.argv[1], sys.argv[2], Path(directory), stack)
