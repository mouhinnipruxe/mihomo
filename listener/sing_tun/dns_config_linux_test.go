//go:build linux

package sing_tun

import (
	_ "embed"
	"os"
	"os/exec"
	"path/filepath"
	"testing"

	"github.com/stretchr/testify/require"
)

//go:embed testdata/dns_hijack_e2e.py
var dnsHijackE2E string

//go:embed testdata/service_dns_e2e.py
var serviceDNSE2E []byte

//go:embed testdata/controller_selection_e2e.py
var controllerSelectionE2E string

func TestLinuxControllerSelectionPersistence(t *testing.T) {
	if os.Getenv("SING_TUN_INTEGRATION") != "1" {
		t.Skip("requires the Linux integration runner")
	}
	binary := os.Getenv("MIHOMO_TEST_BINARY")
	require.NotEmpty(t, binary)
	cmd := exec.Command("python3", "-c", controllerSelectionE2E, binary)
	out, err := cmd.CombinedOutput()
	require.NoError(t, err, string(out))
	t.Log(string(out))
}

func TestLinuxServiceDNSPolicies(t *testing.T) {
	if os.Getenv("SING_TUN_INTEGRATION") != "1" {
		t.Skip("requires privileged Linux network and mount namespaces")
	}
	binary := os.Getenv("MIHOMO_TEST_BINARY")
	require.NotEmpty(t, binary)
	script := filepath.Join(t.TempDir(), "service_dns_e2e.py")
	require.NoError(t, os.WriteFile(script, serviceDNSE2E, 0600))
	for _, scenario := range []string{"dns-disabled", "dns-disabled-legacy", "strict-v4", "restart", "iptables-only", "policy-route"} {
		t.Run(scenario, func(t *testing.T) {
			cmd := exec.Command("unshare", "--mount", "--net", "--pid", "--fork", "--kill-child",
				"--mount-proc", "--propagation", "private", "python3", script, binary, scenario)
			out, err := cmd.CombinedOutput()
			require.NoError(t, err, string(out))
			t.Log(string(out))
		})
	}
}

func TestLinuxConfiguredDNSHijack(t *testing.T) {
	if os.Getenv("SING_TUN_INTEGRATION") != "1" {
		t.Skip("requires privileged Linux network and mount namespaces")
	}
	binary := os.Getenv("MIHOMO_TEST_BINARY")
	require.NotEmpty(t, binary, "the full-program regression requires the jointly built Mihomo executable")
	for _, mode := range []string{"false", "true", "true-legacy", "marked"} {
		t.Run("auto-redirect-"+mode, func(t *testing.T) {
			for _, client := range []string{"host", "gateway", "workload"} {
				t.Run(client, func(t *testing.T) {
					cmd := exec.Command("unshare", "--mount", "--net", "--propagation", "private", "python3", "-c", dnsHijackE2E, binary, mode, client)
					out, err := cmd.CombinedOutput()
					require.NoError(t, err, string(out))
					t.Log(string(out))
				})
			}
		})
	}
}
