package upgradepreflight

import (
	"context"
	"errors"
	"testing"

	corev1 "k8s.io/api/core/v1"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/apimachinery/pkg/runtime"
	"sigs.k8s.io/controller-runtime/pkg/client"
	"sigs.k8s.io/controller-runtime/pkg/client/fake"
)

func nodeForPreflight(name string, ready, diskPressure, unschedulable bool) *corev1.Node {
	readyStatus := corev1.ConditionFalse
	if ready {
		readyStatus = corev1.ConditionTrue
	}
	diskStatus := corev1.ConditionFalse
	if diskPressure {
		diskStatus = corev1.ConditionTrue
	}
	return &corev1.Node{
		ObjectMeta: metav1.ObjectMeta{Name: name},
		Spec:       corev1.NodeSpec{Unschedulable: unschedulable},
		Status: corev1.NodeStatus{
			Conditions: []corev1.NodeCondition{
				{Type: corev1.NodeReady, Status: readyStatus},
				{Type: corev1.NodeDiskPressure, Status: diskStatus},
			},
		},
	}
}

func nodeClient(t *testing.T, objects ...client.Object) client.Client {
	t.Helper()
	scheme := runtime.NewScheme()
	if err := corev1.AddToScheme(scheme); err != nil {
		t.Fatal(err)
	}
	return fake.NewClientBuilder().WithScheme(scheme).WithObjects(objects...).Build()
}

func TestCheckClusterNodeHealth(t *testing.T) {
	t.Run("no nodes listed stays non-blocking", func(t *testing.T) {
		if err := CheckClusterNodeHealth(context.Background(), nodeClient(t)); err != nil {
			t.Fatalf("expected nil for empty node list, got %v", err)
		}
	})

	t.Run("healthy ready node passes", func(t *testing.T) {
		cli := nodeClient(t,
			nodeForPreflight("node-a", true, true, false),
			nodeForPreflight("node-b", true, false, false),
		)
		if err := CheckClusterNodeHealth(context.Background(), cli); err != nil {
			t.Fatalf("expected healthy node to pass, got %v", err)
		}
	})

	t.Run("all schedulable ready nodes under disk pressure refused", func(t *testing.T) {
		cli := nodeClient(t,
			nodeForPreflight("node-a", true, true, false),
			nodeForPreflight("node-cordoned", true, false, true),
		)
		err := CheckClusterNodeHealth(context.Background(), cli)
		var preflightErr *RegistryCoordinationError
		if !errors.As(err, &preflightErr) || preflightErr.Code != "NODE_DISK_PRESSURE" {
			t.Fatalf("expected NODE_DISK_PRESSURE refusal, got %v", err)
		}
	})

	t.Run("no schedulable ready nodes refused", func(t *testing.T) {
		cli := nodeClient(t,
			nodeForPreflight("node-not-ready", false, false, false),
			nodeForPreflight("node-cordoned", true, false, true),
		)
		err := CheckClusterNodeHealth(context.Background(), cli)
		var preflightErr *RegistryCoordinationError
		if !errors.As(err, &preflightErr) || preflightErr.Code != "CLUSTER_NODES_NOT_READY" {
			t.Fatalf("expected CLUSTER_NODES_NOT_READY refusal, got %v", err)
		}
	})
}
