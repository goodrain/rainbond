package configs

import (
	"testing"

	"github.com/spf13/pflag"
)

// capability_id: rainbond.offline.namespace-authority
func TestRbdNamespaceUsesParsedCLIOverEnvironment(t *testing.T) {
	previous := defaultConfig
	t.Cleanup(func() { defaultConfig = previous })
	for _, test := range []struct {
		name, environment, expected string
		arguments                   []string
	}{
		{"CLI without environment", "", "custom-system", []string{"--rbd-namespace=custom-system"}},
		{"CLI with conflicting environment", "rbd-system", "custom-system", []string{"--rbd-namespace=custom-system"}},
		{"standard default", "", "rbd-system", nil},
	} {
		t.Run(test.name, func(t *testing.T) {
			t.Setenv("RBD_NAMESPACE", test.environment)
			public := &PublicConfig{}
			flags := pflag.NewFlagSet("namespace", pflag.ContinueOnError)
			AddPublicFlags(flags, public)
			if err := flags.Parse(test.arguments); err != nil {
				t.Fatal(err)
			}
			defaultConfig = &Config{PublicConfig: public}
			if got := RbdNamespace(); got != test.expected {
				t.Fatalf("resolved CLI namespace was replaced by environment: %q", got)
			}
		})
	}
}

// capability_id: rainbond.offline.namespace-authority
func TestRbdNamespacePreservesUninitializedEnvironmentAndDefaultFallback(t *testing.T) {
	previous := defaultConfig
	t.Cleanup(func() { defaultConfig = previous })
	for _, configuration := range []*Config{nil, {}, {PublicConfig: &PublicConfig{}}} {
		for _, environment := range []string{"", "job-system"} {
			t.Setenv("RBD_NAMESPACE", environment)
			defaultConfig = configuration
			expected := environment
			if expected == "" {
				expected = "rbd-system"
			}
			if got := RbdNamespace(); got != expected {
				t.Fatalf("standalone fallback namespace: got %q, want %q", got, expected)
			}
		}
	}
}
