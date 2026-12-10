package offlinepackager

import (
	"context"
	"crypto/ed25519"
	"crypto/rand"
	"encoding/json"
	"os"
	"os/exec"
	"path/filepath"
	"strings"
	"testing"

	"github.com/goodrain/rainbond/pkg/offlinebundle"
)

// capability_id: rainbond.cnb-release.signed-offline-source
func TestPythonAdapterPublishesInspectableCompleteEnvironment(t *testing.T) {
	python, err := exec.LookPath("python3")
	if err != nil {
		t.Fatal("Python 3 is required for the CNB publisher integration test")
	}
	repository, err := filepath.Abs("../..")
	if err != nil {
		t.Fatal(err)
	}
	for _, artifacts := range []string{"none", "current", "legacy"} {
		t.Run("OCIArtifacts="+artifacts, func(t *testing.T) {
			root, err := filepath.EvalSymlinks(t.TempDir())
			if err != nil {
				t.Fatal(err)
			}
			// This invokes the production adapter with tiny public graph/SDK fixtures.
			// Its resolver uses exact hashes and native job identities; no remote IO.
			script := `import sys
from pathlib import Path
sys.path.insert(0, 'hack/cnb-release')
import offline_bundle as bundle
from offline_bundle_test import OfflineBundleTests
args, *_ = OfflineBundleTests().fixture(Path(sys.argv[1]), artifact=False if sys.argv[2] == 'none' else sys.argv[2])
bundle.prepare(**args)
`
			command := exec.Command(python, "-c", script, root, artifacts)
			command.Dir = repository
			command.Env = append(os.Environ(), "PYTHONDONTWRITEBYTECODE=1")
			preparedOutput, prepareErr := command.CombinedOutput()
			if artifacts == "legacy" {
				if prepareErr == nil || !strings.Contains(string(preparedOutput), "legacy OCI artifact manifest transport is unsupported") {
					t.Fatal("unsupported legacy graph was not explicitly blocked before signing")
				}
				return
			}
			if prepareErr != nil {
				t.Fatalf("prepare current publisher source: %v\n%s", prepareErr, preparedOutput)
			}
			configuration, err := os.ReadFile(filepath.Join(root, "prepared", "bundle-config.json"))
			if err != nil {
				t.Fatal(err)
			}
			var manifest offlinebundle.Manifest
			if err := json.Unmarshal(configuration, &manifest); err != nil {
				t.Fatal(err)
			}
			// Follow the existing in-memory package test key pattern. No publisher
			// key file, production trust record or external signing service exists.
			public, private, err := ed25519.GenerateKey(rand.Reader)
			if err != nil {
				t.Fatal(err)
			}
			defer clear(private)
			output := filepath.Join(root, "environment.tar")
			result, err := Build(context.Background(), filepath.Join(root, "prepared", "payload"), manifest, private, output)
			if err != nil {
				t.Fatal("publish Python adapter payload:", err)
			}
			verified, err := offlinebundle.Inspect(context.Background(), output, filepath.Join(root, "verified"), offlinebundle.Options{
				TrustedKeys: map[string]ed25519.PublicKey{manifest.KeyID: public}, PlatformVersion: "v6.13.0-release", Architectures: []string{"amd64", "arm64"},
			})
			if err != nil {
				t.Fatal("inspect signed adapter output:", err)
			}
			if verified.ArchiveSHA256 != result.SHA256 || verified.CNB == nil || len(verified.CNB.Languages) != 6 || len(verified.CNB.Images) != 5 || len(verified.CNB.Packages) != 3 {
				t.Fatal("signed bundle lost its current descriptor, dual SDKs or image roles")
			}
			for path := range verified.Manifest.Files {
				if strings.Contains(strings.ToLower(path), "key") {
					t.Fatalf("unexpected signing material path in payload: %s", path)
				}
			}
		})
	}
}
