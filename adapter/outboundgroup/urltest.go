package outboundgroup

import (
	"context"
	"encoding/json"
	"errors"
	"sync"
	"time"

	"github.com/metacubex/mihomo/common/callback"
	N "github.com/metacubex/mihomo/common/net"
	"github.com/metacubex/mihomo/common/utils"
	C "github.com/metacubex/mihomo/constant"
	P "github.com/metacubex/mihomo/constant/provider"
)

type URLTestOption struct {
	Tolerance uint16 `group:"tolerance,omitempty"`
}

type URLTest struct {
	*GroupBase
	selected       string
	testUrl        string
	expectedStatus string
	tolerance      uint16
	disableUDP     bool

	fastMu       sync.Mutex
	fastNode     C.Proxy
	fastAt       time.Time
	fastVersions []uint32
}

func (u *URLTest) Now() string {
	return u.fast(false).Name()
}

func (u *URLTest) Set(name string) error {
	var p C.Proxy
	for _, proxy := range u.GetProxies(false) {
		if proxy.Name() == name {
			p = proxy
			break
		}
	}
	if p == nil {
		return errors.New("proxy not exist")
	}
	u.ForceSet(name)
	return nil
}

func (u *URLTest) ForceSet(name string) {
	u.fastMu.Lock()
	defer u.fastMu.Unlock()
	u.selected = name
	u.fastAt = time.Time{}
}

// DialContext implements C.ProxyAdapter
func (u *URLTest) DialContext(ctx context.Context, metadata *C.Metadata) (c C.Conn, err error) {
	proxy := u.fast(true)
	c, err = proxy.DialContext(ctx, metadata)
	if err == nil {
		c.AppendToChains(u)
	} else {
		u.onDialFailed(proxy.Type(), err, u.healthCheck)
	}

	if N.NeedHandshake(c) {
		c = callback.NewFirstWriteCallBackConn(c, func(err error) {
			if err == nil {
				u.onDialSuccess()
			} else {
				u.onDialFailed(proxy.Type(), err, u.healthCheck)
			}
		})
	}

	return c, err
}

// ListenPacketContext implements C.ProxyAdapter
func (u *URLTest) ListenPacketContext(ctx context.Context, metadata *C.Metadata) (C.PacketConn, error) {
	proxy := u.fast(true)
	pc, err := proxy.ListenPacketContext(ctx, metadata)
	if err == nil {
		pc.AppendToChains(u)
	} else {
		u.onDialFailed(proxy.Type(), err, u.healthCheck)
	}

	return pc, err
}

// Unwrap implements C.ProxyAdapter
func (u *URLTest) Unwrap(metadata *C.Metadata, touch bool) C.Proxy {
	return u.fast(touch)
}

func (u *URLTest) healthCheck() {
	u.invalidateFast()
	u.GroupBase.healthCheck()
	u.invalidateFast()
}

func (u *URLTest) invalidateFast() {
	u.fastMu.Lock()
	u.fastAt = time.Time{}
	u.fastMu.Unlock()
}

func (u *URLTest) fast(touch bool) C.Proxy {
	if touch {
		u.Touch()
	}
	u.fastMu.Lock()
	defer u.fastMu.Unlock()

	for i, provider := range u.providers {
		if version := provider.Version(); version != u.fastVersions[i] {
			u.fastVersions[i] = version
			u.fastAt = time.Time{}
		}
	}
	if time.Since(u.fastAt) >= 10*time.Second {
		u.fastNode = u.selectFast(u.GetProxies(false))
		u.fastAt = time.Now()
	}
	return u.fastNode
}

func (u *URLTest) selectFast(proxies []C.Proxy) C.Proxy {
	target := C.URLTestTarget{URL: u.testUrl, Type: u.testType}
	if u.selected != "" {
		for _, proxy := range proxies {
			if proxy.Name() == u.selected && target.Alive(proxy) {
				return proxy
			}
		}
	}

	var previous proxyMember
	if u.fastNode != nil {
		previous = memberOf(u.fastNode)
	}
	var fastest, current C.Proxy
	var minDelay uint16
	for _, proxy := range proxies {
		if !target.Alive(proxy) {
			continue
		}
		if u.fastNode != nil && memberOf(proxy) == previous {
			current = proxy
		}
		delay := target.Delay(proxy)
		if fastest == nil || delay < minDelay {
			fastest, minDelay = proxy, delay
		}
	}
	switch {
	case current != nil && uint32(target.Delay(current)) <= uint32(minDelay)+uint32(u.tolerance):
		return current
	case fastest != nil:
		return fastest
	default:
		return proxies[0]
	}
}

// SupportUDP implements C.ProxyAdapter
func (u *URLTest) SupportUDP() bool {
	if u.disableUDP {
		return false
	}
	return u.fast(false).SupportUDP()
}

// IsL3Protocol implements C.ProxyAdapter
func (u *URLTest) IsL3Protocol(metadata *C.Metadata) bool {
	return u.fast(false).IsL3Protocol(metadata)
}

// MarshalJSON implements C.ProxyAdapter
func (u *URLTest) MarshalJSON() ([]byte, error) {
	all := []string{}
	for _, proxy := range u.GetProxies(false) {
		all = append(all, proxy.Name())
	}
	u.fastMu.Lock()
	fixed := u.selected
	u.fastMu.Unlock()
	return json.Marshal(map[string]any{
		"type":           u.Type().String(),
		"now":            u.Now(),
		"all":            all,
		"testUrl":        u.testUrl,
		"testType":       u.testType.String(),
		"expectedStatus": u.expectedStatus,
		"fixed":          fixed,
		"hidden":         u.Hidden(),
		"icon":           u.Icon(),
		"emptyFallback":  u.EmptyFallback().Name(),
	})
}

func (u *URLTest) Providers() []P.ProxyProvider {
	return u.providers
}

func (u *URLTest) Proxies() []C.Proxy {
	return u.GetProxies(false)
}

func (u *URLTest) URLTest(ctx context.Context, url string, expectedStatus utils.IntRanges[uint16]) (map[string]uint16, error) {
	return u.GroupBase.URLTest(ctx, u.testUrl, expectedStatus)
}

func NewURLTest(option GroupCommonOption, urlTestOption URLTestOption, emptyFallback C.Proxy, providers []P.ProxyProvider) (*URLTest, error) {
	if emptyFallback == nil {
		return nil, errors.New("empty fallback proxy not exist")
	}
	urlTest := &URLTest{
		GroupBase: NewGroupBase(GroupBaseOption{
			Name:           option.Name,
			Type:           C.URLTest,
			Hidden:         option.Hidden,
			Icon:           option.Icon,
			Filter:         option.Filter,
			ExcludeFilter:  option.ExcludeFilter,
			ExcludeType:    option.ExcludeType,
			TestTimeout:    option.TestTimeout,
			MaxFailedTimes: option.MaxFailedTimes,
			EmptyFallback:  emptyFallback,
			Providers:      providers,
			TestType:       option.urlTestType(),
		}),
		fastVersions:   make([]uint32, len(providers)),
		disableUDP:     option.DisableUDP,
		testUrl:        option.URL,
		expectedStatus: option.ExpectedStatus,
		tolerance:      urlTestOption.Tolerance,
	}

	return urlTest, nil
}
