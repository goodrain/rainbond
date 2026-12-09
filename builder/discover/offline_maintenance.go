package discover

import (
	"context"
	"os"

	"github.com/goodrain/rainbond/pkg/component/k8s"
	"github.com/goodrain/rainbond/pkg/offlineupgrade"
)

func reportOfflineConsumer(ctx context.Context) (bool, error) {
	component := k8s.Default()
	if component == nil || component.Clientset == nil {
		return false, nil
	}
	namespace := os.Getenv("RBD_NAMESPACE")
	if namespace == "" {
		namespace = "rbd-system"
	}
	pod := os.Getenv("POD_NAME")
	if pod == "" {
		pod, _ = os.Hostname()
	}
	return offlineupgrade.ReportConsumerPause(ctx, component.Clientset, namespace, pod)
}

var offlineConsumerPauseReporter = reportOfflineConsumer
