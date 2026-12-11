//go:build linux && !android

package iface

import (
	"bytes"
	"errors"
	"fmt"
	"net"
	"net/netip"
	"os"
	"os/exec"
	"reflect"
	"sort"
	"strings"
	"syscall"
	"testing"
	"unsafe"

	"golang.org/x/sys/unix"
)

func TestLinuxInterfaceCacheSnapshot(t *testing.T) {
	if os.Getenv("MIHOMO_IFACE_INTEGRATION") != "1" {
		t.Skip("requires an isolated Linux network namespace")
	}
	if os.Getenv("MIHOMO_IFACE_TEST_CHILD") != "1" {
		binary, err := os.Executable()
		if err != nil {
			t.Fatal(err)
		}
		cmd := exec.Command("unshare", "--net", "--mount", "--propagation", "private", binary,
			"-test.run=^TestLinuxInterfaceCacheSnapshot$", "-test.v")
		cmd.Env = append(os.Environ(), "MIHOMO_IFACE_TEST_CHILD=1")
		out, err := cmd.CombinedOutput()
		if err != nil {
			t.Fatalf("isolated interface test: %v\n%s", err, out)
		}
		t.Log(string(out))
		return
	}
	var commands strings.Builder
	commands.WriteString("link set lo up\n")
	for i := 0; i < 24; i++ {
		fmt.Fprintf(&commands, "link add cache%d type dummy\n", i)
		fmt.Fprintf(&commands, "addr add 192.0.2.%d/24 dev cache%d\n", i+1, i)
		fmt.Fprintf(&commands, "link set cache%d up\n", i)
	}
	commands.WriteString("addr add 192.0.2.100/25 dev cache0 label cache0:alias\n")
	commands.WriteString("addr add fd00:1234::1/64 dev cache0 nodad\n")
	commands.WriteString("link add down0 type dummy\naddr add 203.0.113.7/32 dev down0\n")
	commands.WriteString("tuntap add dev peer0 mode tun\n")
	commands.WriteString("addr add 198.18.0.1 peer 198.18.0.2/30 dev peer0\n")
	commands.WriteString("addr add fd00:2345::1 peer fd00:2345::2/126 dev peer0 nodad\nlink set peer0 up\n")
	commands.WriteString("link add nlmon0 type nlmon\nlink set nlmon0 up\n")
	cmd := exec.Command("ip", "-batch", "-")
	cmd.Stdin = strings.NewReader(commands.String())
	if out, err := cmd.CombinedOutput(); err != nil {
		t.Fatalf("create actual interface fixtures: %v\n%s", err, out)
	}
	monitor, err := net.InterfaceByName("nlmon0")
	if err != nil {
		t.Fatal(err)
	}
	protocolBytes := [2]byte{0, unix.ETH_P_ALL}
	protocol := *(*uint16)(unsafe.Pointer(&protocolBytes[0]))
	fd, err := unix.Socket(unix.AF_PACKET, unix.SOCK_RAW|unix.SOCK_CLOEXEC, int(protocol))
	if err != nil {
		t.Fatal(err)
	}
	defer unix.Close(fd)
	if err := unix.SetsockoptInt(fd, unix.SOL_SOCKET, unix.SO_RCVBUFFORCE, 4<<20); err != nil {
		t.Fatal(err)
	}
	if err := unix.Bind(fd, &unix.SockaddrLinklayer{Protocol: protocol, Ifindex: monitor.Index}); err != nil {
		t.Fatal(err)
	}
	FlushCache()
	interfaces, err := Interfaces()
	if err != nil {
		t.Fatal(err)
	}
	requests := 0
	buf := make([]byte, 65536)
	// Linux's RTM_GETADDR dump request has a 17-byte header and rtgenmsg.
	requestHeader := syscall.NlMsghdr{Len: 17, Type: syscall.RTM_GETADDR, Flags: syscall.NLM_F_REQUEST | syscall.NLM_F_DUMP}
	request := (*[syscall.NLMSG_HDRLEN]byte)(unsafe.Pointer(&requestHeader))[:8]
	for {
		n, _, err := unix.Recvfrom(fd, buf, unix.MSG_DONTWAIT)
		if errors.Is(err, unix.EAGAIN) {
			break
		}
		if err != nil {
			t.Fatal(err)
		}
		requests += bytes.Count(buf[:n], request)
	}
	if requests == 0 {
		t.Fatal("nlmon did not observe an actual address-dump request")
	}
	stats, err := unix.GetsockoptTpacketStats(fd, unix.SOL_PACKET, unix.PACKET_STATISTICS)
	if err != nil {
		t.Fatal(err)
	}
	if stats.Drops != 0 {
		t.Fatalf("nlmon dropped %d packets; address-query counts are incomplete", stats.Drops)
	}
	for name, got := range interfaces {
		standard, err := net.InterfaceByName(name)
		if err != nil {
			t.Fatal(err)
		}
		if got.Index != standard.Index || got.MTU != standard.MTU || got.Flags != standard.Flags || !bytes.Equal(got.HardwareAddr, standard.HardwareAddr) {
			t.Errorf("%s interface metadata differs: %+v vs %+v", name, got, standard)
		}
		addrs, err := standard.Addrs()
		if err != nil {
			t.Fatal(err)
		}
		var want []netip.Prefix
		for _, addr := range addrs {
			prefix, err := netip.ParsePrefix(addr.String())
			if err != nil {
				t.Fatal(err)
			}
			want = append(want, prefix)
		}
		sort.Slice(want, func(i, j int) bool { return want[i].String() < want[j].String() })
		actual := append([]netip.Prefix(nil), got.Addresses...)
		sort.Slice(actual, func(i, j int) bool { return actual[i].String() < actual[j].String() })
		if !reflect.DeepEqual(actual, want) {
			t.Errorf("%s addresses differ: got %v want %v", name, actual, want)
		}
	}
	if _, err := ResolveInterfaceByAddr(netip.MustParseAddr("203.0.113.7")); !errors.Is(err, ErrIfaceNotFound) {
		t.Errorf("down interface participated in address routing: %v", err)
	}
	if got, err := ResolveInterfaceByAddr(netip.MustParseAddr("192.0.2.100")); err != nil || got.Name != "cache0" {
		t.Errorf("IPv4 alias lookup: got %v err %v", got, err)
	}
	t.Logf("interfaces=%d RTM_GETADDR requests=%d", len(interfaces), requests)
	if requests != 1 {
		t.Fatalf("one cache refresh must use one address snapshot, got %d full address dumps", requests)
	}
	if out, err := exec.Command("ip", "addr", "del", "192.0.2.100/25", "dev", "cache0").CombinedOutput(); err != nil {
		t.Fatalf("remove IPv4 alias: %v\n%s", err, out)
	}
	FlushCache()
	if local, err := IsLocalIp(netip.MustParseAddr("192.0.2.100")); err != nil || local {
		t.Errorf("removed address remained in cache: local=%v err=%v", local, err)
	}
}
