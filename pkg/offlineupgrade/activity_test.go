package offlineupgrade

import (
	"context"
	"fmt"
	"testing"

	corev1 "k8s.io/api/core/v1"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/apimachinery/pkg/runtime"
	"k8s.io/apimachinery/pkg/types"
	"k8s.io/client-go/kubernetes/fake"
	ktesting "k8s.io/client-go/testing"
)

// capability_id: rainbond.offline.consumer-drain
func TestDrainWaitsForPrePodWorkAndConsumerAcknowledgement(t *testing.T) {
	ctx := context.Background()
	pod := &corev1.Pod{ObjectMeta: metav1.ObjectMeta{Name: "chaos", Namespace: "rbd-system", UID: types.UID("chaos-uid"), Labels: map[string]string{"name": "rbd-chaos"}}, Status: corev1.PodStatus{Phase: corev1.PodRunning}}
	kube := fake.NewSimpleClientset(pod)
	s := NewService(kube, nil, Config{Namespace: "rbd-system", Root: t.TempDir()})
	cleanup, err := RegisterBuildActivity(ctx, kube, "rbd-system", "chaos", "source-download")
	if err != nil {
		t.Fatal(err)
	}
	if err = s.pauseBuilds(ctx, "operation"); err != nil {
		t.Fatal(err)
	}
	if done, err := s.buildsDrained(ctx, "operation"); err != nil || done {
		t.Fatalf("consumer did not acknowledge yet: %v %v", done, err)
	}
	paused, err := ReportConsumerPause(ctx, kube, "rbd-system", "chaos")
	if err != nil || !paused {
		t.Fatalf("pause acknowledgement missing: %v %v", paused, err)
	}
	if done, err := s.buildsDrained(ctx, "operation"); err != nil || done {
		t.Fatalf("active source download was missed: %v %v", done, err)
	}
	cleanup()
	if done, err := s.buildsDrained(ctx, "operation"); err != nil || !done {
		t.Fatalf("drained consumer not accepted: %v %v", done, err)
	}
}

// capability_id: rainbond.offline.consumer-drain
func TestMaintenanceReadFailureStopsAdmissionAndDoesNotAcknowledgePause(t *testing.T) {
	ctx := context.Background()
	pod := &corev1.Pod{ObjectMeta: metav1.ObjectMeta{Name: "chaos", Namespace: "rbd-system", UID: types.UID("uid")}}
	kube := fake.NewSimpleClientset(pod)
	kube.PrependReactor("get", "configmaps", func(ktesting.Action) (bool, runtime.Object, error) {
		return true, nil, fmt.Errorf("control plane unavailable")
	})
	if cleanup, err := RegisterBuildActivity(ctx, kube, "rbd-system", "chaos", "source"); err == nil || cleanup != nil {
		t.Fatal("unknown maintenance state accepted source work")
	}
	if paused, err := ReportConsumerPause(ctx, kube, "rbd-system", "chaos"); err == nil || paused {
		t.Fatal("unverified consumer acknowledged quiescence")
	}
}

// capability_id: rainbond.offline.consumer-drain
func TestPausedConsumerCannotAcceptNewActivity(t *testing.T) {
	ctx := context.Background()
	pod := &corev1.Pod{ObjectMeta: metav1.ObjectMeta{Name: "chaos", Namespace: "rbd-system", UID: types.UID("uid")}}
	kube := fake.NewSimpleClientset(pod, &corev1.ConfigMap{ObjectMeta: metav1.ObjectMeta{Name: "rbd-offline-maintenance", Namespace: "rbd-system"}, Data: map[string]string{"paused": "true", "operation_id": "operation"}})
	if cleanup, err := RegisterBuildActivity(ctx, kube, "rbd-system", "chaos", "waiting-task"); err != ErrBuildMaintenance || cleanup != nil {
		t.Fatalf("paused message accepted: %v", err)
	}
	records, err := kube.CoreV1().ConfigMaps("rbd-system").List(ctx, metav1.ListOptions{LabelSelector: "rainbond.io/build-active=true"})
	if err != nil || len(records.Items) != 0 {
		t.Fatalf("paused work left an active marker: %#v %v", records, err)
	}
}
