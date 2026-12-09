package offlineupgrade

import (
	"context"
	"errors"
	"testing"

	"github.com/goodrain/rainbond/util/cnbruntime"
	"github.com/goodrain/rainbond/util/constants"
)

func usageEnvironment(versions ...string) *cnbruntime.Snapshot {
	entries := []constants.CNBVersion{}
	for i, v := range versions {
		entries = append(entries, constants.CNBVersion{Version: v, Default: i == 0})
	}
	return &cnbruntime.Snapshot{Languages: map[string][]constants.CNBVersion{"nodejs": entries}}
}

// capability_id: rainbond.offline.runtime-usage-compatibility
func TestRuntimeUsagePermitsOnlyUnusedOrStillSupportedVersionRetirement(t *testing.T) {
	current, target := usageEnvironment("22.1.0", "20.1.0"), usageEnvironment("22.1.0", "24.1.0")
	proof := &RuntimeUsage{SchemaVersion: 1, Complete: true, Components: []RuntimeUse{}}
	if err := validateRuntimeUsage(current, target, proof); err != nil {
		t.Fatalf("unused version prevented activation: %v", err)
	}
	proof.Components = []RuntimeUse{{ServiceID: "component-a", Language: "nodejs", Version: "22.1.0"}}
	if err := validateRuntimeUsage(current, target, proof); err != nil {
		t.Fatalf("retained explicit version prevented activation: %v", err)
	}
	proof.Components[0].Version = "20.1.0"
	if err := validateRuntimeUsage(current, target, proof); err == nil {
		t.Fatal("in-use retired version passed compatibility")
	}
	proof.Components[0].Version = ""
	proof.Components[0].Unknown = true
	if err := validateRuntimeUsage(current, target, proof); err == nil {
		t.Fatal("unknown project constraints were treated as unused")
	}
	proof.Components = nil
	proof.Complete = false
	if err := validateRuntimeUsage(current, target, proof); err == nil {
		t.Fatal("incomplete inventory accepted")
	}
}

// capability_id: rainbond.offline.runtime-usage-compatibility
func TestRuntimeUsageChecksLanguageArchitecture(t *testing.T) {
	current, target := usageEnvironment("22.1.0"), usageEnvironment("22.1.0")
	target.Architectures = map[string][]string{"nodejs": {"amd64"}}
	proof := &RuntimeUsage{SchemaVersion: 1, Complete: true, Components: []RuntimeUse{{ServiceID: "component-a", Language: "nodejs", Version: "22.1.0", Arch: "arm64"}}}
	if err := validateRuntimeUsage(current, target, proof); err == nil {
		t.Fatal("unsupported language architecture accepted")
	}
	proof.Components[0].Arch = "amd64"
	if err := validateRuntimeUsage(current, target, proof); err != nil {
		t.Fatal(err)
	}
}

// capability_id: rainbond.offline.runtime-usage-compatibility
func TestRetryRechecksRuntimeUsageBeforeResumingActivation(t *testing.T) {
	s := testService(t)
	ctx := context.Background()
	id := newID()
	old := &RuntimeUsage{SchemaVersion: 1, Complete: true, Components: []RuntimeUse{}}
	op := storedOperation{Operation: Operation{ID: id, Action: "activate", Attempt: 1, Status: "failed", Plan: Plan{Action: "activate", RuntimeUsage: old}}}
	if err := s.create(ctx, "operation", id, op); err != nil {
		t.Fatal(err)
	}
	called := false
	s.Submit = func(context.Context, *Operation) error { called = true; return nil }
	fresh := &RuntimeUsage{SchemaVersion: 1, Complete: true, Components: []RuntimeUse{{ServiceID: "new-component", Language: "nodejs", Version: "20.1.0"}}}
	if _, err := s.RetryWithUsage(ctx, id, fresh); !errors.Is(err, ErrConflict) || called {
		t.Fatalf("stale runtime inventory resumed activation: %v", err)
	}
}
