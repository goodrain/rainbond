package cnbprepare

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"log"
	"net/http"
	"net/http/httptest"
	"strings"
	"sync/atomic"
	"testing"
	"time"

	"github.com/google/go-containerregistry/pkg/authn"
	"github.com/google/go-containerregistry/pkg/name"
	"github.com/google/go-containerregistry/pkg/registry"
	v1 "github.com/google/go-containerregistry/pkg/v1"
	"github.com/google/go-containerregistry/pkg/v1/empty"
	"github.com/google/go-containerregistry/pkg/v1/mutate"
	"github.com/google/go-containerregistry/pkg/v1/remote"
	registrytransport "github.com/google/go-containerregistry/pkg/v1/remote/transport"
	"github.com/google/go-containerregistry/pkg/v1/static"
	"github.com/google/go-containerregistry/pkg/v1/types"
)

func testImage(t *testing.T, arch string, languages map[string][]Version) v1.Image {
	t.Helper()
	cfg, _ := empty.Image.ConfigFile()
	cfg.OS, cfg.Architecture = "linux", arch
	if languages != nil {
		raw, _ := json.Marshal(map[string]interface{}{"schema_version": 1, "release": "0.0.1", "snapshot": "0123456789abcdef", "architecture": arch, "languages": languages})
		cfg.Config.Labels = map[string]string{CapabilityLabel: string(raw)}
	}
	image, err := mutate.ConfigFile(empty.Image, cfg)
	if err != nil {
		t.Fatal(err)
	}
	return image
}

func testIndex(t *testing.T, labels bool) v1.ImageIndex {
	t.Helper()
	var adds []mutate.IndexAddendum
	for _, arch := range []string{"amd64", "arm64"} {
		var languages map[string][]Version
		if labels {
			languages = map[string][]Version{"nodejs": {{Version: "22.1.0", Default: true}}}
			if arch == "amd64" {
				languages["php"] = []Version{{Version: "8.3", Default: true}}
			}
		}
		adds = append(adds, mutate.IndexAddendum{Add: testImage(t, arch, languages), Descriptor: v1.Descriptor{Platform: &v1.Platform{OS: "linux", Architecture: arch}}})
	}
	return mutate.AppendManifests(empty.Index, adds...)
}

func testServer(t *testing.T, observe func(*http.Request)) *httptest.Server {
	t.Helper()
	handler := registry.New(registry.Logger(log.New(io.Discard, "", 0)))
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if observe != nil {
			observe(r)
		}
		handler.ServeHTTP(w, r)
	}))
	t.Cleanup(server.Close)
	return server
}
func putIndex(t *testing.T, host, path string, index v1.ImageIndex) string {
	t.Helper()
	ref, err := name.NewTag(host + "/" + path)
	if err != nil {
		t.Fatal(err)
	}
	if err = remote.WriteIndex(ref, index); err != nil {
		t.Fatal(err)
	}
	digest, err := index.Digest()
	if err != nil {
		t.Fatal(err)
	}
	return ref.Name() + "@" + digest.String()
}
func host(s *httptest.Server) string { return strings.TrimPrefix(s.URL, "http://") }

// capability_id: rainbond.cnb.api-image-preparation
func TestPrepareDefaultLocalPairDoesNotAccessSources(t *testing.T) {
	var requests atomic.Int64
	source := testServer(t, func(r *http.Request) { requests.Add(1) })
	target := testServer(t, nil)
	builder, run := testIndex(t, true), testIndex(t, false)
	builderSource := putIndex(t, host(source), "upstream/builder:0.1.2", builder)
	runSource := putIndex(t, host(source), "upstream/run:0.2.3", run)
	putIndex(t, host(target), "tenant/prefix/ubuntu-noble-builder:0.1.2", builder)
	putIndex(t, host(target), "tenant/prefix/ubuntu-noble-run:0.2.3", run)
	requests.Store(0)
	result, err := Prepare(context.Background(), Config{BuilderSource: builderSource, RunSource: runSource, RegistryPrefix: host(target) + "/tenant/prefix", Architectures: []string{"amd64", "arm64"}})
	if err != nil {
		t.Fatal(err)
	}
	if requests.Load() != 0 {
		t.Fatalf("local default consulted source %d times", requests.Load())
	}
	if !strings.HasPrefix(result.BuilderImage, host(target)+"/tenant/prefix/ubuntu-noble-builder:0.1.2@sha256:") {
		t.Fatal(result.BuilderImage)
	}
	if len(result.Architectures["amd64"]["php"]) != 1 || len(result.Architectures["arm64"]["php"]) != 0 {
		t.Fatalf("architecture capabilities lost: %#v", result.Architectures)
	}
}

func TestPrepareMissingDefaultsCopiesEntirePairAndLabels(t *testing.T) {
	source, target := testServer(t, nil), testServer(t, nil)
	builderSource := putIndex(t, host(source), "upstream/builder:0.1.2", testIndex(t, true))
	runSource := putIndex(t, host(source), "upstream/run:0.2.3", testIndex(t, false))
	result, err := Prepare(context.Background(), Config{BuilderSource: builderSource, RunSource: runSource, RegistryPrefix: host(target) + "/space", Architectures: []string{"amd64", "arm64"}})
	if err != nil {
		t.Fatal(err)
	}
	for _, reference := range []string{result.BuilderImage, result.RunImage} {
		ref, _ := name.ParseReference(reference)
		desc, e := remote.Get(ref)
		if e != nil {
			t.Fatal(e)
		}
		index, e := desc.ImageIndex()
		if e != nil {
			t.Fatal(e)
		}
		m, e := index.IndexManifest()
		if e != nil || len(m.Manifests) != 2 {
			t.Fatalf("index not preserved: %v %#v", e, m)
		}
	}
}

func TestPrepareExplicitSourceRefreshesSameTagAndDoesNotFallback(t *testing.T) {
	source, target := testServer(t, nil), testServer(t, nil)
	builder := testIndex(t, true)
	run := testIndex(t, false)
	builderSource := putIndex(t, host(source), "upstream/builder:custom", builder)
	runSource := putIndex(t, host(source), "upstream/run:custom", run)
	cfg := Config{BuilderSource: strings.Split(builderSource, "@")[0], RunSource: strings.Split(runSource, "@")[0], ExplicitBuilder: true, ExplicitRun: true, RegistryPrefix: host(target) + "/space"}
	old, err := Prepare(context.Background(), cfg)
	if err != nil {
		t.Fatal(err)
	}
	changed := mutate.AppendManifests(empty.Index, mutate.IndexAddendum{Add: testImage(t, "amd64", map[string][]Version{"nodejs": {{Version: "24.0.0", Default: true}}}), Descriptor: v1.Descriptor{Platform: &v1.Platform{OS: "linux", Architecture: "amd64"}}})
	putIndex(t, host(source), "upstream/builder:custom", changed)
	next, err := Prepare(context.Background(), cfg)
	if err != nil {
		t.Fatal(err)
	}
	if old.BuilderImage == next.BuilderImage || next.Architectures["amd64"]["nodejs"][0].Version != "24.0.0" {
		t.Fatalf("explicit source was ignored: %#v", next)
	}
	source.Close()
	ctx, cancel := context.WithTimeout(context.Background(), 100*time.Millisecond)
	defer cancel()
	if _, err := Prepare(ctx, cfg); err == nil {
		t.Fatal("unreachable explicit source accepted cached target")
	}
}

func TestPrepareRejectsUnsupportedLabelsAndRunArchitecture(t *testing.T) {
	for _, tc := range []struct {
		name         string
		builder, run v1.ImageIndex
	}{
		{"missing labels", testIndex(t, false), testIndex(t, false)},
		{"missing run architecture", testIndex(t, true), mutate.AppendManifests(empty.Index, mutate.IndexAddendum{Add: testImage(t, "amd64", nil), Descriptor: v1.Descriptor{Platform: &v1.Platform{OS: "linux", Architecture: "amd64"}}})},
	} {
		t.Run(tc.name, func(t *testing.T) {
			source, target := testServer(t, nil), testServer(t, nil)
			b := putIndex(t, host(source), "builder:1", tc.builder)
			r := putIndex(t, host(source), "run:1", tc.run)
			if _, err := Prepare(context.Background(), Config{BuilderSource: b, RunSource: r, RegistryPrefix: host(target) + "/space", Architectures: []string{"amd64", "arm64"}}); err == nil {
				t.Fatal("unsupported environment accepted")
			}
		})
	}
}

func TestReadCapabilitiesRejectsMalformedInventory(t *testing.T) {
	good := `{"schema_version":1,"release":"0.1.2","snapshot":"0123456789abcdef","architecture":"amd64","languages":{"python":[{"version":"3.12","default":true}]}}`
	tests := []string{"", strings.Repeat("x", 65537), strings.Replace(good, `"schema_version":1`, `"schema_version":5`, 1), strings.Replace(good, `"amd64"`, `"arm64"`, 1), strings.Replace(good, `"python"`, `"ruby"`, 1), strings.Replace(good, `"3.12"`, `"garbage"`, 1), strings.Replace(good, `"default":true`, `"default":false`, 1), strings.Replace(good, `[{"version":"3.12","default":true}]`, `[{"version":"3.12","default":true},{"version":"3.12","default":false}]`, 1), strings.Replace(good, `"default":true`, `"default":"yes"`, 1), strings.Replace(good, `"schema_version":1`, `"schema_version":1,"schema_version":1`, 1)}
	for _, raw := range tests {
		if _, err := ReadCapabilities(raw, "amd64"); err == nil {
			t.Fatalf("invalid label accepted: %.100s", raw)
		}
	}
	if _, err := ReadCapabilities(good, "amd64"); err != nil {
		t.Fatal(err)
	}
	v2 := strings.Replace(good, `"schema_version":1`, `"schema_version":2,"image_role":"builder","upstream":{},"paired_run":{}`, 1)
	if _, err := ReadCapabilities(v2, "amd64"); err != nil {
		t.Fatal(err)
	}
}

func TestDestinationMappingAndInvalidConfig(t *testing.T) {
	digest := "sha256:" + strings.Repeat("a", 64)
	for _, tc := range []struct{ source, want string }{{"source.example/upstream/builder:0.1.2@" + digest, "0.1.2"}, {"source.example/upstream/builder@" + digest, "sha256-" + strings.Repeat("a", 64)}} {
		tag, err := DestinationTag(tc.source, "target.example:5000/space/deep", "ubuntu-noble-builder", false)
		if err != nil || tag.TagStr() != tc.want {
			t.Fatalf("mapping %s: %s %v", tc.source, tag, err)
		}
	}
	for _, source := range []string{"https://user:password@host/b:1", "host/b", "a/b:1\n"} {
		if _, err := DestinationTag(source, "target.example/space", "ubuntu-noble-builder", false); err == nil {
			t.Fatalf("invalid source accepted: %s", source)
		}
	}
	if _, err := DestinationTag("source.example/b:1", "https://target.example/space", "ubuntu-noble-builder", false); err == nil {
		t.Fatal("invalid target accepted")
	}
	if _, err := Prepare(context.Background(), Config{BuilderSource: "source.example/b:1", RunSource: "source.example/r:1", RegistryPrefix: "target.example/space"}); err == nil {
		t.Fatal("mutable compiled default accepted")
	}
}

func TestPrepareSingleArchitectureAndNestedIndex(t *testing.T) {
	for _, nested := range []bool{false, true} {
		t.Run(fmt.Sprint(nested), func(t *testing.T) {
			source, target := testServer(t, nil), testServer(t, nil)
			builder := testImage(t, "amd64", map[string][]Version{"java": {{Version: "21", Default: true}}})
			run := testImage(t, "amd64", nil)
			var builderSource, runSource string
			if nested {
				one := mutate.AppendManifests(empty.Index, mutate.IndexAddendum{Add: builder, Descriptor: v1.Descriptor{Platform: &v1.Platform{OS: "linux", Architecture: "amd64"}}})
				index := mutate.AppendManifests(empty.Index, mutate.IndexAddendum{Add: one})
				builderSource = putIndex(t, host(source), "builder:1", index)
			} else {
				builderSource = putImage(t, host(source), "builder:1", builder)
			}
			runSource = putImage(t, host(source), "run:1", run)
			result, err := Prepare(context.Background(), Config{BuilderSource: builderSource, RunSource: runSource, RegistryPrefix: host(target) + "/space", Insecure: true})
			if err != nil {
				t.Fatal(err)
			}
			if len(result.Architectures) != 1 || result.Architectures["amd64"]["java"][0].Version != "21" {
				t.Fatal(result.Architectures)
			}
		})
	}
}

func putImage(t *testing.T, host, path string, image v1.Image) string {
	t.Helper()
	ref, err := name.NewTag(host + "/" + path)
	if err != nil {
		t.Fatal(err)
	}
	if err = remote.Write(ref, image); err != nil {
		t.Fatal(err)
	}
	digest, err := image.Digest()
	if err != nil {
		t.Fatal(err)
	}
	return ref.Name() + "@" + digest.String()
}

func TestConfigurationsRejectsAmbiguousOrIncorrectArchitecture(t *testing.T) {
	amd := testImage(t, "amd64", map[string][]Version{"python": {{Version: "3.12", Default: true}}})
	for _, tc := range []struct {
		name  string
		index v1.ImageIndex
	}{
		{"duplicate architecture", mutate.AppendManifests(empty.Index, mutate.IndexAddendum{Add: amd}, mutate.IndexAddendum{Add: amd})},
		{"wrong descriptor", mutate.AppendManifests(empty.Index, mutate.IndexAddendum{Add: amd, Descriptor: v1.Descriptor{Platform: &v1.Platform{OS: "linux", Architecture: "arm64"}}})},
	} {
		t.Run(tc.name, func(t *testing.T) {
			server := testServer(t, nil)
			reference := putIndex(t, host(server), "builder:1", tc.index)
			ref, _ := name.ParseReference(reference)
			desc, err := remote.Get(ref)
			if err != nil {
				t.Fatal(err)
			}
			if _, err = configurations(desc); err == nil {
				t.Fatal("invalid architecture accepted")
			}
		})
	}
}

func TestPrepareRejectsNoSupportedArchitectureAndMissingRequiredBuilder(t *testing.T) {
	for _, arch := range []string{"s390x", "amd64"} {
		t.Run(arch, func(t *testing.T) {
			source, target := testServer(t, nil), testServer(t, nil)
			builder := putImage(t, host(source), "builder:1", testImage(t, arch, nil))
			run := putImage(t, host(source), "run:1", testImage(t, arch, nil))
			required := []string{}
			if arch == "amd64" {
				required = []string{"arm64"}
			}
			if _, err := Prepare(context.Background(), Config{BuilderSource: builder, RunSource: run, RegistryPrefix: host(target) + "/space", Architectures: required}); err == nil {
				t.Fatal("unusable architecture accepted")
			}
		})
	}
}

func TestPrepareRegistryCredentialsAndTimeout(t *testing.T) {
	source := testServer(t, nil)
	handler := registry.New(registry.Logger(log.New(io.Discard, "", 0)))
	var authorized atomic.Int64
	target := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.Header.Get("Authorization") == "" {
			w.Header().Set("WWW-Authenticate", `Basic realm="fixture"`)
			w.WriteHeader(http.StatusUnauthorized)
			return
		}
		authorized.Add(1)
		handler.ServeHTTP(w, r)
	}))
	t.Cleanup(target.Close)
	cfg := Config{BuilderSource: putIndex(t, host(source), "builder:1", testIndex(t, true)), RunSource: putIndex(t, host(source), "run:1", testIndex(t, false)), RegistryPrefix: host(target) + "/space", Keychain: testKeys{domain: host(target)}, Transport: http.DefaultTransport}
	if _, err := Prepare(context.Background(), cfg); err != nil {
		t.Fatal(err)
	}
	if authorized.Load() == 0 {
		t.Fatal("configured registry authentication was not used")
	}
	blocked := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) { <-r.Context().Done() }))
	defer blocked.Close()
	cfg.BuilderSource = host(blocked) + "/builder:1"
	cfg.ExplicitBuilder = true
	ctx, cancel := context.WithTimeout(context.Background(), 100*time.Millisecond)
	defer cancel()
	started := time.Now()
	if _, err := Prepare(ctx, cfg); err == nil {
		t.Fatal("stalled registry accepted")
	}
	if time.Since(started) > time.Second {
		t.Fatal("preparation ignored context timeout")
	}
}

type testKeys struct{ domain string }

func (k testKeys) Resolve(resource authn.Resource) (authn.Authenticator, error) {
	if resource.RegistryStr() == k.domain {
		return authn.FromConfig(authn.AuthConfig{Username: "fixture", Password: "not-a-real-credential"}), nil
	}
	return authn.Anonymous, nil
}

func TestReadCapabilitiesAdditionalValidation(t *testing.T) {
	good := `{"schema_version":1,"architecture":"amd64","languages":{"python":[{"version":"3.12","default":true}]}}`
	for _, raw := range []string{`{`, good + ` {}`, strings.Replace(good, `"version":"3.12","default":true`, `"version":"3.12"`, 1), strings.Replace(good, `"python"`, `"java"`, 1), strings.Replace(good, `"3.12"`, `"3"`, 1), strings.Replace(good, `"languages":{"python":[{"version":"3.12","default":true}]}`, `"languages":{}`, 1)} {
		if _, err := ReadCapabilities(raw, "amd64"); err == nil {
			t.Fatalf("invalid label accepted: %.80s", raw)
		}
	}
	if _, err := DestinationTag("source.example/builder:latest", "target.example/space", "ubuntu-noble-builder", false); err != nil {
		t.Fatal(err)
	}
	if _, err := DestinationTag("source.example/builder:1", "target.example/space", "builder", false); err == nil {
		t.Fatal("legacy image role accepted")
	}
	if _, err := Prepare(context.Background(), Config{BuilderSource: "source.example/builder:1", RunSource: "source.example/run:1", RegistryPrefix: "target.example/space", Architectures: []string{"s390x"}}); err == nil {
		t.Fatal("unknown target architecture accepted")
	}
}

func TestPrepareCopiesForeignLayersAndReadsLocalLabelsWithoutLayers(t *testing.T) {
	layer := static.NewLayer([]byte("synthetic image content; never executed"), types.OCIUncompressedRestrictedLayer)
	image, err := mutate.AppendLayers(testImage(t, "amd64", map[string][]Version{"python": {{Version: "3.12", Default: true}}}), layer)
	if err != nil {
		t.Fatal(err)
	}
	source := testServer(t, nil)
	layerDigest, _ := layer.Digest()
	var forbidLayer atomic.Bool
	var layerReads atomic.Int64
	target := testServer(t, func(r *http.Request) {
		if forbidLayer.Load() && r.Method == http.MethodGet && strings.HasSuffix(r.URL.Path, "/blobs/"+layerDigest.String()) {
			layerReads.Add(1)
		}
	})
	ref, _ := name.NewTag(host(source) + "/builder:1")
	if err = remote.Write(ref, image, remote.WithNondistributable); err != nil {
		t.Fatal(err)
	}
	digest, _ := image.Digest()
	cfg := Config{BuilderSource: ref.Name() + "@" + digest.String(), RunSource: putImage(t, host(source), "run:1", testImage(t, "amd64", nil)), RegistryPrefix: host(target) + "/space"}
	result, err := Prepare(context.Background(), cfg)
	if err != nil {
		t.Fatal(err)
	}
	targetRef, _ := name.ParseReference(result.BuilderImage)
	prepared, err := remote.Image(targetRef)
	if err != nil {
		t.Fatal(err)
	}
	targetLayer, err := prepared.LayerByDigest(layerDigest)
	if err != nil {
		t.Fatal(err)
	}
	contents, err := targetLayer.Compressed()
	if err != nil {
		t.Fatalf("foreign layer missing from target: %v", err)
	}
	_, err = io.Copy(io.Discard, contents)
	contents.Close()
	if err != nil {
		t.Fatal(err)
	}
	source.Close()
	forbidLayer.Store(true)
	if _, err = Prepare(context.Background(), cfg); err != nil {
		t.Fatal(err)
	}
	if layerReads.Load() != 0 {
		t.Fatal("capabilities inspection downloaded image filesystem layers")
	}
}

func TestPrepareRegistryFailuresDoNotExposeResponseContent(t *testing.T) {
	const sentinel = "sensitive-response-fixture-must-stay-private"
	denied := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.URL.Path == "/v2/" {
			w.WriteHeader(http.StatusOK)
			return
		}
		w.Header().Set("Content-Type", "application/json")
		w.WriteHeader(http.StatusUnauthorized)
		io.WriteString(w, `{"errors":[{"code":"UNAUTHORIZED","message":"`+sentinel+`"}]}`)
	}))
	defer denied.Close()
	target := testServer(t, nil)
	_, err := Prepare(context.Background(), Config{BuilderSource: host(denied) + "/builder:1", RunSource: host(denied) + "/run:1", ExplicitBuilder: true, ExplicitRun: true, RegistryPrefix: host(target) + "/space"})
	if err == nil {
		t.Fatal("unauthorized source accepted")
	}
	if strings.Contains(err.Error(), sentinel) {
		t.Fatalf("registry response content leaked: %v", err)
	}
	if !strings.Contains(err.Error(), "Builder") || !strings.Contains(err.Error(), "source") {
		t.Fatalf("error lost selected stage: %v", err)
	}
}

func TestRegistryFailureCategoriesAreSafe(t *testing.T) {
	for _, status := range []int{http.StatusUnauthorized, http.StatusForbidden, http.StatusNotFound, http.StatusGatewayTimeout, http.StatusTooManyRequests, http.StatusInternalServerError} {
		err := registryFailure("selected source", &registrytransport.Error{StatusCode: status, Errors: []registrytransport.Diagnostic{{Code: "UNKNOWN", Message: "private-fixture"}}})
		if strings.Contains(err.Error(), "private-fixture") || !strings.Contains(err.Error(), "selected source") {
			t.Fatal(err)
		}
	}
	for _, cause := range []error{context.Canceled, context.DeadlineExceeded} {
		if err := registryFailure("selected source", cause); !errors.Is(err, cause) {
			t.Fatal("context cancellation identity lost")
		}
	}
	if err := registryFailure("selected source", errors.New("private-fixture")); strings.Contains(err.Error(), "private-fixture") {
		t.Fatal(err)
	}
}
