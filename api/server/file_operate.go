package server

import (
	"net/http"

	"github.com/go-chi/chi"
	"github.com/goodrain/rainbond/api/api_routers/websocket"
)

// apiRouter exposes file operations on the API listener used by mutual TLS
// deployments. Their handlers enforce operation-specific timeouts, so file
// transfers must not inherit the ordinary API router's five-second deadline.
func apiRouter(ordinary http.Handler) http.Handler {
	router := chi.NewRouter()
	router.Mount("/v2/file-operate", websocket.FileOperateRoutes())
	router.Mount("/", ordinary)
	return router
}
