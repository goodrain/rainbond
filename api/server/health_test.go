package server

import (
	"net/http"
	"net/http/httptest"
	"testing"

	"github.com/goodrain/rainbond/db"
)

// capability_id: rainbond.platform.database-readiness
func TestAPIHealthRoutesSeparateProcessAndDatabase(t *testing.T) {
	previous := db.GetManager()
	db.SetTestManager(nil)
	t.Cleanup(func() { db.SetTestManager(previous) })
	for path, expected := range map[string]int{"/healthz": http.StatusOK, "/readyz": http.StatusServiceUnavailable} {
		response := httptest.NewRecorder()
		healthRouter().ServeHTTP(response, httptest.NewRequest(http.MethodGet, path, nil))
		if response.Code != expected {
			t.Errorf("%s returned %d, want %d", path, response.Code, expected)
		}
	}
}
