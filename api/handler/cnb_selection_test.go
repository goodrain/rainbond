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
func TestAPIResolvesVersionFromActualArchitectureWithoutLegacyDBPolicy(t *testing.T) {
	selected := &cnbruntime.Selection{
		Images: cnbruntime.Images{
			Builder: "registry.local/ns/builder:1@sha256:" + strings.Repeat("a", 64),
			Run:     "registry.local/ns/run:2@sha256:" + strings.Repeat("b", 64),
		},
		Architectures: map[string]map[string][]constants.CNBVersion{
			"amd64": {
				"nodejs": {{Version: "24.1.2", Default: true}, {Version: "22.1.2"}},
				"php":    {{Version: "8.5", Default: true}, {Version: "8.3"}},
			},
			"arm64": {
				"nodejs": {{Version: "22.1.2", Default: true}},
			},
		},
	}
	for _, tc := range []struct {
		name, lang, arch, version, source, want string
		deny                                    bool
	}{
		{"family", "Node.js", "amd64", "24", "user", "24.1.2", false},
		{"wrong arch version", "Node.js", "arm64", "24", "user", "", true},
		{"wrong arch language", "PHP", "arm64", "8.5", "user", "", true},
		{"stale default falls back to arch default amd64", "Node.js", "amd64", "20.1.1", "default", "24.1.2", false},
		{"stale default falls back to arch default arm64", "Node.js", "arm64", "20.1.1", "default", "22.1.2", false},
		{"stale explicit rejected", "Node.js", "amd64", "20.1.1", "user", "", true},
		{"current saved default preserved", "Node.js", "amd64", "22.1.2", "default", "22.1.2", false},
		{"empty uses arch default", "PHP", "amd64", "", "", "8.5", false},
		{"pure static skips runtime version", "static", "amd64", "", "", "", false},
	} {
		t.Run(tc.name, func(t *testing.T) {
			env := map[string]string{"CNB_NODE_VERSION": tc.version, "CNB_RUNTIME_VERSION_SOURCE": tc.source}
			if tc.lang == "PHP" {
				env = map[string]string{"BP_PHP_VERSION": tc.version, "CNB_RUNTIME_VERSION_SOURCE": tc.source}
			}
			got, err := resolveCNBSelection(selected, tc.lang, tc.arch, "", env)
			if (err != nil) != tc.deny || got != tc.want {
				t.Fatalf("got %q %v (want %q deny=%v)", got, err, tc.want, tc.deny)
			}
		})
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

type failingLongVersionDao struct {
	dao.LongVersionDao
}

func (failingLongVersionDao) ListVersionByLanguageAndStrategy(string, string, string) ([]*dbmodel.EnterpriseLanguageVersion, error) {
	panic("CNB build/check must not query legacy enterprise_language_version table")
}

type staticCNBPolicyDB struct {
	db.Manager
	policy   dao.LongVersionDao
	versions dao.VersionInfoDao
}

func (d staticCNBPolicyDB) LongVersionDao() dao.LongVersionDao { return d.policy }
func (d staticCNBPolicyDB) VersionInfoDao() dao.VersionInfoDao { return d.versions }

// capability_id: rainbond.cnb.api-build-admission
func TestServiceCheckAndPrepareCNBBuildIgnoreLegacyLanguageTable(t *testing.T) {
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
				"golang": {
					{Version: "1.26", Default: true},
					{Version: "1.27"},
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

	restore := cnbruntime.EnableMemory()
	defer restore()
	if err := cnbruntime.PublishSelection(selected); err != nil {
		t.Fatal(err)
	}
	versionsDao := &cnbAdmissionVersions{}
	previous := db.GetManager()
	db.SetTestManager(staticCNBPolicyDB{policy: failingLongVersionDao{}, versions: versionsDao})
	defer db.SetTestManager(previous)

	t.Run("buildServiceCheckCNBInventory uses prepared selection directly", func(t *testing.T) {
		inv := buildServiceCheckCNBInventory(selected)
		if got := defaultOf(inv["nodejs"]); got != "24.23.0" {
			t.Fatalf("expected nodejs default 24.23.0, got %q", got)
		}
		if got := defaultOf(inv["golang"]); got != "1.26" {
			t.Fatalf("expected golang default 1.26, got %q", got)
		}
		dir := t.TempDir()
		if err := os.WriteFile(filepath.Join(dir, "package.json"), []byte(`{"name":"demo","engines":{"node":"20.20.2"}}`), 0600); err != nil {
			t.Fatal(err)
		}
		rt, err := code.CheckRuntimeByInventory(dir, code.Nodejs, "cnb", inv)
		if err != nil {
			t.Fatal(err)
		}
		if rt["RUNTIMES"] != "20.20.2" || rt["NODE_VERSION_SOURCE"] != "engines.node" {
			t.Fatalf("explicit project constraint was not preserved: %+v", rt)
		}
		resolved, err := resolveCNBSelection(selected, "Node.js", "amd64", "", map[string]string{
			"CNB_NODE_VERSION":           rt["RUNTIMES"],
			"CNB_RUNTIME_VERSION_SOURCE": rt["NODE_VERSION_SOURCE"],
		})
		if err != nil || resolved != "20.20.2" {
			t.Fatalf("build admission failed for valid project constraint: resolved=%q err=%v", resolved, err)
		}
	})

	t.Run("ServiceCheck enqueues prepared cnb_inventory without DB query", func(t *testing.T) {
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
		if got := defaultOf(source.CNBInventory["nodejs"]); got != "24.23.0" {
			t.Fatalf("expected ServiceCheck cnb_inventory default 24.23.0, got %q (%+v)", got, source.CNBInventory["nodejs"])
		}
	})

	t.Run("prepareCNBBuild succeeds without querying LongVersionDao", func(t *testing.T) {
		req := &apimodel.ComponentBuildReq{}
		req.ServiceID = "svc-go"
		req.DeployVersion = "v1"
		req.Arch = "amd64"
		req.CodeInfo.Lang = "Golang"
		req.BuildENVs = map[string]string{}
		body := map[string]interface{}{"envs": req.BuildENVs}
		if err := prepareCNBBuild(body, req); err != nil {
			t.Fatalf("prepareCNBBuild failed: %v", err)
		}
		if body["runtime"] != "1.26" {
			t.Fatalf("expected runtime 1.26, got %v", body["runtime"])
		}
		if versionsDao.saved == nil || versionsDao.saved.CNBBuilderImage != selected.Images.Builder {
			t.Fatalf("expected VersionInfo to retain builder image, got %+v", versionsDao.saved)
		}
	})
}
