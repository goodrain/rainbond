package offlinebundle

import (
	"archive/tar"
	"bytes"
	"compress/gzip"
	"context"
	"crypto/ed25519"
	"crypto/rand"
	"crypto/sha256"
	"encoding/base64"
	"encoding/hex"
	"encoding/json"
	"os"
	"path/filepath"
	"strings"
	"testing"

	"github.com/goodrain/rainbond/util/constants"
	"github.com/klauspost/compress/zstd"
)

func hashBytes(data []byte) string { sum := sha256.Sum256(data); return hex.EncodeToString(sum[:]) }

func mustJSON(t *testing.T, value interface{}) []byte {
	t.Helper()
	data, err := json.Marshal(value)
	if err != nil {
		t.Fatal(err)
	}
	return data
}

func platformFixture(t *testing.T) (Manifest, map[string][]byte) {
	t.Helper()
	files := map[string][]byte{}
	addBlob := func(data []byte) map[string]interface{} {
		digest := hashBytes(data)
		files["images/blobs/sha256/"+digest] = data
		return map[string]interface{}{"digest": "sha256:" + digest, "size": len(data)}
	}
	config := addBlob([]byte(`{"architecture":"amd64","os":"linux","config":{}}`))
	config["mediaType"] = "application/vnd.oci.image.config.v1+json"
	layer := addBlob([]byte("compressed layer bytes are opaque to inspection"))
	layer["mediaType"] = "application/vnd.oci.image.layer.v1.tar+gzip"
	image := addBlob(mustJSON(t, map[string]interface{}{"schemaVersion": 2, "mediaType": "application/vnd.oci.image.manifest.v1+json", "config": config, "layers": []interface{}{layer}}))
	image["mediaType"] = "application/vnd.oci.image.manifest.v1+json"
	image["platform"] = map[string]string{"os": "linux", "architecture": "amd64"}
	files["images/index.json"] = mustJSON(t, map[string]interface{}{"schemaVersion": 2, "manifests": []interface{}{image}})
	files["images/oci-layout"] = []byte(`{"imageLayoutVersion":"1.0.0"}`)
	manifest := Manifest{SchemaVersion: 1, Kind: KindPlatform, Version: "v6.12.0-patch.1", PlatformRange: ">=6.12.0, <6.13.0", Protocol: 1, KeyID: "test-publisher", Architectures: []string{"amd64"}, Components: map[string]Image{"rbd-api": {Reference: "registry.example/rbd-api:v6.12.0-patch.1@" + image["digest"].(string), Architectures: []string{"amd64"}}}, Files: map[string]File{}}
	return manifest, files
}

type tarMember struct {
	name string
	data []byte
	kind byte
	link string
}

func writeBundle(t *testing.T, manifest Manifest, files map[string][]byte, compression string, extras ...tarMember) (string, Options) {
	t.Helper()
	public, private, err := ed25519.GenerateKey(rand.Reader)
	if err != nil {
		t.Fatal(err)
	}
	manifest.Files = map[string]File{}
	for name, data := range files {
		manifest.Files[name] = File{SHA256: hashBytes(data), Size: int64(len(data))}
	}
	canonical, err := CanonicalManifest(manifest)
	if err != nil {
		t.Fatal(err)
	}
	var archive bytes.Buffer
	writer := tar.NewWriter(&archive)
	put := func(member tarMember) {
		kind := member.kind
		if kind == 0 {
			kind = tar.TypeReg
		}
		hdr := &tar.Header{Name: member.name, Mode: 0600, Typeflag: kind, Size: int64(len(member.data)), Linkname: member.link}
		if kind != tar.TypeReg {
			hdr.Size = 0
		}
		if err := writer.WriteHeader(hdr); err != nil {
			t.Fatal(err)
		}
		if hdr.Size > 0 {
			if _, err := writer.Write(member.data); err != nil {
				t.Fatal(err)
			}
		}
	}
	put(tarMember{name: "bundle.json", data: canonical})
	put(tarMember{name: "bundle.sig", data: []byte(base64.StdEncoding.EncodeToString(ed25519.Sign(private, canonical)))})
	for name, data := range files {
		put(tarMember{name: name, data: data})
	}
	for _, member := range extras {
		put(member)
	}
	if err := writer.Close(); err != nil {
		t.Fatal(err)
	}
	data := archive.Bytes()
	switch compression {
	case "gzip":
		var b bytes.Buffer
		w := gzip.NewWriter(&b)
		if _, err := w.Write(data); err != nil {
			t.Fatal(err)
		}
		if err := w.Close(); err != nil {
			t.Fatal(err)
		}
		data = b.Bytes()
	case "zstd":
		var b bytes.Buffer
		w, err := zstd.NewWriter(&b)
		if err != nil {
			t.Fatal(err)
		}
		if _, err = w.Write(data); err != nil {
			t.Fatal(err)
		}
		if err = w.Close(); err != nil {
			t.Fatal(err)
		}
		data = b.Bytes()
	}
	p := filepath.Join(t.TempDir(), "upload.tar")
	if err := os.WriteFile(p, data, 0600); err != nil {
		t.Fatal(err)
	}
	return p, Options{TrustedKeys: map[string]ed25519.PublicKey{manifest.KeyID: public}, PlatformVersion: "v6.12.0-release", Architectures: []string{"amd64"}}
}

// capability_id: rainbond.offline.bundle-verification
func TestInspectVerifiesSignedPlatformArchives(t *testing.T) {
	for _, compression := range []string{"tar", "gzip", "zstd"} {
		t.Run(compression, func(t *testing.T) {
			manifest, files := platformFixture(t)
			archive, opts := writeBundle(t, manifest, files, compression)
			dest := filepath.Join(t.TempDir(), "verified")
			bundle, err := Inspect(context.Background(), archive, dest, opts)
			if err != nil {
				t.Fatal(err)
			}
			if bundle.Manifest.Kind != KindPlatform || bundle.Directory != dest || bundle.ArchiveSHA256 == "" || bundle.ManifestSHA256 == "" {
				t.Fatalf("incomplete inspected bundle: %#v", bundle)
			}
			if bundle.Manifest.ImagesPath != "images" {
				t.Fatalf("OCI root = %q", bundle.Manifest.ImagesPath)
			}
		})
	}
}

// capability_id: rainbond.offline.bundle-verification
func TestInspectRejectsUnsafeAndUntrustedArchives(t *testing.T) {
	for _, test := range []struct {
		name   string
		alter  func(*Manifest, map[string][]byte, *Options)
		extras []tarMember
	}{
		{name: "unknown publisher", alter: func(_ *Manifest, _ map[string][]byte, o *Options) { o.TrustedKeys = nil }},
		{name: "platform mismatch", alter: func(_ *Manifest, _ map[string][]byte, o *Options) { o.PlatformVersion = "v6.13.0-release" }},
		{name: "missing architecture", alter: func(_ *Manifest, _ map[string][]byte, o *Options) { o.Architectures = []string{"arm64"} }},
		{name: "unknown component", alter: func(m *Manifest, _ map[string][]byte, _ *Options) { m.Components["mysql"] = m.Components["rbd-api"] }},
		{name: "missing required component", alter: func(m *Manifest, _ map[string][]byte, _ *Options) { m.RequiredComponents = []string{"rbd-chaos"} }},
		{name: "mutable reference", alter: func(m *Manifest, _ map[string][]byte, _ *Options) {
			m.Components["rbd-api"] = Image{Reference: "registry.example/rbd-api:latest", Architectures: []string{"amd64"}}
		}},
		{name: "unknown protocol", alter: func(m *Manifest, _ map[string][]byte, _ *Options) { m.Protocol = 2 }},
		{name: "undeclared payload", extras: []tarMember{{name: "unlisted.txt", data: []byte("unexpected")}}},
		{name: "path traversal", extras: []tarMember{{name: "../escaped", data: []byte("escape")}}},
		{name: "absolute path", extras: []tarMember{{name: "/tmp/escaped", data: []byte("escape")}}},
		{name: "windows traversal", extras: []tarMember{{name: `..\escaped`, data: []byte("escape")}}},
		{name: "duplicate member", extras: []tarMember{{name: "bundle.json", data: []byte("{}")}}},
		{name: "symlink", extras: []tarMember{{name: "linked", kind: tar.TypeSymlink, link: "/tmp"}}},
		{name: "hardlink", extras: []tarMember{{name: "linked", kind: tar.TypeLink, link: "bundle.json"}}},
		{name: "device", extras: []tarMember{{name: "device", kind: tar.TypeChar}}},
		{name: "expanded limit", alter: func(_ *Manifest, _ map[string][]byte, o *Options) { o.Limits.MaxExpandedBytes = 100 }},
		{name: "member limit", alter: func(_ *Manifest, _ map[string][]byte, o *Options) { o.Limits.MaxFiles = 2 }},
	} {
		t.Run(test.name, func(t *testing.T) {
			manifest, files := platformFixture(t)
			var opts Options
			if test.alter != nil {
				test.alter(&manifest, files, &opts)
			}
			archive, actual := writeBundle(t, manifest, files, "gzip", test.extras...)
			if test.alter != nil {
				test.alter(&manifest, files, &actual)
			}
			dest := filepath.Join(t.TempDir(), "verified")
			if _, err := Inspect(context.Background(), archive, dest, actual); err == nil {
				t.Fatal("unsafe archive accepted")
			}
			if _, err := os.Stat(dest); !os.IsNotExist(err) {
				t.Fatalf("failed inspection left destination behind: %v", err)
			}
		})
	}
}

// capability_id: rainbond.offline.bundle-verification
func TestInspectRejectsOCIContentNotBoundToTheSignedImage(t *testing.T) {
	for _, mode := range []string{"missing image", "lying platform", "broken blob name", "unreachable image"} {
		t.Run(mode, func(t *testing.T) {
			m, files := platformFixture(t)
			switch mode {
			case "missing image":
				image := m.Components["rbd-api"]
				image.Reference = "registry.example/rbd-api:v1@sha256:" + strings.Repeat("1", 64)
				m.Components["rbd-api"] = image
			case "lying platform":
				image := m.Components["rbd-api"]
				image.Architectures = []string{"arm64"}
				m.Components["rbd-api"] = image
			case "broken blob name":
				for name := range files {
					if strings.Contains(name, "/blobs/") {
						files[name] = []byte("different content")
						break
					}
				}
			case "unreachable image":
				files["images/index.json"] = []byte(`{"schemaVersion":2,"manifests":[]}`)
			}
			archive, opts := writeBundle(t, m, files, "tar")
			if _, err := Inspect(context.Background(), archive, filepath.Join(t.TempDir(), "out"), opts); err == nil {
				t.Fatal("invalid OCI graph accepted")
			}
		})
	}
}

func buildInventoryFixture(t *testing.T) (Manifest, map[string][]byte, map[string]interface{}) {
	t.Helper()
	m, files := platformFixture(t)
	m.Kind = KindBuildEnvironment
	m.Components = nil
	m.Version = "2026.12.1"
	ref := "registry.example/environment:v1@" + strings.Split(mustImageReference(files), "@")[1]
	dependencies := []byte("verified dependency archive bytes")
	files["packages/cnb-packages-amd64.tar.gz"] = dependencies
	languages := map[string][]constants.CNBVersion{}
	arches := map[string][]string{}
	for _, language := range []string{"java", "nodejs", "python", "golang", "dotnet", "php"} {
		languages[language] = []constants.CNBVersion{{Version: map[string]string{"java": "17", "nodejs": "22.1.0", "python": "3.13", "golang": "1.26", "dotnet": "8.0", "php": "8.3"}[language], Default: true}}
		arches[language] = []string{"amd64"}
	}
	cnb := map[string]interface{}{"schema_version": 1, "release": "v6.13.0-release", "images": map[string]string{"builder": ref, "run": ref, "php_builder": ref, "php_run": ref, "buildkit": ref}, "languages": languages, "language_architectures": arches, "image_architectures": map[string][]string{"builder": {"amd64"}, "run": {"amd64"}, "php_builder": {"amd64"}, "php_run": {"amd64"}, "buildkit": {"amd64"}}, "nginx_buildpack_version": "1.3.8", "lock_sha256": strings.Repeat("a", 64), "packages": []CNBPackage{{Name: "cnb-packages-amd64.tar.gz", Kind: "dependencies", Architecture: "amd64", SHA256: hashBytes(dependencies), Size: int64(len(dependencies))}}, "generated_files": map[string]string{"util/constants/cnb_release_generated.go": "example"}, "evidence_note": "来源保持 Unicode and <html>"}
	files["cnb-release.json"] = mustJSON(t, cnb)
	files["cnb-release.json.sha256"] = []byte(hashBytes(files["cnb-release.json"]) + "  cnb-release.json\n")
	return m, files, cnb
}

// capability_id: rainbond.offline.bundle-verification
func TestInspectReadsExistingCNBInventory(t *testing.T) {
	m, files, _ := buildInventoryFixture(t)
	archive, opts := writeBundle(t, m, files, "gzip")
	bundle, err := Inspect(context.Background(), archive, filepath.Join(t.TempDir(), "out"), opts)
	if err != nil {
		t.Fatal(err)
	}
	if bundle.CNB == nil || bundle.CNB.Release != "v6.13.0-release" || bundle.CNB.Languages["nodejs"][0].Version != "22.1.0" {
		t.Fatalf("CNB inventory not loaded: %#v", bundle.CNB)
	}
	if bundle.CNB.RawManifestSHA256 != hashBytes(files["cnb-release.json"]) || bundle.CNB.SemanticSHA256 == bundle.CNB.RawManifestSHA256 || bundle.CNB.SemanticSHA256 == "" {
		t.Fatal("raw/semantic identities are missing or conflated")
	}
}

func mustImageReference(files map[string][]byte) string {
	var index struct {
		Manifests []struct {
			Digest string `json:"digest"`
		} `json:"manifests"`
	}
	_ = json.Unmarshal(files["images/index.json"], &index)
	return "registry.example/image:v1@" + index.Manifests[0].Digest
}

// capability_id: rainbond.offline.bundle-verification
func TestExtractTarHonorsCancellationAndExistingDestination(t *testing.T) {
	m, files := platformFixture(t)
	archive, opts := writeBundle(t, m, files, "tar")
	ctx, cancel := context.WithCancel(context.Background())
	cancel()
	if _, err := Inspect(ctx, archive, filepath.Join(t.TempDir(), "out"), opts); err == nil {
		t.Fatal("cancelled inspection succeeded")
	}
	dest := t.TempDir()
	sentinel := filepath.Join(dest, "keep")
	if err := os.WriteFile(sentinel, []byte("original"), 0600); err != nil {
		t.Fatal(err)
	}
	if err := ExtractTar(context.Background(), archive, dest, Limits{}); err == nil {
		t.Fatal("existing destination accepted")
	}
	data, err := os.ReadFile(sentinel)
	if err != nil || string(data) != "original" {
		t.Fatal("existing destination modified")
	}
}
