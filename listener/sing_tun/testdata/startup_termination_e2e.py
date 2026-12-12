import http.server
import json
import os
from pathlib import Path
import signal
import shlex
import subprocess
import sys
import tempfile
import threading
import time


binary, scenario = sys.argv[1:]
assert scenario in ("startup", "reload", "steady")


def command(*args):
    return subprocess.check_output(args, text=True)


command("ip", "link", "set", "lo", "up")
command("ip", "link", "add", "startup0", "type", "dummy")
command("ip", "address", "add", "192.0.2.2/24", "dev", "startup0")
command("ip", "link", "set", "startup0", "up")
command("ip", "route", "add", "default", "via", "192.0.2.1")
original = json.loads(command("ip", "-j", "rule"))
requested = threading.Event()
release = threading.Event()


class Handler(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        if self.path == "/blocked":
            requested.set()
            release.wait(40)
        body = b"payload:\n  - DOMAIN,example.test\n" if self.path != "/proof" else b"startup-proof"
        self.send_response(200)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        try:
            self.wfile.write(body)
        except BrokenPipeError:
            pass

    def log_message(self, *args):
        pass


server = http.server.ThreadingHTTPServer(("127.0.0.1", 18888), Handler)
threading.Thread(target=server.serve_forever, daemon=True).start()
with tempfile.TemporaryDirectory() as directory:
    root = Path(directory)
    config = {
        "mode": "rule", "log-level": "debug",
        "hosts": {"serve.example.test": "127.0.0.1"},
        "dns": {"enable": True, "nameserver": ["223.5.5.5"]},
        "tun": {"enable": True, "stack": "mixed", "mtu": 1500,
                "auto-route": True, "auto-detect-interface": True},
        "sniffer": {"enable": True, "parse-pure-ip": True, "override-destination": True,
                    "sniff": {"HTTP": {"ports": [18888]}}},
        "rule-providers": {"blocking": {"type": "http", "behavior": "classical", "interval": 3600,
            "url": "http://127.0.0.1:18888/" + ("blocked" if scenario == "startup" else "rules"),
            "path": "./rules/initial.yaml"}},
        "rules": ["RULE-SET,blocking,DIRECT", "MATCH,DIRECT"],
    }
    path = root / "config.yaml"
    path.write_text(json.dumps(config))
    log_path = root / "mihomo.log"
    env = {k: v for k, v in os.environ.items()
           if not k.startswith("CLASH_") and k.lower() not in ("http_proxy", "https_proxy", "all_proxy", "no_proxy")}
    hook_path = root / "post-down-rules.json"
    env["CLASH_POST_DOWN"] = "ip -j rule > " + shlex.quote(str(hook_path))
    with log_path.open("w") as log:
        process = subprocess.Popen([binary, "-d", directory], env=env, stdout=log, stderr=log)
        try:
            if scenario != "startup":
                deadline = time.monotonic() + 20
                while True:
                    p = subprocess.run(["curl", "-q", "--noproxy", "*", "--silent", "--max-time", "1",
                        "-H", "Host: serve.example.test", "http://203.0.113.14:18888/proof"], capture_output=True)
                    if p.returncode == 0 and p.stdout == b"startup-proof":
                        break
                    assert process.poll() is None and time.monotonic() < deadline, log_path.read_text()
                    time.sleep(.05)
            if scenario == "reload":
                config["rule-providers"]["blocking"].update(url="http://127.0.0.1:18888/blocked", path="./rules/reload.yaml")
                path.write_text(json.dumps(config))
                process.send_signal(signal.SIGHUP)
            if scenario != "steady":
                assert requested.wait(20), "The real HTTP provider did not enter its blocked read"
            active = json.loads(command("ip", "-j", "rule"))
            assert active != original, "TUN routing rules were never installed"
            process.terminate()
            result = process.wait(timeout=5)
            restored = json.loads(command("ip", "-j", "rule"))
            print(json.dumps({"scenario": scenario, "exitCode": result, "rulesBefore": original,
                              "rulesAfter": restored}), flush=True)
            assert result == 0, log_path.read_text()
            assert restored == original, log_path.read_text()
            if scenario == "startup":
                assert not hook_path.exists(), "post-down ran before startup completed"
            else:
                assert json.loads(hook_path.read_text()) == original, "post-down ran before TUN cleanup"
        finally:
            release.set()
            if process.poll() is None:
                process.kill()
                process.wait()
server.shutdown()
server.server_close()
