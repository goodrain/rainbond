package offlineupgrade

import (
	"context"
	"fmt"

	corev1 "k8s.io/api/core/v1"
	apierrors "k8s.io/apimachinery/pkg/api/errors"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/client-go/kubernetes"
)

// ErrBuildMaintenance asks the consumer to preserve the original queued message.
var ErrBuildMaintenance = fmt.Errorf("offline platform maintenance is active")

func maintenanceState(ctx context.Context, kube kubernetes.Interface, namespace string) (bool, string, error) {
	cm, err := kube.CoreV1().ConfigMaps(namespace).Get(ctx, "rbd-offline-maintenance", metav1.GetOptions{})
	if apierrors.IsNotFound(err) {
		return false, "", nil
	}
	if err != nil {
		return false, "", err
	}
	return cm.Data["paused"] == "true", cm.Data["operation_id"], nil
}
func ownedActivity(pod *corev1.Pod, name, label string, data map[string]string) *corev1.ConfigMap {
	return &corev1.ConfigMap{ObjectMeta: metav1.ObjectMeta{Name: name, Namespace: pod.Namespace, Labels: map[string]string{label: "true"}, OwnerReferences: []metav1.OwnerReference{{APIVersion: "v1", Kind: "Pod", Name: pod.Name, UID: pod.UID}}}, Data: data}
}

// RegisterBuildActivity records accepted work before asynchronous dispatch, covering
// source download and other phases that have not created a build Pod yet.
func RegisterBuildActivity(ctx context.Context, kube kubernetes.Interface, namespace, podName, taskID string) (func(), error) {
	pod, err := kube.CoreV1().Pods(namespace).Get(ctx, podName, metav1.GetOptions{})
	if err != nil || pod.UID == "" {
		return nil, fmt.Errorf("cannot bind active build to its consumer Pod")
	}
	name := "rbd-build-active-" + fingerprint(taskID)[:32]
	cm := ownedActivity(pod, name, "rainbond.io/build-active", map[string]string{"pod_name": podName, "pod_uid": string(pod.UID)})
	created, err := kube.CoreV1().ConfigMaps(namespace).Create(ctx, cm, metav1.CreateOptions{})
	if err != nil {
		return nil, err
	}
	cleanup := func() {
		uid := created.UID
		options := metav1.DeleteOptions{}
		if uid != "" {
			options.Preconditions = &metav1.Preconditions{UID: &uid}
		}
		_ = kube.CoreV1().ConfigMaps(namespace).Delete(context.WithoutCancel(ctx), name, options)
	}
	paused, _, err := maintenanceState(ctx, kube, namespace)
	if err != nil {
		cleanup()
		return nil, err
	}
	if paused {
		cleanup()
		return nil, ErrBuildMaintenance
	}
	return cleanup, nil
}

// ReportConsumerPause acknowledges that no message is held between dequeue and
// synchronous activity registration. The coordinator waits for every live Pod.
func ReportConsumerPause(ctx context.Context, kube kubernetes.Interface, namespace, podName string) (bool, error) {
	paused, operation, err := maintenanceState(ctx, kube, namespace)
	if err != nil {
		return false, err
	}
	pod, err := kube.CoreV1().Pods(namespace).Get(ctx, podName, metav1.GetOptions{})
	if err != nil || pod.UID == "" {
		return false, fmt.Errorf("cannot bind consumer quiescence to its Pod")
	}
	value := "false"
	if paused {
		value = "true"
	}
	name := "rbd-build-consumer-" + fingerprint(string(pod.UID))[:32]
	data := map[string]string{"pod_name": podName, "pod_uid": string(pod.UID), "paused": value, "operation_id": operation}
	existing, err := kube.CoreV1().ConfigMaps(namespace).Get(ctx, name, metav1.GetOptions{})
	if apierrors.IsNotFound(err) {
		_, err = kube.CoreV1().ConfigMaps(namespace).Create(ctx, ownedActivity(pod, name, "rainbond.io/build-consumer", data), metav1.CreateOptions{})
		return paused, err
	}
	if err != nil {
		return false, err
	}
	if existing.Data["paused"] == value && existing.Data["operation_id"] == operation {
		return paused, nil
	}
	existing.Data = data
	_, err = kube.CoreV1().ConfigMaps(namespace).Update(ctx, existing, metav1.UpdateOptions{})
	return paused, err
}
