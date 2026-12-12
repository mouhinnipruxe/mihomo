//go:build linux

package sing_tun

import (
	"archive/zip"
	"bytes"
	"encoding/json"
	"io"
	"net"
	"net/http"
	"net/http/httptest"
	"os"
	"os/exec"
	"path/filepath"
	"syscall"
	"testing"
	"time"

	"github.com/stretchr/testify/require"
)

func TestLinuxControllerLifecycle(t *testing.T) {
	if os.Getenv("SING_TUN_INTEGRATION") != "1" {
		t.Skip("requires the Linux integration runner")
	}
	binary := os.Getenv("MIHOMO_TEST_BINARY")
	require.NotEmpty(t, binary)
	for _, scenario := range []string{"reload", "ui"} {
		t.Run(scenario, func(t *testing.T) {
			const oldAddr, newAddr = "127.0.0.1:19091", "127.0.0.1:19092"
			var body bytes.Buffer
			if scenario == "ui" {
				archive := zip.NewWriter(&body)
				page, err := archive.Create("dist/index.html")
				require.NoError(t, err)
				_, err = io.WriteString(page, "controller-ui")
				require.NoError(t, err)
				require.NoError(t, archive.Close())
			} else {
				body.WriteString("proxies: [{name: ready, type: direct}]")
			}
			requested, release := make(chan struct{}, 1), make(chan struct{}, 1)
			server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				select {
				case requested <- struct{}{}:
				default:
				}
				select {
				case <-release:
					_, _ = w.Write(body.Bytes())
				case <-r.Context().Done():
				}
			}))
			defer server.Close()
			dir := t.TempDir()
			sock := filepath.Join(dir, "controller")
			cfg := map[string]any{"external-controller": oldAddr, "external-controller-unix": sock, "mixed-port": 19090, "rules": []string{"MATCH,DIRECT"}}
			if scenario == "ui" {
				cfg["external-ui"], cfg["external-ui-url"] = "ui", server.URL+"/ui.zip"
			}
			write := func() {
				data, err := json.Marshal(cfg)
				require.NoError(t, err)
				require.NoError(t, os.WriteFile(filepath.Join(dir, "config.yaml"), data, 0600))
			}
			write()
			cmd := exec.Command(binary, "-d", dir)
			var logs bytes.Buffer
			cmd.Stdout, cmd.Stderr = &logs, &logs
			require.NoError(t, cmd.Start())
			defer func() {
				_ = cmd.Process.Signal(syscall.SIGTERM)
				require.NoError(t, cmd.Wait(), logs.String())
				if t.Failed() {
					t.Log(logs.String())
				}
			}()
			defer close(release)
			client := http.Client{Transport: &http.Transport{DisableKeepAlives: true}, Timeout: time.Second}
			get := func(addr, path string) []byte {
				r, err := client.Get("http://" + addr + path)
				if err != nil {
					return nil
				}
				defer r.Body.Close()
				data, err := io.ReadAll(r.Body)
				if err != nil || r.StatusCode != http.StatusOK {
					return nil
				}
				return data
			}
			waitController := func(addr string, port int) {
				var data []byte
				require.Eventually(t, func() bool {
					data = get(addr, "/configs")
					return data != nil
				}, 5*time.Second, 20*time.Millisecond)
				var current struct {
					MixedPort int `json:"mixed-port"`
				}
				require.NoError(t, json.Unmarshal(data, &current))
				require.Equal(t, port, current.MixedPort)
			}
			if scenario == "reload" {
				waitController(oldAddr, 19090)
				cfg["external-controller"], cfg["mixed-port"] = newAddr, 19091
				cfg["proxy-providers"] = map[string]any{"hold": map[string]any{
					"type": "http", "url": server.URL + "/provider", "path": "./hold.yaml", "interval": 3600,
				}}
				write()
				require.NoError(t, cmd.Process.Signal(syscall.SIGHUP))
			}
			select {
			case <-requested:
			case <-time.After(8 * time.Second):
				t.Fatal("initial download never started")
			}
			if scenario == "reload" {
				require.True(t, get(newAddr, "/configs") == nil)
				_, err := os.Stat(sock)
				require.ErrorIs(t, err, os.ErrNotExist, "old controller still available during reload")
				release <- struct{}{}
				waitController(newAddr, 19091)
				conn, err := net.DialTimeout("tcp", oldAddr, time.Second)
				require.NoError(t, err)
				require.NoError(t, conn.Close())
			} else {
				waitController(oldAddr, 19090)
				release <- struct{}{}
				require.Eventually(t, func() bool { return string(get(oldAddr, "/ui/")) == "controller-ui" }, 5*time.Second, 20*time.Millisecond)
			}
		})
	}
}
