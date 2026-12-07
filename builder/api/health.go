package api

import (
	"github.com/go-chi/chi"
	"github.com/goodrain/rainbond/builder/api/controller"
	"github.com/goodrain/rainbond/pkg/component/health"
)

// RecoveryServer adds dependency-specific probes to the existing builder API.
func RecoveryServer() *chi.Mux {
	router := APIServer()
	router.Get("/v2/builder/healthz", health.Liveness)
	router.Get("/v2/builder/readyz", health.WithDatabase(controller.CheckHealth))
	return router
}
