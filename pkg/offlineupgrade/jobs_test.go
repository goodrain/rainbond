package offlineupgrade

import (
	"context"
	"strings"
	"testing"

	"github.com/goodrain/rainbond/config/configs"
	"github.com/spf13/pflag"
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

func useConfiguredOfflineNamespace(t *testing.T, environment string) {
	t.Helper()
	previous := configs.Default().PublicConfig
	t.Cleanup(func() { configs.Default().PublicConfig = previous })
	t.Setenv("RBD_NAMESPACE", environment)
	public := &configs.PublicConfig{}
	flags := pflag.NewFlagSet("offline namespace", pflag.ContinueOnError)
	configs.AddPublicFlags(flags, public)
	if err := flags.Parse([]string{"--rbd-namespace=custom-system"}); err != nil {
		t.Fatal(err)
	}
	configs.Default().PublicConfig = public
}

// capability_id: rainbond.offline.platform-execution
func TestOfflineConfiguredNamespaceIsolatesRecordsAndCoordinatorJobs(t *testing.T) {
	for _, environment := range []string{"", "rbd-system"} {
		t.Run(environment, func(t *testing.T) {
			useConfiguredOfflineNamespace(t, environment)
			t.Setenv("OFFLINE_UPGRADE_ROOT", t.TempDir())
			t.Setenv("OFFLINE_UPGRADE_PVC", "offline-packages")
			t.Setenv("OFFLINE_UPGRADE_RUNNER_IMAGE", "")
			t.Setenv("OFFLINE_UPGRADE_REGISTRY_CA", "")
			t.Setenv("POD_NAME", "api")
			ctx := context.Background()
			image := "internal.invalid/api@sha256:" + strings.Repeat("a", 64)
			kube := fake.NewSimpleClientset()
			id := strings.Repeat("b", 32)
			for _, namespace := range []string{"rbd-system", "custom-system"} {
				pod := &corev1.Pod{ObjectMeta: metav1.ObjectMeta{Name: "api", Namespace: namespace}, Spec: corev1.PodSpec{NodeName: "node-a", Containers: []corev1.Container{{Name: "api", Image: image}}}}
				if _, err := kube.CoreV1().Pods(namespace).Create(ctx, pod, metav1.CreateOptions{}); err != nil {
					t.Fatal(err)
				}
				service := NewService(kube, nil, Config{Namespace: namespace})
				if err := service.create(ctx, "package", id, map[string]string{"namespace": namespace}); err != nil {
					t.Fatal(err)
				}
			}
			service := NewService(kube, nil, ConfigFromEnvironment())
			var record map[string]string
			if err := service.read(ctx, "package", id, &record); err != nil || record["namespace"] != "custom-system" {
				t.Errorf("offline service read another namespace's record: %v, %v", record, err)
			}
			op := &Operation{ID: newID(), Attempt: 1}
			if err := service.submitJob(ctx, op); err != nil {
				t.Fatal(err)
			}
			jobs, err := kube.BatchV1().Jobs("custom-system").List(ctx, metav1.ListOptions{})
			if err != nil || len(jobs.Items) != 1 {
				t.Fatalf("coordinator escaped the configured namespace: %#v, %v", jobs, err)
			}
			otherJobs, err := kube.BatchV1().Jobs("rbd-system").List(ctx, metav1.ListOptions{})
			if err != nil || len(otherJobs.Items) != 0 {
				t.Fatal("coordinator changed another namespace", err)
			}
			found := false
			for _, env := range jobs.Items[0].Spec.Template.Spec.Containers[0].Env {
				if env.Name == "RBD_NAMESPACE" {
					found = true
					t.Setenv("RBD_NAMESPACE", env.Value)
				}
			}
			if !found {
				t.Fatal("standalone coordinator lost its namespace environment")
			}
			configs.Default().PublicConfig = &configs.PublicConfig{}
			if got := configFromEnvironment().Namespace; got != "custom-system" {
				t.Fatalf("standalone coordinator ignored its namespace environment: %q", got)
			}
		})
	}
}

// capability_id: rainbond.offline.platform-execution
func TestOfflineUninitializedConfigPreservesNamespaceFallback(t *testing.T) {
	previous := configs.Default().PublicConfig
	t.Cleanup(func() { configs.Default().PublicConfig = previous })
	configs.Default().PublicConfig = nil
	for _, environment := range []string{"", "job-system"} {
		t.Setenv("RBD_NAMESPACE", environment)
		expected := environment
		if expected == "" {
			expected = "rbd-system"
		}
		if got := ConfigFromEnvironment().Namespace; got != expected {
			t.Fatalf("uninitialized runner namespace: got %q, want %q", got, expected)
		}
	}
}
