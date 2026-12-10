package controller

import (
	"net/http"

	"github.com/goodrain/rainbond/builder/build/cnb"
	httputil "github.com/goodrain/rainbond/util/http"
)

// GetCNBRuntime exposes this chaos process's configured release capability.
func GetCNBRuntime(w http.ResponseWriter, r *http.Request) {
	capabilities := cnb.RuntimeCapabilities()
	bootstrap, err := cnb.CaptureBootstrap()
	if err != nil {
		httputil.ReturnError(r, w, http.StatusServiceUnavailable, "current CNB environment is unavailable")
		return
	}
	capabilities.Bootstrap = bootstrap
	httputil.ReturnSuccess(r, w, capabilities)
}
