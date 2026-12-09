package offlineupgrade

import (
	"context"
	"strings"
	"testing"

	corev1 "k8s.io/api/core/v1"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/client-go/kubernetes/fake"
)

// capability_id: rainbond.offline.platform-execution
func TestCoordinatorOwnsItsIdentityAndSurvivesSourcePodReplacement(t *testing.T) {
	ctx := context.Background()
	pod := &corev1.Pod{ObjectMeta: metav1.ObjectMeta{Name: "old-api", Namespace: "rbd-system"}, Spec: corev1.PodSpec{NodeName: "node-a", ServiceAccountName: "platform", Containers: []corev1.Container{{Name: "api", Image: "internal.invalid/rbd-api@sha256:" + strings.Repeat("a", 64), VolumeMounts: []corev1.VolumeMount{{Name: "api-tls", MountPath: "/api-tls"}}}}, Volumes: []corev1.Volume{{Name: "api-tls", VolumeSource: corev1.VolumeSource{Secret: &corev1.SecretVolumeSource{SecretName: "api-tls"}}}}, HostAliases: []corev1.HostAlias{{IP: "10.0.0.1", Hostnames: []string{"goodrain.me"}}}}}
	s := NewService(fake.NewSimpleClientset(pod), nil, Config{Namespace: "rbd-system", Root: t.TempDir(), Claim: "offline-packages", PodName: pod.Name, PlatformVersion: "v6.12.0"})
	op := &Operation{ID: newID(), Attempt: 2}
	if err := s.submitJob(ctx, op); err != nil {
		t.Fatal(err)
	}
	jobs, err := s.Kube.BatchV1().Jobs(s.Config.Namespace).List(ctx, metav1.ListOptions{})
	if err != nil || len(jobs.Items) != 1 {
		t.Fatal("coordinator missing", err)
	}
	job := jobs.Items[0]
	if len(job.OwnerReferences) != 0 || len(job.Spec.Template.OwnerReferences) != 0 {
		t.Fatal("upgrade runner is owned by a replaceable source Pod")
	}
	c := job.Spec.Template.Spec.Containers[0]
	if !strings.Contains(strings.Join(c.Args, " "), "--attempt 2") {
		t.Fatal("runner has no immutable attempt fence")
	}
	found := false
	for _, env := range c.Env {
		if env.Name == "POD_NAME" {
			found = env.Value == "" && env.ValueFrom != nil && env.ValueFrom.FieldRef != nil && env.ValueFrom.FieldRef.FieldPath == "metadata.name"
		}
	}
	if !found {
		t.Fatal("runner depends on deleted source API identity")
	}
	for _, volume := range job.Spec.Template.Spec.Volumes {
		if volume.Secret != nil && volume.Secret.SecretName == "api-tls" {
			t.Fatal("unneeded API private-key volume projected to upgrader")
		}
	}
	if job.Spec.Template.Spec.NodeName != "node-a" || len(job.Spec.Template.Spec.HostAliases) == 0 {
		t.Fatal("RWO placement or internal registry routing was lost")
	}
}
