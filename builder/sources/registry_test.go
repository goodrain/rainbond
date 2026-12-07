package sources

import (
	"testing"

	"github.com/distribution/reference"
)

// capability_id: rainbond.source-image.tag-from-ref
func TestGetTagFromNamedRef(t *testing.T) {
	const digest = "sha256:0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef"
	tests := []struct {
		name       string
		input      string
		normalized string
		tag        string
	}{
		{"tagged short name", "nginx:1.25", "docker.io/library/nginx:1.25", "1.25"},
		{"untagged short name", "nginx", "docker.io/library/nginx", "latest"},
		{"legacy Docker Hub hostname", "index.docker.io/nginx:1.25", "docker.io/library/nginx:1.25", "1.25"},
		{"Docker Hub namespace", "team/app:release", "docker.io/team/app:release", "release"},
		{"digest takes precedence over tag", "nginx:1.25@" + digest, "docker.io/library/nginx:1.25@" + digest, digest},
		{"registry port", "registry.example.com:5000/team/app:release", "registry.example.com:5000/team/app:release", "release"},
		{"IPv6 registry port", "[2001:db8::1]:5000/team/app:release", "[2001:db8::1]:5000/team/app:release", "release"},
	}
	for _, tt := range tests {
		t.Run(tt.name, func(t *testing.T) {
			named, err := reference.ParseNormalizedNamed(tt.input)
			if err != nil {
				t.Fatal(err)
			}
			if got := named.String(); got != tt.normalized {
				t.Fatalf("normalized reference = %q, want %q", got, tt.normalized)
			}
			if got := GetTagFromNamedRef(named); got != tt.tag {
				t.Fatalf("tag or digest = %q, want %q", got, tt.tag)
			}
		})
	}
}
