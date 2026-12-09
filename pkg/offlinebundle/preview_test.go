package offlinebundle

import (
	"archive/tar"
	"bytes"
	"compress/gzip"
	"context"
	"os"
	"path/filepath"
	"reflect"
	"sort"
	"strconv"
	"strings"
	"testing"

	"github.com/google/go-containerregistry/pkg/name"
	"github.com/google/go-containerregistry/pkg/v1/random"
	"github.com/google/go-containerregistry/pkg/v1/tarball"
	"github.com/klauspost/compress/zstd"
)

func barePreviewArchive(t *testing.T, files map[string][]byte, compression string, extras ...tarMember) string {
	t.Helper()
	var buf bytes.Buffer
	tw := tar.NewWriter(&buf)
	names := make([]string, 0, len(files))
	for name := range files {
		names = append(names, name)
	}
	sort.Strings(names)
	entries := []tarMember{}
	for _, name := range names {
		entries = append(entries, tarMember{name: name, data: files[name], kind: tar.TypeReg})
	}
	entries = append(entries, extras...)
	for _, entry := range entries {
		kind := entry.kind
		if kind == 0 {
			kind = tar.TypeReg
		}
		hdr := &tar.Header{Name: entry.name, Mode: 0600, Size: int64(len(entry.data)), Typeflag: kind, Linkname: entry.link}
		if kind != tar.TypeReg {
			hdr.Size = 0
		}
		if err := tw.WriteHeader(hdr); err != nil {
			t.Fatal(err)
		}
		if hdr.Size > 0 {
			if _, err := tw.Write(entry.data); err != nil {
				t.Fatal(err)
			}
		}
	}
	if err := tw.Close(); err != nil {
		t.Fatal(err)
	}
	data := buf.Bytes()
	switch compression {
	case "gzip":
		var out bytes.Buffer
		w := gzip.NewWriter(&out)
		if _, err := w.Write(data); err != nil {
			t.Fatal(err)
		}
		if err := w.Close(); err != nil {
			t.Fatal(err)
		}
		data = out.Bytes()
	case "zstd":
		var out bytes.Buffer
		w, err := zstd.NewWriter(&out)
		if err != nil {
			t.Fatal(err)
		}
		if _, err := w.Write(data); err != nil {
			t.Fatal(err)
		}
		if err := w.Close(); err != nil {
			t.Fatal(err)
		}
		data = out.Bytes()
	}
	file := filepath.Join(t.TempDir(), "images.tar")
	if err := os.WriteFile(file, data, 0600); err != nil {
		t.Fatal(err)
	}
	return file
}

// capability_id: rainbond.offline.unverified-image-preview
func TestBareDockerArchivePreviewIsReadOnlyAndNeverClaimsManifestDigests(t *testing.T) {
	for _, compression := range []string{"tar", "gzip", "zstd"} {
		t.Run(compression, func(t *testing.T) {
			manifest := []byte(`[{"Config":"image-id.json","RepoTags":["registry.example/rbd-api:v6.12.0","goodrain/rainbond:v6.12.0","example/business:v1"],"Layers":["layer/layer.tar"]}]`)
			file := barePreviewArchive(t, map[string][]byte{"manifest.json": manifest, "layer/layer.tar": []byte("opaque layer bytes"), "image-id.json": []byte(`{"architecture":"amd64"}`)}, compression)
			before, err := os.ReadDir(filepath.Dir(file))
			if err != nil {
				t.Fatal(err)
			}
			preview, err := PreviewArchive(context.Background(), file, Limits{})
			if err != nil {
				t.Fatal(err)
			}
			if !preview.Unverified || preview.Format != "docker" || preview.Kind != "platform-images" || len(preview.Candidates) != 3 {
				t.Fatalf("unexpected unverified candidate summary: %#v", preview)
			}
			components := map[string]bool{}
			for _, candidate := range preview.Candidates {
				components[candidate.Component] = true
				if candidate.Digest != "" {
					t.Fatal("Docker image ID was mislabeled as registry manifest digest")
				}
			}
			if !components["rbd-api"] || !components["rbd-app-ui"] || !components[""] {
				t.Fatal("platform role mapping or unknown-image distinction is wrong")
			}
			after, err := os.ReadDir(filepath.Dir(file))
			if err != nil || len(before) != len(after) {
				t.Fatal("read-only preview extracted archive content")
			}
		})
	}
}

// capability_id: rainbond.offline.unverified-image-preview
func TestBareOCIPreviewReadsRefAnnotationsWithoutTrustingContent(t *testing.T) {
	sha := "sha256:" + strings.Repeat("a", 64)
	files := map[string][]byte{"./oci-layout": []byte(`{"imageLayoutVersion":"1.0.0"}`), "./index.json": []byte(`{"schemaVersion":2,"manifests":[{"mediaType":"application/vnd.oci.image.index.v1+json","digest":"` + sha + `","size":42,"annotations":{"org.opencontainers.image.ref.name":"registry.example/rbd-worker:v1"}}]}`)}
	file := barePreviewArchive(t, files, "tar", tarMember{name: "./", kind: tar.TypeDir})
	preview, err := PreviewArchive(context.Background(), file, Limits{})
	if err != nil {
		t.Fatal(err)
	}
	want := []PreviewImage{{Component: "rbd-worker", Reference: "registry.example/rbd-worker:v1", Digest: sha}}
	if !preview.Unverified || preview.Format != "oci" || !reflect.DeepEqual(preview.Candidates, want) {
		t.Fatalf("OCI summary = %#v", preview)
	}
	// Missing blobs remain explicitly unverified. This function cannot produce a
	// trusted execution manifest; Inspect must still authenticate the whole graph.
	if _, err := Inspect(context.Background(), file, filepath.Join(t.TempDir(), "not-trusted"), Options{}); err == nil {
		t.Fatal("bare preview archive became executable")
	}
}

// capability_id: rainbond.offline.unverified-image-preview
func TestUnverifiedPreviewRejectsUnsafeAmbiguousAndOversizedMetadata(t *testing.T) {
	base := []byte(`[{"RepoTags":["registry.example/rbd-api:v1"]}]`)
	for _, test := range []struct {
		name   string
		files  map[string][]byte
		extras []tarMember
		limits Limits
	}{
		{"traversal", map[string][]byte{"manifest.json": base}, []tarMember{{name: "../escape", data: []byte("x")}}, Limits{}},
		{"windows drive", map[string][]byte{"manifest.json": base}, []tarMember{{name: "C:/escape", data: []byte("x")}}, Limits{}},
		{"digest-shaped path traversal", map[string][]byte{"manifest.json": base}, []tarMember{{name: "sha256:" + strings.Repeat("a", 64) + "/../escape", data: []byte("x")}}, Limits{}},
		{"malformed digest filename", map[string][]byte{"manifest.json": base}, []tarMember{{name: "sha256:not-a-digest", data: []byte("x")}}, Limits{}},
		{"symlink", map[string][]byte{"manifest.json": base}, []tarMember{{name: "link", kind: tar.TypeSymlink, link: "/tmp"}}, Limits{}},
		{"duplicate normalized path", map[string][]byte{"manifest.json": base}, []tarMember{{name: "./manifest.json", data: base}}, Limits{}},
		{"userinfo", map[string][]byte{"manifest.json": []byte(`[{"RepoTags":["https://user:sensitive@registry.example/api:v1"]}]`)}, nil, Limits{}},
		{"control character", map[string][]byte{"manifest.json": []byte(`[{"RepoTags":["registry.example/api:v1\n"]}]`)}, nil, Limits{}},
		{"metadata limit", map[string][]byte{"manifest.json": base}, nil, Limits{MaxMetadataBytes: 16}},
		{"entry limit", map[string][]byte{"manifest.json": base, "other": []byte("x")}, nil, Limits{MaxFiles: 1}},
		{"expanded limit", map[string][]byte{"manifest.json": base}, nil, Limits{MaxExpandedBytes: 8}},
		{"missing metadata", map[string][]byte{"arbitrary.txt": []byte("x")}, nil, Limits{}},
		{"duplicate JSON keys", map[string][]byte{"manifest.json": []byte(`[{"RepoTags":[],"RepoTags":["registry.example/rbd-api:v1"]}]`)}, nil, Limits{}},
	} {
		t.Run(test.name, func(t *testing.T) {
			file := barePreviewArchive(t, test.files, "gzip", test.extras...)
			if _, err := PreviewArchive(context.Background(), file, test.limits); err == nil {
				t.Fatal("unsafe unverified archive accepted")
			}
		})
	}
	tags := []string{}
	for i := 0; i < 257; i++ {
		tags = append(tags, "registry.example/rbd-api:v"+strconv.Itoa(i))
	}
	data := mustJSON(t, []map[string]interface{}{{"RepoTags": tags}})
	if _, err := PreviewArchive(context.Background(), barePreviewArchive(t, map[string][]byte{"manifest.json": data}, "tar"), Limits{}); err == nil {
		t.Fatal("preview image candidate count was not bounded")
	}
}

// capability_id: rainbond.offline.unverified-image-preview
func TestBrokenSignaturePreviewRemainsUnverified(t *testing.T) {
	m, files := platformFixture(t)
	archive, opts := writeBundle(t, m, files, "tar")
	rewriteArchive(t, archive, func(name string, data []byte) []byte {
		if name == "bundle.sig" {
			return []byte("invalid-signature")
		}
		return data
	})
	if _, err := Inspect(context.Background(), archive, filepath.Join(t.TempDir(), "rejected"), opts); err == nil {
		t.Fatal("broken release signature was accepted")
	}
	preview, err := PreviewArchive(context.Background(), archive, Limits{})
	if err != nil {
		t.Fatal(err)
	}
	if !preview.Unverified || len(preview.Candidates) == 0 {
		t.Fatal("broken signature fallback was not explicitly unverified")
	}
}

// capability_id: rainbond.offline.unverified-image-preview
func TestBareDockerArchivePreviewSupportsRealGCRConfigMemberNames(t *testing.T) {
	image, err := random.Image(128, 1)
	if err != nil {
		t.Fatal(err)
	}
	reference, err := name.NewTag("registry.example/rbd-worker:v6.12.0")
	if err != nil {
		t.Fatal(err)
	}
	file := filepath.Join(t.TempDir(), "docker-save.tar")
	if err := tarball.WriteToFile(file, reference, image); err != nil {
		t.Fatal(err)
	}
	preview, err := PreviewArchive(context.Background(), file, Limits{})
	if err != nil {
		t.Fatal(err)
	}
	if !preview.Unverified || preview.Format != "docker" || len(preview.Candidates) != 1 || preview.Candidates[0].Component != "rbd-worker" || preview.Candidates[0].Reference != reference.Name() || preview.Candidates[0].Digest != "" {
		t.Fatalf("real Docker archive preview = %#v", preview)
	}
	if _, err := Inspect(context.Background(), file, filepath.Join(t.TempDir(), "never-execute"), Options{}); err == nil {
		t.Fatal("bare Docker archive was promoted into a trusted execution bundle")
	}
}
