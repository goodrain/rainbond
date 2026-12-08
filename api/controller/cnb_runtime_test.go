package controller

import (
	dbmodel "github.com/goodrain/rainbond/db/model"
	"github.com/goodrain/rainbond/util/cnbruntime"
	"github.com/goodrain/rainbond/util/constants"
	"testing"
)

// capability_id: rainbond.cnb-runtime.default-consistency
func TestActualChaosCatalogOverridesAPIAvailabilityWithoutChangingAdminPermissions(t *testing.T) {
	for _, tc := range []struct{ manifest, lock, state string }{
		{constants.CNBReleaseManifestSHA256, constants.CNBReleaseLockSHA256, "verified"},
		{"new-semantic-snapshot", "new-lock", "updating"},
	} {
		record := &dbmodel.EnterpriseLanguageVersion{Lang: "node", Version: "24.23.0", BuildStrategy: "cnb", IsAllowed: false, Show: false, FirstChoice: false}
		rows := languageVersionResponses([]*dbmodel.EnterpriseLanguageVersion{record})
		bindBuilderRuntime(rows, &cnbruntime.Capabilities{Version: 1, ManifestSHA256: tc.manifest, LockSHA256: tc.lock, Languages: map[string]cnbruntime.Language{
			"nodejs": {State: "verified", Identity: "actual-chaos-identity", Versions: []constants.CNBVersion{{Version: "24.23.0", Default: true}}, SupportedArchitectures: []string{"arm64"}},
		}})
		if !*rows[0].IsAvailable || rows[0].CNBRuntime.State != tc.state || rows[0].IsAllowed || rows[0].Show || rows[0].FirstChoice {
			t.Fatalf("actual capability must not enable an administrator-disabled version: %+v", rows[0])
		}
	}
	current := constants.DefaultCNBVersion("nodejs")
	rows := languageVersionResponses([]*dbmodel.EnterpriseLanguageVersion{{Lang: "node", Version: current, BuildStrategy: "cnb"}, {Lang: "node", Version: current, BuildStrategy: "slug"}})
	bindBuilderRuntime(rows, nil)
	if rows[0].CNBRuntime.State != "unknown" || !*rows[0].IsAvailable || rows[1].CNBRuntime != nil {
		t.Fatalf("old chaos must remain unknown; slug unchanged: %+v", rows)
	}
}
