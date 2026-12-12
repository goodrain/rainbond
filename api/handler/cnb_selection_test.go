package handler

import (
	"context"
	"encoding/json"
	"os"
	"path/filepath"
	"strings"
	"testing"

	apimodel "github.com/goodrain/rainbond/api/model"
	"github.com/goodrain/rainbond/builder/parser/code"
	"github.com/goodrain/rainbond/db"
	"github.com/goodrain/rainbond/db/dao"
	dbmodel "github.com/goodrain/rainbond/db/model"
	"github.com/goodrain/rainbond/mq/client"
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

type staticCNBPolicyDao struct {
	dao.LongVersionDao
	byLang map[string][]*dbmodel.EnterpriseLanguageVersion
}

func (d staticCNBPolicyDao) ListVersionByLanguageAndStrategy(lang, _, _ string) ([]*dbmodel.EnterpriseLanguageVersion, error) {
	return d.byLang[lang], nil
}

type staticCNBPolicyDB struct {
	db.Manager
	policy staticCNBPolicyDao
}

func (d staticCNBPolicyDB) LongVersionDao() dao.LongVersionDao { return d.policy }

// capability_id: rainbond.cnb.api-build-admission
func TestServiceCheckCNBInventoryRespectsAllowedPolicyDefaults(t *testing.T) {
	selected := &cnbruntime.Selection{
		Images: cnbruntime.Images{
			Builder: "registry.local/ns/builder:1@sha256:" + strings.Repeat("a", 64),
			Run:     "registry.local/ns/run:2@sha256:" + strings.Repeat("b", 64),
		},
		Architectures: map[string]map[string][]constants.CNBVersion{
			"amd64": {
				"nodejs": {
					{Version: "20.20.1"},
					{Version: "20.20.2"},
					{Version: "24.23.0", Default: true},
				},
			},
		},
	}

	defaultOf := func(versions []constants.CNBVersion) string {
		for _, v := range versions {
			if v.Default {
				return v.Version
			}
		}
		return ""
	}

	t.Run("disabled builder default falls back to highest allowed visible version", func(t *testing.T) {
		policies := []*dbmodel.EnterpriseLanguageVersion{
			{Lang: "node", Version: "20.20.1", BuildStrategy: "cnb", Show: true, IsAllowed: true, FirstChoice: false},
			{Lang: "node", Version: "20.20.2", BuildStrategy: "cnb", Show: true, IsAllowed: true, FirstChoice: false},
			{Lang: "node", Version: "24.23.0", BuildStrategy: "cnb", Show: false, IsAllowed: false, FirstChoice: false},
		}
		inv := buildServiceCheckCNBInventoryWithPolicy(selected, func(lang string) ([]*dbmodel.EnterpriseLanguageVersion, error) {
			if lang == "node" {
				return policies, nil
			}
			return nil, nil
		})
		if len(inv["nodejs"]) != 3 {
			t.Fatalf("expected all 3 available versions retained in inventory, got %+v", inv["nodejs"])
		}
		if got := defaultOf(inv["nodejs"]); got != "20.20.2" {
			t.Fatalf("expected default 20.20.2, got %q (%+v)", got, inv["nodejs"])
		}
		// Verify end-to-end with CheckRuntimeByInventory + resolveCNBSelection:
		dir := t.TempDir()
		if err := os.WriteFile(filepath.Join(dir, "package.json"), []byte(`{"name":"demo"}`), 0600); err != nil {
			t.Fatal(err)
		}
		rt, err := code.CheckRuntimeByInventory(dir, code.Nodejs, "cnb", inv)
		if err != nil {
			t.Fatal(err)
		}
		if rt["RUNTIMES"] != "20.20.2" || rt["NODE_VERSION_SOURCE"] != "default" {
			t.Fatalf("unexpected default runtime detection: %+v", rt)
		}
		resolved, err := resolveCNBSelection(selected, "Node.js", "amd64", "", map[string]string{
			"CNB_NODE_VERSION":           rt["RUNTIMES"],
			"CNB_RUNTIME_VERSION_SOURCE": rt["NODE_VERSION_SOURCE"],
		}, policies)
		if err != nil || resolved != "20.20.2" {
			t.Fatalf("build admission rejected code_check default: resolved=%q err=%v", resolved, err)
		}
	})

	t.Run("prefers administrator first_choice allowed version", func(t *testing.T) {
		policies := []*dbmodel.EnterpriseLanguageVersion{
			{Lang: "node", Version: "20.20.1", BuildStrategy: "cnb", Show: true, IsAllowed: true, FirstChoice: true},
			{Lang: "node", Version: "20.20.2", BuildStrategy: "cnb", Show: true, IsAllowed: true, FirstChoice: false},
			{Lang: "node", Version: "24.23.0", BuildStrategy: "cnb", Show: false, IsAllowed: false, FirstChoice: false},
		}
		inv := buildServiceCheckCNBInventoryWithPolicy(selected, func(lang string) ([]*dbmodel.EnterpriseLanguageVersion, error) {
			return policies, nil
		})
		if got := defaultOf(inv["nodejs"]); got != "20.20.1" {
			t.Fatalf("expected admin first_choice 20.20.1, got %q", got)
		}
	})

	t.Run("prefers builder declared default when allowed and no first_choice", func(t *testing.T) {
		policies := []*dbmodel.EnterpriseLanguageVersion{
			{Lang: "node", Version: "20.20.1", BuildStrategy: "cnb", Show: true, IsAllowed: true, FirstChoice: false},
			{Lang: "node", Version: "20.20.2", BuildStrategy: "cnb", Show: true, IsAllowed: true, FirstChoice: false},
			{Lang: "node", Version: "24.23.0", BuildStrategy: "cnb", Show: true, IsAllowed: true, FirstChoice: false},
		}
		inv := buildServiceCheckCNBInventoryWithPolicy(selected, func(lang string) ([]*dbmodel.EnterpriseLanguageVersion, error) {
			return policies, nil
		})
		if got := defaultOf(inv["nodejs"]); got != "24.23.0" {
			t.Fatalf("expected builder declared default 24.23.0, got %q", got)
		}
	})

	t.Run("explicit engines.node constraint is never overridden", func(t *testing.T) {
		policies := []*dbmodel.EnterpriseLanguageVersion{
			{Lang: "node", Version: "20.20.1", BuildStrategy: "cnb", Show: true, IsAllowed: true, FirstChoice: false},
			{Lang: "node", Version: "20.20.2", BuildStrategy: "cnb", Show: true, IsAllowed: true, FirstChoice: false},
			{Lang: "node", Version: "24.23.0", BuildStrategy: "cnb", Show: false, IsAllowed: false, FirstChoice: false},
		}
		inv := buildServiceCheckCNBInventoryWithPolicy(selected, func(lang string) ([]*dbmodel.EnterpriseLanguageVersion, error) {
			return policies, nil
		})
		dir := t.TempDir()
		if err := os.WriteFile(filepath.Join(dir, "package.json"), []byte(`{"name":"demo","engines":{"node":"24.23.0"}}`), 0600); err != nil {
			t.Fatal(err)
		}
		rt, err := code.CheckRuntimeByInventory(dir, code.Nodejs, "cnb", inv)
		if err != nil {
			t.Fatal(err)
		}
		if rt["RUNTIMES"] != "24.23.0" || rt["NODE_VERSION_SOURCE"] != "engines.node" {
			t.Fatalf("explicit engines.node constraint was mutated: %+v", rt)
		}
		if _, err := resolveCNBSelection(selected, "Node.js", "amd64", "", map[string]string{
			"CNB_NODE_VERSION":           rt["RUNTIMES"],
			"CNB_RUNTIME_VERSION_SOURCE": rt["NODE_VERSION_SOURCE"],
		}, policies); err == nil {
			t.Fatal("disallowed explicit project constraint must still be rejected at build time")
		}
	})

	t.Run("zero allowed versions never bypass policy", func(t *testing.T) {
		policies := []*dbmodel.EnterpriseLanguageVersion{
			{Lang: "node", Version: "20.20.1", BuildStrategy: "cnb", Show: false, IsAllowed: false},
			{Lang: "node", Version: "20.20.2", BuildStrategy: "cnb", Show: false, IsAllowed: false},
			{Lang: "node", Version: "24.23.0", BuildStrategy: "cnb", Show: false, IsAllowed: false},
		}
		inv := buildServiceCheckCNBInventoryWithPolicy(selected, func(lang string) ([]*dbmodel.EnterpriseLanguageVersion, error) {
			return policies, nil
		})
		if got := defaultOf(inv["nodejs"]); got != "24.23.0" {
			t.Fatalf("expected original inventory default preserved when zero versions allowed, got %q", got)
		}
		if _, err := resolveCNBSelection(selected, "Node.js", "amd64", "", map[string]string{
			"CNB_NODE_VERSION":           "24.23.0",
			"CNB_RUNTIME_VERSION_SOURCE": "default",
		}, policies); err == nil {
			t.Fatal("build must be rejected when zero versions are allowed")
		}
	})

	t.Run("hidden allowed version used when no visible allowed version exists", func(t *testing.T) {
		policies := []*dbmodel.EnterpriseLanguageVersion{
			{Lang: "node", Version: "20.20.1", BuildStrategy: "cnb", Show: false, IsAllowed: true},
			{Lang: "node", Version: "20.20.2", BuildStrategy: "cnb", Show: false, IsAllowed: true},
			{Lang: "node", Version: "24.23.0", BuildStrategy: "cnb", Show: false, IsAllowed: false},
		}
		inv := buildServiceCheckCNBInventoryWithPolicy(selected, func(lang string) ([]*dbmodel.EnterpriseLanguageVersion, error) {
			return policies, nil
		})
		if got := defaultOf(inv["nodejs"]); got != "20.20.2" {
			t.Fatalf("expected highest allowed hidden version 20.20.2, got %q", got)
		}
	})

	t.Run("ServiceCheck enqueues policy-adjusted cnb_inventory", func(t *testing.T) {
		restore := cnbruntime.EnableMemory()
		defer restore()
		if err := cnbruntime.PublishSelection(selected); err != nil {
			t.Fatal(err)
		}
		previous := db.GetManager()
		db.SetTestManager(staticCNBPolicyDB{policy: staticCNBPolicyDao{byLang: map[string][]*dbmodel.EnterpriseLanguageVersion{
			"node": {
				{Lang: "node", Version: "20.20.1", BuildStrategy: "cnb", Show: true, IsAllowed: true},
				{Lang: "node", Version: "20.20.2", BuildStrategy: "cnb", Show: true, IsAllowed: true},
				{Lang: "node", Version: "24.23.0", BuildStrategy: "cnb", Show: false, IsAllowed: false},
			},
		}}})
		defer db.SetTestManager(previous)

		var capturedSourceBody string
		action := &ServiceAction{MQClient: queuedTarMQ{send: func(task client.TaskStruct) error {
			raw, err := json.Marshal(task.TaskBody)
			if err != nil {
				return err
			}
			var body struct {
				SourceBody string `json:"source_body"`
			}
			if err := json.Unmarshal(raw, &body); err != nil {
				return err
			}
			capturedSourceBody = body.SourceBody
			return nil
		}}}
		req := &apimodel.ServiceCheckStruct{}
		req.Body.SourceType = "sourcecode"
		req.Body.SourceBody = `{"repository_url":"https://example.com/demo.git","branch":"main","build_strategy":"cnb"}`
		if _, _, err := action.ServiceCheck(req); err != nil {
			t.Fatalf("ServiceCheck failed: %v", err)
		}
		var source struct {
			CNBInventory map[string][]constants.CNBVersion `json:"cnb_inventory"`
		}
		if err := json.Unmarshal([]byte(capturedSourceBody), &source); err != nil {
			t.Fatal(err)
		}
		if got := defaultOf(source.CNBInventory["nodejs"]); got != "20.20.2" {
			t.Fatalf("expected ServiceCheck cnb_inventory default 20.20.2, got %q (%+v)", got, source.CNBInventory["nodejs"])
		}
	})
}
