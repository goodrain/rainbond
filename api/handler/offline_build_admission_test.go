package handler

import (
	"context"
	"testing"

	corev1 "k8s.io/api/core/v1"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/client-go/kubernetes/fake"
)

// capability_id: rainbond.offline.build-maintenance-admission
func TestOfflineMaintenanceRejectsOnlyNewBuildAdmission(t *testing.T) {
	ctx := context.Background()
	client := fake.NewSimpleClientset()
	if err := checkOfflineBuildAdmissionWithClient(ctx, client, "rbd-system"); err != nil {
		t.Fatal(err)
	}
	_, err := client.CoreV1().ConfigMaps("rbd-system").Create(ctx, &corev1.ConfigMap{ObjectMeta: metav1.ObjectMeta{Name: "rbd-offline-maintenance"}, Data: map[string]string{"paused": "true", "operation_id": "upgrade-1"}}, metav1.CreateOptions{})
	if err != nil {
		t.Fatal(err)
	}
	if err = checkOfflineBuildAdmissionWithClient(ctx, client, "rbd-system"); err == nil {
		t.Fatal("new build was admitted during platform maintenance")
	}
}
