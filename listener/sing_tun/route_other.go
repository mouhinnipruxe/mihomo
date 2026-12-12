//go:build !linux || android

package sing_tun

import "net/netip"

func routeInterfaceName(netip.Addr, int) string {
	return ""
}
