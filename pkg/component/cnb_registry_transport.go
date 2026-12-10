package component

import (
	"context"
	"crypto/tls"
	"crypto/x509"
	"fmt"
	"net/http"

	apierrors "k8s.io/apimachinery/pkg/api/errors"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/client-go/kubernetes"
)

// cnbRegistryHTTPTransport reuses the existing platform hub public certificate.
// Trust is restricted to the selected target registry; upstream sources continue
// to use normal system trust. No TLS private key is read or projected.
func cnbRegistryHTTPTransport(ctx context.Context, kube kubernetes.Interface, namespace, registry string, base *http.Transport) (http.RoundTripper, error) {
	secret, err := kube.CoreV1().Secrets(namespace).Get(ctx, "hub-image-repository", metav1.GetOptions{})
	if apierrors.IsNotFound(err) {
		return base, nil
	}
	if err != nil {
		return nil, fmt.Errorf("platform registry public certificate is unavailable")
	}
	certificate := secret.Data["cert"]
	if len(certificate) == 0 {
		certificate = secret.Data["tls.crt"]
	}
	if len(certificate) == 0 {
		return base, nil
	}
	target := base.Clone()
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
	return &cnbTargetRegistryTransport{registry: registry, base: base, target: target}, nil
}

type cnbTargetRegistryTransport struct {
	registry string
	base     http.RoundTripper
	target   http.RoundTripper
}

func (t *cnbTargetRegistryTransport) RoundTrip(request *http.Request) (*http.Response, error) {
	if request.URL.Host == t.registry {
		return t.target.RoundTrip(request)
	}
	return t.base.RoundTrip(request)
}
