package server

import (
	"github.com/go-chi/chi"
	"github.com/goodrain/rainbond/pkg/component/health"
)

func healthRouter() *chi.Mux {
	router := chi.NewRouter()
	router.Get("/healthz", health.Liveness)
	router.Get("/readyz", health.Readiness)
	return router
}
