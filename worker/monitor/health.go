package monitor

import (
	"net/http"

	"github.com/goodrain/rainbond/pkg/component/health"
	httputil "github.com/goodrain/rainbond/util/http"
	"github.com/goodrain/rainbond/worker/discover"
)

func registerHealthRoutes(mux *http.ServeMux) {
	workerHealth := func(w http.ResponseWriter, r *http.Request) {
		status := discover.HealthCheckContext(r.Context())
		if status["status"] != "health" {
			httputil.ReturnError(r, w, http.StatusServiceUnavailable, "worker service unavailable")
			return
		}
		httputil.ReturnSuccess(r, w, status)
	}
	mux.HandleFunc("/worker/health", workerHealth)
	mux.HandleFunc("/worker/healthz", health.Liveness)
	mux.HandleFunc("/worker/readyz", health.WithDatabase(workerHealth))
}
