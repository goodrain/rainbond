// Package cnbruntime describes the catalog compiled from validated release outputs.
// It never inspects, downloads, or treats a mutable image tag as verified evidence.
package cnbruntime

import (
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"strings"

	"github.com/goodrain/rainbond/util/constants"
)

// LegacyRelease marks binaries that compile their CNB catalog and images in
// directly, without a generated release manifest and lock.
const LegacyRelease = "legacy-bootstrap"

// Images pairs the build and runtime images for a language.
type Images struct {
	Builder string `json:"builder"`
	Run     string `json:"run"`
}

// Language describes supported runtimes and their verified environment identity.
type Language struct {
	Images                 *Images                `json:"images,omitempty"`
	State                  string                 `json:"state"`
	Identity               string                 `json:"identity,omitempty"`
	Versions               []constants.CNBVersion `json:"versions"`
	SupportedArchitectures []string               `json:"supported_architectures"`
	BuilderDigest          string                 `json:"builder_digest,omitempty"`
	RunDigest              string                 `json:"run_digest,omitempty"`
}

// Capabilities reports one process's effective CNB inventory.
type Capabilities struct {
	Version        int                 `json:"version"`
	ReleaseVersion string              `json:"release_version"`
	ManifestSHA256 string              `json:"manifest_sha256"`
	LockSHA256     string              `json:"lock_sha256"`
	Languages      map[string]Language `json:"languages"`
	Bootstrap      *Bootstrap          `json:"bootstrap,omitempty"`
}

// New compares the final configured image references with the generated expected
// pins. Registry aliases are equivalent only when their immutable digests agree.
// ManifestSHA256 is the platform_sync semantic snapshot identity, not a raw file hash.
//
// A legacy release has no manifest or lock. Its catalog was compiled together
// with its default images, so it is verified exactly when the final
// configuration still uses those compiled defaults; any override stays unknown.
func New(release, manifest, lock string, catalog map[string]Language, expected, actual map[string]Images) Capabilities {
	result := Capabilities{Version: 1, ReleaseVersion: release, ManifestSHA256: manifest, LockSHA256: lock, Languages: map[string]Language{}}
	legacy := release == LegacyRelease && manifest == "" && lock == ""
	for key, value := range catalog {
		value.Versions = append([]constants.CNBVersion{}, value.Versions...)
		value.SupportedArchitectures = append([]string{}, value.SupportedArchitectures...)
		value.State, value.Identity = "unknown", ""
		value.BuilderDigest, value.RunDigest = digest(actual[key].Builder), digest(actual[key].Run)
		var encoded []byte
		switch {
		case legacy:
			if actual[key].Builder != "" && actual[key].Run != "" && actual[key] == expected[key] {
				encoded, _ = json.Marshal(struct {
					Release  string
					Key      string
					Images   Images
					Language Language
				}{release, key, actual[key], value})
			}
		case validSHA(manifest) && validSHA(lock) && value.BuilderDigest != "" && value.RunDigest != "" &&
			value.BuilderDigest == digest(expected[key].Builder) && value.RunDigest == digest(expected[key].Run):
			encoded, _ = json.Marshal(struct {
				Manifest, Lock string
				Key            string
				Language       Language
			}{manifest, lock, key, value})
		}
		if encoded != nil {
			value.State = "verified"
			hash := sha256.Sum256(encoded)
			value.Identity = hex.EncodeToString(hash[:])
		}
		result.Languages[key] = value
	}
	return result
}

func validSHA(value string) bool {
	if len(value) != 64 {
		return false
	}
	_, err := hex.DecodeString(value)
	return err == nil
}

func digest(image string) string {
	parts := strings.Split(image, "@sha256:")
	if len(parts) != 2 || !validSHA(parts[1]) {
		return ""
	}
	return "sha256:" + strings.ToLower(parts[1])
}

// CompiledCatalog returns the built-in inventory used before importing an environment.
func CompiledCatalog() map[string]Language {
	result := map[string]Language{}
	for _, language := range []string{"java", "nodejs", "golang", "python", "dotnet", "php"} {
		result[language] = Language{Versions: constants.CNBVersions(language), SupportedArchitectures: constants.CNBArchitectures(language)}
	}
	return result
}
