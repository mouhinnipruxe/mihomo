//go:build linux && !android

package iface

import (
	"net"
	"syscall"
	"unsafe"

	"golang.org/x/sys/unix"
)

func interfaceAddressTable() (map[int][]net.Addr, error) {
	data, err := syscall.NetlinkRIB(syscall.RTM_GETADDR, syscall.AF_UNSPEC)
	if err != nil {
		return nil, err
	}
	messages, err := syscall.ParseNetlinkMessage(data)
	if err != nil {
		return nil, err
	}
	addresses := make(map[int][]net.Addr)
	for _, message := range messages {
		if message.Header.Flags&unix.NLM_F_DUMP_INTR != 0 {
			return nil, syscall.EINTR
		}
		if message.Header.Type != syscall.RTM_NEWADDR {
			continue
		}
		if len(message.Data) < syscall.SizeofIfAddrmsg {
			return nil, syscall.EINVAL
		}
		info := (*syscall.IfAddrmsg)(unsafe.Pointer(&message.Data[0]))
		var length int
		switch info.Family {
		case syscall.AF_INET:
			length = net.IPv4len
		case syscall.AF_INET6:
			length = net.IPv6len
		default:
			continue
		}
		attrs, err := syscall.ParseNetlinkRouteAttr(&message)
		if err != nil {
			return nil, err
		}
		var address, local []byte
		for _, attr := range attrs {
			switch attr.Attr.Type {
			case syscall.IFA_ADDRESS:
				address = attr.Value
			case syscall.IFA_LOCAL:
				local = attr.Value
			}
		}
		// Match net.Interface.Addrs: keep the local endpoint and the kernel's prefix length.
		if local != nil {
			address = local
		}
		if len(address) != length || int(info.Prefixlen) > 8*length {
			return nil, syscall.EINVAL
		}
		ip := append(net.IP(nil), address...)
		if length == net.IPv4len {
			ip = net.IPv4(ip[0], ip[1], ip[2], ip[3])
		}
		index := int(info.Index)
		addresses[index] = append(addresses[index], &net.IPNet{IP: ip, Mask: net.CIDRMask(int(info.Prefixlen), 8*length)})
	}
	return addresses, nil
}
