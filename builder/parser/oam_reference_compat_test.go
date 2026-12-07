package parser

import (
	"testing"

	"github.com/goodrain/rainbond-oam/pkg/ram/v1alpha1"
	oamdocker "github.com/goodrain/rainbond-oam/pkg/util/docker"
)

func TestOAMSavedImageReferenceCompatibility(t *testing.T) {
	tests := []struct {
		input  string
		domain string
		name   string
		tag    string
	}{
		{"nginx", "docker.io", "nginx", "latest"},
		{"index.docker.io/nginx:1.25", "docker.io", "nginx", "1.25"},
		{"team/app:release", "docker.io", "app", "release"},
		{"registry.example.com:5000/team/app:release", "registry.example.com:5000", "app", "release"},
		{"[2001:db8::1]:5000/team/app:release", "[2001:db8::1]:5000", "app", "release"},
	}
	for _, tt := range tests {
		t.Run(tt.input, func(t *testing.T) {
			for _, withDomain := range []bool{false, true} {
				want := tt.name + ":" + tt.tag
				if withDomain {
					want = tt.domain + "/" + want
				}
				got, err := oamdocker.GetOldSaveImageName(tt.input, withDomain)
				if err != nil || got != want {
					t.Fatalf("old saved image (domain=%t) = %q, %v; want %q", withDomain, got, err, want)
				}
			}
			hub := v1alpha1.ImageInfo{HubURL: "registry.example.com:5000", Namespace: "target"}
			want := "registry.example.com:5000/target/" + tt.name + ":" + tt.tag
			got, err := oamdocker.NewImageName(tt.input, hub)
			if err != nil || got != want {
				t.Fatalf("new saved image = %q, %v; want %q", got, err, want)
			}
		})
	}
}
