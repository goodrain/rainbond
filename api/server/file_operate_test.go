package server

import (
	"crypto/tls"
	"crypto/x509"
	"net/http"
	"net/http/httptest"
	"testing"
)

// capability_id: rainbond.file-operate.api-listener
func TestAPIRouterServesAuthenticatedFileOperations(t *testing.T) {
	t.Setenv("TOKEN", "")
	cert := &x509.Certificate{Raw: []byte("file-client-fixture")}
	verified := &tls.ConnectionState{PeerCertificates: []*x509.Certificate{cert}, VerifiedChains: [][]*x509.Certificate{{cert}}}
	fallback := http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		t.Error("file request reached the ordinary API router")
		w.WriteHeader(http.StatusNotFound)
	})
	router := apiRouter(fallback)
	for _, method := range []string{http.MethodGet, http.MethodHead, http.MethodPost} {
		path := "/v2/file-operate/list"
		if method == http.MethodHead {
			path = "/v2/file-operate/transfers/aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa/content"
		}
		if method == http.MethodPost {
			path = "/v2/file-operate/transfers/uploads"
		}
		req := httptest.NewRequest(method, path, nil)
		req.TLS = verified
		response := httptest.NewRecorder()
		router.ServeHTTP(response, req)
		if response.Code != http.StatusForbidden {
			t.Fatalf("%s %s: expected component scope rejection after mTLS, got %d", method, path, response.Code)
		}
	}
	req := httptest.NewRequest(http.MethodGet, "/v2/file-operate/list", nil)
	response := httptest.NewRecorder()
	router.ServeHTTP(response, req)
	if response.Code != http.StatusUnauthorized {
		t.Fatalf("plaintext file request status=%d", response.Code)
	}
}

func TestAPIRouterPreservesOrdinaryRoutes(t *testing.T) {
	router := apiRouter(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.URL.Path != "/v2/health" {
			t.Errorf("unexpected path %s", r.URL.Path)
		}
		w.WriteHeader(http.StatusNoContent)
	}))
	response := httptest.NewRecorder()
	router.ServeHTTP(response, httptest.NewRequest(http.MethodGet, "/v2/health", nil))
	if response.Code != http.StatusNoContent {
		t.Fatalf("status=%d", response.Code)
	}
}
