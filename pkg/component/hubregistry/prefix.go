package hubregistry

import (
	"fmt"
	"net/url"
	"strings"

	"github.com/google/go-containerregistry/pkg/name"
)

// ImagePrefix returns the registry and project used in image names, and whether HTTP was requested.
func ImagePrefix(domain, namespace string) (string, bool, error) {
	insecure := false
	if strings.Contains(domain, "://") {
		u, err := url.Parse(domain)
		if err != nil || u.User != nil || u.RawQuery != "" || u.Fragment != "" || (u.Scheme != "http" && u.Scheme != "https") {
			return "", false, fmt.Errorf("invalid platform image registry")
		}
		domain = u.Host + strings.TrimSuffix(u.Path, "/")
		insecure = u.Scheme == "http"
	}
	prefix := strings.TrimSuffix(domain, "/")
	if namespace != "" {
		prefix += "/" + strings.Trim(namespace, "/")
	}
	if prefix == "" || strings.ContainsAny(prefix, "\r\n\x00@") {
		return "", false, fmt.Errorf("invalid platform image registry")
	}
	if _, err := name.NewRepository(prefix+"/image", name.StrictValidation); err != nil {
		return "", false, fmt.Errorf("invalid platform image registry prefix")
	}
	return prefix, insecure, nil
}
