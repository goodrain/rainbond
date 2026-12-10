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
	"github.com/google/go-containerregistry/pkg/registry"
	"github.com/google/go-containerregistry/pkg/v1/empty"
	"github.com/google/go-containerregistry/pkg/v1/layout"
	"github.com/google/go-containerregistry/pkg/v1/mutate"
	"github.com/google/go-containerregistry/pkg/v1/random"
	appsv1 "k8s.io/api/apps/v1"
	batchv1 "k8s.io/api/batch/v1"
	corev1 "k8s.io/api/core/v1"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/apimachinery/pkg/apis/meta/v1/unstructured"
	"k8s.io/apimachinery/pkg/runtime"
	"k8s.io/apimachinery/pkg/runtime/schema"
	dynamicfake "k8s.io/client-go/dynamic/fake"
	"k8s.io/client-go/kubernetes/fake"
	ktesting "k8s.io/client-go/testing"
)

// capability_id: rainbond.offline.platform-execution
func TestPlatformExecutionImportsBeforePatchAndSurvivesServiceRestart(t *testing.T) {
	ctx := context.Background()
	server := httptest.NewTLSServer(registry.New(registry.Logger(log.New(io.Discard, "", 0))))
	defer server.Close()
	content := t.TempDir()
	ca := filepath.Join(t.TempDir(), "ca.pem")
	if err := os.WriteFile(ca, pem.EncodeToMemory(&pem.Block{Type: "CERTIFICATE", Bytes: server.Certificate().Raw}), 0600); err != nil {
		t.Fatal(err)
	}
	t.Setenv("OFFLINE_UPGRADE_REGISTRY_CA", ca)
	image, err := random.Image(64, 1)
	if err != nil {
		t.Fatal(err)
	}
	digest, err := image.Digest()
	if err != nil {
		t.Fatal(err)
	}
	_, err = layout.Write(filepath.Join(content, "images"), mutate.AppendManifests(empty.Index, mutate.IndexAddendum{Add: image}))
	if err != nil {
		t.Fatal(err)
	}
	registryHost := strings.TrimPrefix(server.URL, "https://")
	source := "source.invalid/rbd-worker:v6.12.0@" + digest.String()
	target := registryHost + "/rbd-worker:v6.12.0@" + digest.String()
	old := "source.invalid/rbd-worker:v6.12.0"
	api := &corev1.Pod{ObjectMeta: metav1.ObjectMeta{Name: "api", Namespace: "rbd-system"}, Spec: corev1.PodSpec{Containers: []corev1.Container{{Name: "api", Image: "source.invalid/api@sha256:" + strings.Repeat("b", 64)}}}}
	kube := fake.NewSimpleClientset(api)
	object := &unstructured.Unstructured{Object: map[string]interface{}{"apiVersion": "rainbond.io/v1alpha1", "kind": "RbdComponent", "metadata": map[string]interface{}{"name": "rbd-worker", "namespace": "rbd-system"}, "spec": map[string]interface{}{"image": old}}}
	dyn := dynamicfake.NewSimpleDynamicClientWithCustomListKinds(runtime.NewScheme(), map[schema.GroupVersionResource]string{components: "RbdComponentList"}, object)
	cfg := Config{Namespace: "rbd-system", Root: t.TempDir(), PlatformVersion: "v6.12.0", PodName: "api", Registry: registryHost, TrustedKeys: map[string]ed25519.PublicKey{"test": make([]byte, 32)}}
	s := NewService(kube, dyn, cfg)
	s.Submit = func(context.Context, *Operation) error { return nil }
	p, err := s.CreatePackage(ctx, CreatePackageRequest{Name: "update.tar", Size: 3})
	if err != nil {
		t.Fatal(err)
	}
	if _, err = s.Upload(ctx, p.ID, 0, 3, strings.NewReader("tar")); err != nil {
		t.Fatal(err)
	}
	manifest := offlinebundle.Manifest{SchemaVersion: 1, Kind: offlinebundle.KindPlatform, Version: "v6.12.0", PlatformRange: ">=6.12.0 <6.13.0", Protocol: 1, ImagesPath: "images", Components: map[string]offlinebundle.Image{"rbd-worker": {Reference: source}}}
	if err = s.update(ctx, "package", p.ID, func(raw string) (interface{}, error) {
		p.Status = "ready"
		p.Kind = manifest.Kind
		p.Manifest = &manifest
		p.ManifestSHA256 = strings.Repeat("c", 64)
		return p, nil
	}); err != nil {
		t.Fatal(err)
	}
	plan, err := s.CreatePlan(ctx, p.ID, "platform")
	if err != nil {
		t.Fatal(err)
	}
	op, err := s.CreateOperation(ctx, plan.ID, "platform-execution-idempotency")
	if err != nil {
		t.Fatal(err)
	}
	patched := false
	dyn.PrependReactor("patch", "rbdcomponents", func(action ktesting.Action) (bool, runtime.Object, error) {
		// Import must have succeeded before mutation starts: its persisted stage is checked here.
		progress, err := s.GetOperation(ctx, op.ID)
		if err != nil {
			t.Fatal(err)
		}
		if progress.Phase != "images_imported" {
			t.Fatalf("patch before import: %s", progress.Phase)
		}
		patched = true
		one := int32(1)
		_, err = kube.AppsV1().Deployments("rbd-system").Create(ctx, &appsv1.Deployment{ObjectMeta: metav1.ObjectMeta{Name: "rbd-worker", Generation: 2}, Spec: appsv1.DeploymentSpec{Replicas: &one, Selector: &metav1.LabelSelector{MatchLabels: map[string]string{"name": "rbd-worker"}}}, Status: appsv1.DeploymentStatus{ObservedGeneration: 2, UpdatedReplicas: 1, AvailableReplicas: 1}}, metav1.CreateOptions{})
		if err != nil {
			t.Fatal(err)
		}
		_, err = kube.CoreV1().Pods("rbd-system").Create(ctx, &corev1.Pod{ObjectMeta: metav1.ObjectMeta{Name: "worker", Labels: map[string]string{"name": "rbd-worker"}}, Spec: corev1.PodSpec{Containers: []corev1.Container{{Name: "worker", Image: target}}}, Status: corev1.PodStatus{ContainerStatuses: []corev1.ContainerStatus{{Name: "worker", Ready: true, ImageID: target}}}}, metav1.CreateOptions{})
		if err != nil {
			t.Fatal(err)
		}
		return false, nil, nil
	})
	// A different service instance represents a coordinator process starting after API submission.
	restarted := NewService(kube, dyn, cfg)
	restarted.Config.PlatformVersion = "v6.13.0"
	restarted.Inspect = func(_ context.Context, _ string, _ string, options offlinebundle.Options) (*offlinebundle.Bundle, error) {
		if options.PlatformVersion != "v6.12.0" {
			t.Fatalf("resume verified package against new API version: %s", options.PlatformVersion)
		}
		return &offlinebundle.Bundle{Directory: content, Manifest: manifest, ManifestSHA256: p.ManifestSHA256}, nil
	}
	if err = restarted.Execute(ctx, op.ID); err != nil {
		t.Fatal(err)
	}
	done, err := restarted.GetOperation(ctx, op.ID)
	if err != nil || done.Status != "succeeded" || !patched {
		t.Fatalf("execution incomplete: %#v %v", done, err)
	}
	if err = restarted.Execute(ctx, op.ID); err != nil {
		t.Fatal("completed execution replay failed", err)
	}
}

// capability_id: rainbond.offline.operation-admission
func TestExhaustedRunnerIsRecoverableWithoutStealingLiveTask(t *testing.T) {
	ctx := context.Background()
	s := testService(t)
	id := newID()
	record := storedOperation{Operation: Operation{ID: id, Status: "running", Attempt: 1, Steps: []Step{{Name: "verified", Status: "completed"}}}}
	if err := s.create(ctx, "operation", id, record); err != nil {
		t.Fatal(err)
	}
	_, err := s.Kube.BatchV1().Jobs(s.Config.Namespace).Create(ctx, &batchv1.Job{ObjectMeta: metav1.ObjectMeta{Name: "rbd-offline-" + id + "-1"}, Status: batchv1.JobStatus{Conditions: []batchv1.JobCondition{{Type: batchv1.JobFailed, Status: corev1.ConditionTrue, Reason: "DeadlineExceeded"}}}}, metav1.CreateOptions{})
	if err != nil {
		t.Fatal(err)
	}
	op, err := s.GetOperation(ctx, id)
	if err != nil || op.Status != "partial_failed" || !strings.Contains(op.Error, "DeadlineExceeded") {
		t.Fatalf("exhausted runner not reconciled: %#v %v", op, err)
	}
}
