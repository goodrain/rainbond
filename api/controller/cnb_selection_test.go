package controller

import (
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"

	dbmodel "github.com/goodrain/rainbond/db/model"
	"github.com/goodrain/rainbond/util/cnbruntime"
	"github.com/goodrain/rainbond/util/constants"
)

// capability_id: rainbond.cnb.api-memory-response
func TestUnpreparedLanguagePageFailsWithoutBuilderOrDatabase(t *testing.T) {
	restore := cnbruntime.EnableMemory()
	defer restore()
	response := httptest.NewRecorder()
	request := httptest.NewRequest("GET", "/v2/cluster/langVersion?build_strategy=cnb", nil)
	(&ClusterController{}).GetLangVersion(response, request)
	if response.Code != 503 || !strings.Contains(response.Body.String(), "preparing") {
		t.Fatal(response.Code, response.Body.String())
	}
}

// capability_id: rainbond.cnb.api-memory-response
func TestGetLangVersionCNBServesPreparedSelectionWithoutDatabase(t *testing.T) {
	restore := cnbruntime.EnableMemory()
	defer restore()
	selected := &cnbruntime.Selection{
		Images: cnbruntime.Images{
			Builder: "example.local/builder:v1@sha256:" + strings.Repeat("a", 64),
			Run:     "example.local/run:v1@sha256:" + strings.Repeat("b", 64),
		},
		Architectures: map[string]map[string][]constants.CNBVersion{
			"amd64": {
				"golang": {{Version: "1.26", Default: true}, {Version: "1.27"}},
				"nodejs": {{Version: "24.23.0", Default: true}, {Version: "20.20.1"}},
				"php":    {{Version: "8.5", Default: true}, {Version: "8.3"}},
			},
			"arm64": {
				"golang": {{Version: "1.26"}, {Version: "1.27", Default: true}},
				"nodejs": {{Version: "24.23.0", Default: true}},
			},
		},
	}
	if err := cnbruntime.PublishSelection(selected); err != nil {
		t.Fatal(err)
	}

	t.Run("per-architecture versions and default exclude other-arch-only versions", func(t *testing.T) {
		rec := httptest.NewRecorder()
		req := httptest.NewRequest("GET", "/v2/cluster/langVersion?build_strategy=cnb&language=node&architecture=arm64", nil)
		(&ClusterController{}).GetLangVersion(rec, req)
		if rec.Code != http.StatusOK {
			t.Fatalf("status=%d body=%s", rec.Code, rec.Body.String())
		}
		var env struct {
			List []map[string]interface{} `json:"list"`
		}
		if err := json.Unmarshal(rec.Body.Bytes(), &env); err != nil {
			t.Fatal(err)
		}
		if len(env.List) != 1 || env.List[0]["version"] != "24.23.0" {
			t.Fatalf("expected only arm64 version 24.23.0, got %+v", env.List)
		}
		row := env.List[0]
		if row["show"] != true || row["is_allowed"] != true || row["is_available"] != true || row["first_choice"] != true {
			t.Fatalf("unexpected compat fields: %+v", row)
		}
		rt, _ := row["cnb_runtime"].(map[string]interface{})
		if rt["state"] != "verified" {
			t.Fatalf("expected verified cnb_runtime, got %+v", rt)
		}
	})

	t.Run("architecture-specific default overrides cross-arch union default", func(t *testing.T) {
		rec := httptest.NewRecorder()
		req := httptest.NewRequest("GET", "/v2/cluster/langVersion?build_strategy=cnb&language=golang&architecture=arm64", nil)
		(&ClusterController{}).GetLangVersion(rec, req)
		if rec.Code != http.StatusOK {
			t.Fatalf("status=%d body=%s", rec.Code, rec.Body.String())
		}
		var env struct {
			List []struct {
				Version     string `json:"version"`
				FirstChoice bool   `json:"first_choice"`
				Show        bool   `json:"show"`
				IsAllowed   bool   `json:"is_allowed"`
				IsAvailable bool   `json:"is_available"`
			} `json:"list"`
		}
		if err := json.Unmarshal(rec.Body.Bytes(), &env); err != nil {
			t.Fatal(err)
		}
		if len(env.List) != 2 {
			t.Fatalf("expected 2 golang versions, got %+v", env.List)
		}
		if env.List[0].Version != "1.26" || env.List[0].FirstChoice || env.List[1].Version != "1.27" || !env.List[1].FirstChoice {
			t.Fatalf("arm64 default should be 1.27, got %+v", env.List)
		}
	})

	t.Run("unsupported architecture exposes real supported_architectures without selectable versions", func(t *testing.T) {
		rec := httptest.NewRecorder()
		req := httptest.NewRequest("GET", "/v2/cluster/langVersion?build_strategy=cnb&language=php&architecture=arm64", nil)
		(&ClusterController{}).GetLangVersion(rec, req)
		if rec.Code != http.StatusOK {
			t.Fatalf("status=%d body=%s", rec.Code, rec.Body.String())
		}
		var env struct {
			List []struct {
				Version                string   `json:"version"`
				Show                   bool     `json:"show"`
				IsAllowed              bool     `json:"is_allowed"`
				FirstChoice            bool     `json:"first_choice"`
				IsAvailable            bool     `json:"is_available"`
				SupportedArchitectures []string `json:"supported_architectures"`
			} `json:"list"`
		}
		if err := json.Unmarshal(rec.Body.Bytes(), &env); err != nil {
			t.Fatal(err)
		}
		if len(env.List) == 0 {
			t.Fatal("expected architecture metadata rows for unsupported arch")
		}
		for _, row := range env.List {
			if row.Show || row.IsAllowed || row.FirstChoice {
				t.Fatalf("unsupported arch must not expose selectable/allowed/default versions: %+v", row)
			}
			if !row.IsAvailable || len(row.SupportedArchitectures) != 1 || row.SupportedArchitectures[0] != "amd64" {
				t.Fatalf("expected amd64-only architecture evidence, got %+v", row)
			}
		}
	})

	t.Run("uppercase build_strategy=CNB returns arm64 catalog with aligned cnb_runtime default", func(t *testing.T) {
		rec := httptest.NewRecorder()
		req := httptest.NewRequest("GET", "/v2/cluster/langVersion?build_strategy=CNB&language=golang&architecture=arm64&show=true", nil)
		(&ClusterController{}).GetLangVersion(rec, req)
		if rec.Code != http.StatusOK {
			t.Fatalf("status=%d body=%s", rec.Code, rec.Body.String())
		}
		var env struct {
			List []struct {
				Version     string `json:"version"`
				FirstChoice bool   `json:"first_choice"`
				CNBRuntime  *struct {
					Versions []struct {
						Version string `json:"version"`
						Default bool   `json:"default"`
					} `json:"versions"`
				} `json:"cnb_runtime"`
			} `json:"list"`
		}
		if err := json.Unmarshal(rec.Body.Bytes(), &env); err != nil {
			t.Fatal(err)
		}
		if len(env.List) != 2 || env.List[0].Version != "1.26" || env.List[0].FirstChoice ||
			env.List[1].Version != "1.27" || !env.List[1].FirstChoice {
			t.Fatalf("uppercase CNB strategy should resolve arm64 golang catalog, got %+v", env.List)
		}
		rt := env.List[0].CNBRuntime
		if rt == nil || len(rt.Versions) != 2 ||
			rt.Versions[0].Version != "1.26" || rt.Versions[0].Default ||
			rt.Versions[1].Version != "1.27" || !rt.Versions[1].Default {
			t.Fatalf("embedded cnb_runtime.versions should match arm64 default 1.27, got %+v", rt)
		}
	})

	t.Run("non-empty show filters out non-shown unsupported-arch metadata matching legacy DAO", func(t *testing.T) {
		rec := httptest.NewRecorder()
		req := httptest.NewRequest("GET", "/v2/cluster/langVersion?build_strategy=cnb&language=php&architecture=arm64&show=true", nil)
		(&ClusterController{}).GetLangVersion(rec, req)
		if rec.Code != http.StatusOK {
			t.Fatalf("status=%d body=%s", rec.Code, rec.Body.String())
		}
		var env struct {
			List []interface{} `json:"list"`
		}
		if err := json.Unmarshal(rec.Body.Bytes(), &env); err != nil {
			t.Fatal(err)
		}
		if len(env.List) != 0 {
			t.Fatalf("expected non-empty show to filter out non-shown unsupported-arch metadata, got %+v", env.List)
		}
	})
}

func TestCNBLangVersionWritesRejectedBeforeDatabase(t *testing.T) {
	ctrl := &ClusterController{}
	for _, tc := range []struct {
		name   string
		method string
		body   string
		call   func(http.ResponseWriter, *http.Request)
	}{
		{"create", http.MethodPost, `{"lang":"golang","version":"1.26","build_strategy":"cnb","show":true}`, ctrl.CreateLangVersion},
		{"update", http.MethodPut, `{"lang":"golang","version":"1.26","build_strategy":"cnb","show":false,"is_allowed":false}`, ctrl.UpdateLangVersion},
		{"delete", http.MethodDelete, `{"lang":"golang","version":"1.26","build_strategy":"cnb"}`, ctrl.DeleteLangVersion},
	} {
		t.Run(tc.name, func(t *testing.T) {
			rec := httptest.NewRecorder()
			req := httptest.NewRequest(tc.method, "/v2/cluster/langVersion", strings.NewReader(tc.body))
			req.Header.Set("Content-Type", "application/json")
			tc.call(rec, req)
			if rec.Code != http.StatusBadRequest || !strings.Contains(rec.Body.String(), "read-only") {
				t.Fatalf("expected 400 read-only error without touching DB, got %d %s", rec.Code, rec.Body.String())
			}
		})
	}
}

// capability_id: rainbond.cnb.api-memory-response
func TestAPIInventoryUsesActualVersionArchitectureAndDefault(t *testing.T) {
	selected := &cnbruntime.Selection{Images: cnbruntime.Images{Builder: "example.local/builder:v1@sha256:" + strings.Repeat("a", 64), Run: "example.local/run:v1@sha256:" + strings.Repeat("b", 64)}, Architectures: map[string]map[string][]constants.CNBVersion{"amd64": {"php": {{Version: "8.3", Default: true}, {Version: "8.4"}}}, "arm64": {"php": {{Version: "8.4", Default: true}}}}}
	yes := true
	original := &dbmodel.EnterpriseLanguageVersion{Lang: "php", Version: "8.3", BuildStrategy: "cnb", FirstChoice: true}
	rows := []*languageVersionResponse{{EnterpriseLanguageVersion: original, IsAvailable: &yes}, {EnterpriseLanguageVersion: &dbmodel.EnterpriseLanguageVersion{Lang: "php", Version: "8.4", BuildStrategy: "cnb"}, IsAvailable: &yes}}
	bindAPISelection(rows, selected, "arm64")
	if rows[0].FirstChoice || !rows[1].FirstChoice || !original.FirstChoice {
		t.Fatal("architecture response mutated/lost administrator policy")
	}
	if len(*rows[0].SupportedArchitectures) != 1 || (*rows[0].SupportedArchitectures)[0] != "amd64" {
		t.Fatal("invented PHP architecture support")
	}
	if rows[1].CNBRuntime.State != "verified" || rows[1].CNBRuntime.Images.Builder != selected.Images.Builder {
		t.Fatal("response lost selected image identity")
	}
}
