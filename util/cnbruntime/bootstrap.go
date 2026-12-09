package cnbruntime

import (
	"fmt"
	"net/url"
	"strings"

	"github.com/Masterminds/semver/v3"
	"github.com/google/go-containerregistry/pkg/name"
)

// Bootstrap freezes the original process's compiled catalog and configured
// images for an already accepted build. Expected and actual images are kept
// separately so custom overrides retain unknown capability status.
type Bootstrap struct {
	SchemaVersion         int                 `json:"schema_version"`
	ReleaseVersion        string              `json:"release_version"`
	ManifestSHA256        string              `json:"manifest_sha256"`
	LockSHA256            string              `json:"lock_sha256"`
	Catalog               map[string]Language `json:"catalog"`
	ExpectedImages        map[string]Images   `json:"expected_images"`
	ActualImages          map[string]Images   `json:"actual_images"`
	DependencyMirror      string              `json:"dependency_mirror"`
	NginxBuildpackVersion string              `json:"nginx_buildpack_version"`
}

// Validate rejects incomplete metadata without promoting custom images to
// verified defaults. Capability derives trust from expected/actual equality.
func (b *Bootstrap) Validate() error {
	if b == nil || b.SchemaVersion != 1 || b.ReleaseVersion == "" || len(b.Catalog) == 0 || len(b.Catalog) > 6 {
		return fmt.Errorf("invalid frozen bootstrap environment")
	}
	if b.ReleaseVersion == LegacyRelease {
		if b.ManifestSHA256 != "" || b.LockSHA256 != "" {
			return fmt.Errorf("legacy bootstrap cannot acquire a release evidence identity")
		}
	} else if !validSHA(b.ManifestSHA256) || !validSHA(b.LockSHA256) {
		return fmt.Errorf("frozen release evidence is incomplete")
	}
	for lang, capability := range b.Catalog {
		switch lang {
		case "java", "nodejs", "python", "golang", "dotnet", "php":
		default:
			return fmt.Errorf("unsupported frozen language")
		}
		if len(capability.Versions) == 0 || len(capability.Versions) > 1000 || len(capability.SupportedArchitectures) == 0 {
			return fmt.Errorf("frozen language inventory is incomplete")
		}
		defaults := 0
		seen := map[string]bool{}
		for _, version := range capability.Versions {
			if _, err := semver.NewVersion(version.Version); err != nil || seen[version.Version] {
				return fmt.Errorf("invalid frozen language version")
			}
			seen[version.Version] = true
			if version.Default {
				defaults++
			}
		}
		if defaults != 1 {
			return fmt.Errorf("frozen language default is invalid")
		}
		for _, arch := range capability.SupportedArchitectures {
			if arch != "amd64" && arch != "arm64" {
				return fmt.Errorf("unsupported frozen architecture")
			}
		}
		for _, images := range []Images{b.ExpectedImages[lang], b.ActualImages[lang]} {
			for _, reference := range []string{images.Builder, images.Run} {
				if reference == "" || len(reference) > 1024 {
					return fmt.Errorf("frozen image reference is absent")
				}
				if _, err := name.ParseReference(reference, name.StrictValidation); err != nil {
					return fmt.Errorf("invalid frozen image reference")
				}
			}
		}
	}
	if len(b.ExpectedImages) != len(b.Catalog) || len(b.ActualImages) != len(b.Catalog) {
		return fmt.Errorf("frozen image catalog differs from language inventory")
	}
	if len(b.DependencyMirror) > 2048 || strings.ContainsAny(b.DependencyMirror, "\x00\r\n") {
		return fmt.Errorf("invalid frozen dependency mirror")
	}
	if strings.HasPrefix(b.DependencyMirror, "file:") {
		mirror := strings.TrimPrefix(b.DependencyMirror, "file://../../../../grdata/cnb")
		if mirror == b.DependencyMirror || (mirror != "" && !strings.HasPrefix(mirror, "/")) || strings.Contains(mirror, "..") {
			return fmt.Errorf("invalid frozen local dependency path")
		}
	} else {
		mirror, err := url.Parse(b.DependencyMirror)
		if err != nil || (mirror.Scheme != "https" && mirror.Scheme != "http") || mirror.Host == "" || mirror.User != nil {
			return fmt.Errorf("invalid frozen remote dependency mirror")
		}
	}
	if _, err := semver.NewVersion(b.NginxBuildpackVersion); err != nil {
		return fmt.Errorf("invalid frozen Nginx buildpack version")
	}
	return nil
}

// Capability reconstructs the source process's original capability identity.
func (b *Bootstrap) Capability() Capabilities {
	return New(b.ReleaseVersion, b.ManifestSHA256, b.LockSHA256, b.Catalog, b.ExpectedImages, b.ActualImages)
}

// SnapshotSourceConfigured distinguishes database initialization before the
// Kubernetes-backed source is available from a genuinely empty fresh cluster.
func SnapshotSourceConfigured() bool {
	snapshotSource.RLock()
	defer snapshotSource.RUnlock()
	return snapshotSource.active != nil
}
