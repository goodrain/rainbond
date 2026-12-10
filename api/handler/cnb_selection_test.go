package handler

import (
	"context"
	"strings"
	"testing"

	dbmodel "github.com/goodrain/rainbond/db/model"
	"github.com/goodrain/rainbond/util/cnbruntime"
	"github.com/goodrain/rainbond/util/constants"
)

// capability_id: rainbond.cnb.api-build-admission
func TestAPIResolvesVersionFromActualArchitectureAndAdminPolicy(t *testing.T) {
	selected := &cnbruntime.Selection{Images: cnbruntime.Images{Builder: "registry.local/ns/builder:1@sha256:" + strings.Repeat("a", 64), Run: "registry.local/ns/run:2@sha256:" + strings.Repeat("b", 64)}, Architectures: map[string]map[string][]constants.CNBVersion{"amd64": {"nodejs": {{Version: "24.1.2", Default: true}, {Version: "22.1.2"}}}, "arm64": {"nodejs": {{Version: "22.1.2", Default: true}}}}}
	policy := []*dbmodel.EnterpriseLanguageVersion{{Version: "24.1.2", FirstChoice: true, Show: true, IsAllowed: true}, {Version: "22.1.2", IsAllowed: true, Show: true}}
	for _, tc := range []struct {
		name, arch, version, source, want string
		deny                              bool
	}{{"family", "amd64", "24", "user", "24.1.2", false}, {"wrong arch", "arm64", "24", "user", "", true}, {"stale default", "amd64", "20.1.1", "default", "24.1.2", false}, {"stale explicit", "amd64", "20.1.1", "user", "", true}, {"current saved default", "amd64", "22.1.2", "default", "22.1.2", false}} {
		t.Run(tc.name, func(t *testing.T) {
			env := map[string]string{"CNB_NODE_VERSION": tc.version, "CNB_RUNTIME_VERSION_SOURCE": tc.source}
			got, err := resolveCNBSelection(selected, "Node.js", tc.arch, "", env, policy)
			if (err != nil) != tc.deny || got != tc.want {
				t.Fatalf("got %q %v", got, err)
			}
		})
	}
	policy[0].IsAllowed = false
	if _, err := resolveCNBSelection(selected, "Node.js", "amd64", "", map[string]string{}, policy); err == nil {
		t.Fatal("denied default accepted")
	}
}

// capability_id: rainbond.cnb.api-build-admission
func TestAPIDoesNotRestoreAdministratorClearedDefault(t *testing.T) {
	selected := &cnbruntime.Selection{Architectures: map[string]map[string][]constants.CNBVersion{"amd64": {"nodejs": {{Version: "24.1.2", Default: true}}}}}
	if _, err := resolveCNBSelection(selected, "Node.js", "amd64", "", nil, []*dbmodel.EnterpriseLanguageVersion{{Version: "24.1.2", IsAllowed: true, Show: true}}); err == nil {
		t.Fatal("cleared administrator default restored")
	}
}

// capability_id: rainbond.cnb.api-build-admission
func TestBootstrapEvidenceUsesPreparedAPICatalog(t *testing.T) {
	restore := cnbruntime.EnableMemory()
	defer restore()
	if _, err := CaptureCNBBootstrap(context.Background()); err == nil {
		t.Fatal("unprepared API fell back to builder metadata")
	}
	selected := &cnbruntime.Selection{Images: cnbruntime.Images{Builder: "registry.local/ns/builder:1@sha256:" + strings.Repeat("a", 64), Run: "registry.local/ns/run:2@sha256:" + strings.Repeat("b", 64)}, Architectures: map[string]map[string][]constants.CNBVersion{"amd64": {"nodejs": {{Version: "40.1.2", Default: true}}}}}
	if err := cnbruntime.PublishSelection(selected); err != nil {
		t.Fatal(err)
	}
	bootstrap, err := CaptureCNBBootstrap(context.Background())
	if err != nil {
		t.Fatal(err)
	}
	if bootstrap.Catalog["nodejs"].Versions[0].Version != "40.1.2" || bootstrap.ActualImages["nodejs"] != selected.Images {
		t.Fatal("evidence used another environment")
	}
}
