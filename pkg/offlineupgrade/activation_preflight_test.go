package offlineupgrade

import (
	"context"
	"crypto/ed25519"
	"encoding/json"
	"encoding/pem"
	"io"
	"log"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"strings"
	"testing"
	"time"

	"github.com/goodrain/rainbond/pkg/offlinebundle"
	"github.com/goodrain/rainbond/util/cnbruntime"
	"github.com/google/go-containerregistry/pkg/name"
	"github.com/google/go-containerregistry/pkg/registry"
	"github.com/google/go-containerregistry/pkg/v1/empty"
	"github.com/google/go-containerregistry/pkg/v1/mutate"
	"github.com/google/go-containerregistry/pkg/v1/remote"
	batchv1 "k8s.io/api/batch/v1"
	coordinationv1 "k8s.io/api/coordination/v1"
	corev1 "k8s.io/api/core/v1"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/apimachinery/pkg/labels"
	"k8s.io/client-go/kubernetes"
	"k8s.io/client-go/rest"
)

// capability_id: rainbond.offline.resource-preflight
func TestImportedActivationChecksAllNodeResourcesBeforeChangingPointer(t *testing.T) {
	for _, scenario := range []string{"ready", "missing marker", "empty marker", "corrupt non-default SDK"} {
		t.Run(scenario, func(t *testing.T) {
			ctx := context.Background()
			root, id, archiveSHA := provisionPreflightNode(t)
			registryServer := httptest.NewTLSServer(registry.New(registry.Logger(log.New(io.Discard, "", 0))))
			defer registryServer.Close()
			ca := filepath.Join(t.TempDir(), "registry-ca.pem")
			if err := os.WriteFile(ca, pem.EncodeToMemory(&pem.Block{Type: "CERTIFICATE", Bytes: registryServer.Certificate().Raw}), 0600); err != nil {
				t.Fatal(err)
			}
			t.Setenv("OFFLINE_UPGRADE_REGISTRY_CA", ca)
			s, api, _ := newVerifierClient(t)
			s.Dynamic = testService(t).Dynamic
			s.Config.Claim = "packages"
			s.Config.Registry = strings.TrimPrefix(registryServer.URL, "https://") + "/team"
			s.Config.TrustedKeys = map[string]ed25519.PublicKey{"test": make([]byte, ed25519.PublicKeySize)}
			imageConfig, err := empty.Image.ConfigFile()
			if err != nil {
				t.Fatal(err)
			}
			imageConfig.OS, imageConfig.Architecture = "linux", "amd64"
			image, err := mutate.ConfigFile(empty.Image, imageConfig)
			if err != nil {
				t.Fatal(err)
			}
			digest, err := image.Digest()
			if err != nil {
				t.Fatal(err)
			}
			targetRef := s.Config.Registry + "/shared@" + digest.String()
			parsed, err := name.NewDigest(targetRef)
			if err != nil {
				t.Fatal(err)
			}
			if err = remote.Write(parsed, image, remote.WithTransport(registryServer.Client().Transport)); err != nil {
				t.Fatal(err)
			}
			sourceImages := map[string]string{}
			target := verifierSnapshot()
			if target.ID != id {
				t.Fatal("node fixture identity does not match target")
			}
			for _, role := range []string{"builder", "run", "php_builder", "php_run", "buildkit"} {
				sourceImages[role] = "source.invalid/shared@" + digest.String()
				target.Images[role] = targetRef
			}
			var lease *coordinationv1.Lease
			preflightCount, sampleCount := 0, 0
			server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				w.Header().Set("Content-Type", "application/json")
				write := func(value interface{}) { _ = json.NewEncoder(w).Encode(value) }
				if r.Method == http.MethodGet && r.URL.Path == "/api/v1/namespaces/rbd-system/configmaps" {
					selector, err := labels.Parse(r.URL.Query().Get("labelSelector"))
					if err != nil {
						w.WriteHeader(400)
						return
					}
					api.mu.Lock()
					defer api.mu.Unlock()
					list := &corev1.ConfigMapList{}
					for _, cm := range api.configMaps {
						if selector.Matches(labels.Set(cm.Labels)) {
							list.Items = append(list.Items, cm)
						}
					}
					write(list)
					return
				}
				if strings.HasPrefix(r.URL.Path, "/apis/coordination.k8s.io/v1/namespaces/rbd-system/leases") {
					api.mu.Lock()
					defer api.mu.Unlock()
					if r.Method == http.MethodGet && lease == nil {
						w.WriteHeader(404)
						write(metav1.Status{Status: "Failure", Reason: metav1.StatusReasonNotFound, Code: 404})
						return
					}
					if r.Method == http.MethodPost || r.Method == http.MethodPut {
						var value coordinationv1.Lease
						if json.NewDecoder(r.Body).Decode(&value) != nil {
							w.WriteHeader(400)
							return
						}
						lease = &value
					}
					write(lease)
					return
				}
				if r.Method == http.MethodPost && r.URL.Path == "/apis/batch/v1/namespaces/rbd-system/jobs" {
					var job batchv1.Job
					if json.NewDecoder(r.Body).Decode(&job) != nil {
						w.WriteHeader(400)
						return
					}
					if strings.HasPrefix(job.Name, "rbd-offline-check-") {
						api.mu.Lock()
						preflightCount++
						api.mu.Unlock()
						// Execute the fixed node verifier against owned real files;
						// this fixture maps its /node-cnb mount to root, not a host path.
						if err := runNodeCommandWithIO(ctx, root, strings.NewReader(""), job.Spec.Template.Spec.Containers[0].Args[1:]); err != nil {
							job.Status.Failed = 1
						} else {
							job.Status.Succeeded = 1
						}
					} else {
						api.mu.Lock()
						sampleCount++
						api.mu.Unlock()
					}
					api.mu.Lock()
					api.jobs[job.Name] = job
					api.mu.Unlock()
					w.WriteHeader(201)
					write(&job)
					return
				}
				if r.Method == http.MethodGet && strings.HasPrefix(r.URL.Path, "/apis/batch/v1/namespaces/rbd-system/jobs/rbd-offline-check-") {
					name := r.URL.Path[strings.LastIndex(r.URL.Path, "/")+1:]
					api.mu.Lock()
					job := api.jobs[name]
					api.mu.Unlock()
					write(&job)
					return
				}
				api.serveHTTP(w, r)
			}))
			defer server.Close()
			kube, err := kubernetes.NewForConfig(&rest.Config{Host: server.URL, QPS: 1000, Burst: 1000, ContentConfig: rest.ContentConfig{ContentType: "application/json", AcceptContentTypes: "application/json"}})
			if err != nil {
				t.Fatal(err)
			}
			s.Kube = kube
			s.Snapshots = cnbruntime.NewSnapshotStore(kube, s.Config.Namespace)
			current := verifierSnapshot()
			current.ID = strings.Repeat("d", 64)
			current.DependencyMirrors["amd64"] = "file://../../../../grdata/cnb/releases/" + current.ID + "/amd64"
			if err := s.Snapshots.Save(ctx, current); err != nil {
				t.Fatal(err)
			}
			if _, err := s.Snapshots.Activate(ctx, current.ID, ""); err != nil {
				t.Fatal(err)
			}
			_, revision, err := s.Snapshots.Active(ctx)
			if err != nil {
				t.Fatal(err)
			}
			if err := s.Snapshots.Save(ctx, target); err != nil {
				t.Fatal(err)
			}
			packageID := newID()
			if err := os.MkdirAll(s.packageDir(packageID), 0700); err != nil {
				t.Fatal(err)
			}
			if err := os.WriteFile(s.archivePath(packageID), []byte("tar"), 0600); err != nil {
				t.Fatal(err)
			}
			if err := s.create(ctx, "package", packageID, Package{ID: packageID, Size: 3, Status: "ready", Kind: offlinebundle.KindBuildEnvironment, ManifestSHA256: target.ID}); err != nil {
				t.Fatal(err)
			}
			s.Inspect = func(context.Context, string, string, offlinebundle.Options) (*offlinebundle.Bundle, error) {
				return &offlinebundle.Bundle{Directory: t.TempDir(), ManifestSHA256: target.ID, CNB: &offlinebundle.CNBRelease{SemanticSHA256: target.ManifestSHA256, LockSHA256: target.LockSHA256, Images: sourceImages, Packages: []offlinebundle.CNBPackage{{Kind: "dependencies", Architecture: "amd64", SHA256: archiveSHA}}}}, nil
			}
			baseline, err := s.baseline(ctx)
			if err != nil {
				t.Fatal(err)
			}
			plan := Plan{ID: newID(), PackageID: packageID, Action: "activate", SnapshotID: target.ID, ActiveRevision: revision, Baseline: baseline, RuntimeUsage: &RuntimeUsage{SchemaVersion: 1, Complete: true}, SourcePlatformVersion: "v6.12.0", CanExecute: true, ExpiresAt: time.Now().Add(time.Minute)}
			plan.SourceID = fingerprint(struct {
				Base     map[string]string
				Revision string
				Manifest string
			}{baseline, revision, target.ID})
			op := &Operation{ID: newID(), PackageID: packageID, Action: "activate", Attempt: 1, Status: "running", Plan: plan}
			if err := s.create(ctx, "operation", op.ID, storedOperation{Operation: *op}); err != nil {
				t.Fatal(err)
			}
			switch scenario {
			case "missing marker":
				_ = os.Remove(filepath.Join(root, ".ready-"+id+"-amd64"))
			case "empty marker":
				_ = os.WriteFile(filepath.Join(root, ".ready-"+id+"-amd64"), nil, 0600)
			case "corrupt non-default SDK":
				_ = os.WriteFile(filepath.Join(root, "releases", id, "amd64", "runtime", "sdk.tar.gz"), []byte("corrupt-runtime"), 0644)
			}
			err = s.activateEnvironment(ctx, op)
			api.mu.Lock()
			checked, sampled := preflightCount, sampleCount
			api.mu.Unlock()
			active, _, activeErr := s.Snapshots.Active(ctx)
			if activeErr != nil {
				t.Fatal(activeErr)
			}
			if scenario == "ready" {
				if err != nil || active.ID != target.ID || checked != 1 || sampled == 0 {
					t.Fatalf("verified activation did not complete: active=%s preflight=%d samples=%d err=%v", active.ID, checked, sampled, err)
				}
			} else {
				if err == nil || active.ID != current.ID || checked != 1 || sampled != 0 {
					t.Fatalf("damaged resources reached activation/sample: active=%s preflight=%d samples=%d err=%v", active.ID, checked, sampled, err)
				}
			}
		})
	}
}
