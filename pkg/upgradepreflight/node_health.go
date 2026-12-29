package upgradepreflight

import (
	"context"

	corev1 "k8s.io/api/core/v1"
	apierrors "k8s.io/apimachinery/pkg/api/errors"
	"sigs.k8s.io/controller-runtime/pkg/client"
)

// CheckUpgradePreflight runs read-only prerequisite checks before any component
// image is patched.
func CheckUpgradePreflight(ctx context.Context, cli client.Client, namespace string) error {
	if err := CheckRegistryCoordination(ctx, cli, namespace); err != nil {
		return err
	}
	return CheckClusterNodeHealth(ctx, cli)
}

// CheckClusterNodeHealth refuses an upgrade when observed cluster nodes are all
// unready or under DiskPressure, preventing avoidable image-pull and database
// startup failures without mutating the cluster.
func CheckClusterNodeHealth(ctx context.Context, cli client.Client) error {
	if cli == nil {
		return nil
	}
	var nodes corev1.NodeList
	if err := cli.List(ctx, &nodes); err != nil {
		// Do not block upgrades in clusters or fixtures that do not expose
		// cluster-scoped node reads.
		if apierrors.IsForbidden(err) || apierrors.IsNotFound(err) {
			return nil
		}
		return nil
	}
	if len(nodes.Items) == 0 {
		return nil
	}
	readyNodes := 0
	healthyDiskNodes := 0
	for i := range nodes.Items {
		node := &nodes.Items[i]
		if node.Spec.Unschedulable {
			continue
		}
		ready := false
		diskPressure := false
		for _, cond := range node.Status.Conditions {
			if cond.Type == corev1.NodeReady && cond.Status == corev1.ConditionTrue {
				ready = true
			}
			if cond.Type == corev1.NodeDiskPressure && cond.Status == corev1.ConditionTrue {
				diskPressure = true
			}
		}
		if ready {
			readyNodes++
			if !diskPressure {
				healthyDiskNodes++
			}
		}
	}
	if readyNodes == 0 {
		return refusal("CLUSTER_NODES_NOT_READY", "No schedulable Ready cluster nodes are available; restore node health before upgrading.")
	}
	if healthyDiskNodes == 0 {
		return refusal("NODE_DISK_PRESSURE", "All schedulable Ready cluster nodes report DiskPressure; free node disk space before upgrading.")
	}
	return nil
}
