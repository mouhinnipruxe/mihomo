package outboundgroup

import (
	"bufio"
	"context"
	"encoding/json"
	"io"
	"net"
	"net/http"
	"net/http/httptest"
	"net/netip"
	"os"
	"path/filepath"
	"strings"
	"sync/atomic"
	"testing"
	"time"

	A "github.com/metacubex/mihomo/adapter"
	"github.com/metacubex/mihomo/adapter/outbound"
	P "github.com/metacubex/mihomo/adapter/provider"
	"github.com/metacubex/mihomo/common/utils"
	"github.com/metacubex/mihomo/component/resource"
	C "github.com/metacubex/mihomo/constant"
	CP "github.com/metacubex/mihomo/constant/provider"
	"github.com/metacubex/mihomo/internal/testutil"
	"github.com/stretchr/testify/require"
)

func parseSelectionGroup(t *testing.T, config map[string]any, providers map[string]CP.ProxyProvider, nodes ...C.Proxy) ProxyGroup {
	t.Helper()
	proxies := map[string]C.Proxy{"COMPATIBLE": A.NewProxy(outbound.NewCompatible())}
	for _, p := range nodes {
		proxies[p.Name()] = p
	}
	config["name"] = "review"
	g, err := ParseProxyGroup(config, proxies, providers, nil, nil)
	require.NoError(t, err)
	return g
}

func TestFallbackPendingProbePreservesLatestChoice(t *testing.T) {
	for _, choice := range []struct{ action, name string }{{"select", "fast"}, {"clear", ""}} {
		t.Run(choice.action, func(t *testing.T) {
			entered := make(chan struct{}, 1)
			retest, release := context.WithCancel(context.Background())
			var checking atomic.Bool
			server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, req *http.Request) {
				if !checking.Load() {
					w.WriteHeader(http.StatusServiceUnavailable)
					return
				}
				select {
				case entered <- struct{}{}:
				default:
				}
				select {
				case <-retest.Done():
				case <-req.Context().Done():
					return
				}
				w.WriteHeader(http.StatusNoContent)
			}))
			defer server.Close()
			defer release()
			slow := A.NewProxy(outbound.NewDirectWithOption(outbound.DirectOption{Name: "slow"}))
			fast := A.NewProxy(outbound.NewDirectWithOption(outbound.DirectOption{Name: "fast"}))
			group := parseSelectionGroup(t, map[string]any{"type": "fallback", "proxies": []string{"slow", "fast"},
				"url": server.URL, "expected-status": "204"}, map[string]CP.ProxyProvider{}, slow, fast).(*Fallback)
			expected, err := utils.NewUnsignedRanges[uint16]("204")
			require.NoError(t, err)
			_, err = slow.URLTest(context.Background(), server.URL, expected)
			require.NoError(t, err)
			require.False(t, slow.AliveForTestUrl(server.URL))
			checking.Store(true)
			done := make(chan error, 1)
			go func() { done <- group.Set("slow") }()
			select {
			case <-entered:
			case <-time.After(2 * time.Second):
				t.Fatal("slow member did not begin its retest")
			}
			if choice.name == "" {
				group.ForceSet("")
			} else {
				require.NoError(t, group.Set(choice.name))
			}
			release()
			select {
			case err := <-done:
				require.ErrorIs(t, err, ErrSelectionSuperseded)
			case <-time.After(2 * time.Second):
				t.Fatal("manual selection did not finish after its retest")
			}
			data, err := group.MarshalJSON()
			require.NoError(t, err)
			var state struct{ Fixed string }
			require.NoError(t, json.Unmarshal(data, &state))
			require.Equal(t, choice.name, state.Fixed)
		})
	}
}

func inlineSelectionProvider(t *testing.T, name string) CP.ProxyProvider {
	t.Helper()
	p, err := P.ParseProxyProvider(name, map[string]any{"type": "inline", "payload": []map[string]any{{"type": "direct", "name": "shared"}}}, nil)
	require.NoError(t, err)
	t.Cleanup(func() { require.NoError(t, p.(*P.InlineProvider).Close()) })
	return p
}

func TestStickySessionsKeepsSameProviderOnRefresh(t *testing.T) {
	file := filepath.Join(t.TempDir(), "nodes")
	parser := func(data []byte) ([]C.Proxy, error) {
		var proxies []C.Proxy
		for _, name := range strings.Split(string(data), "\n") {
			p, err := A.ParseProxy(map[string]any{"name": name, "type": "direct"}, A.WithProviderName("A"))
			if err != nil {
				return nil, err
			}
			proxies = append(proxies, p)
		}
		return proxies, nil
	}
	first, err := P.NewProxySetProvider("A", 0, nil, parser, resource.NewFileVehicle(file), P.NewHealthCheck(nil, "", 5000, 0, false, nil))
	require.NoError(t, err)
	defer first.Close()
	second := inlineSelectionProvider(t, "B")
	g := parseSelectionGroup(t, map[string]any{"type": "load-balance", "strategy": "sticky-sessions", "use": []string{"A", "B"}}, map[string]CP.ProxyProvider{"A": first, "B": second}).(*LoadBalance)
	req := request("", "session.example")
	require.Equal(t, "B", g.Unwrap(req, true).ProxyInfo().ProviderName)
	for _, names := range []string{"shared", "other\nshared"} {
		require.NoError(t, os.WriteFile(file, []byte(names), 0600))
		require.NoError(t, first.Update())
		require.Equal(t, "B", g.Unwrap(req, true).ProxyInfo().ProviderName, "healthy original exit is still present")
	}
}

func TestURLTestKeepsSameProviderWithinTolerance(t *testing.T) {
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) { w.WriteHeader(204) }))
	defer srv.Close()
	first, second := inlineSelectionProvider(t, "A"), inlineSelectionProvider(t, "B")
	for _, p := range []CP.ProxyProvider{first, second} {
		_, err := p.Proxies()[0].URLTest(context.Background(), srv.URL, nil)
		require.NoError(t, err)
	}
	g := parseSelectionGroup(t, map[string]any{"type": "url-test", "tolerance": 1000, "url": srv.URL, "use": []string{"A", "B"}}, map[string]CP.ProxyProvider{"A": first, "B": second}).(*URLTest)
	// Establish A as the active exit before a normal cache recomputation.
	require.NoError(t, g.Set("shared"))
	require.Equal(t, "A", g.Unwrap(nil, true).ProxyInfo().ProviderName)
	g.ForceSet("")
	require.Equal(t, "A", g.Unwrap(nil, true).ProxyInfo().ProviderName)
}

func TestRegistryRejectionDoesNotChangePlainFallback(t *testing.T) {
	testutil.WithDockerCLI(t)
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) { w.WriteHeader(204) }))
	defer srv.Close()
	p := A.NewProxy(outbound.NewDirect())
	b := A.NewProxy(outbound.NewDirectWithOption(outbound.DirectOption{Name: "backup"}))
	g := parseSelectionGroup(t, map[string]any{"type": "fallback", "url": srv.URL + "/plain", "proxies": []string{"DIRECT", "backup"}}, map[string]CP.ProxyProvider{}, p, b).(*Fallback)
	require.Equal(t, "DIRECT", g.Now())
	manifest := srv.URL + "/manifest"
	options := C.URLTestOptions{Type: C.URLTestTypeDockerRegistry}
	_, err := C.URLTestWithOptions(p, context.Background(), manifest, options)
	require.ErrorContains(t, err, "returned status 204")
	require.False(t, (C.URLTestTarget{URL: manifest, Type: C.URLTestTypeDockerRegistry}).Alive(p))
	require.Equal(t, "DIRECT", g.Now(), "an unrelated reachable HTTP endpoint failed only the Registry success predicate")

	srv.Close()
	_, err = C.URLTestWithOptions(p, context.Background(), manifest, options)
	require.Error(t, err)
	require.Equal(t, "backup", g.Now(), "a dial failure still updates ordinary reachability")
}

func TestAnonymousRegistryFallbackDownloadsThroughHealthyMember(t *testing.T) {
	testutil.WithDockerCLI(t)
	payload := strings.Repeat("registry-healthy-exit\n", 4096)
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if strings.HasPrefix(r.URL.Path, "/v2/") {
			w.Header().Set("Content-Type", "application/vnd.oci.image.manifest.v1+json")
			w.WriteHeader(http.StatusOK)
			return
		}
		_, _ = io.WriteString(w, payload)
	}))
	defer server.Close()
	closed, err := net.Listen("tcp", "127.0.0.1:0")
	require.NoError(t, err)
	port := closed.Addr().(*net.TCPAddr).Port
	require.NoError(t, closed.Close())
	bad, err := A.ParseProxy(map[string]any{"name": "unreachable", "type": "http", "server": "127.0.0.1", "port": port})
	require.NoError(t, err)
	good := A.NewProxy(outbound.NewDirectWithOption(outbound.DirectOption{Name: "healthy"}))
	url := server.URL + "/v2/example/manifests/latest"
	g := parseSelectionGroup(t, map[string]any{"type": "fallback", "test-type": "docker-registry", "url": url,
		"proxies": []string{"unreachable", "healthy"}}, map[string]CP.ProxyProvider{}, bad, good).(*Fallback)
	for _, provider := range g.Providers() {
		provider.HealthCheck()
	}
	target := C.URLTestTarget{URL: url, Type: C.URLTestTypeDockerRegistry}
	require.False(t, target.Alive(bad))
	require.True(t, target.Alive(good))
	require.Equal(t, "healthy", g.Now())
	metadata := &C.Metadata{}
	require.NoError(t, metadata.SetRemoteAddress(server.Listener.Addr().String()))
	ctx, cancel := context.WithTimeout(context.Background(), time.Second*3)
	defer cancel()
	connection, err := g.DialContext(ctx, metadata)
	require.NoError(t, err)
	defer connection.Close()
	require.NoError(t, connection.SetDeadline(time.Now().Add(time.Second*3)))
	request, err := http.NewRequest(http.MethodGet, server.URL+"/payload", nil)
	require.NoError(t, err)
	require.NoError(t, request.Write(connection))
	response, err := http.ReadResponse(bufio.NewReader(connection), request)
	require.NoError(t, err)
	defer response.Body.Close()
	body, err := io.ReadAll(response.Body)
	require.NoError(t, err)
	require.Equal(t, http.StatusOK, response.StatusCode)
	require.Equal(t, payload, string(body))
}

func TestURLTestDialsNewMemberAfterProviderRefresh(t *testing.T) {
	var oldHits, newHits atomic.Int32
	endpoint := func(hits *atomic.Int32) *httptest.Server {
		s := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
			if r.Method != http.MethodConnect {
				t.Errorf("method %s", r.Method)
			}
			hits.Add(1)
			w.WriteHeader(200)
		}))
		t.Cleanup(s.Close)
		return s
	}
	old, newServer := endpoint(&oldHits), endpoint(&newHits)
	file := filepath.Join(t.TempDir(), "members")
	parser := func(data []byte) ([]C.Proxy, error) {
		name := string(data)
		s := old
		if name == "new" {
			s = newServer
		}
		p, err := A.ParseProxy(map[string]any{"type": "http", "name": name, "server": "127.0.0.1", "port": s.Listener.Addr().(*net.TCPAddr).Port}, A.WithProviderName("source"))
		return []C.Proxy{p}, err
	}
	pd, err := P.NewProxySetProvider("source", 0, nil, parser, resource.NewFileVehicle(file), P.NewHealthCheck(nil, "", 5000, 0, false, nil))
	require.NoError(t, err)
	t.Cleanup(func() { _ = pd.Close() })
	update := func(name string) {
		require.NoError(t, os.WriteFile(file, []byte(name), 0600))
		require.NoError(t, pd.Update())
		require.Equal(t, name, pd.Proxies()[0].Name())
	}
	update("old")
	g, err := ParseProxyGroup(map[string]any{"name": "review", "type": "url-test", "use": []string{"source"}}, map[string]C.Proxy{"COMPATIBLE": A.NewProxy(outbound.NewCompatible())}, map[string]CP.ProxyProvider{"source": pd}, nil, nil)
	require.NoError(t, err)
	u := g.(*URLTest)
	dial := func() {
		c, err := u.DialContext(context.Background(), &C.Metadata{DstIP: netip.MustParseAddr("192.0.2.5"), DstPort: 443})
		require.NoError(t, err)
		require.NoError(t, c.Close())
	}
	dial()
	require.EqualValues(t, 1, oldHits.Load())
	update("new")
	require.Equal(t, "new", u.Proxies()[0].Name())
	dial()
	require.EqualValues(t, 1, newHits.Load(), "new connections must use a currently published member")
	require.EqualValues(t, 1, oldHits.Load(), "removed member must not receive another connection")
}
