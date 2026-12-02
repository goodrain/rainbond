package api

import (
	"net/http"
	"net/http/httptest"
	"testing"

	"github.com/goodrain/rainbond/db"
)

// capability_id: rainbond.platform.database-readiness
func TestBuilderHealthRoutesSeparateProcessAndDatabase(t *testing.T) {
	previous := db.GetManager()
	db.SetTestManager(nil)
	t.Cleanup(func() { db.SetTestManager(previous) })
	for path, expected := range map[string]int{"/v2/builder/healthz": http.StatusOK, "/v2/builder/readyz": http.StatusServiceUnavailable} {
		response := httptest.NewRecorder()
		RecoveryServer().ServeHTTP(response, httptest.NewRequest(http.MethodGet, path, nil))
		if response.Code != expected {
			t.Errorf("%s returned %d, want %d", path, response.Code, expected)
		}
	}
}
