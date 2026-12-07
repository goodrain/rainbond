package kubeidentity

import (
	"testing"

	corev1 "k8s.io/api/core/v1"
)

func TestRuntimeInventoryMountDerivesSocketFromObservedDirectory(t *testing.T) {
	directory := corev1.HostPathDirectory
	pod := &corev1.Pod{Spec: corev1.PodSpec{Containers: []corev1.Container{{VolumeMounts: []corev1.VolumeMount{{Name: "runtime", MountPath: "/run/containerd"}}}}, Volumes: []corev1.Volume{{Name: "runtime", VolumeSource: corev1.VolumeSource{HostPath: &corev1.HostPathVolumeSource{Path: "/run/k3s/containerd", Type: &directory}}}}}}
	volume, mount, ok := runtimeInventoryMount(pod)
	if !ok || volume.HostPath == nil || volume.HostPath.Path != "/run/k3s/containerd/containerd.sock" || volume.HostPath.Type == nil || *volume.HostPath.Type != corev1.HostPathSocket || mount.MountPath != "/runtime/containerd.sock" || !mount.ReadOnly {
		t.Fatal("observed runtime directory did not resolve to a bounded socket")
	}
	if pod.Spec.Volumes[0].HostPath.Path != "/run/k3s/containerd" {
		t.Fatal("source Pod was mutated")
	}
	pod.Spec.Containers[0].VolumeMounts[0].SubPathExpr = "$(UNTRUSTED_PATH)"
	if _, _, ok := runtimeInventoryMount(pod); ok {
		t.Fatal("dynamic source path accepted")
	}
}
