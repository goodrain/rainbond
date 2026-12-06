package code

import (
	"reflect"
	"strings"
	"testing"

	"github.com/Masterminds/semver/v3"
	"github.com/goodrain/rainbond/util/constants"
)

// capability_id: rainbond.cnb-version.resolve-supported
func TestGetCNBVersions(t *testing.T) {
	for _, language := range []string{"java", "nodejs", "python", "golang", "dotnet", "php"} {
		t.Run("catalog invariants "+language, func(t *testing.T) { assertCNBCatalog(t, language, language) })
	}
	tests := []struct {
		name    string
		lang    string
		catalog string // empty means unsupported
	}{
		// Single languages
		{"nodejs returns versions", "nodejs", "nodejs"},
		{"java returns versions", "java", "java"},
		{"java-maven returns versions", "java-maven", "java"},
		{"go returns versions", "go", "golang"},
		{"golang returns versions", "golang", "golang"},
		{"python returns versions", "python", "python"},
		{"Go returns versions", "Go", "golang"},
		{"Node.js returns versions", "Node.js", "nodejs"},
		{"node returns versions", "node", "nodejs"},
		{"NODEJS returns versions (case-insensitive)", "NODEJS", "nodejs"},
		{"dotnet returns versions", "dotnet", "dotnet"},
		{"php returns versions", "php", "php"},
		{"dockerfile returns empty", "dockerfile", ""},
		{"empty string returns empty", "", ""},
		// Composite languages (comma-separated)
		{"dockerfile,Node.js returns versions", "dockerfile,Node.js", "nodejs"},
		{"Node.js,dockerfile returns versions", "Node.js,dockerfile", "nodejs"},
		{"dockerfile,nodejs returns versions", "dockerfile,nodejs", "nodejs"},
		{"dockerfile,python returns versions", "dockerfile,python", "python"},
		{"dockerfile,static returns empty", "dockerfile,static", ""},
		{"Dockerfile,Node.js (mixed case)", "Dockerfile,Node.js", "nodejs"},
		// Whitespace around parts
		{"dockerfile, Node.js (space after comma)", "dockerfile, Node.js", "nodejs"},
	}
	for _, tt := range tests {
		t.Run(tt.name, func(t *testing.T) {
			got := GetCNBVersions(tt.lang)
			if want := constants.CNBVersions(tt.catalog); !reflect.DeepEqual(got, want) {
				t.Errorf("GetCNBVersions(%q) = %#v, want generated catalog %#v", tt.lang, got, want)
			}
		})
	}
}

// capability_id: rainbond.cnb-version.python-order-and-default
func TestGetCNBVersionsPythonOrderingAndDefault(t *testing.T) {
	assertCNBCatalog(t, "python", "python")
}

// capability_id: rainbond.cnb-version.golang-order-and-default
func TestGetCNBVersionsGoOrderingAndDefault(t *testing.T) {
	assertCNBCatalog(t, "go", "golang")
}

func assertCNBCatalog(t *testing.T, alias, language string) {
	t.Helper()
	versions := GetCNBVersions(alias)
	if len(versions) == 0 {
		t.Fatalf("empty generated catalog for %s", language)
	}
	if !reflect.DeepEqual(versions, constants.CNBVersions(language)) {
		t.Fatalf("catalog %s differs from generated release inventory", language)
	}
	defaults := 0
	var previous *semver.Version
	for _, entry := range versions {
		current, err := semver.NewVersion(entry.Version)
		if err != nil {
			t.Fatalf("invalid %s catalog version %q: %v", language, entry.Version, err)
		}
		if previous != nil && !previous.LessThan(current) {
			t.Fatalf("%s catalog is not strictly sorted and unique at %s", language, entry.Version)
		}
		previous = current
		if entry.Default {
			defaults++
			if got := GetDefaultCNBVersion(alias); got != entry.Version {
				t.Errorf("%s default %q differs from declared default %q", language, got, entry.Version)
			}
		}
	}
	if defaults != 1 {
		t.Errorf("%s catalog has %d defaults; want exactly one", language, defaults)
	}
}

// Fixed parser fixtures intentionally survive future upstream catalog changes.
func fixtureCNBVersions(lang string) []CNBVersion {
	for _, part := range strings.Split(strings.ToLower(lang), ",") {
		switch strings.TrimSpace(part) {
		case "nodejs", "node.js":
			return []CNBVersion{{Version: "24.13.0", Default: true}, {Version: "20.19.6"}, {Version: "22.22.0"}, {Version: "20.20.0"}}
		case "java", "java-maven":
			return []CNBVersion{{Version: "11"}, {Version: "17", Default: true}, {Version: "21"}}
		case "python":
			return []CNBVersion{{Version: "3.11"}, {Version: "3.12"}, {Version: "3.14", Default: true}}
		case "go", "golang":
			return []CNBVersion{{Version: "1.24"}, {Version: "1.25", Default: true}}
		}
	}
	return nil
}

// capability_id: rainbond.cnb-version.match-language
func TestMatchCNBVersion_CompositeLanguage(t *testing.T) {
	tests := []struct {
		name        string
		lang        string
		versionSpec string
		want        string
	}{
		// Composite language should resolve version correctly
		{"dockerfile,Node.js with major 20", "dockerfile,Node.js", "20", "20.20.0"},
		{"dockerfile,Node.js with major 22", "dockerfile,Node.js", "22", "22.22.0"},
		{"dockerfile,Node.js with exact", "dockerfile,Node.js", "20.19.6", "20.19.6"},
		{"dockerfile,Node.js empty spec returns default", "dockerfile,Node.js", "", "24.13.0"},
		// Single language still works
		{"nodejs with major 20", "nodejs", "20", "20.20.0"},
		{"Node.js with fuzzy 20.x", "Node.js", "20.x", "20.20.0"},
		{"Node.js with >=22", "Node.js", ">=22", "24.13.0"},
		{"java with exact major 17", "java", "17", "17"},
		{"java-maven empty spec returns default", "java-maven", "", "17"},
		{"python with exact version", "python", "3.11", "3.11"},
		{"python with fuzzy 3.12.x", "python", "3.12.x", "3.12"},
		{"python empty spec returns default", "python", "", "3.14"},
		// Unsupported language returns empty
		{"dockerfile alone returns empty", "dockerfile", "20", ""},
		{"retired node major does not use default", "nodejs", "16", ""},
		{"missing exact patch does not use latest patch", "nodejs", "20.19.999", ""},
	}
	for _, tt := range tests {
		t.Run(tt.name, func(t *testing.T) {
			got := matchCNBVersions(tt.lang, tt.versionSpec, fixtureCNBVersions(tt.lang))
			if got != tt.want {
				t.Errorf("MatchCNBVersion(%q, %q) = %q, want %q", tt.lang, tt.versionSpec, got, tt.want)
			}
		})
	}
}

// capability_id: rainbond.cnb-version.match-golang
func TestMatchCNBVersion_Golang(t *testing.T) {
	tests := []struct {
		name        string
		lang        string
		versionSpec string
		want        string
	}{
		{"go empty spec returns default", "go", "", "1.25"},
		{"go exact version", "go", "1.24", "1.24"},
		{"Go patch version normalizes to major.minor", "Go", "1.24.7", "1.24"},
		{"golang toolchain version normalizes to major.minor", "golang", "go1.25.3", "1.25"},
	}

	for _, tt := range tests {
		t.Run(tt.name, func(t *testing.T) {
			got := matchCNBVersions(tt.lang, tt.versionSpec, fixtureCNBVersions(tt.lang))
			if got != tt.want {
				t.Errorf("MatchCNBVersion(%q, %q) = %q, want %q", tt.lang, tt.versionSpec, got, tt.want)
			}
		})
	}
}

// capability_id: rainbond.cnb-version.extract-major
func TestExtractMajorFromSpec(t *testing.T) {
	tests := []struct {
		spec string
		want int
	}{
		{"20", 20},
		{"20.x", 20},
		{">=20.0", 20},
		{"^22.0.0", 22},
		{"~18.10", 18},
		{"v24", 24},
		{"=20.0.0", 20},
		{"", 0},
		{"abc", 0},
	}
	for _, tt := range tests {
		t.Run(tt.spec, func(t *testing.T) {
			got := extractMajorFromSpec(tt.spec)
			if got != tt.want {
				t.Errorf("extractMajorFromSpec(%q) = %d, want %d", tt.spec, got, tt.want)
			}
		})
	}
}
