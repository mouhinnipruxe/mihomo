#!/usr/bin/env python3
"""Exercise manifest negotiation against a real Registry and the full Mihomo program."""
import hashlib
import http.client
import json
import os
from pathlib import Path
import platform
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import urllib.parse
import uuid


IMAGE = 'registry:2.8.3'
REPOSITORY = 'integration/app'


def command(*args):
    return subprocess.check_output(args, text=True, stderr=subprocess.STDOUT, timeout=120).strip()


class UnixHTTP(http.client.HTTPConnection):
    def connect(self):
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.sock.settimeout(self.timeout)
        self.sock.connect(self.host)


def exchange(url, method='GET', body=None, headers=None):
    parts = urllib.parse.urlsplit(url)
    with_http = http.client.HTTPConnection(parts.hostname, parts.port, timeout=5)
    try:
        with_http.request(method, parts.path + ('?' + parts.query if parts.query else ''),
                          body=body, headers=headers or {})
        response = with_http.getresponse()
        return response.status, dict(response.getheaders()), response.read()
    finally:
        with_http.close()


def api(path, endpoint):
    connection = UnixHTTP(str(path), timeout=5)
    try:
        connection.request('GET', endpoint, headers={'Host': 'localhost'})
        response = connection.getresponse()
        body = response.read()
        assert response.status == 200, (endpoint, response.status, body)
        return json.loads(body)
    finally:
        connection.close()


def digest(data):
    return 'sha256:' + hashlib.sha256(data).hexdigest()


def main():
    binary = Path(sys.argv[1]).resolve()
    output = Path(sys.argv[2]).resolve()
    if output.exists() and any(output.iterdir()):
        raise RuntimeError('Use a new evidence directory')
    output.mkdir(parents=True, exist_ok=True)
    if not binary.is_file() or not shutil.which('docker'):
        raise RuntimeError('A jointly built Mihomo executable and Docker are required')
    report = {'passed': False, 'binarySHA256': hashlib.sha256(binary.read_bytes()).hexdigest(),
              'image': IMAGE, 'cases': []}
    (output / 'report.json').write_text(json.dumps(report, indent=2) + '\n')
    architecture = command('docker', 'info', '--format', '{{.Architecture}}')
    native = {'aarch64': 'arm64', 'arm64': 'arm64', 'x86_64': 'amd64', 'amd64': 'amd64'}.get(architecture)
    if native is None or platform.system() == 'Darwin' and native != 'arm64':
        raise RuntimeError('This test requires a native amd64/arm64 daemon; macOS uses Linux arm64')
    name = 'mihomo-registry-test-' + uuid.uuid4().hex[:12]
    process = None
    created = False
    records = []
    try:
        command('docker', 'pull', '--platform', 'linux/' + native, IMAGE)
        identity = json.loads(command('docker', 'image', 'inspect', IMAGE))[0]
        report.update(imageID=identity['Id'], imageDigests=identity.get('RepoDigests'), platform=native)
        command('docker', 'run', '-d', '--name', name, '--platform', 'linux/' + native,
                '-p', '127.0.0.1::5000', IMAGE)
        created = True
        port = json.loads(command('docker', 'inspect', name))[0]['NetworkSettings']['Ports']['5000/tcp'][0]['HostPort']
        base = 'http://127.0.0.1:' + port
        deadline = time.monotonic() + 15
        while True:
            try:
                if exchange(base + '/v2/')[0] == 200:
                    break
            except OSError:
                pass
            assert time.monotonic() < deadline, command('docker', 'logs', name)
            time.sleep(.05)

        config = json.dumps({'architecture': native, 'os': 'linux', 'rootfs': {'type': 'layers', 'diff_ids': []}}).encode()
        config_digest = digest(config)
        status, headers, _ = exchange(base + '/v2/' + REPOSITORY + '/blobs/uploads/', 'POST')
        assert status == 202
        location = urllib.parse.urljoin(base, headers['Location'])
        status, _, _ = exchange(location + ('&' if '?' in location else '?') + 'digest=' + config_digest,
                                'PUT', config, {'Content-Type': 'application/octet-stream'})
        assert status == 201
        fixtures = []
        for prefix, manifest_type, index_type, config_type in [
            ('oci', 'application/vnd.oci.image.manifest.v1+json', 'application/vnd.oci.image.index.v1+json',
             'application/vnd.oci.image.config.v1+json'),
            ('docker', 'application/vnd.docker.distribution.manifest.v2+json',
             'application/vnd.docker.distribution.manifest.list.v2+json', 'application/vnd.docker.container.image.v1+json'),
        ]:
            manifest = {'schemaVersion': 2, 'mediaType': manifest_type,
                        'config': {'mediaType': config_type, 'digest': config_digest, 'size': len(config)}, 'layers': []}
            wire = json.dumps(manifest).encode()
            index = {'schemaVersion': 2, 'mediaType': index_type, 'manifests': [
                {'mediaType': manifest_type, 'digest': digest(wire), 'size': len(wire),
                 'platform': {'architecture': native, 'os': 'linux'}}]}
            for tag, content in [(prefix, manifest), (prefix + '-index', index)]:
                raw = json.dumps(content).encode()
                url = base + '/v2/' + REPOSITORY + '/manifests/' + tag
                status, _, _ = exchange(url, 'PUT', raw, {'Content-Type': content['mediaType']})
                assert status == 201, (tag, status)
                status, _, _ = exchange(url, 'HEAD', headers={'Accept': content['mediaType']})
                assert status == 200, (tag, status)
                status, response_headers, received = exchange(url, headers={'Accept': content['mediaType']})
                assert status == 200 and received == raw and response_headers.get('Docker-Content-Digest') == digest(raw)
                fixtures.append({'tag': tag, 'url': url, 'mediaType': content['mediaType'], 'digest': digest(raw)})

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            sock = root / 'controller'
            groups = [{'name': row['tag'], 'type': 'url-test', 'test-type': 'docker-registry',
                       'url': row['url'], 'proxies': ['healthy'], 'interval': 600, 'lazy': False} for row in fixtures]
            (root / 'config.yaml').write_text(json.dumps({
                'external-controller-unix': str(sock), 'mode': 'rule',
                'proxies': [{'name': 'healthy', 'type': 'direct'}], 'proxy-groups': groups, 'rules': ['MATCH,REJECT']}))
            with (output / 'mihomo.log').open('w') as log:
                process = subprocess.Popen([str(binary), '-d', directory], stdout=log, stderr=log)
                # The controller can accept requests before the proxy groups are installed.
                expected = {group['name'] for group in groups}
                deadline = time.monotonic() + 12
                while True:
                    try:
                        available = api(sock, '/group')['proxies'] or []
                    except (FileNotFoundError, ConnectionRefusedError):
                        available = []
                    missing = expected.difference(group['name'] for group in available)
                    if not missing:
                        break
                    assert process.poll() is None and time.monotonic() < deadline, ('missing groups', sorted(missing))
                    time.sleep(.04)
                for row in fixtures:
                    endpoint = '/group/' + row['tag'] + '/delay?' + urllib.parse.urlencode({'url': row['url'], 'timeout': 5000})
                    values = api(sock, endpoint)
                    assert values.get('healthy', 0) > 0, (row['tag'], values)
                    node = api(sock, '/proxies/healthy')['extra'][row['url']]
                    assert node['alive'] and node['history'][-1]['delay'] > 0, node
                    record = {**row, 'delay': values['healthy'], 'alive': node['alive']}
                    records.append(record)
                    print(json.dumps(record), flush=True)
    finally:
        if process and process.poll() is None:
            process.terminate()
            try:
                process.wait(timeout=8)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(timeout=3)
        if created:
            (output / 'registry.log').write_text(command('docker', 'logs', name))
            command('docker', 'rm', '-f', '-v', name)
        report['cases'] = records
        (output / 'report.json').write_text(json.dumps(report, indent=2) + '\n')
    assert len(records) == 4
    report['passed'] = True
    (output / 'report.json').write_text(json.dumps(report, indent=2) + '\n')


if __name__ == '__main__':
    main()
