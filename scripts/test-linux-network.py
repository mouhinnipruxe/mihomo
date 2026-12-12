#!/usr/bin/env python3
"""Run real-kernel regressions in disposable namespaces, without changing the host network."""

import hashlib
import json
import os
from pathlib import Path
import platform
import re
import resource
import shutil
import signal
import subprocess
import sys
import tempfile
import time


ROOT = Path(__file__).resolve().parents[1]
TUN = ROOT.parent / 'sing-tun'


def command(args, **kwargs):
    return subprocess.run(args, check=True, text=True, **kwargs)


def main():
    if platform.system() != 'Linux' or os.geteuid() != 0:
        raise RuntimeError('Run as root on Linux; every case uses private network, mount and PID namespaces')
    for tool in ['go', 'make', 'unshare', 'mount', 'ip', 'nft', 'iptables', 'ip6tables',
                 'iptables-legacy', 'ip6tables-legacy', 'iptables-nft', 'ip6tables-nft',
                 'ipvsadm', 'conntrack', 'python3', 'socat', 'curl']:
        if shutil.which(tool) is None:
            raise RuntimeError('Missing required integration tool: ' + tool)
    if not (TUN / 'go.mod').is_file():
        raise RuntimeError('The sibling sing-tun checkout is required')
    resource.setrlimit(resource.RLIMIT_MEMLOCK, (resource.RLIM_INFINITY, resource.RLIM_INFINITY))
    output = Path(sys.argv[1] if len(sys.argv) > 1 else tempfile.mkdtemp(prefix='mihomo-network-')).resolve()
    if output.exists() and any(output.iterdir()):
        raise RuntimeError('Use a new output directory to preserve previous evidence')
    output.mkdir(parents=True, exist_ok=True)
    env = dict(os.environ, GOWORK=str(ROOT / 'go.local.work'), SING_TUN_INTEGRATION='1',
               MIHOMO_IFACE_INTEGRATION='1', CGO_ENABLED='0')
    report = {'passed': False, 'kernel': platform.release(), 'architecture': platform.machine(), 'cases': []}
    report['tools'] = {tool: command([tool, flag], capture_output=True).stdout.strip()
                       for tool, flag in [('iptables', '--version'), ('iptables-legacy', '--version'),
                                          ('iptables-nft', '--version'), ('nft', '--version'), ('ipvsadm', '--version')]}
    # The lock regression needs legacy xtables. Only this process's PATH changes;
    # explicit nft frontends and native nftables remain available to their cases.
    frontends = output / 'legacy-bin'
    frontends.mkdir()
    for tool in ['iptables', 'ip6tables']:
        for suffix in ['', '-save', '-restore']:
            target = shutil.which(tool + '-legacy' + suffix)
            if target is None:
                raise RuntimeError('Missing legacy frontend: ' + tool + '-legacy' + suffix)
            (frontends / (tool + suffix)).symlink_to(target)
    env['PATH'] = str(frontends) + os.pathsep + env['PATH']
    for name, repo in [('mihomo', ROOT), ('sing-tun', TUN)]:
        if (repo / '.git').exists() and shutil.which('git'):
            report[name] = {
                'commit': command(['git', '-C', str(repo), 'rev-parse', 'HEAD'], capture_output=True).stdout.strip(),
                'status': command(['git', '-C', str(repo), 'status', '--porcelain'], capture_output=True).stdout,
            }
        else:
            # Source archives retain metadata written by the exporting checkout.
            report[name] = json.loads((repo / '.network-test-source.json').read_text())
    arch = command(['go', 'env', 'GOARCH'], env=env, capture_output=True).stdout.strip()
    (output / 'report.json').write_text(json.dumps(report, indent=2) + '\n')
    with (output / 'build.log').open('w') as log:
        command(['make', 'build-local-sing-tun', 'BINDIR=' + str(output), 'BRANCH=Alpha',
                 'VERSION=network-test-' + report['mihomo']['commit'][:8]],
                cwd=ROOT, env=env, stdout=log, stderr=log)
        suites = [
            ('sing-tun', TUN, '.', sorted({name for path in TUN.glob('*_test.go')
                if path.name.startswith(('route_', 'redirect_', 'tun_linux'))
                for name in re.findall(r'^func (Test\w+)\(', path.read_text(), re.M)})),
            ('dns-rules', ROOT, './listener/sing_tun', ['TestLinuxConfiguredDNSHijack', 'TestLinuxServiceDNSPolicies',
                                                    'TestLinuxControllerSelectionPersistence', 'TestLinuxControllerLifecycle',
                                                    'TestLinuxAutoDetectRoutedInterface', 'TestLinuxStartupTermination']),
            ('interface-cache', ROOT, './component/iface', ['TestLinuxInterfaceCacheSnapshot']),
        ]
        for label, package, files in [
            ('dialer-routing', 'component/dialer', ['interface_test.go']),
            ('startup-context', 'hub/executor', ['startup_context_test.go']),
            ('http-probes', 'adapter', ['adapter_urltest_test.go', 'urltest_claude_test.go', 'urltest_delay_test.go']),
            ('provider-refresh', 'adapter/provider', ['healthcheck_urltest_test.go']),
            ('probe-config', 'constant', ['urltest_test.go']),
            ('system-dns', 'dns', ['system_config_test.go']),
            ('dns-config', 'listener/sing_tun', ['dns_hijack_test.go']),
            ('group-selection', 'adapter/outboundgroup', ['provider_selection_test.go', 'sticky_test.go',
                'urltest_tolerance_test.go', 'parser_urltest_test.go', 'loadbalance_test.go']),
        ]:
            names = sorted({name for file in files for name in re.findall(
                r'^func (Test\w+)\(', (ROOT / package / file).read_text(), re.M)})
            suites.append((label, ROOT, './' + package, names))
        report['expectedCases'] = sum(len(names) for _, _, _, names in suites)
        for label, repo, package, names in suites:
            binary = output / (label + '.test')
            command(['go', 'test', '-c', '-tags=with_gvisor', '-o', str(binary), package],
                    cwd=repo, env=env, stdout=log, stderr=log)
            discovered = command([str(binary), '-test.list=^Test'], env=env, capture_output=True).stdout.splitlines()
            if not names or set(names) - set(discovered):
                raise RuntimeError('Required tests were not discovered: ' + label + ' ' + str(set(names) - set(discovered)))
    env['MIHOMO_TEST_BINARY'] = str(output / ('mihomo-linux-' + arch))
    report['binary'] = {'file': Path(env['MIHOMO_TEST_BINARY']).name,
                        'sha256': hashlib.sha256(Path(env['MIHOMO_TEST_BINARY']).read_bytes()).hexdigest()}
    failed = []
    for label, repo, package, names in suites:
        for name in names:
            start = time.monotonic()
            log_path = output / (label + '-' + name + '.jsonl')
            # A PID namespace also reaps fixture processes if a test panics or times out.
            args = ['go', 'tool', 'test2json', '-t', '-p', label, 'unshare', '--mount', '--net',
                    '--pid', '--fork', '--kill-child', '--mount-proc', '--propagation', 'private',
                    'sh', '-ec', 'mount -t tmpfs tmpfs /run; mkdir -p /run/netns; '
                    'mount -t bpf bpf /sys/fs/bpf; ip link set lo up; exec "$@"', 'network-test',
                    str(output / (label + '.test')), '-test.v', '-test.timeout=180s',
                    '-test.run=^' + re.escape(name) + '$']
            with log_path.open('w') as log:
                process = subprocess.Popen(args, env=env, cwd=repo, stdout=log, stderr=subprocess.STDOUT, start_new_session=True)
                try:
                    code = process.wait(timeout=210)
                except subprocess.TimeoutExpired:
                    os.killpg(process.pid, signal.SIGKILL)
                    process.wait()
                    code = 124
            events = []
            for line in log_path.read_text().splitlines():
                try:
                    events.append(json.loads(line))
                except json.JSONDecodeError:
                    pass
            skipped = [event.get('Test', label) for event in events if event.get('Action') == 'skip']
            child_output = ''.join(event.get('Output', '') for event in events)
            skipped.extend(sorted(set(re.findall(r'--- SKIP: (\S+)', child_output)) - set(skipped)))
            missing_entry = 'warning: no tests to run' in child_output
            passed = any(event.get('Action') == 'pass' and event.get('Test') == name for event in events)
            failures = [event.get('Test', label) for event in events if event.get('Action') == 'fail']
            ok = code == 0 and passed and not skipped and not failures and not missing_entry
            case = {'suite': label, 'test': name, 'passed': ok, 'exitCode': code, 'skipped': skipped,
                    'failures': failures, 'missingEntry': missing_entry,
                    'seconds': round(time.monotonic() - start, 3), 'log': log_path.name}
            report['cases'].append(case)
            (output / 'report.json').write_text(json.dumps(report, indent=2) + '\n')
            print(('PASS' if ok else 'FAIL'), label, name, flush=True)
            if not ok:
                failed.append(label + '/' + name)
    report['passed'] = not failed
    (output / 'report.json').write_text(json.dumps(report, indent=2) + '\n')
    if failed:
        raise RuntimeError('Failed or skipped required cases: ' + ', '.join(failed))
    print('Evidence: ' + str(output / 'report.json'))


if __name__ == '__main__':
    main()
