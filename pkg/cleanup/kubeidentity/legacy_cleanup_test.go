package kubeidentity

import (
	"strings"
	"testing"

	corev1 "k8s.io/api/core/v1"
)

func TestDisabledCleanerAcceptsRuntimeDigestForVersionTaggedDeployment(t *testing.T) {
	pod := gcCleanerFixture()
	pod.Spec.Containers[0].Image = "example.test/chaos:v6.10.4-disk-dev3"
	if err := validateDisabledCleaner(pod); err != nil {
		t.Fatal("normal tagged deployment with an observed immutable runtime was rejected", err)
	}
}

func TestDisabledCleanerStillRequiresOneRunningImmutableRuntime(t *testing.T) {
	cases := map[string]func(*corev1.Pod){
		"missing status":    func(p *corev1.Pod) { p.Status.ContainerStatuses = nil },
		"missing container": func(p *corev1.Pod) { p.Status.ContainerStatuses[0].ContainerID = "" },
		"terminated": func(p *corev1.Pod) {
			p.Status.ContainerStatuses[0].State = corev1.ContainerState{Terminated: &corev1.ContainerStateTerminated{}}
		},
		"unresolved image": func(p *corev1.Pod) { p.Status.ContainerStatuses[0].ImageID = "example.test/chaos:latest" },
		"duplicate status": func(p *corev1.Pod) {
			p.Status.ContainerStatuses = append(p.Status.ContainerStatuses, p.Status.ContainerStatuses[0])
		},
		"pinned content changed": func(p *corev1.Pod) {
			p.Spec.Containers[0].Image = "example.test/chaos@sha256:" + strings.Repeat("d", 64)
		},
	}
	for name, change := range cases {
		t.Run(name, func(t *testing.T) {
			pod := gcCleanerFixture()
			pod.Spec.Containers[0].Image = "example.test/chaos:v6.10.4-disk-dev3"
			change(pod)
			if err := validateDisabledCleaner(pod); err == nil {
				t.Fatal("unverified runtime accepted")
			}
		})
	}
}
