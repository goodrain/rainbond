package middleware

import (
	"net/http"
	"strings"

	"github.com/goodrain/rainbond/api/handler"
	"github.com/goodrain/rainbond/pkg/filemanager"
	httputil "github.com/goodrain/rainbond/util/http"
)

// FileOperationScope requires the component scope supplied by the authenticated
// Console proxy. It must run after PlatformIdentity, before parsing uploaded files.
func FileOperationScope(next http.Handler) http.Handler {
	return fileOperationScope(func(serviceID, tenantID, podName, namespace, containerName string) error {
		return handler.GetServiceManager().ValidateFileTarget(serviceID, tenantID, podName, namespace, containerName)
	})(next)
}

func fileOperationScope(validate func(string, string, string, string, string) error) func(http.Handler) http.Handler {
	return func(next http.Handler) http.Handler {
		return http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
			w.Header().Set("Cache-Control", "no-store")
			limit := filemanager.MaxTransferBytes + (16 << 20)
			if strings.Contains(r.URL.Path, "/transfers/") {
				limit = 10 << 20
			}
			r.Body = http.MaxBytesReader(w, r.Body, limit)
			// Chunk metadata is in the query; authorize before reading its bounded body.
			if strings.HasSuffix(r.URL.Path, "/chunk") && strings.Contains(r.URL.Path, "/transfers/") {
				r.Form = r.URL.Query()
			}
			tenantID := r.Header.Get("X-Rainbond-File-Tenant")
			serviceID := r.Header.Get("X-Rainbond-File-Service")
			if tenantID == "" || serviceID == "" || (strings.Contains(r.URL.Path, "/transfers/") && r.Header.Get("X-Rainbond-File-Actor") == "") {
				httputil.ReturnError(r, w, http.StatusForbidden, "file target is not authorized")
				return
			}
			podName, namespace, containerName := r.FormValue("pod_name"), r.FormValue("namespace"), r.FormValue("container_name")
			if r.MultipartForm != nil {
				defer r.MultipartForm.RemoveAll()
			}
			if err := validate(serviceID, tenantID, podName, namespace, containerName); err != nil {
				httputil.ReturnError(r, w, http.StatusForbidden, "file target is not authorized")
				return
			}
			next.ServeHTTP(w, r)
		})
	}
}
