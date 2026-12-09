package offlineupgrade

import (
	"context"
	"crypto/ed25519"
	"crypto/sha256"
	"encoding/hex"
	"strings"
	"testing"
	"time"

	"github.com/goodrain/rainbond/pkg/offlinebundle"
	"k8s.io/apimachinery/pkg/apis/meta/v1/unstructured"
	"k8s.io/apimachinery/pkg/runtime"
	"k8s.io/apimachinery/pkg/runtime/schema"
	dynamicfake "k8s.io/client-go/dynamic/fake"
	"k8s.io/client-go/kubernetes/fake"
)

// capability_id: rainbond.offline.upload-resume
func TestUploadResumesAcrossServiceRestartAndRejectsOffset(t *testing.T) {
	ctx := context.Background()
	kube := fake.NewSimpleClientset()
	root := t.TempDir()
	first := NewService(kube, nil, Config{Namespace: "rbd-system", Root: root})
	sum := sha256.Sum256([]byte("abcdef"))
	p, err := first.CreatePackage(ctx, CreatePackageRequest{Name: "update.tar", Size: 6, SHA256: hex.EncodeToString(sum[:])})
	if err != nil {
		t.Fatal(err)
	}
	if _, err = first.Upload(ctx, p.ID, 0, 3, strings.NewReader("abc")); err != nil {
		t.Fatal(err)
	}
	second := NewService(kube, nil, Config{Namespace: "rbd-system", Root: root})
	if _, err = second.Upload(ctx, p.ID, 0, 3, strings.NewReader("xyz")); err == nil {
		t.Fatal("stale offset accepted")
	}
	got, err := second.Upload(ctx, p.ID, 3, 3, strings.NewReader("def"))
	if err != nil || got.Offset != 6 {
		t.Fatalf("resume: %#v, %v", got, err)
	}
}

func testService(t *testing.T) *Service {
	t.Helper()
	objects := []runtime.Object{}
	for _, component := range []string{"rbd-api", "rbd-worker", "rbd-chaos"} {
		objects = append(objects, &unstructured.Unstructured{Object: map[string]interface{}{"apiVersion": "rainbond.io/v1alpha1", "kind": "RbdComponent", "metadata": map[string]interface{}{"name": component, "namespace": "rbd-system"}, "spec": map[string]interface{}{"image": "registry.invalid/" + component + ":v6.12.0"}}})
	}
	dyn := dynamicfake.NewSimpleDynamicClientWithCustomListKinds(runtime.NewScheme(), map[schema.GroupVersionResource]string{components: "RbdComponentList"}, objects...)
	return NewService(fake.NewSimpleClientset(), dyn, Config{Namespace: "rbd-system", Root: t.TempDir(), PlatformVersion: "v6.12.0", TrustedKeys: map[string]ed25519.PublicKey{"test": make([]byte, 32)}})
}

// capability_id: rainbond.offline.operation-admission
func TestPlatformPlanUpdatesOnlyDeclaredComponentsAndOperationIsIdempotent(t *testing.T) {
	ctx := context.Background()
	s := testService(t)
	id := newID()
	manifest := &offlinebundle.Manifest{Kind: offlinebundle.KindPlatform, Protocol: 1, Version: "v6.12.0", PlatformRange: ">=6.12.0 <6.13.0", Components: map[string]offlinebundle.Image{"rbd-worker": {Reference: "registry.invalid/rbd-worker:v6.12.0@sha256:" + strings.Repeat("a", 64)}}}
	p := Package{ID: id, Status: "ready", Kind: manifest.Kind, Version: manifest.Version, Manifest: manifest, ManifestSHA256: strings.Repeat("b", 64)}
	if err := s.create(ctx, "package", id, p); err != nil {
		t.Fatal(err)
	}
	plan, err := s.CreatePlan(ctx, id, "platform")
	if err != nil {
		t.Fatal(err)
	}
	if !plan.CanExecute || len(plan.Changes) != 1 || plan.Changes[0].Component != "rbd-worker" {
		t.Fatalf("unexpected plan: %#v", plan)
	}
	calls := 0
	s.Submit = func(context.Context, *Operation) error { calls++; return nil }
	first, err := s.CreateOperation(ctx, plan.ID, "same-operation-idempotency")
	if err != nil {
		t.Fatal(err)
	}
	second, err := s.CreateOperation(ctx, plan.ID, "same-operation-idempotency")
	if err != nil {
		t.Fatal(err)
	}
	if first.ID != second.ID || calls != 1 {
		t.Fatalf("idempotency failed: %d submissions", calls)
	}
}

// capability_id: rainbond.offline.operation-admission
func TestStalePlanDoesNotCreateExecution(t *testing.T) {
	ctx := context.Background()
	s := testService(t)
	plan := Plan{ID: newID(), PackageID: newID(), CanExecute: true, ExpiresAt: time.Now().Add(-time.Minute)}
	if err := s.create(ctx, "plan", plan.ID, plan); err != nil {
		t.Fatal(err)
	}
	called := false
	s.Submit = func(context.Context, *Operation) error { called = true; return nil }
	if _, err := s.CreateOperation(ctx, plan.ID, "expired-plan-test"); err == nil || called {
		t.Fatal("expired plan reached executor")
	}
}

// capability_id: rainbond.offline.upload-resume
func TestArchiveHashMismatchNeverReachesInspection(t *testing.T) {
	ctx := context.Background()
	s := testService(t)
	p, err := s.CreatePackage(ctx, CreatePackageRequest{Name: "update.tar", Size: 3, SHA256: strings.Repeat("a", 64)})
	if err != nil {
		t.Fatal(err)
	}
	if _, err = s.Upload(ctx, p.ID, 0, 3, strings.NewReader("bad")); err != nil {
		t.Fatal(err)
	}
	called := false
	s.Inspect = func(context.Context, string, string, offlinebundle.Options) (*offlinebundle.Bundle, error) {
		called = true
		return nil, nil
	}
	if _, err = s.verify(ctx, p.ID); err == nil || called {
		t.Fatal("corrupt uploaded archive reached package inspection")
	}
}

// capability_id: rainbond.offline.operation-admission
func TestOperationLeaseRejectsConcurrentTask(t *testing.T) {
	ctx := context.Background()
	s := NewService(fake.NewSimpleClientset(), nil, Config{Namespace: "rbd-system", Root: t.TempDir()})
	if err := s.acquire(ctx, "first"); err != nil {
		t.Fatal(err)
	}
	if err := s.acquire(ctx, "second"); err == nil {
		t.Fatal("concurrent mutation admitted")
	}
	if err := s.acquire(ctx, "first"); err != nil {
		t.Fatal("same task cannot resume", err)
	}
}

// capability_id: rainbond.offline.upload-resume
func TestUploadMetadataRejectsUnsafeNamesAndSizes(t *testing.T) {
	s := NewService(fake.NewSimpleClientset(), nil, Config{Namespace: "rbd-system", Root: t.TempDir()})
	for _, input := range []CreatePackageRequest{{Name: "../../etc/passwd", Size: 1, SHA256: strings.Repeat("a", 64)}, {Name: "a.tar", Size: -1, SHA256: strings.Repeat("a", 64)}, {Name: "a.tar", Size: 1, SHA256: "invalid"}} {
		if _, err := s.CreatePackage(context.Background(), input); err == nil {
			t.Fatalf("accepted %#v", input)
		}
	}
}
