//go:build !linux || android

package iface

import "net"

func interfaceAddressTable() (map[int][]net.Addr, error) {
	return nil, nil
}
