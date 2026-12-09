package exector

import (
	"context"
	"testing"

	"github.com/goodrain/rainbond/mq/api/grpc/pb"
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
