package controller

import (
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
