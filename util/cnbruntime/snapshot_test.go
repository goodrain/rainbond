package cnbruntime

import (
	"context"
	"strings"
	"testing"

	"github.com/goodrain/rainbond/util/constants"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/client-go/kubernetes/fake"
)

func snapshotFixture() *Snapshot {
	sha := strings.Repeat("a", 64)
	return &Snapshot{SchemaVersion: 1, ID: sha, Version: "2026.12.1", PlatformRange: ">=6.12.0 <7.0.0", Protocol: 1,
		ManifestSHA256: sha, LockSHA256: strings.Repeat("b", 64),
		Images:            map[string]string{"builder": "goodrain.me/builder@sha256:" + sha, "run": "goodrain.me/run@sha256:" + sha},
		Languages:         map[string][]constants.CNBVersion{"nodejs": {{Version: "24.1.0", Default: true}}},
		Architectures:     map[string][]string{"nodejs": {"amd64"}},
		DependencyMirrors: map[string]string{"amd64": "file://../../../../grdata/cnb/releases/" + sha + "/amd64"}, NginxBuildpackVersion: "1.3.8"}
}

// capability_id: rainbond.cnb.uploaded-environment-snapshot
func TestSnapshotStoreActivationIsImmutableAndCompareAndSwap(t *testing.T) {
	ctx := context.Background()
	client := fake.NewSimpleClientset()
	store := NewSnapshotStore(client, "rbd-system")
	if active, _, err := store.Active(ctx); err != nil || active != nil {
		t.Fatalf("new cluster active = %#v, %v", active, err)
	}
	one := snapshotFixture()
	if err := store.Save(ctx, one); err != nil {
		t.Fatal(err)
	}
	if err := store.Save(ctx, one); err != nil {
		t.Fatalf("identical import should be idempotent: %v", err)
	}
	changed := snapshotFixture()
	changed.Version = "changed"
	if err := store.Save(ctx, changed); err == nil {
		t.Fatal("changed immutable environment accepted")
	}
	if _, err := store.Activate(ctx, one.ID, ""); err != nil {
		t.Fatal(err)
	}
	got, revision, err := store.Active(ctx)
	if err != nil || got.ID != one.ID || revision == "" {
		t.Fatalf("active = %#v %q %v", got, revision, err)
	}
	two := snapshotFixture()
	two.ID = strings.Repeat("c", 64)
	two.Version = "2026.12.2"
	if err := store.Save(ctx, two); err != nil {
		t.Fatal(err)
	}
	if _, err := store.Activate(ctx, two.ID, "stale"); err == nil {
		t.Fatal("stale activation accepted")
	}
	if _, err := store.Activate(ctx, two.ID, revision); err != nil {
		t.Fatal(err)
	}
	old, err := store.Get(ctx, one.ID)
	if err != nil || old.Version != one.Version {
		t.Fatalf("old task environment was not retained: %#v %v", old, err)
	}
	if err := client.CoreV1().ConfigMaps("rbd-system").Delete(ctx, ActiveSnapshotConfigMap, metav1.DeleteOptions{}); err != nil {
		t.Fatal(err)
	}
	if _, _, err := store.Active(ctx); err == nil {
		t.Fatal("missing active pointer silently fell back after activation")
	}
}

// capability_id: rainbond.cnb.uploaded-environment-snapshot
func TestSnapshotRejectsUnpinnedImagesAndIncompleteCapabilities(t *testing.T) {
	for _, mutation := range []func(*Snapshot){
		func(s *Snapshot) { s.Images["builder"] = "goodrain.me/builder:latest" },
		func(s *Snapshot) { s.Languages["nodejs"][0].Default = false },
		func(s *Snapshot) { s.DependencyMirrors = nil },
		func(s *Snapshot) { s.Protocol = 99 },
		func(s *Snapshot) { s.Architectures["nodejs"] = []string{"arm64"} },
	} {
		s := snapshotFixture()
		mutation(s)
		if err := s.Validate(); err == nil {
			t.Fatalf("invalid environment accepted: %#v", s)
		}
	}
}
