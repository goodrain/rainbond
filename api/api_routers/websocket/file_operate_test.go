package websocket

import (
	"net/http"
	"net/http/httptest"
	"testing"
)

// capability_id: rainbond.file-operate.authentication
func TestFileOperateRoutesRejectAnonymousRequests(t *testing.T) {
	for _, configured := range []string{"", t.Name()} {
		t.Setenv("TOKEN", configured)
		for _, request := range []struct{ method, path string }{{"GET", "/download/file.txt"}, {"GET", "/list"}, {"POST", "/archive"}, {"POST", "/delete"}, {"POST", "/upload"}, {"POST", "/mkdir"}, {"OPTIONS", "/upload"}, {"POST", "/transfers/uploads"}, {"POST", "/transfers/downloads"},
			{"GET", "/transfers/aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"}, {"GET", "/transfers/aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa/content"},
			{"HEAD", "/transfers/aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa/content"}, {"POST", "/transfers/aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa/chunk"},
			{"POST", "/transfers/aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa/complete"}, {"POST", "/transfers/aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa/cancel"}} {
			t.Run(configured+request.method+request.path, func(t *testing.T) {
				req := httptest.NewRequest(request.method, request.path, nil)
				req.Header.Set("Origin", "https://untrusted.example")
				response := httptest.NewRecorder()
				FileOperateRoutes().ServeHTTP(response, req)
				if response.Code != http.StatusUnauthorized {
					t.Fatalf("expected 401 before any cluster access, got %d", response.Code)
				}
				if response.Header().Get("Access-Control-Allow-Origin") != "" {
					t.Fatal("file API must not reflect an untrusted origin")
				}
			})
		}
	}
}

func TestFileOperateRoutesRequireTrustedScopeAfterAuthentication(t *testing.T) {
	t.Setenv("TOKEN", t.Name())
	req := httptest.NewRequest(http.MethodPost, "/upload", nil)
	req.Header.Set("Authorization", "Token "+t.Name())
	response := httptest.NewRecorder()
	FileOperateRoutes().ServeHTTP(response, req)
	if response.Code != http.StatusForbidden {
		t.Fatalf("expected 403 without component scope, got %d", response.Code)
	}
}
