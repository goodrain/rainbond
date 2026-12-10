package offlinepackager

import (
	"archive/tar"
	"context"
	"crypto/ed25519"
	"crypto/rand"
	"crypto/sha256"
	"crypto/x509"
	"encoding/base64"
	"encoding/hex"
	"encoding/json"
	"encoding/pem"
	"io"
	"os"
	"path/filepath"
	"testing"

	"github.com/goodrain/rainbond/pkg/offlinebundle"
)

// capability_id: rainbond.offline-package.publish
func TestBuildCreatesContentBoundSignedArchive(t *testing.T) {
	public, private, err := ed25519.GenerateKey(rand.Reader)
	if err != nil {
		t.Fatal(err)
	}
	root := t.TempDir()
	source := filepath.Join(root, "source")
	if err := os.MkdirAll(filepath.Join(source, "images"), 0700); err != nil {
		t.Fatal(err)
	}
	content := []byte("actual payload")
	jsonData := func(value interface{}) []byte {
		body, err := json.Marshal(value)
		if err != nil {
			t.Fatal(err)
		}
		return body
	}
	files := map[string][]byte{}
	blob := func(data []byte, media string) map[string]interface{} {
		sum := sha256.Sum256(data)
		digest := hex.EncodeToString(sum[:])
		files["images/blobs/sha256/"+digest] = data
		return map[string]interface{}{"digest": "sha256:" + digest, "size": len(data), "mediaType": media}
	}
	config := blob([]byte(`{"architecture":"amd64","os":"linux","config":{}}`), "application/vnd.oci.image.config.v1+json")
	layer := blob(content, "application/vnd.oci.image.layer.v1.tar+gzip")
	image := blob(jsonData(map[string]interface{}{"schemaVersion": 2, "mediaType": "application/vnd.oci.image.manifest.v1+json", "config": config, "layers": []interface{}{layer}}), "application/vnd.oci.image.manifest.v1+json")
	image["platform"] = map[string]string{"os": "linux", "architecture": "amd64"}
	files["images/index.json"] = jsonData(map[string]interface{}{"schemaVersion": 2, "manifests": []interface{}{image}})
	files["images/oci-layout"] = []byte(`{"imageLayoutVersion":"1.0.0"}`)
	for name, body := range files {
		file := filepath.Join(source, name)
		if err := os.MkdirAll(filepath.Dir(file), 0700); err != nil {
			t.Fatal(err)
		}
		if err := os.WriteFile(file, body, 0600); err != nil {
			t.Fatal(err)
		}
	}
	manifest := offlinebundle.Manifest{SchemaVersion: 1, Kind: offlinebundle.KindPlatform, Version: "v6.12.0-patch.1", PlatformRange: ">=6.12.0, <6.13.0", Protocol: 1, KeyID: "test-publisher", Architectures: []string{"amd64"}, Components: map[string]offlinebundle.Image{"rbd-api": {Reference: "registry.example/rbd-api:patch@" + image["digest"].(string), Architectures: []string{"amd64"}}}}
	output := filepath.Join(root, "update.tar")
	result, err := Build(context.Background(), source, manifest, private, output)
	if err != nil {
		t.Fatal(err)
	}
	file, err := os.Open(output)
	if err != nil {
		t.Fatal(err)
	}
	defer file.Close()
	members := map[string][]byte{}
	reader := tar.NewReader(file)
	for {
		header, err := reader.Next()
		if err == io.EOF {
			break
		}
		if err != nil {
			t.Fatal(err)
		}
		members[header.Name], err = io.ReadAll(reader)
		if err != nil {
			t.Fatal(err)
		}
	}
	var actual offlinebundle.Manifest
	if err := json.Unmarshal(members["bundle.json"], &actual); err != nil {
		t.Fatal(err)
	}
	canonical, err := offlinebundle.CanonicalManifest(actual)
	if err != nil {
		t.Fatal(err)
	}
	signature, err := base64.StdEncoding.DecodeString(string(members["bundle.sig"]))
	if err != nil || !ed25519.Verify(public, canonical, signature) {
		t.Fatal("archive signature did not verify")
	}
	sum := sha256.Sum256(content)
	if got := actual.Files["images/blobs/sha256/"+hex.EncodeToString(sum[:])]; got.SHA256 != hex.EncodeToString(sum[:]) || got.Size != int64(len(content)) {
		t.Fatalf("incorrect payload declaration: %+v", got)
	}
	if result.Files != len(files) || result.SHA256 == "" {
		t.Fatal("missing published archive identity")
	}
	again, err := Build(context.Background(), source, manifest, private, filepath.Join(root, "same-content.tar"))
	if err != nil || again.SHA256 != result.SHA256 {
		t.Fatal("identical payload and manifest must produce the same archive")
	}
	if _, err := Build(context.Background(), source, manifest, private, output); err == nil {
		t.Fatal("existing archive was overwritten")
	}
}

// capability_id: rainbond.offline-package.publish
func TestBuildRejectsLinksAndSourceOverlappingOutput(t *testing.T) {
	_, key, err := ed25519.GenerateKey(rand.Reader)
	if err != nil {
		t.Fatal(err)
	}
	for _, scenario := range []string{"symlink", "output-in-source", "reserved-metadata", "cancelled"} {
		t.Run(scenario, func(t *testing.T) {
			root := t.TempDir()
			source := filepath.Join(root, "source")
			if err := os.Mkdir(source, 0700); err != nil {
				t.Fatal(err)
			}
			if err := os.WriteFile(filepath.Join(source, "payload"), []byte("payload"), 0600); err != nil {
				t.Fatal(err)
			}
			output := filepath.Join(root, "bundle.tar")
			ctx := context.Background()
			switch scenario {
			case "symlink":
				if err := os.Symlink("payload", filepath.Join(source, "alias")); err != nil {
					t.Fatal(err)
				}
			case "output-in-source":
				output = filepath.Join(source, "bundle.tar")
			case "reserved-metadata":
				if err := os.WriteFile(filepath.Join(source, "bundle.sig"), []byte("unexpected"), 0600); err != nil {
					t.Fatal(err)
				}
			case "cancelled":
				var cancel context.CancelFunc
				ctx, cancel = context.WithCancel(ctx)
				cancel()
			}
			if _, err := Build(ctx, source, offlinebundle.Manifest{KeyID: "publisher"}, key, output); err == nil {
				t.Fatal("unsafe source was accepted")
			}
			if _, err := os.Stat(output); !os.IsNotExist(err) {
				t.Fatal("failed package left an output archive")
			}
		})
	}
}

func TestLoadPrivateKeyRejectsInvalidAndMismatchedKeys(t *testing.T) {
	_, key, err := ed25519.GenerateKey(rand.Reader)
	if err != nil {
		t.Fatal(err)
	}
	root := t.TempDir()
	p := filepath.Join(root, "publisher-key")
	for _, data := range [][]byte{[]byte("invalid"), append([]byte(nil), key...)} {
		if len(data) == ed25519.PrivateKeySize {
			data[len(data)-1] ^= 1
		}
		if err := os.WriteFile(p, data, 0600); err != nil {
			t.Fatal(err)
		}
		if _, err := LoadPrivateKey(p); err == nil {
			t.Fatal("invalid key was accepted")
		}
	}
	if err := os.WriteFile(p, key.Seed(), 0600); err != nil {
		t.Fatal(err)
	}
	loaded, err := LoadPrivateKey(p)
	if err != nil || !loaded.Equal(key) {
		t.Fatal("valid publisher seed did not load")
	}
}

func TestLoadPrivateKeySupportsPKCS8AndRejectsExposedKeyFiles(t *testing.T) {
	_, key, err := ed25519.GenerateKey(rand.Reader)
	if err != nil {
		t.Fatal(err)
	}
	der, err := x509.MarshalPKCS8PrivateKey(key)
	if err != nil {
		t.Fatal(err)
	}
	root := t.TempDir()
	name := filepath.Join(root, "publisher")
	if err := os.WriteFile(name, pem.EncodeToMemory(&pem.Block{Type: "PRIVATE KEY", Bytes: der}), 0600); err != nil {
		t.Fatal(err)
	}
	loaded, err := LoadPrivateKey(name)
	if err != nil || !loaded.Equal(key) {
		t.Fatal("PKCS8 publisher key failed to load")
	}
	if err := os.Chmod(name, 0644); err != nil {
		t.Fatal(err)
	}
	if _, err := LoadPrivateKey(name); err == nil {
		t.Fatal("world-readable private key accepted")
	}
	if err := os.Chmod(name, 0600); err != nil {
		t.Fatal(err)
	}
	link := filepath.Join(root, "linked-key")
	if err := os.Symlink(name, link); err != nil {
		t.Fatal(err)
	}
	if _, err := LoadPrivateKey(link); err == nil {
		t.Fatal("private key symlink accepted")
	}
}

// capability_id: rainbond.offline-package.publish
func TestBuildDoesNotPublishInvalidBundle(t *testing.T) {
	_, key, err := ed25519.GenerateKey(rand.Reader)
	if err != nil {
		t.Fatal(err)
	}
	root := t.TempDir()
	source := filepath.Join(root, "source")
	if err := os.Mkdir(source, 0700); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(source, "unexpected-payload"), []byte("not an OCI image"), 0600); err != nil {
		t.Fatal(err)
	}
	output := filepath.Join(root, "invalid.tar")
	manifest := offlinebundle.Manifest{SchemaVersion: 1, Kind: offlinebundle.KindPlatform, Protocol: 1, Version: "v6.12.0", PlatformRange: ">=6.12.0", KeyID: "test-publisher", Architectures: []string{"amd64"}}
	if _, err := Build(context.Background(), source, manifest, key, output); err == nil {
		t.Fatal("invalid offline package was signed and published")
	}
	if _, err := os.Stat(output); !os.IsNotExist(err) {
		t.Fatal("invalid output was left behind")
	}
	entries, err := os.ReadDir(root)
	if err != nil {
		t.Fatal(err)
	}
	if len(entries) != 1 || entries[0].Name() != "source" {
		t.Fatal("temporary validation files were not removed")
	}
}

func TestLoadPrivateKeyRejectsInvalidPEMEnvelopes(t *testing.T) {
	root := t.TempDir()
	for _, data := range [][]byte{
		pem.EncodeToMemory(&pem.Block{Type: "PUBLIC KEY", Bytes: []byte("wrong kind")}),
		pem.EncodeToMemory(&pem.Block{Type: "PRIVATE KEY", Bytes: []byte("invalid DER")}),
		append(pem.EncodeToMemory(&pem.Block{Type: "PRIVATE KEY", Bytes: []byte("invalid DER")}), []byte("trailing data")...),
	} {
		name := filepath.Join(root, "invalid")
		if err := os.WriteFile(name, data, 0600); err != nil {
			t.Fatal(err)
		}
		if _, err := LoadPrivateKey(name); err == nil {
			t.Fatal("invalid PEM key accepted")
		}
	}
}

func TestBuildRequiresPublisherAndNonEmptyPayloadDirectory(t *testing.T) {
	_, private, err := ed25519.GenerateKey(rand.Reader)
	if err != nil {
		t.Fatal(err)
	}
	for _, scenario := range []string{"no publisher", "invalid key", "not a directory", "empty payload"} {
		t.Run(scenario, func(t *testing.T) {
			root := t.TempDir()
			source := filepath.Join(root, "source")
			if err := os.Mkdir(source, 0700); err != nil {
				t.Fatal(err)
			}
			manifest := offlinebundle.Manifest{KeyID: "test-publisher"}
			key := private
			switch scenario {
			case "no publisher":
				manifest.KeyID = ""
			case "invalid key":
				key = nil
			case "not a directory":
				source = filepath.Join(root, "regular-file")
				if err := os.WriteFile(source, []byte("payload"), 0600); err != nil {
					t.Fatal(err)
				}
			}
			if _, err := Build(context.Background(), source, manifest, key, filepath.Join(root, "result.tar")); err == nil {
				t.Fatal("incomplete publisher input accepted")
			}
		})
	}
}
