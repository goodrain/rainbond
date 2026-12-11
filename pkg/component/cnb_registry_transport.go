package component

import (
	"context"
	"crypto/tls"
	"crypto/x509"
	"fmt"
	"net"
	"net/http"
	"net/url"
	"strings"

	apierrors "k8s.io/apimachinery/pkg/api/errors"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/client-go/kubernetes"
)

// cnbRegistryHTTPTransport reuses the existing platform hub public certificate.
// Trust is restricted to the selected target registry; upstream sources continue
// to use normal system trust. No TLS private key is read or projected.
func cnbRegistryHTTPTransport(ctx context.Context, kube kubernetes.Interface, namespace, registry string, base *http.Transport) (http.RoundTripper, error) {
	return cnbRegistryHTTPTransportWithHub(ctx, kube, namespace, registry, "", base)
}

// cnbRegistryHTTPTransportWithHub routes default goodrain.me requests to the
// in-cluster rbd-hub Service (mirroring pkg/component/hubregistry) while
// preserving logical goodrain.me image references for kubelet and build Pods.
func cnbRegistryHTTPTransportWithHub(ctx context.Context, kube kubernetes.Interface, namespace, registry, rbdHub string, base *http.Transport) (http.RoundTripper, error) {
	rewriteURL, err := resolveInClusterHubURL(registry, rbdHub)
	if err != nil {
		return nil, err
	}
	target := base.Clone()
	hasCustomTLS := false
	secret, err := kube.CoreV1().Secrets(namespace).Get(ctx, "hub-image-repository", metav1.GetOptions{})
	if err != nil && !apierrors.IsNotFound(err) {
		return nil, fmt.Errorf("platform registry public certificate is unavailable")
	}
	if err == nil {
		certificate := secret.Data["cert"]
		if len(certificate) == 0 {
			certificate = secret.Data["tls.crt"]
		}
		if len(certificate) > 0 {
			target.TLSClientConfig = &tls.Config{MinVersion: tls.VersionTLS12}
			if base.TLSClientConfig != nil {
				target.TLSClientConfig = base.TLSClientConfig.Clone()
			}
			var roots *x509.CertPool
			if target.TLSClientConfig.RootCAs != nil {
				roots = target.TLSClientConfig.RootCAs.Clone()
			} else {
				roots, err = x509.SystemCertPool()
				if err != nil {
					roots = x509.NewCertPool()
				}
			}
			if !roots.AppendCertsFromPEM(certificate) {
				return nil, fmt.Errorf("platform registry public certificate is invalid")
			}
			target.TLSClientConfig.RootCAs = roots
			hasCustomTLS = true
		}
	}
	if !hasCustomTLS && rewriteURL == nil {
		return base, nil
	}
	return &cnbTargetRegistryTransport{
		registry:   registry,
		rewriteURL: rewriteURL,
		base:       base,
		target:     target,
	}, nil
}

func resolveInClusterHubURL(registry, rbdHub string) (*url.URL, error) {
	host := strings.TrimSpace(registry)
	if h, _, err := net.SplitHostPort(host); err == nil {
		host = h
	}
	if !strings.EqualFold(host, "goodrain.me") {
		return nil, nil
	}
	raw := strings.TrimSpace(rbdHub)
	if raw == "" {
		return nil, nil
	}
	if !strings.Contains(raw, "://") {
		raw = "http://" + raw
	}
	parsed, err := url.Parse(raw)
	if err != nil || parsed.Host == "" || (parsed.Scheme != "http" && parsed.Scheme != "https") {
		return nil, fmt.Errorf("invalid in-cluster hub api address")
	}
	return parsed, nil
}

type cnbTargetRegistryTransport struct {
	registry   string
	rewriteURL *url.URL
	base       http.RoundTripper
	target     http.RoundTripper
}

func (t *cnbTargetRegistryTransport) RoundTrip(request *http.Request) (*http.Response, error) {
	if request.URL.Host == t.registry {
		if t.rewriteURL == nil {
			return t.target.RoundTrip(request)
		}
		origScheme := request.URL.Scheme
		if origScheme == "" {
			origScheme = "https"
		}
		cloned := request.Clone(request.Context())
		cloned.URL.Scheme = t.rewriteURL.Scheme
		cloned.URL.Host = t.rewriteURL.Host
		cloned.Host = t.rewriteURL.Host
		resp, err := t.target.RoundTrip(cloned)
		if err != nil || resp == nil {
			return resp, err
		}
		// Restore the original logical request so relative Location headers
		// (e.g. /v2/<repo>/blobs/uploads/<uuid>) resolve against https://goodrain.me
		// and go-containerregistry's basicTransport keeps sending Basic Auth.
		resp.Request = request
		if loc := resp.Header.Get("Location"); loc != "" {
			if locURL, parseErr := url.Parse(loc); parseErr == nil && locURL.Host == t.rewriteURL.Host {
				locURL.Scheme = origScheme
				locURL.Host = t.registry
				resp.Header.Set("Location", locURL.String())
			}
		}
		return resp, nil
	}
	if t.rewriteURL != nil && request.URL.Host == t.rewriteURL.Host {
		return t.target.RoundTrip(request)
	}
	return t.base.RoundTrip(request)
}
