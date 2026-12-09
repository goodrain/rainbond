package cnbruntime

import (
	"context"
	"errors"
	"strings"
	"testing"

	corev1 "k8s.io/api/core/v1"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/apimachinery/pkg/runtime"
	"k8s.io/client-go/kubernetes/fake"
	ktesting "k8s.io/client-go/testing"
)

// capability_id: rainbond.cnb.persistent-bootstrap-baseline
func TestPersistentBootstrapSurvivesChangedProcessDefaults(t *testing.T) {
	ctx := context.Background()
	client := fake.NewSimpleClientset()
	store := NewSnapshotStore(client, "rbd-system")
	original := bootstrapFixture()
	baseline, revision, err := store.EnsureBootstrap(ctx, original, "*")
	if err != nil || revision == "" || baseline.Bootstrap == nil {
		t.Fatalf("bootstrap baseline = %#v %q %v", baseline, revision, err)
	}
	identity := original.Capability().Languages["nodejs"].Identity
	if err := baseline.Validate(); err != nil {
		t.Fatal(err)
	}
	if baseline.Images["builder"] != original.ActualImages["nodejs"].Builder || baseline.Capability().Languages["nodejs"].Identity != identity {
		t.Fatal("persistence changed legacy images or capability identity")
	}
	changed := bootstrapFixture()
	images := changed.ActualImages["nodejs"]
	images.Builder = "goodrain.me/new-compiled-builder:v2"
	changed.ActualImages["nodejs"] = images
	changed.ExpectedImages["nodejs"] = images
	got, nextRevision, err := store.EnsureBootstrap(ctx, changed, "*")
	if err != nil || got.ID != baseline.ID || nextRevision != revision || got.Images["builder"] != baseline.Images["builder"] {
		t.Fatal("a later platform process replaced the already active baseline")
	}
	loaded, _, err := NewSnapshotStore(client, "rbd-system").Active(ctx)
	if err != nil || loaded.Capability().Languages["nodejs"].Identity != identity {
		t.Fatal("fresh process did not recover frozen baseline identity")
	}
}

// capability_id: rainbond.cnb.persistent-bootstrap-baseline
func TestPersistentBootstrapCannotPromoteUnknownOverridesOrMutateDerivedFields(t *testing.T) {
	frozen := bootstrapFixture()
	images := frozen.ActualImages["nodejs"]
	images.Builder = "goodrain.me/unverified:custom"
	frozen.ActualImages["nodejs"] = images
	baseline, err := SnapshotFromBootstrap(frozen, "*")
	if err != nil {
		t.Fatal(err)
	}
	if capability := baseline.Capability().Languages["nodejs"]; capability.State != "unknown" || capability.Identity != "" {
		t.Fatal("tag-based custom override was promoted to a verified environment")
	}
	for _, mutate := range []func(*Snapshot){func(s *Snapshot) { s.Images["builder"] = "goodrain.me/forged@sha256:" + strings.Repeat("b", 64) }, func(s *Snapshot) { s.Languages["nodejs"][0].Version = "99.0.0" }, func(s *Snapshot) { s.ManifestSHA256 = strings.Repeat("b", 64) }, func(s *Snapshot) { s.DependencyMirrors["amd64"] = "file://../../../../grdata/cnb/other" }} {
		snapshot, err := SnapshotFromBootstrap(frozen, "*")
		if err != nil {
			t.Fatal(err)
		}
		mutate(snapshot)
		if err := snapshot.Validate(); err == nil {
			t.Fatal("forged derived bootstrap content accepted")
		}
	}
}

// capability_id: rainbond.cnb.persistent-bootstrap-baseline
func TestPersistentBootstrapDoesNotReinitializeMissingActiveHistory(t *testing.T) {
	ctx := context.Background()
	client := fake.NewSimpleClientset()
	store := NewSnapshotStore(client, "rbd-system")
	if _, _, err := store.EnsureBootstrap(ctx, bootstrapFixture(), "*"); err != nil {
		t.Fatal(err)
	}
	if err := client.CoreV1().ConfigMaps("rbd-system").Delete(ctx, ActiveSnapshotConfigMap, metav1.DeleteOptions{}); err != nil {
		t.Fatal(err)
	}
	if _, _, err := store.EnsureBootstrap(ctx, bootstrapFixture(), "*"); err == nil {
		t.Fatal("deleted active pointer silently reinitialized from new defaults")
	}
}

// capability_id: rainbond.cnb.persistent-bootstrap-baseline
func TestPendingInitialActivationRecoversOriginalSnapshotAfterActiveCreateFailure(t *testing.T) {
	ctx := context.Background()
	client := fake.NewSimpleClientset()
	first := NewSnapshotStore(client, "rbd-system")
	failActiveCreate := true
	client.PrependReactor("create", "configmaps", func(action ktesting.Action) (bool, runtime.Object, error) {
		cm := action.(ktesting.CreateAction).GetObject().(*corev1.ConfigMap)
		if failActiveCreate && cm.Name == ActiveSnapshotConfigMap {
			return true, nil, errors.New("simulated API loss before initial active pointer commit")
		}
		return false, nil, nil
	})
	original := bootstrapFixture()
	expected, err := SnapshotFromBootstrap(original, "*")
	if err != nil {
		t.Fatal(err)
	}
	if _, _, err := first.EnsureBootstrap(ctx, original, "*"); err == nil {
		t.Fatal("injected initial pointer create failure was ignored")
	}
	if _, _, err := first.Active(ctx); !errors.Is(err, ErrInitialActivationPending) {
		t.Fatalf("initial crash was not distinguishable from lost committed state: %v", err)
	}
	history, err := client.CoreV1().ConfigMaps("rbd-system").Get(ctx, snapshotHistoryConfigMap, metav1.GetOptions{})
	if err != nil {
		t.Fatal(err)
	}
	if history.Data["initial_activation"] != "pending" || history.Data["pending_id"] != expected.ID {
		t.Fatal("original initial target was not durably reserved")
	}
	failActiveCreate = false
	changed := bootstrapFixture()
	images := changed.ActualImages["nodejs"]
	images.Builder = "goodrain.me/new-process-default:v9"
	changed.ActualImages["nodejs"] = images
	changed.ExpectedImages["nodejs"] = images
	restarted := NewSnapshotStore(client, "rbd-system")
	recovered, revision, err := restarted.EnsureBootstrap(ctx, changed, "*")
	if err != nil || revision == "" || recovered.ID != expected.ID || recovered.Images["builder"] != original.ActualImages["nodejs"].Builder {
		t.Fatalf("restart replaced the original pending baseline: %#v %v", recovered, err)
	}
	history, err = client.CoreV1().ConfigMaps("rbd-system").Get(ctx, snapshotHistoryConfigMap, metav1.GetOptions{})
	if err != nil {
		t.Fatal(err)
	}
	if history.Data["initial_activation"] != "committed" || history.Data["pending_id"] != "" {
		t.Fatal("successful recovery did not commit initial history")
	}
}

// capability_id: rainbond.cnb.persistent-bootstrap-baseline
func TestPendingInitialHistoryMustCommitBeforeSubsequentEnvironmentSwitch(t *testing.T) {
	ctx := context.Background()
	client := fake.NewSimpleClientset()
	store := NewSnapshotStore(client, "rbd-system")
	first, err := SnapshotFromBootstrap(bootstrapFixture(), "*")
	if err != nil {
		t.Fatal(err)
	}
	if err := store.Save(ctx, first); err != nil {
		t.Fatal(err)
	}
	// Recreate the crash boundary after active pointer creation but before the
	// initial history's final commit. A later switch must preserve this origin.
	if _, err := client.CoreV1().ConfigMaps("rbd-system").Create(ctx, &corev1.ConfigMap{ObjectMeta: metav1.ObjectMeta{Name: snapshotHistoryConfigMap}, Data: map[string]string{"initialized": "true", "initial_activation": "pending", "pending_id": first.ID}}, metav1.CreateOptions{}); err != nil {
		t.Fatal(err)
	}
	if _, err := client.CoreV1().ConfigMaps("rbd-system").Create(ctx, &corev1.ConfigMap{ObjectMeta: metav1.ObjectMeta{Name: ActiveSnapshotConfigMap}, Data: map[string]string{"snapshot_id": first.ID, "revision": "initial-revision"}}, metav1.CreateOptions{}); err != nil {
		t.Fatal(err)
	}
	second := snapshotFixture()
	if err := store.Save(ctx, second); err != nil {
		t.Fatal(err)
	}
	if _, err := store.Activate(ctx, second.ID, "initial-revision"); err != nil {
		t.Fatal(err)
	}
	history, err := client.CoreV1().ConfigMaps("rbd-system").Get(ctx, snapshotHistoryConfigMap, metav1.GetOptions{})
	if err != nil {
		t.Fatal(err)
	}
	if history.Data["initial_activation"] != "committed" || history.Data["initial_id"] != first.ID {
		t.Fatal("later activation did not retain the pending initial environment identity")
	}
}
