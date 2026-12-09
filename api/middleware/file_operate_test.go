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

type unreadChunkBody struct{ t *testing.T }

func (b unreadChunkBody) Read([]byte) (int, error) {
	b.t.Fatal("chunk body read before target authorization")
	return 0, nil
}

func TestFileTransferChunkAuthorizesQueryBeforeReadingBody(t *testing.T) {
	req := httptest.NewRequest("POST", "/transfers/aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa/chunk?pod_name=pod&namespace=ns&container_name=app", unreadChunkBody{t})
	req.Header.Set("Content-Type", "multipart/form-data; boundary=test")
	req.Header.Set("X-Rainbond-File-Tenant", "team")
	req.Header.Set("X-Rainbond-File-Service", "component")
	req.Header.Set("X-Rainbond-File-Actor", "actor")
	called := false
	middleware := fileOperationScope(func(service, tenant, pod, namespace, container string) error {
		if pod != "pod" || namespace != "ns" || container != "app" {
			t.Fatal("lost target query")
		}
		return nil
	})
	response := httptest.NewRecorder()
	middleware(http.HandlerFunc(func(http.ResponseWriter, *http.Request) { called = true })).ServeHTTP(response, req)
	if !called || response.Code != 200 {
		t.Fatal("authorized chunk rejected", response.Code)
	}
	req.Header.Del("X-Rainbond-File-Actor")
	called = false
	response = httptest.NewRecorder()
	middleware(http.HandlerFunc(func(http.ResponseWriter, *http.Request) { called = true })).ServeHTTP(response, req)
	if called || response.Code != 403 {
		t.Fatal("missing actor was accepted")
	}
}
