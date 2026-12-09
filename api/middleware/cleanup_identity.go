package middleware

import "net/http"

// CleanupIdentity requires the same verified platform identity as file operations.
func CleanupIdentity(next http.Handler) http.Handler {
	return PlatformIdentity(next)
}
