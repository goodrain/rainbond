package kubeidentity

import (
	"context"
	"testing"

	corev1 "k8s.io/api/core/v1"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/client-go/kubernetes/fake"
)

// capability_id: rainbond.cleanup.managed-cache-binding
func TestManagedCachePreparationUsesActualNodeAndVolume(t *testing.T) {
	_, _, pvc, pv := bindingObjects()
	pod := gcCleanerFixture()
	pod.Spec.NodeName = "node"
	pod.Spec.Volumes = []corev1.Volume{{Name: "cache", VolumeSource: corev1.VolumeSource{PersistentVolumeClaim: &corev1.PersistentVolumeClaimVolumeSource{ClaimName: pvc.Name}}}}
	pod.Spec.Containers[0].VolumeMounts = []corev1.VolumeMount{{Name: "cache", MountPath: "/cache", SubPath: "owned"}}
	node := &corev1.Node{ObjectMeta: metav1.ObjectMeta{Name: "node", UID: "node-uid"}}
	client := fake.NewSimpleClientset(pod, pvc, pv, node)
	observed, err := InspectManagedBuildCache(context.Background(), client, "system", pod.Name, string(pod.UID))
	if err != nil || observed.Root != "/cache/build" || observed.NodeUID != "node-uid" || observed.Mount.VolumeUID != volumeIdentity("pvc", "system", string(pvc.UID), string(pv.UID), "owned/build") {
		t.Fatal(observed, err)
	}
	pod.Spec.Containers[0].Command = nil
	client.CoreV1().Pods("system").Update(context.Background(), pod, metav1.UpdateOptions{})
	if _, err := InspectManagedBuildCache(context.Background(), client, "system", pod.Name, string(pod.UID)); err != nil {
		t.Fatal("pinned image entrypoint rejected", err)
	}
	pod.Spec.Containers[0].Command = []string{"/bin/sh"}
	client.CoreV1().Pods("system").Update(context.Background(), pod, metav1.UpdateOptions{})
	if _, err := InspectManagedBuildCache(context.Background(), client, "system", pod.Name, string(pod.UID)); err == nil {
		t.Fatal("unrelated command accepted")
	}
	pod.Spec.Containers[0].Command = nil
	pinned := pod.Spec.Containers[0].Image
	pod.Spec.Containers[0].Image = "example.test/chaos:v6.10.4-disk-dev3"
	client.CoreV1().Pods("system").Update(context.Background(), pod, metav1.UpdateOptions{})
	if _, err := InspectManagedBuildCache(context.Background(), client, "system", pod.Name, string(pod.UID)); err != nil {
		t.Fatal("tagged entrypoint with a verified runtime rejected", err)
	}
	imageID := pod.Status.ContainerStatuses[0].ImageID
	pod.Status.ContainerStatuses[0].ImageID = ""
	client.CoreV1().Pods("system").Update(context.Background(), pod, metav1.UpdateOptions{})
	if _, err := InspectManagedBuildCache(context.Background(), client, "system", pod.Name, string(pod.UID)); err == nil {
		t.Fatal("tagged entrypoint without runtime evidence accepted")
	}
	pod.Status.ContainerStatuses[0].ImageID = imageID
	pod.Spec.Containers[0].Image = pinned
	client.CoreV1().Pods("system").Update(context.Background(), pod, metav1.UpdateOptions{})
	if _, err := InspectManagedBuildCache(context.Background(), client, "system", pod.Name, "replacement"); err == nil {
		t.Fatal("replaced Pod accepted")
	}
	pod.Spec.Containers[0].VolumeMounts = append(pod.Spec.Containers[0].VolumeMounts, corev1.VolumeMount{Name: "nested", MountPath: "/cache/build/other"})
	client.CoreV1().Pods("system").Update(context.Background(), pod, metav1.UpdateOptions{})
	if _, err := InspectManagedBuildCache(context.Background(), client, "system", pod.Name, string(pod.UID)); err == nil {
		t.Fatal("nested mount accepted")
	}
}

// capability_id: rainbond.cleanup.cache-observation-before-readiness
func TestReadOnlyCacheEnrollmentDoesNotRequireDeletionReadiness(t *testing.T) {
	_, _, pvc, pv := bindingObjects()
	pod := gcCleanerFixture()
	pod.Spec.NodeName = "node"
	pod.Spec.Containers[0].Image = "example.test/chaos:legacy"
	pod.Spec.Containers[0].Args = []string{"--clean-up=true"}
	pod.Spec.Volumes = []corev1.Volume{{Name: "cache", VolumeSource: corev1.VolumeSource{PersistentVolumeClaim: &corev1.PersistentVolumeClaimVolumeSource{ClaimName: pvc.Name}}}}
	pod.Spec.Containers[0].VolumeMounts = []corev1.VolumeMount{{Name: "cache", MountPath: "/cache", SubPath: "owned"}}
	node := &corev1.Node{ObjectMeta: metav1.ObjectMeta{Name: "node", UID: "node-uid"}}
	client := fake.NewSimpleClientset(pod, pvc, pv, node)
	if _, err := InspectManagedBuildCacheSource(context.Background(), client, "system", pod.Name, string(pod.UID)); err != nil {
		t.Fatal("read-only identity blocked by write readiness", err)
	}
	if _, err := InspectManagedBuildCache(context.Background(), client, "system", pod.Name, string(pod.UID)); err == nil {
		t.Fatal("legacy writer enabled native deletion")
	}
}

// capability_id: rainbond.cleanup.managed-package-binding
func TestManagedPackagePreparationUsesActualGrdataVolume(t *testing.T) {
	_, _, pvc, pv := bindingObjects()
	pod := gcCleanerFixture()
	pod.Spec.NodeName = "node"
	pod.Spec.Volumes = []corev1.Volume{{Name: "grdata", VolumeSource: corev1.VolumeSource{PersistentVolumeClaim: &corev1.PersistentVolumeClaimVolumeSource{ClaimName: pvc.Name}}}}
	pod.Spec.Containers[0].VolumeMounts = []corev1.VolumeMount{{Name: "grdata", MountPath: "/grdata", SubPath: "owned"}}
	node := &corev1.Node{ObjectMeta: metav1.ObjectMeta{Name: "node", UID: "node-uid"}}
	client := fake.NewSimpleClientset(pod, pvc, pv, node)
	observed, err := InspectManagedPackageSource(context.Background(), client, "system", pod.Name, string(pod.UID))
	if err != nil || observed.Root != "/grdata/package_build" || observed.NodeUID != "node-uid" || observed.Mount.VolumeUID != volumeIdentity("pvc", "system", string(pvc.UID), string(pv.UID), "owned/package_build") {
		t.Fatal(observed, err)
	}
	pod.Spec.Containers[0].VolumeMounts = append(pod.Spec.Containers[0].VolumeMounts, corev1.VolumeMount{Name: "nested", MountPath: "/grdata/package_build/temp"})
	client.CoreV1().Pods("system").Update(context.Background(), pod, metav1.UpdateOptions{})
	if _, err := InspectManagedPackageSource(context.Background(), client, "system", pod.Name, string(pod.UID)); err == nil {
		t.Fatal("nested package mount accepted")
	}
}
