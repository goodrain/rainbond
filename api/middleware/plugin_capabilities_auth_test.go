package middleware

import (
	"crypto/rand"
	"crypto/tls"
	"crypto/x509"
	"encoding/hex"
	"net/http"
	"net/http/httptest"
	"testing"
)

// capability_id: rainbond.plugin-capabilities.verified-client-auth
func TestPluginCapabilitiesAcceptOnlyConfiguredTokenOrVerifiedTLSClient(t *testing.T) {
	key := make([]byte, 32)
	if _, err := rand.Read(key); err != nil {
		t.Fatal(err)
	}
	credential := hex.EncodeToString(key)
	cases := []struct {
		name       string
		configured string
		header     string
		state      *tls.ConnectionState
		want       int
	}{
		{name: "verified client with empty token", state: &tls.ConnectionState{VerifiedChains: [][]*x509.Certificate{{{}}}}, want: http.StatusNoContent},
		{name: "unverified peer certificate", state: &tls.ConnectionState{PeerCertificates: []*x509.Certificate{{}}}, want: http.StatusUnauthorized},
		{name: "empty token and no tls", want: http.StatusUnauthorized},
		{name: "configured token", configured: credential, header: "Token " + credential, want: http.StatusNoContent},
		{name: "wrong token", configured: credential, header: "Token invalid", want: http.StatusUnauthorized},
		{name: "tls without verified chain", state: &tls.ConnectionState{}, want: http.StatusUnauthorized},
	}
	for _, test := range cases {
		t.Run(test.name, func(t *testing.T) {
			t.Setenv("TOKEN", test.configured)
			request := httptest.NewRequest(http.MethodGet, "/v2/platform/plugins/capabilities", nil)
			request.TLS = test.state
			request.Header.Set("Authorization", test.header)
			response := httptest.NewRecorder()
			FullTokenOrVerifiedClientCertificate(http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) { w.WriteHeader(http.StatusNoContent) })).ServeHTTP(response, request)
			if response.Code != test.want {
				t.Fatalf("unexpected auth result: got %d want %d", response.Code, test.want)
			}
		})
	}
}
