package code

import (
	"testing"

	"github.com/goodrain/rainbond/util/constants"
)

// capability_id: rainbond.cnb-release.strict-version-selection
func TestCNBReleaseRejectsUnsupportedExplicitVersions(t *testing.T) {
	for _, spec := range []string{"99999", "99999.x", "20.99999.99999", "invalid", ">=99999 <100000"} {
		if got := MatchCNBVersion("nodejs", spec); got != "" {
			t.Errorf("unsupported explicit version %q resolved to %q", spec, got)
		}
	}
	if got := MatchCNBVersion("nodejs", ""); got != constants.DefaultCNBVersion("nodejs") {
		t.Errorf("empty version resolved to %q; want declared default", got)
	}
}

// capability_id: rainbond.cnb-release.strict-version-selection
func TestCNBReleaseCatalogCannotBeMutatedByCallers(t *testing.T) {
	for _, language := range []string{"java", "nodejs", "python", "golang", "dotnet", "php"} {
		versions := GetCNBVersions(language)
		if len(versions) == 0 {
			t.Fatalf("missing generated capabilities for %s", language)
		}
		first := versions[0]
		versions[0].Version = "modified"
		if got := GetCNBVersions(language)[0]; got != first {
			t.Errorf("caller mutated generated catalog for %s", language)
		}
	}
}
