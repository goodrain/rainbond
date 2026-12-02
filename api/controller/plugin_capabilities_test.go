package controller

import (
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"testing"

	"github.com/goodrain/rainbond/pkg/recoveryguard"
)

// capability_id: rainbond.plugins.object-admission-capabilities
func TestPluginCapabilitiesControllerReturnsGenericBean(t *testing.T) {
	for _, available := range []bool{false, true} {
		c := &PluginCapabilitiesController{capabilities: func() recoveryguard.BridgeCapabilities {
			return recoveryguard.BridgeCapabilities{ObjectAdmissionContract: 1, ReadOnlyBridge: true, Available: available}
		}}
		recorder := httptest.NewRecorder()
		c.GetCapabilities(recorder, httptest.NewRequest(http.MethodGet, "/v2/platform/plugins/capabilities", nil))
		if recorder.Code != http.StatusOK {
			t.Fatal("capability endpoint unavailable")
		}
		var response struct {
			Bean recoveryguard.BridgeCapabilities `json:"bean"`
		}
		if err := json.Unmarshal(recorder.Body.Bytes(), &response); err != nil {
			t.Fatal(err)
		}
		if response.Bean.ObjectAdmissionContract != 1 || !response.Bean.ReadOnlyBridge || response.Bean.Available != available {
			t.Fatal("capability bean mismatch")
		}
	}
}
