package component

import (
	"context"
	"encoding/pem"
	"io"
	"net/http"
	"net/http/httptest"
	"net/url"
	"testing"
	"time"

	"github.com/goodrain/rainbond/pkg/component/hubregistry"
	"github.com/google/go-containerregistry/pkg/authn"
	"github.com/google/go-containerregistry/pkg/name"
	"github.com/google/go-containerregistry/pkg/registry"
	"github.com/google/go-containerregistry/pkg/v1/random"
	"github.com/google/go-containerregistry/pkg/v1/remote"
	corev1 "k8s.io/api/core/v1"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/client-go/kubernetes/fake"
)

// capability_id: rainbond.cnb.api-registry-configuration
func TestCNBRegistryPrefixRetainsExistingConfiguration(t *testing.T) {
	for _, tc := range []struct {
		domain, namespace, want string
		insecure                bool
	}{
		{"registry.example:5000", "customer/nested", "registry.example:5000/customer/nested", false},
		{"http://registry.example:5000/base/", "customer", "registry.example:5000/base/customer", true},
		{"https://registry.example:9443", "", "registry.example:9443", false},
	} {
		prefix, insecure, err := hubregistry.ImagePrefix(tc.domain, tc.namespace)
		if err != nil || prefix != tc.want || insecure != tc.insecure {
			t.Fatalf("registry prefix %q %q: %q %v %v", tc.domain, tc.namespace, prefix, insecure, err)
		}
	}
	for _, domain := range []string{"", "https://user:fixture@registry.example", "https://registry.example?query=yes", "https://registry.example#fragment", "file:///registry", "registry.example\n"} {
		if _, _, err := hubregistry.ImagePrefix(domain, ""); err == nil {
			t.Fatalf("invalid registry accepted: %q", domain)
		}
	}
}

func TestCNBRegistryAuthenticationUsesNormalizedRegistry(t *testing.T) {
	selected := authn.FromConfig(authn.AuthConfig{Username: "fixture"})
	keys := &cnbRegistryKeychain{registry: "docker.io", auth: selected}
	resource, err := name.NewRepository("docker.io/customer/image", name.StrictValidation)
	if err != nil {
		t.Fatal(err)
	}
	actual, err := keys.Resolve(resource)
	if err != nil || actual != selected {
		t.Fatalf("normalized registry did not select configured credentials: %v", err)
	}
}

func TestCNBRegistryPublicCertificateTrustIsTargetOnly(t *testing.T) {
	handler := http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) { w.WriteHeader(http.StatusOK) })
	target, source := httptest.NewTLSServer(handler), httptest.NewTLSServer(handler)
	defer target.Close()
	defer source.Close()
	targetURL, _ := url.Parse(target.URL)
	cert := pem.EncodeToMemory(&pem.Block{Type: "CERTIFICATE", Bytes: target.Certificate().Raw})
	kube := fake.NewSimpleClientset(&corev1.Secret{ObjectMeta: metav1.ObjectMeta{Name: "hub-image-repository", Namespace: "fixture"}, Data: map[string][]byte{"cert": cert}})
	base := http.DefaultTransport.(*http.Transport).Clone()
	transport, err := cnbRegistryHTTPTransport(context.Background(), kube, "fixture", targetURL.Host, base)
	if err != nil {
		t.Fatal(err)
	}
	client := &http.Client{Transport: transport, Timeout: time.Second}
	response, err := client.Get(target.URL)
	if err != nil {
		t.Fatalf("existing hub public certificate was not trusted: %v", err)
	}
	io.Copy(io.Discard, response.Body)
	response.Body.Close()
	if _, err := client.Get(source.URL); err == nil {
		t.Fatal("trust for target registry disabled source TLS validation")
	}
	if base.TLSClientConfig != nil && base.TLSClientConfig.InsecureSkipVerify {
		t.Fatal("base source TLS verification disabled")
	}
}

func TestCNBRegistryCertificateMissingAndMalformed(t *testing.T) {
	base := http.DefaultTransport.(*http.Transport).Clone()
	if _, err := cnbRegistryHTTPTransport(context.Background(), fake.NewSimpleClientset(), "fixture", "registry.example", base); err != nil {
		t.Fatal(err)
	}
	kube := fake.NewSimpleClientset(&corev1.Secret{ObjectMeta: metav1.ObjectMeta{Name: "hub-image-repository", Namespace: "fixture"}, Data: map[string][]byte{"tls.crt": []byte("invalid certificate fixture")}})
	if _, err := cnbRegistryHTTPTransport(context.Background(), kube, "fixture", "registry.example", base); err == nil {
		t.Fatal("malformed public certificate accepted")
	}
}

func TestCNBRegistryRoutesDefaultGoodrainMeToInClusterHub(t *testing.T) {
	var gotAuth string
	var gotPath string
	hub := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		gotAuth = r.Header.Get("Authorization")
		gotPath = r.URL.Path
		w.Header().Set("Location", "http://"+r.Host+"/v2/ubuntu-noble-builder/blobs/uploads/abc?state=1")
		w.WriteHeader(http.StatusAccepted)
	}))
	defer hub.Close()

	base := http.DefaultTransport.(*http.Transport).Clone()
	transport, err := cnbRegistryHTTPTransportWithHub(context.Background(), fake.NewSimpleClientset(), "fixture", "goodrain.me", hub.URL, base)
	if err != nil {
		t.Fatalf("unexpected error: %v", err)
	}
	req, _ := http.NewRequest(http.MethodPost, "https://goodrain.me/v2/ubuntu-noble-builder/blobs/uploads/", nil)
	req.Header.Set("Authorization", "Basic dGVzdDp0ZXN0")
	resp, err := transport.RoundTrip(req)
	if err != nil {
		t.Fatalf("expected goodrain.me request to route to in-cluster hub %s, got %v", hub.URL, err)
	}
	io.Copy(io.Discard, resp.Body)
	resp.Body.Close()

	if resp.StatusCode != http.StatusAccepted {
		t.Fatalf("expected HTTP 202, got %d", resp.StatusCode)
	}
	if gotPath != "/v2/ubuntu-noble-builder/blobs/uploads/" || gotAuth != "Basic dGVzdDp0ZXN0" {
		t.Fatalf("unexpected forwarded request: path=%q auth=%q", gotPath, gotAuth)
	}
	if gotLoc := resp.Header.Get("Location"); gotLoc != "https://goodrain.me/v2/ubuntu-noble-builder/blobs/uploads/abc?state=1" {
		t.Fatalf("expected Location rewritten back to https://goodrain.me, got %q", gotLoc)
	}
	if resp.Request == nil || resp.Request.URL.Host != "goodrain.me" {
		t.Fatalf("expected resp.Request.URL.Host=goodrain.me for relative Location resolution, got %v", resp.Request)
	}

	// Non-default external registry must never be rewritten to rbd-hub.
	if rewrite, err := resolveInClusterHubURL("harbor.corp.local:5000", hub.URL); err != nil || rewrite != nil {
		t.Fatalf("external registry should not rewrite to rbd-hub: rewrite=%v err=%v", rewrite, err)
	}
	// goodrain.me with explicit port must also route to in-cluster hub.
	if rewrite, err := resolveInClusterHubURL("goodrain.me:9443", "rbd-hub:5000"); err != nil || rewrite == nil || rewrite.Scheme != "http" || rewrite.Host != "rbd-hub:5000" {
		t.Fatalf("expected goodrain.me:9443 to rewrite to http://rbd-hub:5000, got rewrite=%v err=%v", rewrite, err)
	}
}

func TestCNBRegistryWriteAndReadThroughGoodrainMeWithBasicAuth(t *testing.T) {
	inner := registry.New()
	authHub := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		u, p, ok := r.BasicAuth()
		if !ok || u != "admin" || p != "secret-fixture" {
			w.Header().Set("Www-Authenticate", `Basic realm="Registry Realm"`)
			w.WriteHeader(http.StatusUnauthorized)
			return
		}
		inner.ServeHTTP(w, r)
	}))
	defer authHub.Close()

	base := http.DefaultTransport.(*http.Transport).Clone()
	transport, err := cnbRegistryHTTPTransportWithHub(context.Background(), fake.NewSimpleClientset(), "fixture", "goodrain.me", authHub.URL, base)
	if err != nil {
		t.Fatalf("unexpected transport error: %v", err)
	}
	keychain := &cnbRegistryKeychain{
		registry: "goodrain.me",
		auth:     authn.FromConfig(authn.AuthConfig{Username: "admin", Password: "secret-fixture"}),
	}
	img, err := random.Image(1024, 2)
	if err != nil {
		t.Fatal(err)
	}
	tag, err := name.NewTag("goodrain.me/ubuntu-noble-builder:0.0.238", name.StrictValidation)
	if err != nil {
		t.Fatal(err)
	}
	opts := []remote.Option{remote.WithAuthFromKeychain(keychain), remote.WithTransport(transport)}
	if err := remote.Write(tag, img, opts...); err != nil {
		t.Fatalf("remote.Write through goodrain.me -> Basic-Auth in-cluster hub failed: %v", err)
	}
	desc, err := remote.Get(tag, opts...)
	if err != nil {
		t.Fatalf("remote.Get through goodrain.me -> Basic-Auth in-cluster hub failed: %v", err)
	}
	wantDigest, _ := img.Digest()
	if desc.Digest != wantDigest {
		t.Fatalf("expected digest %s, got %s", wantDigest, desc.Digest)
	}
}
