package handler

import (
	"context"
	"fmt"
	"os"

	"github.com/goodrain/rainbond/pkg/component/k8s"
	apierrors "k8s.io/apimachinery/pkg/api/errors"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/client-go/kubernetes"
)

func checkOfflineBuildAdmission(ctx context.Context) error {
	component := k8s.Default()
	if component == nil || component.Clientset == nil {
		return nil
	}
	namespace := os.Getenv("RBD_NAMESPACE")
	if namespace == "" {
		namespace = "rbd-system"
	}
	return checkOfflineBuildAdmissionWithClient(ctx, component.Clientset, namespace)
}

func checkOfflineBuildAdmissionWithClient(ctx context.Context, client kubernetes.Interface, namespace string) error {
	cm, err := client.CoreV1().ConfigMaps(namespace).Get(ctx, "rbd-offline-maintenance", metav1.GetOptions{})
	if apierrors.IsNotFound(err) {
		return nil
	}
	if err != nil {
		return fmt.Errorf("cannot verify build maintenance state: %w", err)
	}
	if cm.Data["paused"] == "true" {
		return fmt.Errorf("platform update is in progress; retry new builds after maintenance finishes")
	}
	return nil
}
