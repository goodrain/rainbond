package offlineupgrade

import (
	"context"
	"crypto/ed25519"
	"encoding/pem"
	"io"
	"log"
	"net/http/httptest"
	"os"
	"path/filepath"
	"strings"
	"testing"

	"github.com/goodrain/rainbond/pkg/offlinebundle"
	"github.com/goodrain/rainbond/util/cnbruntime"
	"github.com/google/go-containerregistry/pkg/registry"
	v1 "github.com/google/go-containerregistry/pkg/v1"
	"github.com/google/go-containerregistry/pkg/v1/empty"
	"github.com/google/go-containerregistry/pkg/v1/layout"
	"github.com/google/go-containerregistry/pkg/v1/mutate"
	"github.com/google/go-containerregistry/pkg/v1/random"
	batchv1 "k8s.io/api/batch/v1"
	corev1 "k8s.io/api/core/v1"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/apimachinery/pkg/runtime"
	"k8s.io/client-go/kubernetes/fake"
	ktesting "k8s.io/client-go/testing"
)

// capability_id: rainbond.offline.resource-preflight
func TestBundlePreflightRequiresEveryNativeNodeArchitecture(t *testing.T) {
	for _, tc := range []struct {
		name      string
		arches    []string
		declared  []string
		component []string
		wantErr   bool
	}{
		{"both native architectures", []string{"amd64", "arm64"}, []string{"amd64", "arm64"}, []string{"amd64", "arm64"}, false},
		{"manifest missing arm", []string{"amd64", "arm64"}, []string{"amd64"}, []string{"amd64", "arm64"}, true},
		{"component missing arm", []string{"amd64", "arm64"}, []string{"amd64", "arm64"}, []string{"amd64"}, true},
		{"unknown native architecture", []string{""}, []string{"amd64"}, []string{"amd64"}, true},
		{"unsupported native architecture", []string{"riscv64"}, []string{"amd64"}, []string{"amd64"}, true},
		{"empty target cluster", nil, []string{"amd64"}, []string{"amd64"}, true},
	} {
		t.Run(tc.name, func(t *testing.T) {
			objects := []runtime.Object{}
			for i, arch := range tc.arches {
				objects = append(objects, &corev1.Node{ObjectMeta: metav1.ObjectMeta{Name: string(rune('a' + i))}, Status: corev1.NodeStatus{NodeInfo: corev1.NodeSystemInfo{Architecture: arch, OperatingSystem: "linux"}}})
			}
			s := NewService(fake.NewSimpleClientset(objects...), nil, Config{})
			manifest := &offlinebundle.Manifest{Architectures: tc.declared, Components: map[string]offlinebundle.Image{"rbd-worker": {Architectures: tc.component}}}
			if err := s.checkBundleArchitectures(context.Background(), manifest); (err != nil) != tc.wantErr {
				t.Fatalf("architecture preflight: %v", err)
			}
		})
	}
}

// capability_id: rainbond.offline.resource-preflight
func TestBootstrapIsNotEvidenceOfOfflineResources(t *testing.T) {
	if err := requireVerifiedActiveEnvironment(nil); err == nil {
		t.Fatal("absent environment accepted")
	}
	if err := requireVerifiedActiveEnvironment(&cnbruntime.Snapshot{Bootstrap: &cnbruntime.Bootstrap{}}); err == nil || !strings.Contains(err.Error(), "import and activate") {
		t.Fatalf("bootstrap accepted: %v", err)
	}
}

func provisionPreflightNode(t *testing.T) (string, string, string) {
	t.Helper()
	root := t.TempDir()
	id := strings.Repeat("a", 64)
	sum := strings.Repeat("b", 64)
	target := filepath.Join(root, "releases", id, "amd64")
	if err := os.MkdirAll(filepath.Join(target, "runtime"), 0755); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(target, "runtime", "sdk.tar.gz"), []byte("verified-sdk"), 0644); err != nil {
		t.Fatal(err)
	}
	if err := writeDependencyInventory(target, sum); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(target, ".offline-sha256"), []byte(sum), 0644); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(root, ".ready-"+id+"-amd64"), []byte(sum), 0600); err != nil {
		t.Fatal(err)
	}
	return root, id, sum
}

// capability_id: rainbond.offline.resource-preflight
func TestNodeResourcePreflightChecksBytesMarkersArchitectureAndSpace(t *testing.T) {
	for _, tc := range []string{"valid", "missing marker", "empty marker", "wrong archive hash", "wrong architecture", "corrupt SDK", "missing SDK", "unexpected file", "symlink", "corrupt inventory", "insufficient space"} {
		t.Run(tc, func(t *testing.T) {
			root, id, sum := provisionPreflightNode(t)
			arch := "amd64"
			target := filepath.Join(root, "releases", id, arch)
			switch tc {
			case "missing marker":
				_ = os.Remove(filepath.Join(root, ".ready-"+id+"-amd64"))
			case "empty marker":
				_ = os.WriteFile(filepath.Join(root, ".ready-"+id+"-amd64"), nil, 0600)
			case "wrong archive hash":
				sum = strings.Repeat("c", 64)
			case "wrong architecture":
				arch = "arm64"
			case "corrupt SDK":
				_ = os.WriteFile(filepath.Join(target, "runtime", "sdk.tar.gz"), []byte("corrupt-sdk!"), 0644)
			case "missing SDK":
				_ = os.Remove(filepath.Join(target, "runtime", "sdk.tar.gz"))
			case "unexpected file":
				_ = os.WriteFile(filepath.Join(target, "unexpected"), []byte("new"), 0644)
			case "symlink":
				_ = os.Remove(filepath.Join(target, "runtime", "sdk.tar.gz"))
				_ = os.Symlink("/etc/passwd", filepath.Join(target, "runtime", "sdk.tar.gz"))
			case "corrupt inventory":
				_ = os.WriteFile(filepath.Join(target, ".offline-files.json"), []byte("{}"), 0644)
			}
			available := func(string) (uint64, error) {
				if tc == "insufficient space" {
					return 0, nil
				}
				return freeSpaceReserve + 1, nil
			}
			err := verifyNodeDependenciesWithSpace(root, id, arch, sum, available)
			if (err != nil) != (tc != "valid") {
				t.Fatalf("node resource preflight: %v", err)
			}
		})
	}
}

// capability_id: rainbond.offline.resource-preflight
func TestDependencyInventoryRejectsPayloadMetadataAndLinks(t *testing.T) {
	for _, name := range []string{".offline-files.json", ".offline-sha256", "link"} {
		t.Run(name, func(t *testing.T) {
			root := t.TempDir()
			if name == "link" {
				_ = os.Symlink("/etc/passwd", filepath.Join(root, name))
			} else {
				_ = os.WriteFile(filepath.Join(root, name), []byte("untrusted"), 0644)
			}
			if err := writeDependencyInventory(root, strings.Repeat("a", 64)); err == nil {
				t.Fatal("untrusted metadata or link accepted")
			}
		})
	}
}

// capability_id: rainbond.offline.resource-preflight
func TestPreflightNodeJobIsReadOnlyAndNeverReusesSuccess(t *testing.T) {
	ctx := context.Background()
	api := &corev1.Pod{ObjectMeta: metav1.ObjectMeta{Name: "api", Namespace: "rbd-system"}, Spec: corev1.PodSpec{Containers: []corev1.Container{{Name: "api", Image: "registry.example/api@sha256:" + strings.Repeat("a", 64)}}, HostAliases: []corev1.HostAlias{{IP: "10.0.0.1", Hostnames: []string{"registry.example"}}}}}
	kube := fake.NewSimpleClientset(api)
	kube.PrependReactor("create", "jobs", func(action ktesting.Action) (bool, runtime.Object, error) {
		action.(ktesting.CreateAction).GetObject().(*batchv1.Job).Status.Succeeded = 1
		return false, nil, nil
	})
	s := NewService(kube, nil, Config{Namespace: "rbd-system", PodName: "api", Registry: "registry.example"})
	node := chaosNode{Name: "build-node", Arch: "amd64", Pod: corev1.Pod{Spec: corev1.PodSpec{Containers: []corev1.Container{{VolumeMounts: []corev1.VolumeMount{{Name: "grdata", MountPath: "/grdata"}}}}, Volumes: []corev1.Volume{{Name: "grdata", VolumeSource: corev1.VolumeSource{HostPath: &corev1.HostPathVolumeSource{Path: "/opt/rainbond/grdata"}}}}}}}
	snap := verifierSnapshot()
	for i := 0; i < 2; i++ {
		if err := s.preflightNodeDependencies(ctx, snap, node, strings.Repeat("b", 64)); err != nil {
			t.Fatal(err)
		}
	}
	jobs, err := kube.BatchV1().Jobs("rbd-system").List(ctx, metav1.ListOptions{})
	if err != nil {
		t.Fatal(err)
	}
	if len(jobs.Items) != 2 || jobs.Items[0].Name == jobs.Items[1].Name {
		t.Fatal("preflight reused a stale successful job")
	}
	for _, job := range jobs.Items {
		pod := job.Spec.Template.Spec
		if pod.AutomountServiceAccountToken == nil || *pod.AutomountServiceAccountToken || pod.ServiceAccountName != "" || pod.NodeName != "build-node" || job.Spec.TTLSecondsAfterFinished == nil {
			t.Fatal("preflight has unnecessary credentials, wrong node or no cleanup")
		}
		if len(pod.Volumes) != 1 || pod.Volumes[0].HostPath == nil || pod.Volumes[0].HostPath.Path != "/opt/rainbond/grdata/cnb" || *pod.Volumes[0].HostPath.Type != corev1.HostPathDirectory {
			t.Fatal("preflight mounted more than the existing dependency directory")
		}
		container := pod.Containers[0]
		if len(container.VolumeMounts) != 1 || !container.VolumeMounts[0].ReadOnly {
			t.Fatal("preflight can mutate node dependencies")
		}
		if strings.Join(container.Args, " ") != "offline-upgrade-node --verify "+snap.ID+" --arch amd64 --sha256 "+strings.Repeat("b", 64) {
			t.Fatal("preflight did not use the fixed verifier and signed archive identity")
		}
	}
}

// capability_id: rainbond.offline.resource-preflight
func TestActiveEnvironmentPreflightRejectsMissingSignedSource(t *testing.T) {
	s := NewService(fake.NewSimpleClientset(), nil, Config{Namespace: "rbd-system"})
	if err := s.checkActiveEnvironmentResources(context.Background(), verifierSnapshot()); err == nil || !strings.Contains(err.Error(), "retained signed") {
		t.Fatalf("missing signed source accepted: %v", err)
	}
}

// capability_id: rainbond.offline.resource-preflight
func TestActiveEnvironmentPreflightRechecksSignedRegistryAndNodeResources(t *testing.T) {
	for _, scenario := range []string{"ready", "signed identity differs", "missing SDK", "wrong mirror", "wrong image architecture", "missing image role", "index descriptor wrong native config", "ready native index", "registry unavailable", "node probe failed"} {
		t.Run(scenario, func(t *testing.T) {
			ctx := context.Background()
			server := httptest.NewTLSServer(registry.New(registry.Logger(log.New(io.Discard, "", 0))))
			defer server.Close()
			ca := filepath.Join(t.TempDir(), "registry-ca.pem")
			if err := os.WriteFile(ca, pem.EncodeToMemory(&pem.Block{Type: "CERTIFICATE", Bytes: server.Certificate().Raw}), 0600); err != nil {
				t.Fatal(err)
			}
			t.Setenv("OFFLINE_UPGRADE_REGISTRY_CA", ca)
			image, err := random.Image(64, 1)
			if err != nil {
				t.Fatal(err)
			}
			cfg, err := image.ConfigFile()
			if err != nil {
				t.Fatal(err)
			}
			cfg.OS = "linux"
			cfg.Architecture = "amd64"
			if scenario == "wrong image architecture" || scenario == "index descriptor wrong native config" {
				cfg.Architecture = "arm64"
			}
			image, err = mutate.ConfigFile(image, cfg)
			if err != nil {
				t.Fatal(err)
			}
			var artifact mutate.Appendable = image
			if scenario == "index descriptor wrong native config" || scenario == "ready native index" {
				artifact = mutate.AppendManifests(empty.Index, mutate.IndexAddendum{Add: image, Descriptor: v1.Descriptor{Platform: &v1.Platform{OS: "linux", Architecture: "amd64"}}})
			}
			digest, err := artifact.Digest()
			if err != nil {
				t.Fatal(err)
			}
			source := "source.invalid/shared@" + digest.String()
			images := map[string]string{"builder": source, "run": source, "php_builder": source, "php_run": source, "buildkit": source}
			api := &corev1.Pod{ObjectMeta: metav1.ObjectMeta{Name: "api", Namespace: "rbd-system"}, Spec: corev1.PodSpec{Containers: []corev1.Container{{Name: "api", Image: "source.invalid/api@sha256:" + strings.Repeat("b", 64)}}}}
			chaos := &corev1.Pod{ObjectMeta: metav1.ObjectMeta{Name: "chaos", Namespace: "rbd-system", Labels: map[string]string{"name": "rbd-chaos"}}, Spec: corev1.PodSpec{NodeName: "builder", Containers: []corev1.Container{{Name: "chaos", VolumeMounts: []corev1.VolumeMount{{Name: "grdata", MountPath: "/grdata"}}}}, Volumes: []corev1.Volume{{Name: "grdata", VolumeSource: corev1.VolumeSource{HostPath: &corev1.HostPathVolumeSource{Path: "/opt/rainbond/grdata"}}}}}}
			node := &corev1.Node{ObjectMeta: metav1.ObjectMeta{Name: "builder"}, Status: corev1.NodeStatus{NodeInfo: corev1.NodeSystemInfo{OperatingSystem: "linux", Architecture: "amd64"}}}
			kube := fake.NewSimpleClientset(api, chaos, node)
			kube.PrependReactor("create", "jobs", func(action ktesting.Action) (bool, runtime.Object, error) {
				job := action.(ktesting.CreateAction).GetObject().(*batchv1.Job)
				if scenario == "node probe failed" {
					job.Status.Failed = 1
				} else {
					job.Status.Succeeded = 1
				}
				return false, nil, nil
			})
			s := NewService(kube, nil, Config{Namespace: "rbd-system", PodName: "api", Root: t.TempDir(), Registry: strings.TrimPrefix(server.URL, "https://") + "/team", PlatformVersion: "v6.12.0", TrustedKeys: map[string]ed25519.PublicKey{"test": make([]byte, 32)}})
			content := t.TempDir()
			if _, err = layout.Write(filepath.Join(content, "images"), mutate.AppendManifests(empty.Index, mutate.IndexAddendum{Add: artifact})); err != nil {
				t.Fatal(err)
			}
			if err = s.importImages(ctx, &offlinebundle.Bundle{Directory: content, Manifest: offlinebundle.Manifest{ImagesPath: "images"}, CNB: &offlinebundle.CNBRelease{Images: images}}); err != nil {
				t.Fatal(err)
			}
			snap := verifierSnapshot()
			for role, ref := range images {
				snap.Images[role] = s.internalReference(ref)
			}
			cnB := &offlinebundle.CNBRelease{SemanticSHA256: snap.ManifestSHA256, LockSHA256: snap.LockSHA256, Images: images, Packages: []offlinebundle.CNBPackage{{Kind: "dependencies", Architecture: "amd64", SHA256: strings.Repeat("c", 64)}}}
			switch scenario {
			case "missing image role":
				delete(snap.Images, "buildkit")
			case "signed identity differs":
				cnB.LockSHA256 = strings.Repeat("d", 64)
			case "missing SDK":
				cnB.Packages = nil
			case "wrong mirror":
				snap.DependencyMirrors["amd64"] = "file://../../../../grdata/cnb/releases/" + strings.Repeat("d", 64) + "/amd64"
			case "registry unavailable":
				server.Close()
			}
			id := newID()
			if err = os.MkdirAll(s.packageDir(id), 0700); err != nil {
				t.Fatal(err)
			}
			if err = os.WriteFile(s.archivePath(id), []byte("tar"), 0600); err != nil {
				t.Fatal(err)
			}
			if err = s.create(ctx, "package", id, Package{ID: id, Size: 3, Status: "ready", Kind: offlinebundle.KindBuildEnvironment, ManifestSHA256: snap.ID}); err != nil {
				t.Fatal(err)
			}
			s.Inspect = func(context.Context, string, string, offlinebundle.Options) (*offlinebundle.Bundle, error) {
				return &offlinebundle.Bundle{Directory: t.TempDir(), ManifestSHA256: snap.ID, CNB: cnB}, nil
			}
			err = s.checkActiveEnvironmentResources(ctx, snap)
			if (err != nil) != (scenario != "ready" && scenario != "ready native index") {
				t.Fatalf("active preflight: %v", err)
			}
			jobs, _ := kube.BatchV1().Jobs("rbd-system").List(ctx, metav1.ListOptions{})
			if (scenario == "ready" || scenario == "ready native index") && len(jobs.Items) != 1 {
				t.Fatal("ready environment was not checked on its native node")
			}
			if scenario != "ready" && scenario != "ready native index" && scenario != "node probe failed" && len(jobs.Items) != 0 {
				t.Fatal("invalid metadata or registry content reached node probe")
			}
		})
	}
}
