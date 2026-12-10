package offlineupgrade

import (
	"context"
	"strings"
	"testing"

	appsv1 "k8s.io/api/apps/v1"
	corev1 "k8s.io/api/core/v1"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
)

// capability_id: rainbond.offline.environment-configuration
func TestEnvironmentActivationRejectsConflictingOverridesWithoutReadingValues(t *testing.T) {
	s := testService(t)
	ctx := context.Background()
	workload := &appsv1.DaemonSet{ObjectMeta: metav1.ObjectMeta{Name: "rbd-chaos", Namespace: s.Config.Namespace}, Spec: appsv1.DaemonSetSpec{Template: corev1.PodTemplateSpec{Spec: corev1.PodSpec{Containers: []corev1.Container{{Name: "chaos", Env: []corev1.EnvVar{{Name: "CNB_BUILDER_IMAGE", ValueFrom: &corev1.EnvVarSource{SecretKeyRef: &corev1.SecretKeySelector{LocalObjectReference: corev1.LocalObjectReference{Name: "private-source"}, Key: "image"}}}}}}}}}}
	if _, err := s.Kube.AppsV1().DaemonSets(s.Config.Namespace).Create(ctx, workload, metav1.CreateOptions{}); err != nil {
		t.Fatal(err)
	}
	if err := s.environmentConfiguration(ctx); err == nil || !strings.Contains(err.Error(), "CNB_BUILDER_IMAGE") || strings.Contains(err.Error(), "private-source") {
		t.Fatalf("unsafe or missing configuration error: %v", err)
	}
}
