package middleware

import (
	"net/http"

	"github.com/goodrain/rainbond/api/util"
)

// FullTokenOrVerifiedClientCertificate authenticates the read-only plugin bridge
// through the configured Region token or a client chain verified by native TLS.
// Peer certificate presence and forwarded request headers are not proof.
func FullTokenOrVerifiedClientCertificate(next http.Handler) http.Handler {
	return http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if matchesConfiguredToken(r.Header.Get("Authorization")) || r.TLS != nil && len(r.TLS.VerifiedChains) > 0 {
			next.ServeHTTP(w, r)
			return
		}
		util.CloseRequest(r)
		w.WriteHeader(http.StatusUnauthorized)
	})
}
