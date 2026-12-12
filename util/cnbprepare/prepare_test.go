package cnbprepare

import (
	"context"
	"crypto/tls"
	"crypto/x509"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"log"
	"net"
	"net/http"
	"net/http/httptest"
	"net/url"
	"strings"
	"sync/atomic"
	"syscall"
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

func testSchemaImage(t *testing.T, arch string, label map[string]interface{}) v1.Image {
	t.Helper()
	cfg, _ := empty.Image.ConfigFile()
	cfg.OS, cfg.Architecture = "linux", arch
	if label != nil {
		raw, err := json.Marshal(label)
		if err != nil {
			t.Fatal(err)
		}
		cfg.Config.Labels = map[string]string{CapabilityLabel: string(raw)}
	}
	image, err := mutate.ConfigFile(empty.Image, cfg)
	if err != nil {
		t.Fatal(err)
	}
	return image
}

func TestReadCapabilitiesSchema3ValidAndBackwardCompat(t *testing.T) {
	schema3AllSix := `{"architecture":"amd64","languages":{"dotnet":[{"default":true,"version":"8.0"}],"golang":[{"default":true,"version":"1.24"}],"java":[{"default":true,"version":"21"}],"nodejs":[{"default":true,"version":"24.13.0"}],"php":[{"default":true,"version":"8.3"}],"python":[{"default":true,"version":"3.12"}]},"schema_version":3,"snapshot":"0123456789abcdef"}`
	langs, err := ReadCapabilities(schema3AllSix, "amd64")
	if err != nil {
		t.Fatalf("valid schema 3 with 6 languages rejected: %v", err)
	}
	if len(langs) != 6 || langs["php"][0].Version != "8.3" || !langs["php"][0].Default || langs["nodejs"][0].Version != "24.13.0" || langs["java"][0].Version != "21" {
		t.Fatalf("unexpected schema 3 inventory: %#v", langs)
	}

	schema3Arm64NoPHP := `{"architecture":"arm64","languages":{"dotnet":[{"default":true,"version":"8.0"}],"golang":[{"default":true,"version":"1.24"}],"java":[{"default":true,"version":"21"}],"nodejs":[{"default":true,"version":"24.13.0"}],"python":[{"default":true,"version":"3.12"}]},"schema_version":3,"snapshot":"0123456789abcdef"}`
	armLangs, err := ReadCapabilities(schema3Arm64NoPHP, "arm64")
	if err != nil {
		t.Fatalf("valid schema 3 arm64 without php rejected: %v", err)
	}
	if len(armLangs) != 5 || len(armLangs["php"]) != 0 {
		t.Fatalf("unexpected arm64 schema 3 inventory: %#v", armLangs)
	}

	schema3SinglePHP := `{"architecture":"amd64","languages":{"php":[{"default":true,"version":"8.3"},{"default":false,"version":"8.2"}]},"schema_version":3,"snapshot":"fedcba9876543210"}`
	phpOnly, err := ReadCapabilities(schema3SinglePHP, "amd64")
	if err != nil {
		t.Fatalf("valid schema 3 single php language rejected: %v", err)
	}
	if len(phpOnly["php"]) != 2 {
		t.Fatalf("unexpected php-only schema 3 inventory: %#v", phpOnly)
	}

	// Schema 1 & 2 backward compatibility remains intact.
	schema1 := `{"schema_version":1,"release":"0.1.2","snapshot":"0123456789abcdef","architecture":"amd64","languages":{"python":[{"version":"3.12","default":true}]}}`
	if _, err := ReadCapabilities(schema1, "amd64"); err != nil {
		t.Fatalf("schema 1 compatibility regressed: %v", err)
	}
	schema2 := `{"schema_version":2,"release":"0.1.2","snapshot":"0123456789abcdef","architecture":"arm64","image_role":"builder","upstream":{"builder":"example/b:1"},"paired_run":{"reference":"example/r:1"},"languages":{"golang":[{"version":"1.24","default":true}]}}`
	if _, err := ReadCapabilities(schema2, "arm64"); err != nil {
		t.Fatalf("schema 2 compatibility regressed: %v", err)
	}
}

func TestReadCapabilitiesSchema3RejectsInvalidPayloads(t *testing.T) {
	base := `{"architecture":"amd64","languages":{"php":[{"default":true,"version":"8.3"}],"python":[{"default":true,"version":"3.12"}]},"schema_version":3,"snapshot":"0123456789abcdef"}`
	cases := []struct {
		name string
		raw  string
		arch string
	}{
		{"missing snapshot", `{"architecture":"amd64","languages":{"python":[{"default":true,"version":"3.12"}]},"schema_version":3}`, "amd64"},
		{"empty snapshot", strings.Replace(base, `"0123456789abcdef"`, `""`, 1), "amd64"},
		{"null snapshot", strings.Replace(base, `"0123456789abcdef"`, `null`, 1), "amd64"},
		{"numeric snapshot", strings.Replace(base, `"0123456789abcdef"`, `1234567890123456`, 1), "amd64"},
		{"uppercase hex snapshot", strings.Replace(base, `"0123456789abcdef"`, `"0123456789ABCDEF"`, 1), "amd64"},
		{"short snapshot", strings.Replace(base, `"0123456789abcdef"`, `"0123456789abcde"`, 1), "amd64"},
		{"long snapshot", strings.Replace(base, `"0123456789abcdef"`, `"0123456789abcdef0"`, 1), "amd64"},
		{"non-hex snapshot", strings.Replace(base, `"0123456789abcdef"`, `"0123456789abcdeg"`, 1), "amd64"},
		{"duplicate snapshot key", strings.Replace(base, `"snapshot":"0123456789abcdef"`, `"snapshot":"0123456789abcdef","snapshot":"0123456789abcdef"`, 1), "amd64"},
		{"duplicate nested language key", strings.Replace(base, `"php":[{"default":true,"version":"8.3"}]`, `"php":[{"default":true,"version":"8.3"}],"php":[{"default":true,"version":"8.3"}]`, 1), "amd64"},
		{"missing default field", `{"architecture":"amd64","languages":{"python":[{"version":"3.12"}]},"schema_version":3,"snapshot":"0123456789abcdef"}`, "amd64"},
		{"zero defaults", `{"architecture":"amd64","languages":{"python":[{"default":false,"version":"3.12"}]},"schema_version":3,"snapshot":"0123456789abcdef"}`, "amd64"},
		{"multiple defaults", `{"architecture":"amd64","languages":{"python":[{"default":true,"version":"3.12"},{"default":true,"version":"3.11"}]},"schema_version":3,"snapshot":"0123456789abcdef"}`, "amd64"},
		{"unsupported schema 4", strings.Replace(base, `"schema_version":3`, `"schema_version":4`, 1), "amd64"},
		{"architecture mismatch", base, "arm64"},
		{"unsupported architecture", strings.Replace(base, `"amd64"`, `"s390x"`, 1), "s390x"},
		{"empty languages", `{"architecture":"amd64","languages":{},"schema_version":3,"snapshot":"0123456789abcdef"}`, "amd64"},
	}
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			if _, err := ReadCapabilities(tc.raw, tc.arch); err == nil {
				t.Fatalf("invalid schema 3 payload accepted: %s", tc.raw)
			}
		})
	}
}

func TestPrepareSchema3SingleAndMultiArchSharedNoble(t *testing.T) {
	allSix := map[string][]Version{
		"dotnet": {{Version: "8.0", Default: true}},
		"golang": {{Version: "1.24", Default: true}},
		"java":   {{Version: "21", Default: true}},
		"nodejs": {{Version: "24.13.0", Default: true}},
		"php":    {{Version: "8.3", Default: true}},
		"python": {{Version: "3.12", Default: true}},
	}
	noPHP := map[string][]Version{
		"dotnet": {{Version: "8.0", Default: true}},
		"golang": {{Version: "1.24", Default: true}},
		"java":   {{Version: "21", Default: true}},
		"nodejs": {{Version: "24.13.0", Default: true}},
		"python": {{Version: "3.12", Default: true}},
	}
	const snap = "0123456789abcdef"

	t.Run("single-arch schema 3 preserves upstream version tag on custom hub", func(t *testing.T) {
		source, target := testServer(t, nil), testServer(t, nil)
		builderImg := testSchemaImage(t, "amd64", map[string]interface{}{
			"schema_version": 3,
			"snapshot":       snap,
			"architecture":   "amd64",
			"languages":      allSix,
		})
		runImg := testSchemaImage(t, "amd64", nil)
		builderSource := putImage(t, host(source), "goodrain/ubuntu-noble-builder:0.0.238", builderImg)
		runSource := putImage(t, host(source), "goodrain/ubuntu-noble-run:0.0.156", runImg)

		result, err := Prepare(context.Background(), Config{
			BuilderSource:  builderSource,
			RunSource:      runSource,
			RegistryPrefix: host(target) + "/customer/cnb",
			Architectures:  []string{"amd64"},
		})
		if err != nil {
			t.Fatal(err)
		}
		wantBuilderPrefix := host(target) + "/customer/cnb/ubuntu-noble-builder:0.0.238@sha256:"
		wantRunPrefix := host(target) + "/customer/cnb/ubuntu-noble-run:0.0.156@sha256:"
		if !strings.HasPrefix(result.BuilderImage, wantBuilderPrefix) {
			t.Fatalf("builder target did not preserve upstream version tag: got %s, want prefix %s", result.BuilderImage, wantBuilderPrefix)
		}
		if !strings.HasPrefix(result.RunImage, wantRunPrefix) {
			t.Fatalf("run target did not preserve upstream version tag: got %s, want prefix %s", result.RunImage, wantRunPrefix)
		}
		if result.Snapshot != snap {
			t.Fatalf("unexpected snapshot: got %q, want %q", result.Snapshot, snap)
		}
		if len(result.Architectures["amd64"]) != 6 || result.Architectures["amd64"]["php"][0].Version != "8.3" {
			t.Fatalf("unexpected single-arch schema 3 languages: %#v", result.Architectures)
		}
		// Verify the tagged reference itself was written to the customer target registry.
		tagRef, err := name.NewTag(host(target) + "/customer/cnb/ubuntu-noble-builder:0.0.238")
		if err != nil {
			t.Fatal(err)
		}
		if _, err := remote.Get(tagRef); err != nil {
			t.Fatalf("expected version tag 0.0.238 in customer target registry: %v", err)
		}
	})

	for _, tc := range []struct {
		name      string
		arm64Lang map[string][]Version
		wantArmPH int
	}{
		{"multi-arch shared noble with php on both arches", allSix, 1},
		{"multi-arch shared noble with php only on amd64", noPHP, 0},
	} {
		t.Run(tc.name, func(t *testing.T) {
			source, target := testServer(t, nil), testServer(t, nil)
			amdImg := testSchemaImage(t, "amd64", map[string]interface{}{
				"schema_version": 3,
				"snapshot":       snap,
				"architecture":   "amd64",
				"languages":      allSix,
			})
			armImg := testSchemaImage(t, "arm64", map[string]interface{}{
				"schema_version": 3,
				"snapshot":       snap,
				"architecture":   "arm64",
				"languages":      tc.arm64Lang,
			})
			builderIndex := mutate.AppendManifests(
				empty.Index,
				mutate.IndexAddendum{Add: amdImg, Descriptor: v1.Descriptor{Platform: &v1.Platform{OS: "linux", Architecture: "amd64"}}},
				mutate.IndexAddendum{Add: armImg, Descriptor: v1.Descriptor{Platform: &v1.Platform{OS: "linux", Architecture: "arm64"}}},
			)
			runIndex := testIndex(t, false)
			builderSource := putIndex(t, host(source), "goodrain/ubuntu-noble-builder:0.0.238", builderIndex)
			runSource := putIndex(t, host(source), "goodrain/ubuntu-noble-run:0.0.156", runIndex)

			result, err := Prepare(context.Background(), Config{
				BuilderSource:  builderSource,
				RunSource:      runSource,
				RegistryPrefix: host(target) + "/customer-ns",
				Architectures:  []string{"amd64", "arm64"},
			})
			if err != nil {
				t.Fatal(err)
			}
			if result.Snapshot != snap {
				t.Fatalf("unexpected snapshot: got %q, want %q", result.Snapshot, snap)
			}
			if !strings.HasPrefix(result.BuilderImage, host(target)+"/customer-ns/ubuntu-noble-builder:0.0.238@sha256:") {
				t.Fatalf("unexpected builder image ref: %s", result.BuilderImage)
			}
			if len(result.Architectures["amd64"]["php"]) != 1 || len(result.Architectures["arm64"]["php"]) != tc.wantArmPH {
				t.Fatalf("unexpected php support across architectures: %#v", result.Architectures)
			}
		})
	}
}

func TestPrepareSchema3RejectsSnapshotAndSchemaMismatches(t *testing.T) {
	langs := map[string][]Version{"nodejs": {{Version: "24.13.0", Default: true}}, "php": {{Version: "8.3", Default: true}}}
	cases := []struct {
		name     string
		amdLabel map[string]interface{}
		armLabel map[string]interface{}
	}{
		{
			name:     "cross-arch schema 3 snapshot mismatch",
			amdLabel: map[string]interface{}{"schema_version": 3, "snapshot": "0123456789abcdef", "architecture": "amd64", "languages": langs},
			armLabel: map[string]interface{}{"schema_version": 3, "snapshot": "fedcba9876543210", "architecture": "arm64", "languages": langs},
		},
		{
			name:     "mixed schema 3 amd64 and schema 1 arm64",
			amdLabel: map[string]interface{}{"schema_version": 3, "snapshot": "0123456789abcdef", "architecture": "amd64", "languages": langs},
			armLabel: map[string]interface{}{"schema_version": 1, "release": "0.0.1", "snapshot": "0123456789abcdef", "architecture": "arm64", "languages": langs},
		},
		{
			name:     "mixed schema 2 amd64 and schema 3 arm64",
			amdLabel: map[string]interface{}{"schema_version": 2, "release": "0.0.1", "snapshot": "0123456789abcdef", "architecture": "amd64", "languages": langs},
			armLabel: map[string]interface{}{"schema_version": 3, "snapshot": "0123456789abcdef", "architecture": "arm64", "languages": langs},
		},
		{
			name:     "schema 3 missing snapshot on arm64",
			amdLabel: map[string]interface{}{"schema_version": 3, "snapshot": "0123456789abcdef", "architecture": "amd64", "languages": langs},
			armLabel: map[string]interface{}{"schema_version": 3, "architecture": "arm64", "languages": langs},
		},
	}

	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			source, target := testServer(t, nil), testServer(t, nil)
			builderIndex := mutate.AppendManifests(
				empty.Index,
				mutate.IndexAddendum{Add: testSchemaImage(t, "amd64", tc.amdLabel), Descriptor: v1.Descriptor{Platform: &v1.Platform{OS: "linux", Architecture: "amd64"}}},
				mutate.IndexAddendum{Add: testSchemaImage(t, "arm64", tc.armLabel), Descriptor: v1.Descriptor{Platform: &v1.Platform{OS: "linux", Architecture: "arm64"}}},
			)
			builderSource := putIndex(t, host(source), "goodrain/ubuntu-noble-builder:0.0.238", builderIndex)
			runSource := putIndex(t, host(source), "goodrain/ubuntu-noble-run:0.0.156", testIndex(t, false))
			if _, err := Prepare(context.Background(), Config{
				BuilderSource:  builderSource,
				RunSource:      runSource,
				RegistryPrefix: host(target) + "/customer/ns",
				Architectures:  []string{"amd64", "arm64"},
			}); err == nil {
				t.Fatalf("expected error for %s, got nil", tc.name)
			}
		})
	}
}

func TestDestinationTagPreservesUpstreamVersionWithoutHardcodedRegistry(t *testing.T) {
	digest := "sha256:" + strings.Repeat("b", 64)
	tag, err := DestinationTag("registry.cn-hangzhou.aliyuncs.com/goodrain/ubuntu-noble-builder:0.0.238@"+digest, "harbor.customer.example:8443/team/ns", "ubuntu-noble-builder", false)
	if err != nil {
		t.Fatal(err)
	}
	if tag.Name() != "harbor.customer.example:8443/team/ns/ubuntu-noble-builder:0.0.238" {
		t.Fatalf("unexpected destination tag: %s", tag.Name())
	}
	pinned := targetDigest(tag, digest)
	want := "harbor.customer.example:8443/team/ns/ubuntu-noble-builder:0.0.238@" + digest
	if pinned.String() != want {
		t.Fatalf("unexpected pinned target reference: got %s, want %s", pinned.String(), want)
	}
}

type deadlineObserverTransport struct {
	base     http.RoundTripper
	observed atomic.Int64
}

func (d *deadlineObserverTransport) RoundTrip(req *http.Request) (*http.Response, error) {
	if deadline, ok := req.Context().Deadline(); ok {
		d.observed.CompareAndSwap(0, deadline.UnixNano())
	}
	return d.base.RoundTrip(req)
}

func TestPreparePreservesCallerDeadlineWithoutClamping(t *testing.T) {
	source, target := testServer(t, nil), testServer(t, nil)
	builderSource := putImage(t, host(source), "builder:1", testImage(t, "amd64", map[string][]Version{"python": {{Version: "3.12", Default: true}}}))
	runSource := putImage(t, host(source), "run:1", testImage(t, "amd64", nil))

	t.Run("preserves caller deadline longer than 10m", func(t *testing.T) {
		observer := &deadlineObserverTransport{base: http.DefaultTransport}
		wantDeadline := time.Now().Add(25 * time.Minute)
		ctx, cancel := context.WithDeadline(context.Background(), wantDeadline)
		defer cancel()
		_, err := Prepare(ctx, Config{
			BuilderSource:  builderSource,
			RunSource:      runSource,
			RegistryPrefix: host(target) + "/deadline-keep",
			Transport:      observer,
		})
		if err != nil {
			t.Fatal(err)
		}
		got := time.Unix(0, observer.observed.Load())
		if got.IsZero() {
			t.Fatal("expected request context deadline to be set")
		}
		if got.Before(wantDeadline.Add(-time.Second)) || got.After(wantDeadline.Add(time.Second)) {
			t.Fatalf("caller deadline was clamped or altered: got %s, want ~%s", got, wantDeadline)
		}
	})

	t.Run("applies default 30m deadline when caller has none", func(t *testing.T) {
		observer := &deadlineObserverTransport{base: http.DefaultTransport}
		before := time.Now()
		_, err := Prepare(context.Background(), Config{
			BuilderSource:  builderSource,
			RunSource:      runSource,
			RegistryPrefix: host(target) + "/deadline-default",
			Transport:      observer,
		})
		if err != nil {
			t.Fatal(err)
		}
		got := time.Unix(0, observer.observed.Load())
		remaining := got.Sub(before)
		if remaining < 29*time.Minute || remaining > 31*time.Minute {
			t.Fatalf("expected ~30m default deadline, got %s", remaining)
		}
	})
}

func TestPrepareAutoDiscoversSharedArchitecturesAndRejectsDisjoint(t *testing.T) {
	t.Run("intersects multi-arch builder with single-arch run", func(t *testing.T) {
		source, target := testServer(t, nil), testServer(t, nil)
		builderSource := putIndex(t, host(source), "builder:1", testIndex(t, true))
		runSource := putImage(t, host(source), "run:1", testImage(t, "amd64", nil))

		result, err := Prepare(context.Background(), Config{
			BuilderSource:  builderSource,
			RunSource:      runSource,
			RegistryPrefix: host(target) + "/intersect",
		})
		if err != nil {
			t.Fatalf("expected single-arch intersection to succeed, got: %v", err)
		}
		if len(result.Architectures) != 1 {
			t.Fatalf("expected only shared amd64 architecture, got %#v", result.Architectures)
		}
		if _, ok := result.Architectures["amd64"]; !ok {
			t.Fatalf("expected amd64 in result architectures: %#v", result.Architectures)
		}
	})

	t.Run("rejects disjoint builder and run architectures", func(t *testing.T) {
		source, target := testServer(t, nil), testServer(t, nil)
		builderSource := putImage(t, host(source), "builder:1", testImage(t, "amd64", map[string][]Version{"python": {{Version: "3.12", Default: true}}}))
		runSource := putImage(t, host(source), "run:1", testImage(t, "arm64", nil))

		_, err := Prepare(context.Background(), Config{
			BuilderSource:  builderSource,
			RunSource:      runSource,
			RegistryPrefix: host(target) + "/disjoint",
		})
		if err == nil || !strings.Contains(err.Error(), "share no compatible Linux architecture") {
			t.Fatalf("expected incompatible architecture error, got: %v", err)
		}
	})
}

func testLabeledImage(t *testing.T, arch string, extraLabels map[string]string) v1.Image {
	t.Helper()
	cfg, _ := empty.Image.ConfigFile()
	cfg.OS, cfg.Architecture = "linux", arch
	labels := map[string]string{}
	for k, v := range extraLabels {
		labels[k] = v
	}
	cfg.Config.Labels = labels
	image, err := mutate.ConfigFile(empty.Image, cfg)
	if err != nil {
		t.Fatal(err)
	}
	return image
}

func TestPrepareValidatesBuilderRunCompatibilityOnOverride(t *testing.T) {
	caps := `{"schema_version":3,"snapshot":"0123456789abcdef","architecture":"amd64","languages":{"python":[{"version":"3.12","default":true}]}}`

	t.Run("rejects stack id mismatch", func(t *testing.T) {
		source, target := testServer(t, nil), testServer(t, nil)
		b := putImage(t, host(source), "builder:1", testLabeledImage(t, "amd64", map[string]string{
			CapabilityLabel:          caps,
			"io.buildpacks.stack.id": "io.buildpacks.stacks.jammy",
		}))
		r := putImage(t, host(source), "run:1", testLabeledImage(t, "amd64", map[string]string{
			"io.buildpacks.stack.id": "io.buildpacks.stacks.noble",
		}))
		_, err := Prepare(context.Background(), Config{
			BuilderSource:   b,
			RunSource:       r,
			ExplicitBuilder: true,
			ExplicitRun:     true,
			RegistryPrefix:  host(target) + "/compat",
		})
		if err == nil || !strings.Contains(err.Error(), "incompatible") {
			t.Fatalf("expected stack mismatch error, got: %v", err)
		}
	})

	t.Run("rejects distro version mismatch", func(t *testing.T) {
		source, target := testServer(t, nil), testServer(t, nil)
		b := putImage(t, host(source), "builder:1", testLabeledImage(t, "amd64", map[string]string{
			CapabilityLabel:                     caps,
			"io.buildpacks.base.distro.name":    "ubuntu",
			"io.buildpacks.base.distro.version": "22.04",
		}))
		r := putImage(t, host(source), "run:1", testLabeledImage(t, "amd64", map[string]string{
			"io.buildpacks.base.distro.name":    "ubuntu",
			"io.buildpacks.base.distro.version": "24.04",
		}))
		_, err := Prepare(context.Background(), Config{
			BuilderSource:   b,
			RunSource:       r,
			ExplicitBuilder: true,
			ExplicitRun:     true,
			RegistryPrefix:  host(target) + "/compat-distro",
		})
		if err == nil || !strings.Contains(err.Error(), "incompatible") {
			t.Fatalf("expected distro mismatch error, got: %v", err)
		}
	})

	t.Run("rejects one-sided builder override when builder metadata pins different run digest", func(t *testing.T) {
		source, target := testServer(t, nil), testServer(t, nil)
		otherDigest := "sha256:" + strings.Repeat("f", 64)
		b := putImage(t, host(source), "builder:1", testLabeledImage(t, "amd64", map[string]string{
			CapabilityLabel:                  caps,
			"io.buildpacks.builder.metadata": fmt.Sprintf(`{"images":[{"image":"registry.example/ubuntu-noble-run:0.0.2@%s"}]}`, otherDigest),
		}))
		r := putImage(t, host(source), "run:1", testLabeledImage(t, "amd64", nil))
		_, err := Prepare(context.Background(), Config{
			BuilderSource:   b,
			RunSource:       r,
			ExplicitBuilder: true,
			ExplicitRun:     false,
			RegistryPrefix:  host(target) + "/compat-pin",
		})
		if err == nil || !strings.Contains(err.Error(), "different Run image digest") {
			t.Fatalf("expected builder metadata run pin mismatch error, got: %v", err)
		}
		// Explicitly overriding both Builder and Run with matching stack succeeds.
		if _, err := Prepare(context.Background(), Config{
			BuilderSource:   b,
			RunSource:       r,
			ExplicitBuilder: true,
			ExplicitRun:     true,
			RegistryPrefix:  host(target) + "/compat-both",
		}); err != nil {
			t.Fatalf("expected explicit pair override to succeed, got: %v", err)
		}
	})
}

type hostRewriteRoundTripper struct {
	matchHost  string
	targetAddr string
	refuse443  bool
	base       *http.Transport
}

func (h *hostRewriteRoundTripper) RoundTrip(req *http.Request) (*http.Response, error) {
	if req.URL.Host == h.matchHost {
		if h.refuse443 && req.URL.Scheme == "https" {
			return nil, &net.OpError{Op: "dial", Net: "tcp", Err: syscall.ECONNREFUSED}
		}
		clone := req.Clone(req.Context())
		clone.URL.Host = h.targetAddr
		clone.Host = h.matchHost
		return h.base.RoundTrip(clone)
	}
	return h.base.RoundTrip(req)
}

func TestPreparePlainHTTPSchemelessPrivateRegistryFallback(t *testing.T) {
	source := testServer(t, nil)
	builderSource := putImage(t, host(source), "builder:1", testImage(t, "amd64", map[string][]Version{"python": {{Version: "3.12", Default: true}}}))
	runSource := putImage(t, host(source), "run:1", testImage(t, "amd64", nil))

	t.Run("falls back to HTTP for scheme-less private registry with explicit port", func(t *testing.T) {
		target := testServer(t, nil)
		rt := &hostRewriteRoundTripper{
			matchHost:  "private-hub.internal:5000",
			targetAddr: host(target),
			base:       http.DefaultTransport.(*http.Transport).Clone(),
		}
		result, err := Prepare(context.Background(), Config{
			BuilderSource:  builderSource,
			RunSource:      runSource,
			RegistryPrefix: "private-hub.internal:5000/ns",
			Transport:      rt,
			Insecure:       false,
		})
		if err != nil {
			t.Fatalf("expected plain HTTP scheme-less registry to succeed, got: %v", err)
		}
		if !strings.HasPrefix(result.BuilderImage, "private-hub.internal:5000/ns/ubuntu-noble-builder:1@sha256:") {
			t.Fatalf("unexpected builder image: %s", result.BuilderImage)
		}
	})

	t.Run("falls back to HTTP for scheme-less portless registry when 443 refuses", func(t *testing.T) {
		target := testServer(t, nil)
		rt := &hostRewriteRoundTripper{
			matchHost:  "goodrain.internal",
			targetAddr: host(target),
			refuse443:  true,
			base:       http.DefaultTransport.(*http.Transport).Clone(),
		}
		result, err := Prepare(context.Background(), Config{
			BuilderSource:  builderSource,
			RunSource:      runSource,
			RegistryPrefix: "goodrain.internal/ns",
			Transport:      rt,
			Insecure:       false,
		})
		if err != nil {
			t.Fatalf("expected portless plain HTTP registry to succeed, got: %v", err)
		}
		if !strings.HasPrefix(result.BuilderImage, "goodrain.internal/ns/ubuntu-noble-builder:1@sha256:") {
			t.Fatalf("unexpected builder image: %s", result.BuilderImage)
		}
	})

	t.Run("does not downgrade untrusted HTTPS registry to HTTP", func(t *testing.T) {
		handler := registry.New(registry.Logger(log.New(io.Discard, "", 0)))
		tlsTarget := httptest.NewTLSServer(handler)
		defer tlsTarget.Close()
		parsed, _ := url.Parse(tlsTarget.URL)
		rt := &hostRewriteRoundTripper{
			matchHost:  "untrusted-tls.internal:5000",
			targetAddr: parsed.Host,
			base:       http.DefaultTransport.(*http.Transport).Clone(),
		}
		_, err := Prepare(context.Background(), Config{
			BuilderSource:  builderSource,
			RunSource:      runSource,
			RegistryPrefix: "untrusted-tls.internal:5000/ns",
			Transport:      rt,
			Insecure:       false,
		})
		if err == nil || !strings.Contains(err.Error(), "TLS certificate is not trusted") {
			t.Fatalf("expected untrusted TLS error without HTTP downgrade, got: %v", err)
		}
	})

	t.Run("keeps HTTPS for valid trusted TLS registry", func(t *testing.T) {
		handler := registry.New(registry.Logger(log.New(io.Discard, "", 0)))
		tlsTarget := httptest.NewTLSServer(handler)
		defer tlsTarget.Close()
		parsed, _ := url.Parse(tlsTarget.URL)
		roots := x509.NewCertPool()
		roots.AddCert(tlsTarget.Certificate())
		base := http.DefaultTransport.(*http.Transport).Clone()
		base.TLSClientConfig = &tls.Config{RootCAs: roots, ServerName: "127.0.0.1"}
		rt := &hostRewriteRoundTripper{
			matchHost:  "trusted-tls.internal:5000",
			targetAddr: parsed.Host,
			base:       base,
		}
		result, err := Prepare(context.Background(), Config{
			BuilderSource:  builderSource,
			RunSource:      runSource,
			RegistryPrefix: "trusted-tls.internal:5000/ns",
			Transport:      rt,
			Insecure:       false,
		})
		if err != nil {
			t.Fatalf("expected trusted HTTPS registry to succeed, got: %v", err)
		}
		if !strings.HasPrefix(result.BuilderImage, "trusted-tls.internal:5000/ns/ubuntu-noble-builder:1@sha256:") {
			t.Fatalf("unexpected builder image: %s", result.BuilderImage)
		}
	})
}

func TestPrepareAlignsLocalTagWhenDigestExistsWithoutOrWithStaleTag(t *testing.T) {
	t.Run("re-tags local digest when target tag is missing without touching source", func(t *testing.T) {
		var sourceRequests atomic.Int64
		source := testServer(t, func(*http.Request) { sourceRequests.Add(1) })
		target := testServer(t, nil)

		builder := testIndex(t, true)
		run := testIndex(t, false)
		builderSource := putIndex(t, host(source), "upstream/builder:0.1.2", builder)
		runSource := putIndex(t, host(source), "upstream/run:0.2.3", run)
		// Push identical digests into target under DIFFERENT tags so target:0.1.2 and target:0.2.3 do not exist yet.
		putIndex(t, host(target), "tenant/prefix/ubuntu-noble-builder:imported-other", builder)
		putIndex(t, host(target), "tenant/prefix/ubuntu-noble-run:imported-other", run)

		sourceRequests.Store(0)
		result, err := Prepare(context.Background(), Config{
			BuilderSource:  builderSource,
			RunSource:      runSource,
			RegistryPrefix: host(target) + "/tenant/prefix",
		})
		if err != nil {
			t.Fatal(err)
		}
		if sourceRequests.Load() != 0 {
			t.Fatalf("expected 0 upstream requests when local digest exists, got %d", sourceRequests.Load())
		}
		wantBuilderDigest, _ := builder.Digest()
		wantRunDigest, _ := run.Digest()
		for _, tc := range []struct {
			tag, wantDigest string
		}{
			{host(target) + "/tenant/prefix/ubuntu-noble-builder:0.1.2", wantBuilderDigest.String()},
			{host(target) + "/tenant/prefix/ubuntu-noble-run:0.2.3", wantRunDigest.String()},
		} {
			tagRef, err := name.NewTag(tc.tag)
			if err != nil {
				t.Fatal(err)
			}
			desc, err := remote.Get(tagRef)
			if err != nil {
				t.Fatalf("expected aligned tag %s to exist: %v", tc.tag, err)
			}
			if desc.Digest.String() != tc.wantDigest {
				t.Fatalf("tag %s resolved to %s, want %s", tc.tag, desc.Digest.String(), tc.wantDigest)
			}
		}
		if !strings.HasPrefix(result.BuilderImage, host(target)+"/tenant/prefix/ubuntu-noble-builder:0.1.2@"+wantBuilderDigest.String()) {
			t.Fatalf("unexpected builder image: %s", result.BuilderImage)
		}
	})

	t.Run("re-tags local digest when target tag points to stale digest", func(t *testing.T) {
		var sourceRequests atomic.Int64
		source := testServer(t, func(*http.Request) { sourceRequests.Add(1) })
		target := testServer(t, nil)

		builder := testIndex(t, true)
		staleBuilder := testImage(t, "amd64", map[string][]Version{"nodejs": {{Version: "18.0.0", Default: true}}})
		run := testIndex(t, false)
		builderSource := putIndex(t, host(source), "upstream/builder:0.1.2", builder)
		runSource := putIndex(t, host(source), "upstream/run:0.2.3", run)

		// Put a STALE image on :0.1.2, and put the real digest on :imported.
		putImage(t, host(target), "tenant/prefix/ubuntu-noble-builder:0.1.2", staleBuilder)
		putIndex(t, host(target), "tenant/prefix/ubuntu-noble-builder:imported", builder)
		putIndex(t, host(target), "tenant/prefix/ubuntu-noble-run:0.2.3", run)

		sourceRequests.Store(0)
		_, err := Prepare(context.Background(), Config{
			BuilderSource:  builderSource,
			RunSource:      runSource,
			RegistryPrefix: host(target) + "/tenant/prefix",
		})
		if err != nil {
			t.Fatal(err)
		}
		if sourceRequests.Load() != 0 {
			t.Fatalf("expected 0 upstream requests when local digest exists, got %d", sourceRequests.Load())
		}
		wantBuilderDigest, _ := builder.Digest()
		tagRef, _ := name.NewTag(host(target) + "/tenant/prefix/ubuntu-noble-builder:0.1.2")
		desc, err := remote.Get(tagRef)
		if err != nil {
			t.Fatalf("expected updated tag 0.1.2: %v", err)
		}
		if desc.Digest.String() != wantBuilderDigest.String() {
			t.Fatalf("stale tag was not updated: got %s, want %s", desc.Digest.String(), wantBuilderDigest.String())
		}
	})
}

func TestReadBuilderNginxBuildpackVersion(t *testing.T) {
	cases := []struct {
		name   string
		labels map[string]string
		want   string
	}{
		{
			name:   "extracts paketo nginx buildpack version",
			labels: map[string]string{"io.buildpacks.builder.metadata": `{"buildpacks":[{"id":"paketo-buildpacks/nodejs","version":"10.0.0"},{"id":"paketo-buildpacks/nginx","version":"1.4.1"}]}`},
			want:   "1.4.1",
		},
		{
			name:   "picks highest valid semver when multiple entries exist",
			labels: map[string]string{"io.buildpacks.builder.metadata": `{"buildpacks":[{"id":"paketo-buildpacks/nginx","version":"1.3.10"},{"id":"paketo-buildpacks/nginx","version":"1.4.1"}]}`},
			want:   "1.4.1",
		},
		{
			name:   "returns empty when nginx buildpack absent or metadata missing",
			labels: map[string]string{"io.buildpacks.builder.metadata": `{"buildpacks":[{"id":"paketo-buildpacks/go","version":"4.0.0"}]}`},
			want:   "",
		},
		{
			name:   "returns empty on invalid json",
			labels: map[string]string{"io.buildpacks.builder.metadata": `{`},
			want:   "",
		},
	}
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			if got := readBuilderNginxBuildpackVersion(tc.labels); got != tc.want {
				t.Fatalf("readBuilderNginxBuildpackVersion() = %q, want %q", got, tc.want)
			}
		})
	}
}

func TestEffectiveSyncJobs(t *testing.T) {
	cases := []struct {
		in   int
		want int
	}{
		{in: -2, want: 1},
		{in: 0, want: 1},
		{in: 1, want: 1},
		{in: 2, want: 2},
		{in: 4, want: 4},
	}
	for _, tc := range cases {
		if got := effectiveSyncJobs(tc.in); got != tc.want {
			t.Fatalf("effectiveSyncJobs(%d) = %d, want %d", tc.in, got, tc.want)
		}
	}
}

func TestPrepareDefaultSyncJobsSerializesBlobUploads(t *testing.T) {
	source := testServer(t, nil)

	// Build a multi-layer, multi-arch builder image and record the exact layer
	// digests so we measure layer upload concurrency (excluding the small config
	// JSON blob that go-containerregistry uploads in a separate goroutine).
	layerDigests := map[string]bool{}
	newLayeredImage := func(arch string, languages map[string][]Version, tag string) v1.Image {
		img := testImage(t, arch, languages)
		var layers []v1.Layer
		for i := 0; i < 4; i++ {
			payload := fmt.Sprintf("layer-%s-%s-%d", tag, arch, i)
			layer := static.NewLayer([]byte(payload), types.DockerLayer)
			digest, err := layer.Digest()
			if err != nil {
				t.Fatal(err)
			}
			layerDigests[digest.String()] = true
			layers = append(layers, layer)
		}
		var err error
		img, err = mutate.AppendLayers(img, layers...)
		if err != nil {
			t.Fatal(err)
		}
		return img
	}
	builder := mutate.AppendManifests(empty.Index,
		mutate.IndexAddendum{
			Add:        newLayeredImage("amd64", map[string][]Version{"nodejs": {{Version: "22.1.0", Default: true}}}, "builder"),
			Descriptor: v1.Descriptor{Platform: &v1.Platform{OS: "linux", Architecture: "amd64"}},
		},
		mutate.IndexAddendum{
			Add:        newLayeredImage("arm64", map[string][]Version{"nodejs": {{Version: "22.1.0", Default: true}}}, "builder"),
			Descriptor: v1.Descriptor{Platform: &v1.Platform{OS: "linux", Architecture: "arm64"}},
		},
	)
	run := testIndex(t, false)
	builderSource := putIndex(t, host(source), "upstream/builder:0.1.2", builder)
	runSource := putIndex(t, host(source), "upstream/run:0.2.3", run)

	measureMaxConcurrentLayerUploads := func(t *testing.T, syncJobs int) (int32, int32) {
		t.Helper()
		var inFlight atomic.Int32
		var maxConcurrent atomic.Int32
		var layerUploadCount atomic.Int32
		targetHandler := registry.New(registry.Logger(log.New(io.Discard, "", 0)))
		target := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
			if r.Method == http.MethodPut &&
				strings.Contains(r.URL.Path, "/blobs/uploads/") &&
				layerDigests[r.URL.Query().Get("digest")] {
				layerUploadCount.Add(1)
				cur := inFlight.Add(1)
				for {
					prev := maxConcurrent.Load()
					if cur <= prev || maxConcurrent.CompareAndSwap(prev, cur) {
						break
					}
				}
				time.Sleep(30 * time.Millisecond)
				defer inFlight.Add(-1)
			}
			targetHandler.ServeHTTP(w, r)
		}))
		t.Cleanup(target.Close)

		if _, err := Prepare(context.Background(), Config{
			BuilderSource:  builderSource,
			RunSource:      runSource,
			RegistryPrefix: host(target) + "/tenant/prefix",
			SyncJobs:       syncJobs,
		}); err != nil {
			t.Fatalf("Prepare(SyncJobs=%d) failed: %v", syncJobs, err)
		}
		return layerUploadCount.Load(), maxConcurrent.Load()
	}

	t.Run("default SyncJobs limits concurrent layer uploads to 1", func(t *testing.T) {
		uploads, maxConc := measureMaxConcurrentLayerUploads(t, 0)
		if uploads != int32(len(layerDigests)) {
			t.Fatalf("expected %d layer uploads, got %d", len(layerDigests), uploads)
		}
		if maxConc != 1 {
			t.Fatalf("expected max concurrent layer uploads = 1 with default SyncJobs, got %d", maxConc)
		}
	})

	t.Run("explicit SyncJobs=4 allows parallel layer uploads", func(t *testing.T) {
		uploads, maxConc := measureMaxConcurrentLayerUploads(t, 4)
		if uploads != int32(len(layerDigests)) {
			t.Fatalf("expected %d layer uploads, got %d", len(layerDigests), uploads)
		}
		if maxConc < 2 {
			t.Fatalf("expected parallel layer uploads (>=2) with SyncJobs=4, got %d", maxConc)
		}
	})
}
