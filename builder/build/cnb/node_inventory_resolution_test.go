package cnb

import (
	"strings"
	"testing"

	"github.com/goodrain/rainbond/builder/build"
	"github.com/goodrain/rainbond/builder/parser/code"
)

func TestNodeResolutionUsesExplicitInventoryAndPreservesAdministratorDenial(t *testing.T) {
	inventory := []code.CNBVersion{{Version: "22.22.0", Default: true}, {Version: "24.13.0"}}
	for _, allowed := range [][]string{{"22.22.0", "24.13.0"}, {"22.22.0"}} {
		re := &build.Request{Lang: code.Nodejs, SourceDir: t.TempDir(), BuildEnvs: map[string]string{"BP_NODE_VERSION": "24.13.0"}, CNBVersionPolicy: &build.CNBVersionPolicy{Languages: map[string]build.CNBLanguagePolicy{"nodejs": {AllowedVersions: allowed, DefaultVersion: "22.22.0"}}}}
		actual, err := resolveVersionWithInventory(re, versionPolicyRules[code.Nodejs], inventory)
		if len(allowed) == 1 {
			if err == nil || !strings.Contains(err.Error(), "not allowed") {
				t.Fatalf("a current explicit-inventory version must not fall back around administrator denial: %+v %v", actual, err)
			}
		} else if err != nil || actual.actual != "24.13.0" || actual.fallback {
			t.Fatalf("explicit inventory must be authoritative for a supported request: %+v %v", actual, err)
		}
	}
}
