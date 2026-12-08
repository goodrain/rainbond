// Package trafficpolicy defines the external traffic policy shared by API and Worker.
package trafficpolicy

import (
	"fmt"

	"github.com/goodrain/rainbond/db"
	corev1 "k8s.io/api/core/v1"
)

// Valid accepts only Kubernetes external traffic policy values.
func Valid(policy string) bool {
	return policy == string(corev1.ServiceExternalTrafficPolicyLocal) || policy == string(corev1.ServiceExternalTrafficPolicyCluster)
}

// Resolve honors persisted settings and preserves the existing VM default.
func Resolve(configured string, isVM bool, existing corev1.ServiceExternalTrafficPolicyType) corev1.ServiceExternalTrafficPolicyType {
	if isVM {
		return corev1.ServiceExternalTrafficPolicyLocal
	}
	if Valid(configured) {
		return corev1.ServiceExternalTrafficPolicyType(configured)
	}
	if Valid(string(existing)) {
		return existing
	}
	return corev1.ServiceExternalTrafficPolicyCluster
}

// Refresh replaces stale generated policy with the latest persisted mapping policy.
// It only applies to Rainbond-owned external NodePorts and never infers ownership from a port alone.
func Refresh(service *corev1.Service) error {
	if service.Labels["creator"] != "Rainbond" || service.Labels["tcp"] != "true" || service.Labels["outer"] != "true" || service.Labels["service_id"] == "" || service.Spec.Type != corev1.ServiceTypeNodePort || db.GetManager() == nil {
		return nil
	}
	for _, port := range service.Spec.Ports {
		rules, err := db.GetManager().TCPRuleDao().ListByIPAndPort("0.0.0.0", int(port.NodePort))
		if err != nil {
			return err
		}
		for _, rule := range rules {
			if rule.ServiceID == service.Labels["service_id"] && rule.ContainerPort == int(port.Port) && rule.ExternalTrafficPolicy != "" {
				if !Valid(rule.ExternalTrafficPolicy) {
					return fmt.Errorf("invalid saved traffic policy")
				}
				service.Spec.ExternalTrafficPolicy = corev1.ServiceExternalTrafficPolicyType(rule.ExternalTrafficPolicy)
			}
		}
	}
	return nil
}
