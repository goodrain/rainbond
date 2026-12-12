package controller

import (
	"testing"

	"k8s.io/client-go/rest"
	"k8s.io/client-go/util/flowcontrol"
)

func TestInstallationClientConfigurationDoesNotMutateSharedClient(t *testing.T) {
	if cleanupReferenceRestConfig(nil) != nil {
		t.Fatal("nil configuration accepted")
	}
	limiter := flowcontrol.NewFakeNeverRateLimiter()
	source := &rest.Config{Host: "https://cluster.example", QPS: 1, Burst: 2, RateLimiter: limiter}
	configured := cleanupReferenceRestConfig(source)
	if configured == source || configured.Host != source.Host || configured.QPS != 20 || configured.Burst != 40 || configured.RateLimiter != nil {
		t.Fatal("installation client configuration is invalid")
	}
	if source.QPS != 1 || source.Burst != 2 || source.RateLimiter != limiter {
		t.Fatal("shared configuration changed")
	}
}
