package controller

import "k8s.io/client-go/rest"

// cleanupReferenceRestConfig uses the reviewed installation client's bounded rate
// limits without changing the shared platform client configuration.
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
