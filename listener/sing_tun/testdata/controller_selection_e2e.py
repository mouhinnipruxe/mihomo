"""Verify manual proxy selection, real transfers and persistence through the controller."""
import contextlib
import hashlib
import json
from pathlib import Path
import socket
import socketserver
import subprocess
import sys
import tempfile
import threading
import time
import urllib.parse


class ProxyServer(socketserver.ThreadingTCPServer):
    allow_reuse_address = True
    daemon_threads = True


class ProxyRequest(socketserver.StreamRequestHandler):
    def read_request(self):
        first = self.rfile.readline(8192).decode().split()
        while first and self.rfile.readline(8192) not in (b'', b'\r\n'):
            pass
        return first

    def handle(self):
        self.connection.settimeout(8)
        request = self.read_request()
        if not request:
            return
        if request[0] == 'CONNECT':
            self.wfile.write(b'HTTP/1.1 200 Connection Established\r\n\r\n')
            request = self.read_request()
        if len(request) < 2:
            return
        status, body = '204 No Content', b''
        if request[0] == 'HEAD' and self.server.node == 'slow':
            if self.server.probe_state == 'fail':
                status = '503 Service Unavailable'
            elif self.server.probe_state == 'pending':
                self.server.entered.set()
                if not self.server.release.wait(8):
                    return
        if request[0] == 'GET':
            body = (self.server.node + ':download:' + urllib.parse.urlsplit(request[1]).path).encode()
            status = '200 OK'
        response = f'HTTP/1.1 {status}\r\nContent-Length: {len(body)}\r\nConnection: close\r\n\r\n'
        self.wfile.write(response.encode() + body)


def controller(sock, path, selected=None):
    args = ['curl', '-q', '-sS', '--noproxy', '*', '--max-time', '6',
            '--unix-socket', str(sock), '-w', '\n%{http_code}']
    if selected is not None:
        args += ['-X', 'PUT', '-H', 'Content-Type: application/json',
                 '--data-binary', json.dumps({'name': selected})]
    response = subprocess.run(args + ['http://localhost' + path], capture_output=True, text=True, timeout=8)
    if response.returncode:
        return 0, None
    body, status = response.stdout.rsplit('\n', 1)
    return int(status), json.loads(body) if body.strip() else None


def check(binary):
    subprocess.run(['ip', 'link', 'set', 'lo', 'up'], check=True)
    with tempfile.TemporaryDirectory() as directory, contextlib.ExitStack() as resources:
        root = Path(directory)
        sock, probe_url = root / 'controller', 'http://probe.example.test/health'
        nodes = []
        for name in ['slow', 'fast']:
            server = ProxyServer(('127.0.0.1', 0), ProxyRequest)
            server.node, server.probe_state = name, 'fail'
            server.entered, server.release = threading.Event(), threading.Event()
            threading.Thread(target=server.serve_forever, daemon=True).start()
            resources.callback(server.server_close)
            resources.callback(server.shutdown)
            nodes.append({'name': name, 'type': 'http', 'server': '127.0.0.1',
                          'port': server.server_address[1]})
            if name == 'slow':
                slow = server
        with socket.socket() as reservation:
            reservation.bind(('127.0.0.1', 0))
            port = reservation.getsockname()[1]
        config = {'external-controller-unix': str(sock), 'mixed-port': port, 'mode': 'rule',
                  'tun': {'enable': False, 'auto-route': True, 'stack': 'mixed', 'mtu': 1500},
                  'proxies': nodes, 'profile': {'store-selected': True},
                  'proxy-groups': [{'name': 'Choice', 'type': 'fallback', 'proxies': ['slow', 'fast'],
                                    'url': probe_url, 'expected-status': '204', 'interval': 600, 'lazy': False}],
                  'rules': ['MATCH,Choice']}
        (root / 'config.yaml').write_text(json.dumps(config))

        def start(index):
            log = resources.enter_context((root / ('mihomo-' + str(index) + '.log')).open('w'))
            process = subprocess.Popen([binary, '-d', str(root)], stdout=log, stderr=log)

            def stop():
                if process.poll() is None:
                    process.terminate()
                    try:
                        process.wait(timeout=5)
                    except subprocess.TimeoutExpired:
                        process.kill()
                        process.wait(timeout=3)
            resources.callback(stop)
            return process

        def wait_for(process, condition):
            deadline = time.monotonic() + 12
            while not condition():
                assert process.poll() is None and time.monotonic() < deadline, {
                    p.name: p.read_text()[-2000:] for p in root.glob('mihomo-*.log')}
                time.sleep(.04)

        def first_config(process):
            deadline = time.monotonic() + 12
            while True:
                status, group = controller(sock, '/group/Choice')
                if status:
                    break
                assert process.poll() is None and time.monotonic() < deadline
                time.sleep(.002)
            # Retry only while the socket is unavailable. The first HTTP reply must be usable.
            assert status == 200 and group['name'] == 'Choice', (status, group)
            status, current = controller(sock, '/configs')
            assert status == 200 and current['mixed-port'] == port, (status, current)
            tun = current['tun']
            assert not tun['enable'] and tun['auto-route'] and tun['mtu'] == 1500, tun
            return group

        def health_ready():
            observed = {}
            for name in ['slow', 'fast']:
                status, value = controller(sock, '/proxies/' + name)
                if status == 200:
                    state = value.get('extra', {}).get(probe_url, {})
                    if state.get('history'):
                        observed[name] = state['alive']
            return observed == {'slow': False, 'fast': True}

        def download(label):
            url = 'http://download.example.test/' + label
            result = subprocess.run(['curl', '-q', '-fsS', '--max-time', '5', '--noproxy', '',
                                     '-x', 'http://127.0.0.1:' + str(port), url],
                                    capture_output=True, timeout=7)
            expected = ('fast:download:/' + label).encode()
            assert result.returncode == 0 and result.stdout == expected, {
                'status': result.returncode, 'response': result.stdout.decode(errors='replace'),
                'expected': expected.decode(), 'stderr': result.stderr.decode(errors='replace')}
            return hashlib.sha256(result.stdout).hexdigest()

        process = start(1)
        first_config(process)
        wait_for(process, health_ready)
        slow.probe_state = 'pending'
        replies = []
        pending = threading.Thread(target=lambda: replies.append(controller(sock, '/proxies/Choice', 'slow')[0]))
        pending.start()
        try:
            assert slow.entered.wait(5), 'the earlier selection must enter its real health probe'
            status, _ = controller(sock, '/proxies/Choice', 'fast')
            assert status == 204
            _, current = controller(sock, '/proxies/Choice')
            assert current['fixed'] == 'fast'
        finally:
            slow.release.set()
            pending.join(timeout=8)
        assert not pending.is_alive() and replies == [204], replies
        slow.probe_state = 'pass'
        _, final = controller(sock, '/proxies/Choice')
        first_digest = download('before-restart')
        assert final['fixed'] == final['now'] == 'fast', final
        process.terminate()
        assert process.wait(timeout=6) == 0

        process = start(2)
        restored = first_config(process)
        assert restored['fixed'] == restored['now'] == 'fast', restored
        restored_digest = download('after-restart')
        print(json.dumps({'latestChoice': final['fixed'], 'restoredChoice': restored['fixed'],
                          'lateRequestStatus': replies[0], 'beforeRestartSHA256': first_digest,
                          'afterRestartSHA256': restored_digest}), flush=True)


if __name__ == '__main__':
    check(sys.argv[1])
