package version2

import (
	"crypto/rand"
	"encoding/hex"
	"net/http"
	"net/http/httptest"
	"testing"
)

// capability_id: rainbond.plugins.object-admission-capabilities
func TestPluginCapabilityRouteRequiresConfiguredRegionAuthentication(t *testing.T) {
	value := make([]byte, 32)
	if _, err := rand.Read(value); err != nil {
		t.Fatal("fixture generation failed")
	}
	token := hex.EncodeToString(value)
	for _, configured := range []bool{false, true} {
		if configured {
			t.Setenv("TOKEN", token)
		} else {
			t.Setenv("TOKEN", "")
		}
		router := (&V2{}).platformPluginsRouter()
		for _, authenticated := range []bool{false, true} {
			request := httptest.NewRequest(http.MethodGet, "/plugins/capabilities", nil)
			if authenticated {
				request.Header.Set("Authorization", "Token "+token)
			}
			response := httptest.NewRecorder()
			router.ServeHTTP(response, request)
			want := http.StatusUnauthorized
			if configured && authenticated {
				want = http.StatusOK
			}
			if response.Code != want {
				t.Fatalf("configured=%t authenticated=%t status=%d", configured, authenticated, response.Code)
			}
		}
	}
}
