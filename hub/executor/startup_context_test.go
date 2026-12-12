package executor

import (
	"context"
	"net/http"
	"net/http/httptest"
	"path/filepath"
	"sync/atomic"
	"testing"
	"time"

	"github.com/metacubex/mihomo/component/resource"
	P "github.com/metacubex/mihomo/constant/provider"
	"github.com/stretchr/testify/require"
)

type startupProvider struct {
	*resource.Fetcher[string]
	finished atomic.Bool
}

func (p *startupProvider) Type() P.ProviderType { return P.Rule }

func (p *startupProvider) Initial() error {
	defer p.finished.Store(true)
	_, err := p.Fetcher.Initial()
	return err
}

func (p *startupProvider) Update() error {
	_, _, err := p.Fetcher.Update()
	return err
}

func TestProviderInitializationContextCancellation(t *testing.T) {
	requested := make(chan struct{})
	requestCanceled := make(chan struct{})
	release := make(chan struct{})
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		close(requested)
		select {
		case <-r.Context().Done():
			close(requestCanceled)
		case <-release:
			_, _ = w.Write([]byte("provider-content"))
		}
	}))
	p := &startupProvider{Fetcher: resource.NewFetcher("blocked", 0,
		resource.NewHTTPVehicle(server.URL, filepath.Join(t.TempDir(), "provider"), "", nil, time.Minute, 0),
		nil, func(data []byte) (string, error) { return string(data), nil }, nil)}
	ctx, cancel := context.WithCancel(context.Background())
	t.Cleanup(func() { cancel(); _ = p.Close(); close(release); server.Close() })
	done := make(chan error, 1)
	go func() { done <- loadProvider(ctx, map[string]*startupProvider{"blocked": p}) }()
	select {
	case <-requested:
	case <-time.After(5 * time.Second):
		t.Fatal("HTTP provider was never requested")
	}
	cancel()
	select {
	case err := <-done:
		require.ErrorIs(t, err, context.Canceled)
		require.True(t, p.finished.Load(), "Initial must finish before cleanup can begin")
	case <-time.After(2 * time.Second):
		t.Fatal("provider initialization did not stop before its one-minute HTTP timeout")
	}
	select {
	case <-requestCanceled:
	case <-time.After(2 * time.Second):
		t.Fatal("provider HTTP request was not canceled")
	}
}

func TestProviderInitializationContextSuccess(t *testing.T) {
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) {
		_, _ = w.Write([]byte("provider-content"))
	}))
	defer server.Close()
	var published atomic.Value
	p := &startupProvider{Fetcher: resource.NewFetcher("normal", 0,
		resource.NewHTTPVehicle(server.URL, filepath.Join(t.TempDir(), "provider"), "", nil, time.Minute, 0),
		nil, func(data []byte) (string, error) { return string(data), nil }, func(value string) { published.Store(value) })}
	defer p.Close()
	ctx, cancel := context.WithCancel(context.Background())
	require.NoError(t, loadProvider(ctx, map[string]*startupProvider{"normal": p}))
	require.True(t, p.finished.Load())
	require.Equal(t, "provider-content", published.Load())
	cancel()
	require.NoError(t, p.Update(), "completed initialization must not close the live provider")
}
