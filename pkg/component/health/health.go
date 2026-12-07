// Package health provides dependency-free liveness and bounded database readiness checks.
package health

import (
	"context"
	"net/http"
	"time"

	"github.com/goodrain/rainbond/db"
)

// Liveness reports that the HTTP process is running without checking dependencies.
func Liveness(w http.ResponseWriter, _ *http.Request) {
	w.Header().Set("Cache-Control", "no-store")
	w.WriteHeader(http.StatusOK)
	w.Write([]byte("ok"))
}

// Readiness verifies the database before admitting traffic.
func Readiness(w http.ResponseWriter, r *http.Request) {
	WithDatabase(Liveness)(w, r)
}

// WithDatabase preserves a component's existing dependency checks after a bounded database ping.
func WithDatabase(next http.HandlerFunc) http.HandlerFunc {
	return func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Cache-Control", "no-store")
		manager := db.GetManager()
		if manager == nil || manager.DB() == nil {
			http.Error(w, "not ready", http.StatusServiceUnavailable)
			return
		}
		ctx, cancel := context.WithTimeout(r.Context(), 2*time.Second)
		err := manager.DB().DB().PingContext(ctx)
		cancel()
		if err != nil {
			http.Error(w, "not ready", http.StatusServiceUnavailable)
			return
		}
		next(w, r)
	}
}
