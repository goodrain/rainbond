package component

import (
	"context"
	"errors"
	"reflect"
	"testing"

	"github.com/goodrain/rainbond/config/configs"
	"github.com/goodrain/rainbond/util/cnbruntime"
	"github.com/goodrain/rainbond/util/constants"
	"github.com/spf13/pflag"
	corev1 "k8s.io/api/core/v1"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/apimachinery/pkg/runtime"
	"k8s.io/client-go/kubernetes/fake"
	ktesting "k8s.io/client-go/testing"
)

func startupBootstrapFixture() *cnbruntime.Bootstrap {
	return &cnbruntime.Bootstrap{SchemaVersion: 1, ReleaseVersion: cnbruntime.LegacyRelease,
		Catalog:          map[string]cnbruntime.Language{"nodejs": {Versions: []constants.CNBVersion{{Version: "20.1.0", Default: true}}, SupportedArchitectures: []string{"amd64"}}},
		ExpectedImages:   map[string]cnbruntime.Images{"nodejs": {Builder: "goodrain.me/original-builder:v1", Run: "goodrain.me/original-run:v1"}},
		ActualImages:     map[string]cnbruntime.Images{"nodejs": {Builder: "goodrain.me/original-custom-builder:v1", Run: "goodrain.me/original-run:v1"}},
		DependencyMirror: "file://../../../../grdata/cnb/original", NginxBuildpackVersion: "1.2.3"}
}

// capability_id: rainbond.cnb.startup-environment-recovery
func TestCNBEnvironmentStartupRecoversOriginalPendingBootstrapBeforeCatalogSync(t *testing.T) {
	restoreSource := cnbruntime.SetSnapshotSource(nil, nil)
	defer restoreSource()
	ctx := context.Background()
	client := fake.NewSimpleClientset()
	store := cnbruntime.NewSnapshotStore(client, "rbd-system")
	failPointerCreate := true
	client.PrependReactor("create", "configmaps", func(action ktesting.Action) (bool, runtime.Object, error) {
		cm := action.(ktesting.CreateAction).GetObject().(*corev1.ConfigMap)
		if failPointerCreate && cm.Name == cnbruntime.ActiveSnapshotConfigMap {
			return true, nil, errors.New("simulated process loss before pointer commit")
		}
		return false, nil, nil
	})
	original := startupBootstrapFixture()
	expected, err := cnbruntime.SnapshotFromBootstrap(original, "*")
	if err != nil {
		t.Fatal(err)
	}
	if _, _, err := store.EnsureBootstrap(ctx, original, "*"); err == nil {
		t.Fatal("injected pointer failure ignored")
	}
	if _, _, err := store.Active(ctx); !errors.Is(err, cnbruntime.ErrInitialActivationPending) {
		t.Fatalf("pending state missing: %v", err)
	}
	failPointerCreate = false
	synced := false
	err = initializeCNBEnvironmentSource(ctx, client, func() error {
		snapshot, err := cnbruntime.CurrentSnapshot()
		if err != nil {
			return err
		}
		if snapshot == nil || snapshot.ID != expected.ID || !reflect.DeepEqual(snapshot.Bootstrap, original) {
			t.Fatal("startup substituted current process defaults for pending bootstrap")
		}
		if snapshot.Capability().Languages["nodejs"].State != "unknown" {
			t.Fatal("startup promoted a custom bootstrap image to verified")
		}
		retained, err := cnbruntime.SnapshotByID(expected.ID)
		if err != nil {
			return err
		}
		if retained.ID != expected.ID {
			t.Fatal("frozen build lookup did not retain original bootstrap")
		}
		synced = true
		return nil
	})
	if err != nil || !synced {
		t.Fatalf("startup failed before recovering original environment: synced=%v err=%v", synced, err)
	}
	history, err := client.CoreV1().ConfigMaps("rbd-system").Get(ctx, "rbd-cnb-environment-history", metav1.GetOptions{})
	if err != nil {
		t.Fatal(err)
	}
	if history.Data["initial_activation"] != "committed" || history.Data["initial_id"] != expected.ID || history.Data["pending_id"] != "" {
		t.Fatal("startup did not commit the original initialization history")
	}
}

// capability_id: rainbond.cnb.startup-environment-recovery
func TestCNBEnvironmentStartupRejectsLostCommittedPointerBeforeInstallingSource(t *testing.T) {
	restoreSource := cnbruntime.SetSnapshotSource(nil, nil)
	defer restoreSource()
	ctx := context.Background()
	client := fake.NewSimpleClientset()
	store := cnbruntime.NewSnapshotStore(client, "rbd-system")
	if _, _, err := store.EnsureBootstrap(ctx, startupBootstrapFixture(), "*"); err != nil {
		t.Fatal(err)
	}
	if err := client.CoreV1().ConfigMaps("rbd-system").Delete(ctx, cnbruntime.ActiveSnapshotConfigMap, metav1.DeleteOptions{}); err != nil {
		t.Fatal(err)
	}
	synced := false
	err := initializeCNBEnvironmentSource(ctx, client, func() error { synced = true; return nil })
	if err == nil || synced || cnbruntime.SnapshotSourceConfigured() {
		t.Fatalf("lost committed pointer was replaced or exposed: synced=%v configured=%v err=%v", synced, cnbruntime.SnapshotSourceConfigured(), err)
	}
}

// capability_id: rainbond.cnb.startup-environment-recovery
func TestCNBEnvironmentStartupPropagatesCatalogFailureWithoutRetainingPartialSource(t *testing.T) {
	restoreSource := cnbruntime.SetSnapshotSource(nil, nil)
	defer restoreSource()
	client := fake.NewSimpleClientset()
	store := cnbruntime.NewSnapshotStore(client, "rbd-system")
	original, _, err := store.EnsureBootstrap(context.Background(), startupBootstrapFixture(), "*")
	if err != nil {
		t.Fatal(err)
	}
	failure := errors.New("catalog synchronization failed")
	err = initializeCNBEnvironmentSource(context.Background(), client, func() error {
		snapshot, err := cnbruntime.CurrentSnapshot()
		if err != nil {
			return err
		}
		if snapshot == nil || snapshot.ID != original.ID {
			t.Fatal("catalog sync did not observe retained source")
		}
		return failure
	})
	if !errors.Is(err, failure) || cnbruntime.SnapshotSourceConfigured() {
		t.Fatalf("catalog error ignored or partial source retained: %v", err)
	}
}

// capability_id: rainbond.cnb.startup-environment-recovery
func TestCNBEnvironmentStartupUsesConfiguredNamespaceAndIsolatesSnapshots(t *testing.T) {
	previous := configs.Default().PublicConfig
	t.Cleanup(func() { configs.Default().PublicConfig = previous })
	restore := cnbruntime.SetSnapshotSource(nil, nil)
	defer restore()
	for _, environment := range []string{"", "rbd-system"} {
		t.Run(environment, func(t *testing.T) {
			t.Setenv("RBD_NAMESPACE", environment)
			public := &configs.PublicConfig{}
			flags := pflag.NewFlagSet("namespace", pflag.ContinueOnError)
			configs.AddPublicFlags(flags, public)
			if err := flags.Parse([]string{"--rbd-namespace=custom-system"}); err != nil {
				t.Fatal(err)
			}
			configs.Default().PublicConfig = public
			ctx := context.Background()
			client := fake.NewSimpleClientset()
			other := startupBootstrapFixture()
			other.ActualImages["nodejs"] = cnbruntime.Images{Builder: "goodrain.me/wrong-builder:v2", Run: "goodrain.me/wrong-run:v2"}
			wrong, _, err := cnbruntime.NewSnapshotStore(client, "rbd-system").EnsureBootstrap(ctx, other, "*")
			if err != nil {
				t.Fatal(err)
			}
			expected, _, err := cnbruntime.NewSnapshotStore(client, "custom-system").EnsureBootstrap(ctx, startupBootstrapFixture(), "*")
			if err != nil {
				t.Fatal(err)
			}
			if err := initializeCNBEnvironmentSource(ctx, client, nil); err != nil {
				t.Fatal(err)
			}
			active, err := cnbruntime.CurrentSnapshot()
			if err != nil || active == nil || active.ID != expected.ID {
				t.Fatalf("startup selected another namespace's active pointer: got %#v, err %v", active, err)
			}
			if _, err := cnbruntime.SnapshotByID(wrong.ID); err == nil {
				t.Fatal("frozen snapshot lookup escaped the configured namespace")
			}
		})
	}
}
