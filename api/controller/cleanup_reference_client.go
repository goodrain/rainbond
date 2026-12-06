package controller

import "k8s.io/client-go/rest"

// Cleanup inspection has short request deadlines and must not queue behind
// unrelated platform requests. Keep the original transport and TLS identity.
func cleanupReferenceRestConfig(source *rest.Config) *rest.Config {
	if source == nil {
		return nil
	}
	configured := rest.CopyConfig(source)
	configured.RateLimiter = nil
	configured.QPS = 20
	configured.Burst = 40
	return configured
}
