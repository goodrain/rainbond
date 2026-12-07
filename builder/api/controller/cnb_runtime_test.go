package controller

import (
	"encoding/json"
	"github.com/goodrain/rainbond/util/cnbruntime"
	"net/http/httptest"
	"testing"
)

// capability_id: rainbond.cnb-runtime.default-consistency
func TestCNBRuntimeEndpointUsesFinalChaosConfiguration(t *testing.T) {
	t.Setenv("CNB_BUILDER_IMAGE", "custom.example/override:mutable")
	w := httptest.NewRecorder()
	GetCNBRuntime(w, httptest.NewRequest("GET", "/v2/builder/cnb-runtime", nil))
	var result struct {
		Bean cnbruntime.Capabilities `json:"bean"`
	}
	if w.Code != 200 || json.Unmarshal(w.Body.Bytes(), &result) != nil || len(result.Bean.Languages) != 6 {
		t.Fatalf("bad response: %s", w.Body.String())
	}
	for key, lang := range result.Bean.Languages {
		if lang.State != "unknown" || lang.Identity != "" {
			t.Fatalf("%s custom configuration was attributed to official catalog: %+v", key, lang)
		}
	}
}
