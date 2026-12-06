package controller

import (
	"net/http"

	"github.com/goodrain/rainbond/builder/build/cnb"
	httputil "github.com/goodrain/rainbond/util/http"
)

// GetCNBRuntime exposes this chaos process's configured release capability.
func GetCNBRuntime(w http.ResponseWriter, r *http.Request) {
	httputil.ReturnSuccess(r, w, cnb.RuntimeCapabilities())
}
