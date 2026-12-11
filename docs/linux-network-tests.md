# Linux Network Regression Tests

Place `mihomo` and `sing-tun` as sibling directories and run as `root` from the `mihomo` root directory on Linux. Required tools: Go, `make`, Python 3, `curl`, `util-linux`, `iproute2`, `nftables`, `iptables` (legacy and nft frontends, including `save`/`restore`), `conntrack`, `ipvsadm`, and `socat`. Required kernel features: TUN, network namespaces, `NFQUEUE`, IPVS, BPF, and `nlmon`.

```sh
mihomo_network_results="$(mktemp -d /tmp/mihomo-network.XXXXXX)"
python3 scripts/test-linux-network.py "$mihomo_network_results"
```

The script builds `mihomo` against the sibling `sing-tun` checkout using `make build-local-sing-tun` and runs each test case in isolated network, mount, and PID namespaces. Each run writes to a fresh output directory and fails if any test case is missing or skipped.

## Registry Integration Test

Requires Docker. After the Linux build completes, run the following in the same shell:

```sh
python3 scripts/test-registry-integration.py \
  "$mihomo_network_results/mihomo-linux-$(go env GOARCH)" \
  "$(mktemp -d /tmp/mihomo-registry.XXXXXX)"
```

This test starts a temporary Registry container, publishes OCI manifest/index and Docker schema 2 manifest/manifest list fixtures, verifies group delay-test responses and content digests through the Mihomo controller API, and removes the container and anonymous volumes on exit.

To run this test standalone on Apple Silicon macOS, build with `make build-local-sing-tun BINDIR=/tmp/mihomo-test-bin`, pass `mihomo-darwin-arm64`, and use a Linux `arm64` Docker daemon.

## Outputs and Coverage

`report.json` records versions, environment details, and per-case results; `*.jsonl` files contain test event streams; `build.log` contains build output. The registry test also writes `mihomo.log` and `registry.log`. When running from source archives without `.git` directories, commit metadata for both repositories is read from `.network-test-source.json`.

| Suite | Coverage |
|---|---|
| Kernel tests | IPv4/IPv6 packets, TUN, nftables and legacy iptables, DNAT/IPVS, published ports, RPF/fwmark, CNI routing, topology updates, and cleanup |
| [Full-binary tests](../listener/sing_tun/dns_config_linux_test.go) | Host, gateway, and workload traffic across auto-redirect disabled/enabled, legacy, and fwmark modes; local DNS/HTTP fixtures (`DOMAIN-HIT` routed to `DIRECT`), Fake-IP, domain rules, 512 KiB HTTP downloads, UDP replies, selection persistence, reload, and teardown recovery |
| Probe and selection tests | HTTP probes, provider refresh, healthy member selection, sticky sessions, DNS configuration, and interface cache |
| Registry integration | OCI manifest/index and Docker schema 2 manifest/manifest list format negotiation |
