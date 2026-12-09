package websocket

import (
	"crypto/tls"
	"crypto/x509"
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

// capability_id: rainbond.file-operate.verified-client-identity
func TestFileOperateRoutesAuthenticateVerifiedClientsBeforeScope(t *testing.T) {
	cert := &x509.Certificate{Raw: []byte("file-client-fixture")}
	other := &x509.Certificate{Raw: []byte("other-client-fixture")}
	verified := &tls.ConnectionState{PeerCertificates: []*x509.Certificate{cert}, VerifiedChains: [][]*x509.Certificate{{cert}}}
	for _, tc := range []struct {
		name          string
		configured    bool
		authenticated bool
		state         *tls.ConnectionState
		want          int
	}{
		{name: "anonymous", want: http.StatusUnauthorized},
		{name: "unverified client", state: &tls.ConnectionState{PeerCertificates: []*x509.Certificate{cert}}, want: http.StatusUnauthorized},
		{name: "mismatched chain", state: &tls.ConnectionState{PeerCertificates: []*x509.Certificate{other}, VerifiedChains: verified.VerifiedChains}, want: http.StatusUnauthorized},
		{name: "verified client", state: verified, want: http.StatusForbidden},
		{name: "configured token remains required", configured: true, state: verified, want: http.StatusUnauthorized},
		{name: "configured token", configured: true, authenticated: true, want: http.StatusForbidden},
	} {
		t.Run(tc.name, func(t *testing.T) {
			t.Setenv("TOKEN", "")
			if tc.configured {
				t.Setenv("TOKEN", t.Name())
			}
			req := httptest.NewRequest(http.MethodGet, "/list", nil)
			req.TLS = tc.state
			req.Header.Set("X-Forwarded-Client-Cert", "untrusted-claim")
			if tc.authenticated {
				req.Header.Set("Authorization", "Token "+t.Name())
			}
			response := httptest.NewRecorder()
			FileOperateRoutes().ServeHTTP(response, req)
			if response.Code != tc.want {
				t.Fatalf("status=%d, want %d", response.Code, tc.want)
			}
		})
	}
}
