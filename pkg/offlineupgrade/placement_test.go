package offlineupgrade

import (
	"testing"

	corev1 "k8s.io/api/core/v1"
)

// capability_id: rainbond.offline.api-storage-placement
func TestAPIStoragePlacementRejectsUnpinnedOrAlternativeNodes(t *testing.T) {
	term := corev1.NodeSelectorTerm{MatchExpressions: []corev1.NodeSelectorRequirement{{Key: "kubernetes.io/hostname", Operator: corev1.NodeSelectorOpIn, Values: []string{"node-a"}}}}
	selector := &corev1.NodeSelector{NodeSelectorTerms: []corev1.NodeSelectorTerm{term}}
	if !volumePinnedToNode(selector, "node-a", "node-a") {
		t.Fatal("local-path node affinity not recognized")
	}
	selector.NodeSelectorTerms = append(selector.NodeSelectorTerms, corev1.NodeSelectorTerm{})
	if volumePinnedToNode(selector, "node-a", "node-a") {
		t.Fatal("an unconstrained alternative permits unsafe RWO API movement")
	}
	if volumePinnedToNode(nil, "node-a", "node-a") {
		t.Fatal("unbound network RWO scheduling assumed safe")
	}
}
