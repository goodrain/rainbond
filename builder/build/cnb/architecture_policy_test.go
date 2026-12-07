package cnb

import (
	"strings"
	"testing"

	"github.com/goodrain/rainbond/builder/build"
	"github.com/goodrain/rainbond/builder/parser/code"
	"github.com/goodrain/rainbond/util/constants"
)

// capability_id: rainbond.cnb-release.architecture-guard
// capability_id: rainbond.cnb-runtime.default-consistency
func TestCNBVersionPolicyRejectsUnsupportedArchitectureBeforeChangingLanguage(t *testing.T) {
	t.Setenv("CNB_BUILDER_IMAGE", "registry.example.invalid/custom-builder:fixed")
	cases := []struct {
		name      string
		lang      code.Lang
		key, arch string
	}{
		{"php-arm64", code.PHP, "php", "arm64"}, {"php-amd64", code.PHP, "php", "amd64"},
		{"java-maven", code.JavaMaven, "java", "arm64"}, {"java-jar", code.JavaJar, "java", "arm64"},
		{"java-war", code.JaveWar, "java", "amd64"}, {"gradle", code.Gradle, "java", "arm64"},
		{"node", code.Nodejs, "nodejs", "arm64"}, {"python", code.Python, "python", "arm64"},
		{"go", code.Golang, "golang", "arm64"}, {"dotnet", code.NetCore, "dotnet", "arm64"},
		{"static", code.Static, "nodejs", "arm64"}, {"unknown-php-arch", code.PHP, "php", "s390x"},
		{"unknown-java-arch", code.JavaMaven, "java", "s390x"}, {"unknown-static-arch", code.Static, "nodejs", "s390x"},
	}
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			request := &build.Request{Lang: tc.lang, Arch: tc.arch, BuildStrategy: "cnb", SourceDir: t.TempDir(), BuildEnvs: map[string]string{}}
			if constants.SupportsCNBArchitecture(tc.key, tc.arch) {
				if rule, ok := versionPolicyRules[tc.lang]; ok {
					request.BuildEnvs[rule.explicitKeys[0]] = constants.DefaultCNBVersion(tc.key)
				}
			}
			originalLanguage := request.Lang
			err := applyVersionPolicy(request)
			if !constants.SupportsCNBArchitecture(tc.key, tc.arch) {
				if err == nil || !strings.Contains(err.Error(), tc.key) || !strings.Contains(err.Error(), tc.arch) {
					t.Fatalf("expected explicit %s/%s error, got %v", tc.key, tc.arch, err)
				}
				if len(request.BuildEnvs) != 0 || request.Lang != originalLanguage {
					t.Fatal("unsupported architecture silently changed build parameters")
				}
			} else if err != nil {
				t.Fatalf("supported architecture rejected: %v", err)
			}
		})
	}
	normalized := &build.Request{Lang: code.PHP, Arch: "s390x", BuildStrategy: " CNB ", BuildEnvs: map[string]string{}}
	if err := applyVersionPolicy(normalized); err == nil {
		t.Fatal("case-variant CNB strategy bypassed architecture guard")
	}
	// Older requests may not carry a target architecture yet; preserve this path.
	request := &build.Request{Lang: code.PHP, BuildStrategy: "cnb", SourceDir: t.TempDir(), BuildEnvs: map[string]string{"BP_PHP_VERSION": constants.DefaultCNBVersion("php")}}
	if err := applyVersionPolicy(request); err != nil {
		t.Fatalf("unknown/not-yet-selected arch rejected: %v", err)
	}
}
