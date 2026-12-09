// Legacy bootstrap snapshot of existing checked-in defaults, not release evidence.
// A release must regenerate this file from the validated completed-image manifest.

package constants

// CNB release constants record the selected runtime and builder inventory.
const (
	CNBReleaseVersion        = "legacy-bootstrap"
	CNBReleaseManifestSHA256 = ""
	CNBReleaseLockSHA256     = ""
	CNBDependencyMirror      = "https://buildpack.rainbond.com/cnb"
	CNBBuilderImage          = "registry.cn-hangzhou.aliyuncs.com/goodrain/ubuntu-noble-builder:0.0.98-security.1"
	CNBBuilderImageName      = "ubuntu-noble-builder:0.0.98-security.1"
	CNBRunImage              = "registry.cn-hangzhou.aliyuncs.com/goodrain/ubuntu-noble-run:0.0.73"
	CNBRunImageName          = "ubuntu-noble-run:0.0.73"
	PHPCNBBuilderImage       = "registry.cn-hangzhou.aliyuncs.com/goodrain/builder-jammy-full:0.3.613"
	PHPCNBBuilderImageName   = "builder-jammy-full:0.3.613"
	PHPCNBRunImage           = "registry.cn-hangzhou.aliyuncs.com/goodrain/run-jammy-full:0.1.141"
	PHPCNBRunImageName       = "run-jammy-full:0.1.141"
	CNBBuildKitImage         = "registry.cn-hangzhou.aliyuncs.com/goodrain/buildkit:v0.35.1-rainbond.1"
	CNBBuildKitImageName     = "buildkit:v0.35.1-rainbond.1"
	CNBNginxBuildpackVersion = "1.3.8"
)

// CNBVersion describes a verified runtime capability of this release.
type CNBVersion struct {
	Version string `json:"version"`
	Default bool   `json:"default"`
}

var cnbReleaseLanguages = map[string][]CNBVersion{
	"java": {
		{Version: "8", Default: false},
		{Version: "11", Default: false},
		{Version: "17", Default: true},
		{Version: "21", Default: false},
		{Version: "25", Default: false},
	},
	"nodejs": {
		{Version: "18.20.7", Default: false},
		{Version: "18.20.8", Default: false},
		{Version: "20.19.6", Default: false},
		{Version: "20.20.0", Default: false},
		{Version: "22.21.1", Default: false},
		{Version: "22.22.0", Default: false},
		{Version: "24.12.0", Default: false},
		{Version: "24.13.0", Default: true},
	},
	"python": {
		{Version: "3.10", Default: false},
		{Version: "3.11", Default: false},
		{Version: "3.12", Default: false},
		{Version: "3.13", Default: false},
		{Version: "3.14", Default: true},
	},
	"golang": {
		{Version: "1.24", Default: false},
		{Version: "1.25", Default: true},
	},
	"dotnet": {
		{Version: "8.0", Default: true},
		{Version: "9.0", Default: false},
		{Version: "10.0", Default: false},
	},
	"php": {
		{Version: "8.1", Default: false},
		{Version: "8.2", Default: false},
		{Version: "8.3", Default: true},
	},
}

// CNBVersions returns a copy, so callers cannot mutate the release catalog.
func CNBVersions(language string) []CNBVersion {
	return append([]CNBVersion{}, cnbReleaseLanguages[language]...)
}

// DefaultCNBVersion returns the declared default; unknown languages return empty.
func DefaultCNBVersion(language string) string {
	for _, version := range cnbReleaseLanguages[language] {
		if version.Default {
			return version.Version
		}
	}
	return ""
}

// Existing Noble builders support both architectures; legacy PHP uses the
// amd64-only Jammy Full builder. New releases regenerate this inventory.
var cnbReleaseArchitectures = map[string][]string{
	"java":   {"amd64", "arm64"},
	"nodejs": {"amd64", "arm64"},
	"python": {"amd64", "arm64"},
	"golang": {"amd64", "arm64"},
	"dotnet": {"amd64", "arm64"},
	"php":    {"amd64"},
}

// CNBArchitectures returns a copy of the language's verified target architectures.
func CNBArchitectures(language string) []string {
	return append([]string{}, cnbReleaseArchitectures[language]...)
}

// SupportsCNBArchitecture never guesses support for an unknown language or target.
func SupportsCNBArchitecture(language, architecture string) bool {
	for _, supported := range cnbReleaseArchitectures[language] {
		if supported == architecture {
			return true
		}
	}
	return false
}
