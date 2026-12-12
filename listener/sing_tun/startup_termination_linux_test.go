//go:build linux

package sing_tun

import (
	_ "embed"
	"os"
	"os/exec"
	"testing"

	"github.com/stretchr/testify/require"
)

//go:embed testdata/startup_termination_e2e.py
var startupTerminationE2E string

func TestLinuxStartupTermination(t *testing.T) {
	if os.Getenv("SING_TUN_INTEGRATION") != "1" {
		t.Skip("requires the Linux integration runner")
	}
	binary := os.Getenv("MIHOMO_TEST_BINARY")
	require.NotEmpty(t, binary)
	for _, scenario := range []string{"startup", "reload", "steady"} {
		t.Run(scenario, func(t *testing.T) {
			cmd := exec.Command("unshare", "--mount", "--net", "--pid", "--fork", "--kill-child", "--mount-proc",
				"--propagation", "private", "python3", "-c", startupTerminationE2E, binary, scenario)
			out, err := cmd.CombinedOutput()
			require.NoError(t, err, string(out))
			t.Log(string(out))
		})
	}
}
