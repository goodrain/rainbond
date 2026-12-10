package offlinebundle

import (
	"archive/tar"
	"bytes"
	"context"
	"encoding/json"
	"io"
	"os"
	"path/filepath"
	"strings"
	"testing"

	"github.com/goodrain/rainbond/util/constants"
)

func rewriteArchive(t *testing.T, filename string, rewrite func(string, []byte) []byte) {
	t.Helper()
	data, err := os.ReadFile(filename)
	if err != nil {
		t.Fatal(err)
	}
	reader := tar.NewReader(bytes.NewReader(data))
	var archive bytes.Buffer
	writer := tar.NewWriter(&archive)
	for {
		hdr, err := reader.Next()
		if err == io.EOF {
			break
		}
		if err != nil {
			t.Fatal(err)
		}
		body, err := io.ReadAll(reader)
		if err != nil {
			t.Fatal(err)
		}
		body = rewrite(hdr.Name, body)
		hdr.Size = int64(len(body))
		if err := writer.WriteHeader(hdr); err != nil {
			t.Fatal(err)
		}
		if _, err := writer.Write(body); err != nil {
			t.Fatal(err)
		}
	}
	if err := writer.Close(); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filename, archive.Bytes(), 0600); err != nil {
		t.Fatal(err)
	}
}

// capability_id: rainbond.offline.bundle-verification
func TestInspectDetectsPostSigningMutation(t *testing.T) {
	for _, mode := range []string{"signature", "payload", "duplicate JSON key", "unknown manifest field", "trailing JSON", "invalid JSON"} {
		t.Run(mode, func(t *testing.T) {
			m, files := platformFixture(t)
			archive, opts := writeBundle(t, m, files, "tar")
			rewriteArchive(t, archive, func(name string, data []byte) []byte {
				switch mode {
				case "signature":
					if name == "bundle.sig" {
						return []byte(strings.Repeat("A", 88))
					}
				case "payload":
					if name == "images/oci-layout" {
						return []byte("unexpected bytes")
					}
				case "duplicate JSON key":
					if name == "bundle.json" {
						return append([]byte(`{"schema_version":1,`), data[1:]...)
					}
				case "unknown manifest field":
					if name == "bundle.json" {
						return append([]byte(`{"run_script":"escape",`), data[1:]...)
					}
				case "trailing JSON":
					if name == "bundle.json" {
						return append(data, []byte(` {}`)...)
					}
				case "invalid JSON":
					if name == "bundle.json" {
						return []byte(`{`)
					}
				}
				return data
			})
			if _, err := Inspect(context.Background(), archive, filepath.Join(t.TempDir(), "out"), opts); err == nil {
				t.Fatal("mutated package accepted")
			}
		})
	}
}

// capability_id: rainbond.offline.bundle-verification
func TestInspectRejectsInconsistentCNBInventory(t *testing.T) {
	for _, test := range []struct {
		name  string
		alter func(map[string]interface{}, map[string][]byte)
	}{
		{"language missing", func(c map[string]interface{}, _ map[string][]byte) {
			delete(c["languages"].(map[string][]constants.CNBVersion), "java")
		}},
		{"unsupported language", func(c map[string]interface{}, _ map[string][]byte) {
			c["languages"].(map[string][]constants.CNBVersion)["rust"] = []constants.CNBVersion{{Version: "1.0", Default: true}}
		}},
		{"no default", func(c map[string]interface{}, _ map[string][]byte) {
			c["languages"].(map[string][]constants.CNBVersion)["nodejs"][0].Default = false
		}},
		{"duplicate version", func(c map[string]interface{}, _ map[string][]byte) {
			v := c["languages"].(map[string][]constants.CNBVersion)
			v["java"] = append(v["java"], v["java"][0])
		}},
		{"invalid version", func(c map[string]interface{}, _ map[string][]byte) {
			c["languages"].(map[string][]constants.CNBVersion)["python"][0].Version = "3.14;exec"
		}},
		{"buildkit absent", func(c map[string]interface{}, _ map[string][]byte) {
			delete(c["images"].(map[string]string), "buildkit")
			delete(c["image_architectures"].(map[string][]string), "buildkit")
		}},
		{"image absent", func(c map[string]interface{}, _ map[string][]byte) { delete(c["images"].(map[string]string), "run") }},
		{"invalid image", func(c map[string]interface{}, _ map[string][]byte) {
			c["images"].(map[string]string)["run"] = "registry.example/run:latest"
		}},
		{"unknown image role", func(c map[string]interface{}, _ map[string][]byte) {
			c["images"].(map[string]string)["unexpected"] = c["images"].(map[string]string)["run"]
		}},
		{"buildkit wrong architecture", func(c map[string]interface{}, _ map[string][]byte) {
			c["image_architectures"].(map[string][]string)["buildkit"] = []string{"arm64"}
		}},
		{"missing image architecture", func(c map[string]interface{}, _ map[string][]byte) {
			delete(c["image_architectures"].(map[string][]string), "run")
		}},
		{"false language architecture", func(c map[string]interface{}, _ map[string][]byte) {
			c["language_architectures"].(map[string][]string)["java"] = []string{"arm64"}
		}},
		{"invalid nginx", func(c map[string]interface{}, _ map[string][]byte) { c["nginx_buildpack_version"] = "latest" }},
		{"lock missing", func(c map[string]interface{}, _ map[string][]byte) { c["lock_sha256"] = "" }},
		{"dependency missing", func(_ map[string]interface{}, f map[string][]byte) { delete(f, "packages/cnb-packages-amd64.tar.gz") }},
		{"dependency mismatched", func(c map[string]interface{}, _ map[string][]byte) {
			c["packages"].([]CNBPackage)[0].SHA256 = strings.Repeat("b", 64)
		}},
		{"dependency duplicate", func(c map[string]interface{}, _ map[string][]byte) {
			p := c["packages"].([]CNBPackage)
			c["packages"] = append(p, p[0])
		}},
		{"dependency unsupported", func(c map[string]interface{}, _ map[string][]byte) { c["packages"].([]CNBPackage)[0].Kind = "script" }},
		{"dependency absent arch", func(c map[string]interface{}, _ map[string][]byte) { c["packages"] = []CNBPackage{} }},
	} {
		t.Run(test.name, func(t *testing.T) {
			m, files, cnb := buildInventoryFixture(t)
			test.alter(cnb, files)
			files["cnb-release.json"] = mustJSON(t, cnb)
			files["cnb-release.json.sha256"] = []byte(hashBytes(files["cnb-release.json"]) + "  cnb-release.json\n")
			archive, opts := writeBundle(t, m, files, "tar")
			if _, err := Inspect(context.Background(), archive, filepath.Join(t.TempDir(), "out"), opts); err == nil {
				t.Fatal("inconsistent CNB inventory accepted")
			}
		})
	}
}

// capability_id: rainbond.offline.bundle-verification
func TestInspectPreservesOriginalMultiArchitectureImageIndex(t *testing.T) {
	m, files := platformFixture(t)
	var index ociDocument
	if err := json.Unmarshal(files["images/index.json"], &index); err != nil {
		t.Fatal(err)
	}
	amd64 := index.Manifests[0]
	armConfig := []byte(`{"architecture":"arm64","os":"linux","config":{}}`)
	configDigest := hashBytes(armConfig)
	files["images/blobs/sha256/"+configDigest] = armConfig
	armImage := mustJSON(t, map[string]interface{}{"schemaVersion": 2, "config": ociDescriptor{Digest: "sha256:" + configDigest, Size: int64(len(armConfig)), MediaType: "application/vnd.oci.image.config.v1+json"}, "layers": []interface{}{}})
	armDigest := hashBytes(armImage)
	files["images/blobs/sha256/"+armDigest] = armImage
	childIndex := mustJSON(t, map[string]interface{}{"schemaVersion": 2, "manifests": []ociDescriptor{amd64, {Digest: "sha256:" + armDigest, Size: int64(len(armImage)), MediaType: "application/vnd.oci.image.manifest.v1+json", Platform: ociPlatform{OS: "linux", Architecture: "arm64"}}}})
	indexDigest := hashBytes(childIndex)
	files["images/blobs/sha256/"+indexDigest] = childIndex
	files["images/index.json"] = mustJSON(t, map[string]interface{}{"schemaVersion": 2, "manifests": []ociDescriptor{{Digest: "sha256:" + indexDigest, Size: int64(len(childIndex)), MediaType: "application/vnd.oci.image.index.v1+json"}}})
	m.Architectures = []string{"amd64", "arm64"}
	m.Components["rbd-api"] = Image{Reference: "registry.example/rbd-api:v1@sha256:" + indexDigest, Architectures: m.Architectures}
	archive, opts := writeBundle(t, m, files, "tar")
	opts.Architectures = m.Architectures
	bundle, err := Inspect(context.Background(), archive, filepath.Join(t.TempDir(), "out"), opts)
	if err != nil {
		t.Fatal(err)
	}
	got, err := os.ReadFile(filepath.Join(bundle.Directory, "images/blobs/sha256", indexDigest))
	if err != nil || !bytes.Equal(got, childIndex) {
		t.Fatal("original index bytes changed")
	}
}

// capability_id: rainbond.offline.bundle-verification
func TestCNBSemanticEncodingMatchesReleaseGenerator(t *testing.T) {
	data, err := pythonCanonicalJSON(map[string]interface{}{"z": "来源 <😀>&", "a": []interface{}{true, json.Number("1"), nil}})
	if err != nil {
		t.Fatal(err)
	}
	want := `{"a":[true,1,null],"z":"\u6765\u6e90 <\ud83d\ude00>&"}`
	if string(data) != want {
		t.Fatalf("canonical JSON = %s, want %s", data, want)
	}
}
