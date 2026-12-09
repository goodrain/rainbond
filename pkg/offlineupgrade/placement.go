package offlineupgrade

import (
	"context"
	"fmt"

	corev1 "k8s.io/api/core/v1"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
)

// ReadWriteOnce allows multiple Pods on one node, not attachment to arbitrary
// different nodes. A coordinator must not keep that volume busy while the API
// replacement is scheduled onto another node and waits forever for attachment.
func (s *Service) apiStoragePlacement(ctx context.Context) error {
	if s.Config.Claim == "" {
		return nil
	}
	pvc, err := s.Kube.CoreV1().PersistentVolumeClaims(s.Config.Namespace).Get(ctx, s.Config.Claim, metav1.GetOptions{})
	if err != nil {
		return err
	}
	for _, mode := range pvc.Spec.AccessModes {
		if mode == corev1.ReadWriteMany {
			return nil
		}
	}
	pod, err := s.sourcePod(ctx)
	if err != nil {
		return err
	}
	node, err := s.Kube.CoreV1().Nodes().Get(ctx, pod.Spec.NodeName, metav1.GetOptions{})
	if err != nil {
		return err
	}
	hostname := node.Labels["kubernetes.io/hostname"]
	if pod.Spec.NodeSelector["kubernetes.io/hostname"] != "" && pod.Spec.NodeSelector["kubernetes.io/hostname"] == hostname {
		return nil
	}
	if pod.Spec.Affinity != nil && pod.Spec.Affinity.NodeAffinity != nil && volumePinnedToNode(pod.Spec.Affinity.NodeAffinity.RequiredDuringSchedulingIgnoredDuringExecution, node.Name, hostname) {
		return nil
	}
	if pvc.Spec.VolumeName != "" {
		pv, e := s.Kube.CoreV1().PersistentVolumes().Get(ctx, pvc.Spec.VolumeName, metav1.GetOptions{})
		if e != nil {
			return e
		}
		if pv.Spec.NodeAffinity != nil && volumePinnedToNode(pv.Spec.NodeAffinity.Required, node.Name, hostname) {
			return nil
		}
	}
	return fmt.Errorf("API self-update requires a ReadWriteMany package volume or a persistent volume/API affinity pinned to the current node")
}

func volumePinnedToNode(selector *corev1.NodeSelector, node, hostname string) bool {
	if selector == nil || len(selector.NodeSelectorTerms) == 0 {
		return false
	}
	for _, term := range selector.NodeSelectorTerms {
		pinned := false
		for _, requirement := range term.MatchFields {
			if requirement.Key == "metadata.name" && requirement.Operator == corev1.NodeSelectorOpIn && len(requirement.Values) == 1 && requirement.Values[0] == node {
				pinned = true
			}
		}
		for _, requirement := range term.MatchExpressions {
			if hostname != "" && requirement.Key == "kubernetes.io/hostname" && requirement.Operator == corev1.NodeSelectorOpIn && len(requirement.Values) == 1 && requirement.Values[0] == hostname {
				pinned = true
			}
		}
		if !pinned {
			return false
		}
	}
	return true
}
