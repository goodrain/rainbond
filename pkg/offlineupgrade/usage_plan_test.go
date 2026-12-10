package offlineupgrade

import (
	"context"
	"errors"
	"strings"
	"testing"

	"github.com/goodrain/rainbond/pkg/offlinebundle"
	"github.com/goodrain/rainbond/util/cnbruntime"
	"github.com/goodrain/rainbond/util/constants"
)

func importedActivation(t *testing.T) (*Service, string, *cnbruntime.Snapshot) {
	t.Helper()
	ctx := context.Background()
	s := testService(t)
	current := verifierSnapshot()
	current.Languages = map[string][]constants.CNBVersion{"nodejs": {{Version: "22.1.0", Default: true}, {Version: "20.1.0"}}}
	current.Architectures = map[string][]string{"nodejs": {"amd64"}}
	if err := s.Snapshots.Save(ctx, current); err != nil {
		t.Fatal(err)
	}
	if _, err := s.Snapshots.Activate(ctx, current.ID, ""); err != nil {
		t.Fatal(err)
	}
	target := verifierSnapshot()
	target.ID = strings.Repeat("c", 64)
	target.Version = "new-build-environment"
	target.Languages = map[string][]constants.CNBVersion{"nodejs": {{Version: "22.1.0", Default: true}, {Version: "24.1.0"}}}
	target.Architectures = map[string][]string{"nodejs": {"amd64"}}
	if err := s.Snapshots.Save(ctx, target); err != nil {
		t.Fatal(err)
	}
	id := newID()
	manifest := &offlinebundle.Manifest{SchemaVersion: 1, Kind: offlinebundle.KindBuildEnvironment, Version: target.Version, PlatformRange: ">=6.12.0 <7.0.0", Protocol: 1}
	if err := s.create(ctx, "package", id, Package{ID: id, Status: "ready", Kind: manifest.Kind, Version: target.Version, Manifest: manifest, ManifestSHA256: target.ID}); err != nil {
		t.Fatal(err)
	}
	return s, id, target
}

// capability_id: rainbond.offline.runtime-usage-plan-admission
func TestActivationPlanAllowsUnusedRetirementWithoutChangingActiveEnvironment(t *testing.T) {
	s, id, target := importedActivation(t)
	plan, err := s.CreatePlanWithUsage(context.Background(), id, "activate", &RuntimeUsage{SchemaVersion: 1, Complete: true, Components: []RuntimeUse{}})
	if err != nil || !plan.CanExecute {
		t.Fatalf("unused supplier version blocked activation: %#v %v", plan, err)
	}
	active, _, err := s.Snapshots.Active(context.Background())
	if err != nil || active.ID == target.ID {
		t.Fatal("preview changed current build environment")
	}
	blocked, err := s.CreatePlanWithUsage(context.Background(), id, "activate", &RuntimeUsage{SchemaVersion: 1, Complete: true, Components: []RuntimeUse{{ServiceID: "uses-retired-node", Language: "nodejs", Version: "20.1.0", Arch: "amd64"}}})
	if err != nil || blocked.CanExecute {
		t.Fatalf("in-use supplier retirement was not blocked: %#v %v", blocked, err)
	}
	called := false
	s.Submit = func(context.Context, *Operation) error { called = true; return nil }
	if _, err := s.CreateOperationWithUsage(context.Background(), blocked.ID, "blocked-runtime-retirement", blocked.RuntimeUsage); !errors.Is(err, ErrConflict) || called {
		t.Fatal("blocked preview reached execution")
	}
}

// capability_id: rainbond.offline.runtime-usage-plan-admission
func TestActivationAdmissionRechecksSelectionsAndCanonicalizesInventoryOrder(t *testing.T) {
	s, id, _ := importedActivation(t)
	proof := &RuntimeUsage{SchemaVersion: 1, Complete: true, Components: []RuntimeUse{{ServiceID: "service-z", Language: "nodejs", Version: "22.1.0", Arch: "amd64"}, {ServiceID: "service-a", Language: "nodejs", Version: "24.1.0", Arch: "amd64"}}}
	plan, err := s.CreatePlanWithUsage(context.Background(), id, "activate", proof)
	if err != nil || !plan.CanExecute {
		t.Fatalf("valid usage plan: %#v %v", plan, err)
	}
	called := false
	s.Submit = func(context.Context, *Operation) error { called = true; return nil }
	changed := &RuntimeUsage{SchemaVersion: 1, Complete: true, Components: append([]RuntimeUse{}, proof.Components...)}
	changed.Components[0].Version = "24.1.0"
	if _, err := s.CreateOperationWithUsage(context.Background(), plan.ID, "changed-component-selection", changed); !errors.Is(err, ErrConflict) || called {
		t.Fatal("post-preview runtime selection change was admitted")
	}
	reordered := &RuntimeUsage{SchemaVersion: 1, Complete: true, Components: []RuntimeUse{proof.Components[1], proof.Components[0]}}
	op, err := s.CreateOperationWithUsage(context.Background(), plan.ID, "normalized-component-selection", reordered)
	if err != nil || !called || op.Plan.RuntimeUsage.Components[0].ServiceID != "service-a" {
		t.Fatalf("equivalent inventory order did not preserve plan: %#v %v", op, err)
	}
}

// capability_id: rainbond.offline.runtime-usage-plan-admission
func TestActivationAdmissionRejectsChangedActiveRevisionAndIncompleteInventory(t *testing.T) {
	s, id, _ := importedActivation(t)
	ctx := context.Background()
	proof := &RuntimeUsage{SchemaVersion: 1, Complete: true}
	plan, err := s.CreatePlanWithUsage(ctx, id, "activate", proof)
	if err != nil || !plan.CanExecute {
		t.Fatal(err)
	}
	current, revision, err := s.Snapshots.Active(ctx)
	if err != nil {
		t.Fatal(err)
	}
	if _, err := s.Snapshots.Activate(ctx, current.ID, revision); err != nil {
		t.Fatal(err)
	}
	called := false
	s.Submit = func(context.Context, *Operation) error { called = true; return nil }
	if _, err := s.CreateOperationWithUsage(ctx, plan.ID, "stale-active-environment-revision", proof); !errors.Is(err, ErrConflict) || called {
		t.Fatal("stale active environment plan reached execution")
	}
	for _, invalid := range []*RuntimeUsage{{SchemaVersion: 1, Complete: false}, {SchemaVersion: 1, Complete: true, Components: []RuntimeUse{{ServiceID: "duplicate", Language: "nodejs", Version: "22"}, {ServiceID: "duplicate", Language: "nodejs", Version: "24"}}}, {SchemaVersion: 1, Complete: true, Components: []RuntimeUse{{ServiceID: "unknown-language", Language: "rust", Version: "1"}}}} {
		if _, err := s.CreatePlanWithUsage(ctx, id, "activate", invalid); err == nil {
			t.Fatal("incomplete or ambiguous usage inventory accepted")
		}
	}
}
