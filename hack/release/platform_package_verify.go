// platform_package_verify authenticates an already packed archive against the
// independently provisioned public trust. It never opens a publisher private key.
package main

import (
	"bytes"
	"context"
	"crypto/ed25519"
	"crypto/sha256"
	"encoding/base64"
	"encoding/hex"
	"encoding/json"
	"errors"
	"flag"
	"fmt"
	"io"
	"os"
	"path/filepath"
	"reflect"
	"regexp"

	"github.com/goodrain/rainbond/pkg/offlinebundle"
)

const metadataLimit int64 = 8 << 20

var keyIDPattern = regexp.MustCompile(`^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$`)
var shaPattern = regexp.MustCompile(`^[a-f0-9]{64}$`)

type verification struct {
	SchemaVersion        int                            `json:"schema_version"`
	Kind                 string                         `json:"kind"`
	Verified             bool                           `json:"verified"`
	ArchiveSHA256        string                         `json:"archive_sha256"`
	ArchiveSize          int64                          `json:"archive_size"`
	Files                int                            `json:"files"`
	BundleManifestSHA256 string                         `json:"bundle_manifest_sha256"`
	PublicTrustSHA256    string                         `json:"public_trust_sha256"`
	Version              string                         `json:"version"`
	KeyID                string                         `json:"key_id"`
	PlatformRange        string                         `json:"platform_range"`
	Architectures        []string                       `json:"architectures"`
	Components           map[string]offlinebundle.Image `json:"components"`
}

func checksum(raw []byte) string {
	sum := sha256.Sum256(raw)
	return hex.EncodeToString(sum[:])
}

func readRegular(name string, limit int64) ([]byte, error) {
	info, err := os.Lstat(name)
	if err != nil || !info.Mode().IsRegular() || info.Size() <= 0 || info.Size() > limit {
		return nil, errors.New("bounded regular verification input required")
	}
	file, err := os.Open(name)
	if err != nil {
		return nil, errors.New("cannot read verification input")
	}
	defer file.Close()
	raw, err := io.ReadAll(io.LimitReader(file, limit+1))
	if err != nil || int64(len(raw)) > limit || int64(len(raw)) != info.Size() {
		return nil, errors.New("verification input changed or exceeded its bound")
	}
	return raw, nil
}

func decodeManifest(raw []byte) (offlinebundle.Manifest, error) {
	var value offlinebundle.Manifest
	decoder := json.NewDecoder(bytes.NewReader(raw))
	decoder.DisallowUnknownFields()
	if err := decoder.Decode(&value); err != nil {
		return value, errors.New("invalid strict platform manifest configuration")
	}
	if decoder.Decode(new(interface{})) != io.EOF {
		return value, errors.New("one platform manifest JSON document required")
	}
	return value, nil
}

func trustedKeys(raw []byte) (map[string]ed25519.PublicKey, error) {
	decoder := json.NewDecoder(bytes.NewReader(raw))
	opening, err := decoder.Token()
	if err != nil || opening != json.Delim('{') {
		return nil, errors.New("public trust must be a key-id object")
	}
	keys := map[string]ed25519.PublicKey{}
	for decoder.More() {
		name, err := decoder.Token()
		id, ok := name.(string)
		if err != nil || !ok || !keyIDPattern.MatchString(id) {
			return nil, errors.New("invalid external public key id")
		}
		if _, duplicate := keys[id]; duplicate {
			return nil, errors.New("duplicate external public key id")
		}
		var encoded string
		if err := decoder.Decode(&encoded); err != nil {
			return nil, errors.New("invalid external public key encoding")
		}
		key, err := base64.StdEncoding.Strict().DecodeString(encoded)
		if err != nil || len(key) != ed25519.PublicKeySize {
			return nil, errors.New("external Ed25519 public key must contain 32 bytes")
		}
		keys[id] = ed25519.PublicKey(key)
	}
	if closing, err := decoder.Token(); err != nil || closing != json.Delim('}') || decoder.Decode(new(interface{})) != io.EOF || len(keys) == 0 {
		return nil, errors.New("one nonempty public trust object required")
	}
	return keys, nil
}

func validScope(expected offlinebundle.Manifest) bool {
	names := []string{"rbd-api", "rbd-app-ui", "rbd-chaos", "rbd-worker"}
	arches := expected.Architectures
	validArchitectures := reflect.DeepEqual(arches, []string{"amd64", "arm64"}) || reflect.DeepEqual(arches, []string{"amd64"}) || reflect.DeepEqual(arches, []string{"arm64"})
	if expected.SchemaVersion != 1 || expected.Protocol != 1 || expected.Kind != offlinebundle.KindPlatform || !validArchitectures || expected.ImagesPath != "images" || expected.CNBManifest != "" || expected.DependenciesPath != "" || len(expected.Files) != 0 || len(expected.Components) != len(names) || !reflect.DeepEqual(expected.RequiredComponents, names) {
		return false
	}
	for _, name := range names {
		image, exists := expected.Components[name]
		if !exists || !reflect.DeepEqual(image.Architectures, arches) {
			return false
		}
	}
	return true
}

func verify(archive, trust, trustSHA, configuration string) (*verification, error) {
	if !shaPattern.MatchString(trustSHA) {
		return nil, errors.New("independent public trust SHA256 required")
	}
	rawTrust, err := readRegular(trust, metadataLimit)
	if err != nil {
		return nil, err
	}
	if checksum(rawTrust) != trustSHA {
		return nil, errors.New("external public trust SHA256 differs")
	}
	keys, err := trustedKeys(rawTrust)
	if err != nil {
		return nil, err
	}
	rawConfiguration, err := readRegular(configuration, metadataLimit)
	if err != nil {
		return nil, err
	}
	expected, err := decodeManifest(rawConfiguration)
	if err != nil {
		return nil, err
	}
	if !validScope(expected) {
		return nil, errors.New("exact four-component platform and declared architecture scope required")
	}
	workspace, err := os.MkdirTemp("", "platform-public-trust-verify-")
	if err != nil {
		return nil, errors.New("cannot create owned verification workspace")
	}
	defer os.RemoveAll(workspace)
	bundle, err := offlinebundle.Inspect(context.Background(), archive, filepath.Join(workspace, "contents"), offlinebundle.Options{
		TrustedKeys: keys, Architectures: expected.Architectures,
		Limits: offlinebundle.Limits{MaxArchiveBytes: 40 << 30, MaxExpandedBytes: (64 << 30) + (16 << 20), MaxFileBytes: 64 << 30, MaxMetadataBytes: metadataLimit, MaxFiles: 100002},
	})
	if err != nil {
		return nil, fmt.Errorf("external public-trust signature/content inspection: %w", err)
	}
	rawManifest, err := readRegular(filepath.Join(bundle.Directory, "bundle.json"), metadataLimit)
	if err != nil {
		return nil, err
	}
	actual, err := decodeManifest(rawManifest)
	if err != nil {
		return nil, err
	}
	wanted := expected
	wanted.Files = actual.Files
	if !reflect.DeepEqual(actual, wanted) {
		return nil, errors.New("verified signed manifest differs from the prepared source")
	}
	info, err := os.Stat(archive)
	if err != nil {
		return nil, errors.New("verified archive became unavailable")
	}
	return &verification{SchemaVersion: 1, Kind: "rainbond-platform-package-verification", Verified: true,
		ArchiveSHA256: bundle.ArchiveSHA256, ArchiveSize: info.Size(), Files: len(actual.Files),
		BundleManifestSHA256: checksum(rawManifest), PublicTrustSHA256: checksum(rawTrust),
		Version: actual.Version, KeyID: actual.KeyID, PlatformRange: actual.PlatformRange,
		Architectures: actual.Architectures, Components: actual.Components}, nil
}

func main() {
	archive := flag.String("archive", "", "Original platform archive")
	trust := flag.String("public-trust", "", "Independently provisioned external public trust JSON")
	trustSHA := flag.String("public-trust-sha256", "", "Independently fixed original public trust SHA256")
	configuration := flag.String("manifest", "", "Original prepared platform manifest configuration JSON")
	flag.Parse()
	if *archive == "" || *trust == "" || *trustSHA == "" || *configuration == "" || flag.NArg() != 0 {
		flag.Usage()
		os.Exit(2)
	}
	result, err := verify(*archive, *trust, *trustSHA, *configuration)
	if err != nil {
		fmt.Fprintln(os.Stderr, "platform package verification rejected:", err)
		os.Exit(1)
	}
	if err := json.NewEncoder(os.Stdout).Encode(result); err != nil {
		fmt.Fprintln(os.Stderr, "cannot write public verification summary")
		os.Exit(1)
	}
}
