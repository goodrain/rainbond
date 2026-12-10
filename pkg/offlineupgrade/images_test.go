package offlineupgrade

import (
	"context"
	"encoding/pem"
	"io"
	"log"
	"net/http/httptest"
	"os"
	"path/filepath"
	"strings"
	"testing"

	"github.com/goodrain/rainbond/pkg/offlinebundle"
	"github.com/google/go-containerregistry/pkg/name"
	"github.com/google/go-containerregistry/pkg/registry"
	v1 "github.com/google/go-containerregistry/pkg/v1"
	"github.com/google/go-containerregistry/pkg/v1/empty"
	"github.com/google/go-containerregistry/pkg/v1/layout"
	"github.com/google/go-containerregistry/pkg/v1/mutate"
	"github.com/google/go-containerregistry/pkg/v1/random"
	"github.com/google/go-containerregistry/pkg/v1/remote"
	corev1 "k8s.io/api/core/v1"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/client-go/kubernetes/fake"
)

// capability_id: rainbond.offline.immutable-image-import
func TestImportPreservesCompleteMultiArchitectureIndex(t *testing.T) {
	server := httptest.NewTLSServer(registry.New(registry.Logger(log.New(io.Discard, "", 0))))
	defer server.Close()
	dir := t.TempDir()
	ca := filepath.Join(dir, "registry-ca.pem")
	if err := os.WriteFile(ca, pem.EncodeToMemory(&pem.Block{Type: "CERTIFICATE", Bytes: server.Certificate().Raw}), 0600); err != nil {
		t.Fatal(err)
	}
	t.Setenv("OFFLINE_UPGRADE_REGISTRY_CA", ca)
	var additions []mutate.IndexAddendum
	for _, arch := range []string{"amd64", "arm64"} {
		image, err := random.Image(64, 1)
		if err != nil {
			t.Fatal(err)
		}
		config, err := image.ConfigFile()
		if err != nil {
			t.Fatal(err)
		}
		config.Architecture = arch
		config.OS = "linux"
		image, err = mutate.ConfigFile(image, config)
		if err != nil {
			t.Fatal(err)
		}
		additions = append(additions, mutate.IndexAddendum{Add: image, Descriptor: v1.Descriptor{Platform: &v1.Platform{OS: "linux", Architecture: arch}}})
	}
	index := mutate.AppendManifests(empty.Index, additions...)
	digest, err := index.Digest()
	if err != nil {
		t.Fatal(err)
	}
	if _, err = layout.Write(filepath.Join(dir, "images"), mutate.AppendManifests(empty.Index, mutate.IndexAddendum{Add: index})); err != nil {
		t.Fatal(err)
	}
	pod := &corev1.Pod{ObjectMeta: metav1.ObjectMeta{Name: "api", Namespace: "rbd-system"}, Spec: corev1.PodSpec{Containers: []corev1.Container{{Name: "api", Image: "registry.invalid/api@sha256:" + strings.Repeat("a", 64)}}}}
	s := NewService(fake.NewSimpleClientset(pod), nil, Config{Namespace: "rbd-system", PodName: "api", Registry: strings.TrimPrefix(server.URL, "https://")})
	bundle := &offlinebundle.Bundle{Directory: dir, Manifest: offlinebundle.Manifest{ImagesPath: "images", Components: map[string]offlinebundle.Image{"rbd-worker": {Reference: "source.invalid/rbd-worker:v1@" + digest.String()}}}}
	if err = s.importImages(context.Background(), bundle); err != nil {
		t.Fatal(err)
	}
	options, err := s.registryOptions(context.Background())
	if err != nil {
		t.Fatal(err)
	}
	ref, err := name.ParseReference(s.internalReference(bundle.Manifest.Components["rbd-worker"].Reference))
	if err != nil {
		t.Fatal(err)
	}
	actual, err := remote.Index(ref, options...)
	if err != nil {
		t.Fatal(err)
	}
	got, err := actual.Digest()
	if err != nil || got != digest {
		t.Fatalf("index digest changed: %v %v", got, err)
	}
	manifest, err := actual.IndexManifest()
	if err != nil || len(manifest.Manifests) != 2 {
		t.Fatalf("architecture index was truncated: %#v %v", manifest, err)
	}
}
