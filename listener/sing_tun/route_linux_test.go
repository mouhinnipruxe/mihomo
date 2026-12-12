//go:build linux && !android

package sing_tun

import (
	"net/netip"
	"os"
	"os/exec"
	"strings"
	"testing"

	"github.com/metacubex/mihomo/component/dialer"
	"github.com/metacubex/mihomo/component/iface"
	"github.com/metacubex/mihomo/log"
	tun "github.com/metacubex/sing-tun"
)

func TestLinuxAutoDetectRoutedInterface(t *testing.T) {
	if os.Getenv("SING_TUN_INTEGRATION") != "1" {
		t.Skip("requires an isolated privileged Linux network namespace")
	}
	if os.Getenv("MIHOMO_ROUTE_TEST_CHILD") != "1" {
		binary, err := os.Executable()
		if err != nil {
			t.Fatal(err)
		}
		cmd := exec.Command("unshare", "--net", "--mount", "--propagation", "private", binary,
			"-test.run=^TestLinuxAutoDetectRoutedInterface$", "-test.v")
		cmd.Env = append(os.Environ(), "MIHOMO_ROUTE_TEST_CHILD=1")
		out, err := cmd.CombinedOutput()
		if err != nil {
			t.Fatalf("isolated route lookup: %v\n%s", err, out)
		}
		t.Log(string(out))
		return
	}
	cmd := exec.Command("ip", "-batch", "-")
	cmd.Stdin = strings.NewReader(`link set lo up
link add uplink0 type dummy
addr add 192.0.2.1/24 dev uplink0
link set uplink0 up
route add default via 192.0.2.2 dev uplink0
link add cni0 type dummy
addr add 198.51.100.1/32 dev cni0
link set cni0 up
route add 10.122.166.128/26 dev cni0
link add marked0 type dummy
addr add 203.0.113.1/32 dev marked0
link set marked0 up
route add default dev marked0 table 100
rule add pref 8999 fwmark 0x4321 table 100
link add Meta type dummy
addr add 198.18.0.1/30 dev Meta
link set Meta up
route add default dev Meta table 2022
rule add pref 9000 to 10.122.166.128/26 lookup main
rule add pref 9001 lookup 2022
`)
	if out, err := cmd.CombinedOutput(); err != nil {
		t.Fatalf("create route fixture: %v\n%s", err, out)
	}
	iface.FlushCache()
	networkMonitor, err := tun.NewNetworkUpdateMonitor(log.SingLogger)
	if err != nil {
		t.Fatal(err)
	}
	if err := networkMonitor.Start(); err != nil {
		t.Fatal(err)
	}
	defer networkMonitor.Close()
	monitor, err := tun.NewDefaultInterfaceMonitor(networkMonitor, log.SingLogger,
		tun.DefaultInterfaceMonitorOptions{InterfaceFinder: DefaultInterfaceFinder})
	if err != nil {
		t.Fatal(err)
	}
	if err := monitor.Start(); err != nil {
		t.Fatal(err)
	}
	defer monitor.Close()
	finder := &cDialerInterfaceFinder{tunName: "Meta", defaultInterfaceMonitor: monitor}
	previousMark := dialer.DefaultRoutingMark.Load()
	defer dialer.DefaultRoutingMark.Store(previousMark)
	for _, tc := range []struct {
		name string
		addr string
		mark int32
		want string
	}{
		{"routed-pod", "10.122.166.191", 0, "cni0"},
		{"marked-routed-pod", "10.122.166.191", 0x4321, "marked0"},
		{"tun-route-falls-back", "8.8.8.8", 0, "uplink0"},
	} {
		t.Run(tc.name, func(t *testing.T) {
			dialer.DefaultRoutingMark.Store(tc.mark)
			if got := finder.FindInterfaceName(netip.MustParseAddr(tc.addr)); got != tc.want {
				t.Fatalf("selected %q, want %q from kernel fixture", got, tc.want)
			}
		})
	}
}
