package dialer

import (
	"net/netip"
	"testing"
)

type recordingInterfaceFinder struct {
	legacyCalls int
	mark        int
	destination netip.Addr
}

func (f *recordingInterfaceFinder) FindInterfaceName(destination netip.Addr) string {
	f.legacyCalls++
	return ""
}

func (f *recordingInterfaceFinder) FindInterfaceNameWithRoutingMark(destination netip.Addr, mark int) string {
	f.destination, f.mark = destination, mark
	return ""
}

type legacyInterfaceFinder struct {
	calls int
}

func (f *legacyInterfaceFinder) FindInterfaceName(netip.Addr) string {
	f.calls++
	return ""
}

func TestInterfaceFinderCompatibilityAndOverrides(t *testing.T) {
	previousFinder := DefaultInterfaceFinder.Load()
	previousInterface := DefaultInterface.Load()
	defer DefaultInterfaceFinder.Store(previousFinder)
	defer DefaultInterface.Store(previousInterface)
	DefaultInterface.Store("")
	legacy := &legacyInterfaceFinder{}
	DefaultInterfaceFinder.Store(legacy)
	if got := findInterfaceName(netip.MustParseAddr("10.122.166.191"), 0x4321); got != "" || legacy.calls != 1 {
		t.Fatalf("legacy finder was not preserved: got=%q calls=%d", got, legacy.calls)
	}
	for _, tc := range []struct {
		name    string
		global  string
		options []Option
	}{
		{name: "global-interface", global: "configured-interface"},
		{name: "explicit-interface", options: []Option{WithInterface("configured-interface")}},
	} {
		t.Run(tc.name, func(t *testing.T) {
			DefaultInterface.Store(tc.global)
			finder := &recordingInterfaceFinder{}
			DefaultInterfaceFinder.Store(finder)
			_, _, err := listenConfig("udp4", "127.0.0.1:0", netip.MustParseAddrPort("10.122.166.191:53"), applyOptions(tc.options...))
			if err != nil {
				t.Fatal(err)
			}
			if finder.legacyCalls != 0 || finder.destination.IsValid() {
				t.Fatal("auto-detection overrode the configured interface")
			}
		})
	}
}

func TestInterfaceFinderReceivesRoutingMark(t *testing.T) {
	previousFinder := DefaultInterfaceFinder.Load()
	previousInterface := DefaultInterface.Load()
	previousMark := DefaultRoutingMark.Load()
	defer DefaultInterfaceFinder.Store(previousFinder)
	defer DefaultInterface.Store(previousInterface)
	defer DefaultRoutingMark.Store(previousMark)
	DefaultInterface.Store("")
	DefaultRoutingMark.Store(0x2024)
	destination := netip.MustParseAddrPort("10.122.166.191:53")
	for _, tc := range []struct {
		name    string
		options []Option
		want    int
	}{
		{name: "default", want: 0x2024},
		{name: "explicit", options: []Option{WithRoutingMark(0x4321)}, want: 0x4321},
	} {
		t.Run(tc.name, func(t *testing.T) {
			finder := &recordingInterfaceFinder{}
			DefaultInterfaceFinder.Store(finder)
			_, _, err := listenConfig("udp4", "127.0.0.1:0", destination, applyOptions(tc.options...))
			if err != nil {
				t.Fatal(err)
			}
			if finder.legacyCalls != 0 || finder.destination != destination.Addr() || finder.mark != tc.want {
				t.Fatalf("route lookup got legacy=%d destination=%s mark=%#x, want destination=%s mark=%#x",
					finder.legacyCalls, finder.destination, finder.mark, destination.Addr(), tc.want)
			}
		})
	}
}
