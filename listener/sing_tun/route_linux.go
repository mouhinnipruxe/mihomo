//go:build linux && !android

package sing_tun

import (
	"net/netip"

	"github.com/jsimonetti/rtnetlink"
	"golang.org/x/sys/unix"
)

func routeInterfaceName(destination netip.Addr, routingMark int) string {
	if !destination.IsValid() || destination.IsUnspecified() {
		return ""
	}
	destination = destination.Unmap()
	conn, err := rtnetlink.Dial(nil)
	if err != nil {
		return ""
	}
	defer conn.Close()
	family := uint8(unix.AF_INET6)
	if destination.Is4() {
		family = unix.AF_INET
	}
	routes, err := conn.Route.Get(&rtnetlink.RouteMessage{
		Family:    family,
		DstLength: uint8(destination.BitLen()),
		Flags:     unix.RTM_F_LOOKUP_TABLE,
		Attributes: rtnetlink.RouteAttributes{
			Dst:  destination.AsSlice(),
			Mark: uint32(routingMark),
		},
	})
	if err != nil {
		return ""
	}
	for _, route := range routes {
		if route.Attributes.OutIface == 0 {
			continue
		}
		if device, err := DefaultInterfaceFinder.ByIndex(int(route.Attributes.OutIface)); err == nil {
			return device.Name
		}
	}
	return ""
}
