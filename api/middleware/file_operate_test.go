package middleware

import (
	"errors"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"
)

// capability_id: rainbond.file-operate.trusted-component-scope
func TestFileOperationScope(t *testing.T) {
	for _, scenario := range []string{"allowed", "missing tenant", "missing component", "foreign target"} {
		t.Run(scenario, func(t *testing.T) {
			req := httptest.NewRequest(http.MethodPost, "/upload", strings.NewReader("namespace=ns&pod_name=pod&container_name=app"))
			req.Header.Set("Content-Type", "application/x-www-form-urlencoded")
			req.Header.Set("X-Rainbond-File-Tenant", "team")
			req.Header.Set("X-Rainbond-File-Service", "component")
			if scenario == "missing tenant" {
				req.Header.Del("X-Rainbond-File-Tenant")
			}
			if scenario == "missing component" {
				req.Header.Del("X-Rainbond-File-Service")
			}
			called := false
			validate := func(serviceID, tenantID, podName, namespace, containerName string) error {
				if serviceID != "component" || tenantID != "team" || podName != "pod" || namespace != "ns" || containerName != "app" {
					t.Fatal("untrusted or incomplete scope reached validator")
				}
				if scenario == "foreign target" {
					return errors.New("forbidden")
				}
				return nil
			}
			next := http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) { called = true })
			response := httptest.NewRecorder()
			fileOperationScope(validate)(next).ServeHTTP(response, req)
			if scenario == "allowed" {
				if !called || response.Code != http.StatusOK {
					t.Fatal("authorized request was blocked")
				}
			} else if called || response.Code != http.StatusForbidden {
				t.Fatalf("unauthorized request reached handler: called=%v status=%d", called, response.Code)
			}
		})
	}
}
