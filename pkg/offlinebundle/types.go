// Package offlinebundle verifies administrator-uploaded, self-contained offline
// update archives. It never executes archive content or fetches missing resources.
package offlinebundle

import (
	"context"
	"crypto/ed25519"
	"encoding/json"

	"github.com/goodrain/rainbond/util/constants"
)

const (
	// KindPlatform updates only the platform components named by the manifest.
	KindPlatform = "platform"
	// KindBuildEnvironment carries a complete CNB environment and its dependencies.
	KindBuildEnvironment = "build-environment"
)

// Manifest is signed as CanonicalManifest bytes by the trusted publishing key.
// Files declares every regular payload file, excluding bundle.json and bundle.sig.
type Manifest struct {
	SchemaVersion      int              `json:"schema_version"`
	Kind               string           `json:"kind"`
	Version            string           `json:"version"`
	PlatformRange      string           `json:"platform_range"`
	Protocol           int              `json:"protocol"`
	KeyID              string           `json:"key_id"`
	Architectures      []string         `json:"architectures"`
	Components         map[string]Image `json:"components,omitempty"`
	RequiredComponents []string         `json:"required_components,omitempty"`
	Files              map[string]File  `json:"files"`
	CNBManifest        string           `json:"cnb_manifest,omitempty"`
	ImagesPath         string           `json:"images_path,omitempty"`
	DependenciesPath   string           `json:"dependencies_path,omitempty"`
}

// Image maps an allowed platform component to one immutable image reference.
type Image struct {
	Reference     string   `json:"reference"`
	Architectures []string `json:"architectures"`
}

// File binds an archive member's exact uncompressed bytes to the signed manifest.
type File struct {
	SHA256 string `json:"sha256"`
	Size   int64  `json:"size"`
}

// CNBRelease consumes the existing release pipeline's completed image inventory.
// Additional release evidence is preserved in RawManifest rather than discarded.
type CNBRelease struct {
	SchemaVersion         int                               `json:"schema_version"`
	Release               string                            `json:"release"`
	Images                map[string]string                 `json:"images"`
	Languages             map[string][]constants.CNBVersion `json:"languages"`
	LanguageArchitectures map[string][]string               `json:"language_architectures"`
	ImageArchitectures    map[string][]string               `json:"image_architectures"`
	NginxBuildpackVersion string                            `json:"nginx_buildpack_version"`
	LockSHA256            string                            `json:"lock_sha256"`
	DependencyMirror      string                            `json:"dependency_mirror,omitempty"`
	Packages              []CNBPackage                      `json:"packages"`
	RawManifest           json.RawMessage                   `json:"-"`
	RawManifestSHA256     string                            `json:"-"`
	SemanticSHA256        string                            `json:"-"`
}

// CNBPackage identifies an existing CNB dependency or image archive. URLs are
// informational only: inspection never accesses them.
type CNBPackage struct {
	Name         string `json:"name"`
	Kind         string `json:"kind"`
	Architecture string `json:"architecture"`
	SHA256       string `json:"sha256"`
	Size         int64  `json:"size,omitempty"`
	URL          string `json:"url,omitempty"`
}

// Bundle is returned only after every signature, content and compatibility check.
type Bundle struct {
	Manifest       Manifest    `json:"manifest"`
	Directory      string      `json:"directory"`
	ArchiveSHA256  string      `json:"archive_sha256"`
	ManifestSHA256 string      `json:"manifest_sha256"`
	CNB            *CNBRelease `json:"cnb,omitempty"`
}

// Limits bounds both compressed input and expanded archive resources.
type Limits struct {
	MaxArchiveBytes  int64
	MaxExpandedBytes int64
	MaxFileBytes     int64
	MaxMetadataBytes int64
	MaxFiles         int
}

// Options supplies trust established outside the uploaded archive. Empty keys
// never trust a key embedded in a package. An empty PlatformVersion means parse
// without a cluster compatibility check; execution must check its target first.
type Options struct {
	TrustedKeys     map[string]ed25519.PublicKey
	PlatformVersion string
	Architectures   []string
	Limits          Limits
}

// Inspector lets upload handlers substitute verification in focused API tests.
type Inspector func(context.Context, string, string, Options) (*Bundle, error)

// CanonicalManifest returns deterministic JSON for Ed25519 signatures. Publishers
// must construct this schema, not sign whitespace-dependent archive JSON bytes.
func CanonicalManifest(manifest Manifest) ([]byte, error) {
	return json.Marshal(manifest)
}
