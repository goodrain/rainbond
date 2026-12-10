package offlineupgrade

import (
	"context"
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"encoding/pem"
	"fmt"
	"io"
	"log"
	"net/http"
	"net/http/httptest"
	"os"
	"os/exec"
	"path/filepath"
	"strings"
	"testing"

	"github.com/goodrain/rainbond/pkg/offlinebundle"
	"github.com/google/go-containerregistry/pkg/name"
	"github.com/google/go-containerregistry/pkg/registry"
	corev1 "k8s.io/api/core/v1"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/client-go/kubernetes/fake"
)

// capability_id: rainbond.cnb-release.signed-offline-source
func TestImportAdapterPreservesArtifactGraphThroughTLSRegistry(t *testing.T) {
	python, err := exec.LookPath("python3")
	if err != nil {
		t.Fatal("Python 3 is required for the CNB transport integration test")
	}
	repository, err := filepath.Abs("../..")
	if err != nil {
		t.Fatal(err)
	}
	for _, artifact := range []string{"current", "legacy"} {
		t.Run(artifact, func(t *testing.T) {
			root, err := filepath.EvalSymlinks(t.TempDir())
			if err != nil {
				t.Fatal(err)
			}
			script := `import sys
from pathlib import Path
sys.path.insert(0, 'hack/cnb-release')
import offline_bundle as bundle
from offline_bundle_test import OfflineBundleTests
args, *_ = OfflineBundleTests().fixture(Path(sys.argv[1]), artifact=sys.argv[2])
bundle.prepare(**args)
`
			command := exec.Command(python, "-c", script, root, artifact)
			command.Dir = repository
			command.Env = append(os.Environ(), "PYTHONDONTWRITEBYTECODE=1")
			preparedOutput, prepareErr := command.CombinedOutput()
			if artifact == "legacy" {
				if prepareErr == nil || !strings.Contains(string(preparedOutput), "legacy OCI artifact manifest transport is unsupported") {
					t.Fatal("unsupported legacy graph was not blocked before registry import")
				}
				return
			}
			if prepareErr != nil {
				t.Fatalf("prepare adapter graph: %v\n%s", prepareErr, preparedOutput)
			}
			payload := filepath.Join(root, "prepared", "payload")
			raw, err := os.ReadFile(filepath.Join(payload, "cnb-release.json"))
			if err != nil {
				t.Fatal(err)
			}
			var cnb offlinebundle.CNBRelease
			if err := json.Unmarshal(raw, &cnb); err != nil {
				t.Fatal(err)
			}
			server := httptest.NewTLSServer(registry.New(registry.Logger(log.New(io.Discard, "", 0))))
			defer server.Close()
			certificate := filepath.Join(root, "registry-ca.pem")
			if err := os.WriteFile(certificate, pem.EncodeToMemory(&pem.Block{Type: "CERTIFICATE", Bytes: server.Certificate().Raw}), 0600); err != nil {
				t.Fatal(err)
			}
			t.Setenv("OFFLINE_UPGRADE_REGISTRY_CA", certificate)
			pod := &corev1.Pod{ObjectMeta: metav1.ObjectMeta{Name: "api", Namespace: "rbd-system"}, Spec: corev1.PodSpec{Containers: []corev1.Container{{Name: "api", Image: "registry.invalid/api@sha256:" + strings.Repeat("a", 64)}}}}
			service := NewService(fake.NewSimpleClientset(pod), nil, Config{Namespace: "rbd-system", PodName: "api", Registry: strings.TrimPrefix(server.URL, "https://")})
			bundle := &offlinebundle.Bundle{Directory: payload, Manifest: offlinebundle.Manifest{ImagesPath: "images"}, CNB: &cnb}
			if err := service.importImages(context.Background(), bundle); err != nil {
				t.Fatal("import complete original artifact graph:", err)
			}
			for role, source := range cnb.Images {
				reference, err := name.ParseReference(service.internalReference(source))
				if err != nil {
					t.Fatal(err)
				}
				seen := map[string]bool{}
				var verify func(string, string)
				verify = func(digest, endpoint string) {
					if seen[digest] {
						return
					}
					seen[digest] = true
					local, err := os.ReadFile(filepath.Join(payload, "images", "blobs", "sha256", strings.TrimPrefix(digest, "sha256:")))
					if err != nil {
						t.Fatal(err)
					}
					url := fmt.Sprintf("%s/v2/%s/%s/%s", server.URL, reference.Context().RepositoryStr(), endpoint, digest)
					request, err := http.NewRequest(http.MethodGet, url, nil)
					if err != nil {
						t.Fatal(err)
					}
					request.Header.Set("Accept", "application/vnd.oci.image.index.v1+json, application/vnd.oci.image.manifest.v1+json, application/vnd.docker.distribution.manifest.list.v2+json, application/vnd.docker.distribution.manifest.v2+json, application/vnd.oci.artifact.manifest.v1+json")
					response, err := server.Client().Do(request)
					if err != nil {
						t.Fatal(err)
					}
					actual, readErr := io.ReadAll(response.Body)
					_ = response.Body.Close()
					if readErr != nil || response.StatusCode != http.StatusOK || string(actual) != string(local) {
						t.Fatalf("%s %s original graph bytes changed/unavailable: status=%d error=%v", role, digest, response.StatusCode, readErr)
					}
					hash := sha256.Sum256(actual)
					if "sha256:"+hex.EncodeToString(hash[:]) != digest {
						t.Fatal("registry returned a different content digest")
					}
					if endpoint != "manifests" {
						return
					}
					var document struct {
						Manifests []struct{ Digest string }
						Config    struct{ Digest string }
						Layers    []struct{ Digest string }
						Blobs     []struct{ Digest string }
						Subject   *struct{ Digest string }
					}
					if err := json.Unmarshal(actual, &document); err != nil {
						t.Fatal(err)
					}
					for _, child := range document.Manifests {
						verify(child.Digest, "manifests")
					}
					if document.Config.Digest != "" {
						verify(document.Config.Digest, "blobs")
					}
					for _, layer := range document.Layers {
						verify(layer.Digest, "blobs")
					}
					for _, blob := range document.Blobs {
						verify(blob.Digest, "blobs")
					}
					if document.Subject != nil {
						verify(document.Subject.Digest, "manifests")
					}
				}
				verify(reference.Identifier(), "manifests")
				if len(seen) < 3 {
					t.Fatal("transport verification did not traverse an actual image graph")
				}
			}
		})
	}
}
