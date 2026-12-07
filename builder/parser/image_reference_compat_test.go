package parser

import "testing"

func TestDockerRunReferenceCompatibility(t *testing.T) {
	const digest = "sha256:0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef"
	tests := []struct {
		name       string
		input      string
		normalized string
		tag        string
		domain     string
	}{
		{"short name", "nginx", "docker.io/library/nginx", "latest", "registry-1.docker.io"},
		{"legacy Docker Hub hostname", "index.docker.io/nginx:1.25", "docker.io/library/nginx:1.25", "1.25", "registry-1.docker.io"},
		{"namespace", "team/app:release", "docker.io/team/app:release", "release", "registry-1.docker.io"},
		{"tag and digest", "team/app:release@" + digest, "docker.io/team/app:release@" + digest, digest, "registry-1.docker.io"},
		{"registry port", "registry.example.com:5000/team/app:release", "registry.example.com:5000/team/app:release", "release", "registry.example.com:5000"},
		{"IPv6 registry port", "[2001:db8::1]:5000/team/app:release", "[2001:db8::1]:5000/team/app:release", "release", "[2001:db8::1]:5000"},
	}
	for _, tt := range tests {
		t.Run(tt.name, func(t *testing.T) {
			parser := CreateDockerRunOrImageParse("", "", "", nil, nil, "team")
			parser.ParseDockerun("docker run --rm " + tt.input + " /bin/start")
			image := parser.GetImage()
			if image.String() != tt.normalized || image.Source() != tt.input || image.GetTag() != tt.tag || image.GetDomain() != tt.domain {
				t.Fatalf("image = (%q, %q, %q, %q), want (%q, %q, %q, %q)", image.String(), image.Source(), image.GetTag(), image.GetDomain(), tt.normalized, tt.input, tt.tag, tt.domain)
			}
			if args := parser.GetArgs(); len(args) != 1 || args[0] != "/bin/start" {
				t.Fatalf("command arguments = %v, want [/bin/start]", args)
			}
		})
	}
}
