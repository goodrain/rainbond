package exector

import (
	"context"
	"errors"
	"testing"

	"github.com/goodrain/rainbond/config/configs"
	"github.com/goodrain/rainbond/mq/api/grpc/pb"
	"github.com/goodrain/rainbond/pkg/offlineupgrade"
	"github.com/spf13/pflag"
	corev1 "k8s.io/api/core/v1"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/apimachinery/pkg/types"
	"k8s.io/client-go/kubernetes/fake"
)

// capability_id: rainbond.offline.consumer-drain
func TestLegacyTasksWithoutMQIDStillHaveIndependentActiveRecords(t *testing.T) {
	t.Setenv("POD_NAME", "chaos")
	t.Setenv("RBD_NAMESPACE", "rbd-system")
	ctx := context.Background()
	kube := fake.NewSimpleClientset(&corev1.Pod{ObjectMeta: metav1.ObjectMeta{Name: "chaos", Namespace: "rbd-system", UID: types.UID("uid")}})
	manager := &exectorManager{KubeClient: kube, ctx: ctx}
	first := &pb.TaskMessage{TaskType: "garbage-collection"}
	second := &pb.TaskMessage{TaskType: "garbage-collection"}
	for _, task := range []*pb.TaskMessage{first, second} {
		cleanup, err := manager.registerOfflineActivity(task)
		if err != nil {
			t.Fatal(err)
		}
		manager.offlineActivities.Store(task, cleanup)
		if task.TaskId != "" {
			t.Fatal("activity tracking rewrote the durable message")
		}
	}
	manager.finishOfflineActivity(first)
	records, err := kube.CoreV1().ConfigMaps("rbd-system").List(ctx, metav1.ListOptions{LabelSelector: "rainbond.io/build-active=true"})
	if err != nil || len(records.Items) != 1 {
		t.Fatalf("one task erased another task's active record: %#v %v", records, err)
	}
	manager.finishOfflineActivity(second)
	records, err = kube.CoreV1().ConfigMaps("rbd-system").List(ctx, metav1.ListOptions{LabelSelector: "rainbond.io/build-active=true"})
	if err != nil || len(records.Items) != 0 {
		t.Fatal("finished legacy task still blocks maintenance", err)
	}
}

// capability_id: rainbond.offline.consumer-drain
func TestOfflineActivityStaysInParsedNamespaceWithSameTaskInAnotherInstallation(t *testing.T) {
	for _, paused := range []bool{false, true} {
		t.Run(map[bool]string{false: "configured namespace accepting", true: "configured namespace paused"}[paused], func(t *testing.T) {
			t.Setenv("RBD_NAMESPACE", "rbd-system")
			t.Setenv("POD_NAME", "chaos")
			previous := configs.Default().PublicConfig
			public := &configs.PublicConfig{}
			flags := pflag.NewFlagSet("offline-activity", pflag.ContinueOnError)
			configs.AddPublicFlags(flags, public)
			if err := flags.Parse([]string{"--rbd-namespace=custom-system"}); err != nil {
				t.Fatal(err)
			}
			configs.Default().PublicConfig = public
			t.Cleanup(func() { configs.Default().PublicConfig = previous })
			ctx := context.Background()
			kube := fake.NewSimpleClientset(
				&corev1.Pod{ObjectMeta: metav1.ObjectMeta{Name: "chaos", Namespace: "custom-system", UID: "custom-uid"}},
				&corev1.Pod{ObjectMeta: metav1.ObjectMeta{Name: "chaos", Namespace: "rbd-system", UID: "other-uid"}},
				&corev1.ConfigMap{ObjectMeta: metav1.ObjectMeta{Name: "rbd-offline-maintenance", Namespace: "custom-system"}, Data: map[string]string{"paused": map[bool]string{true: "true", false: "false"}[paused]}},
			)
			// Both installations have the same durable task identity. The other
			// installation's existing record must survive registration and cleanup.
			otherCleanup, err := offlineupgrade.RegisterBuildActivity(ctx, kube, "rbd-system", "chaos", "same-task")
			if err != nil {
				t.Fatal(err)
			}
			defer otherCleanup()
			_, err = kube.CoreV1().ConfigMaps("rbd-system").Create(ctx, &corev1.ConfigMap{ObjectMeta: metav1.ObjectMeta{Name: "rbd-offline-maintenance"}, Data: map[string]string{"paused": map[bool]string{true: "false", false: "true"}[paused]}}, metav1.CreateOptions{})
			if err != nil {
				t.Fatal(err)
			}
			manager := &exectorManager{KubeClient: kube, ctx: ctx}
			cleanup, err := manager.registerOfflineActivity(&pb.TaskMessage{TaskType: "build_from_source_code", TaskId: "same-task"})
			if paused {
				if !errors.Is(err, offlineupgrade.ErrBuildMaintenance) {
					t.Fatalf("configured installation's pause was bypassed: %v", err)
				}
			} else {
				if err != nil {
					t.Fatal(err)
				}
				defer cleanup()
			}
			current, err := kube.CoreV1().ConfigMaps("custom-system").List(ctx, metav1.ListOptions{LabelSelector: "rainbond.io/build-active=true"})
			if err != nil || len(current.Items) != map[bool]int{true: 0, false: 1}[paused] {
				t.Fatalf("activity record has the wrong installation: %#v %v", current, err)
			}
			if !paused && current.Items[0].Data["pod_uid"] != "custom-uid" {
				t.Fatal("activity was bound to another installation's same-named Pod")
			}
			if cleanup != nil {
				cleanup()
			}
			other, err := kube.CoreV1().ConfigMaps("rbd-system").List(ctx, metav1.ListOptions{LabelSelector: "rainbond.io/build-active=true"})
			if err != nil || len(other.Items) != 1 || other.Items[0].Data["pod_uid"] != "other-uid" {
				t.Fatalf("another installation's activity record changed: %#v %v", other, err)
			}
		})
	}
}
