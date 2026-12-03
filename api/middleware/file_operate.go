package middleware

import (
	"net/http"

	"github.com/goodrain/rainbond/api/handler"
	"github.com/goodrain/rainbond/pkg/filemanager"
	httputil "github.com/goodrain/rainbond/util/http"
)

// FileOperationScope requires the component scope supplied by the authenticated
// Console proxy. It must run after FullToken, before parsing uploaded files.
func FileOperationScope(next http.Handler) http.Handler {
	return fileOperationScope(func(serviceID, tenantID, podName, namespace, containerName string) error {
		return handler.GetServiceManager().ValidateFileTarget(serviceID, tenantID, podName, namespace, containerName)
	})(next)
}

func fileOperationScope(validate func(string, string, string, string, string) error) func(http.Handler) http.Handler {
	return func(next http.Handler) http.Handler {
		return http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
			w.Header().Set("Cache-Control", "no-store")
			r.Body = http.MaxBytesReader(w, r.Body, filemanager.MaxTransferBytes+(16<<20))
			tenantID := r.Header.Get("X-Rainbond-File-Tenant")
			serviceID := r.Header.Get("X-Rainbond-File-Service")
			if tenantID == "" || serviceID == "" {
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
