// Package offlineupgrade coordinates durable, administrator-scoped offline updates.
package offlineupgrade

import (
	"context"
	"crypto/ed25519"
	"encoding/json"
	"time"

	"github.com/goodrain/rainbond/pkg/offlinebundle"
	"github.com/goodrain/rainbond/util/cnbruntime"
	"github.com/goodrain/rainbond/util/constants"
)

// MaxChunkBytes bounds one streamed upload request.
const MaxChunkBytes int64 = 20 << 20

// MaxPackageBytes bounds an administrator package before decompression.
const MaxPackageBytes int64 = 40 << 30

// Config contains trusted installation settings, never uploaded execution instructions.
type Config struct {
	Namespace       string
	Root            string
	Claim           string
	PodName         string
	PlatformVersion string
	Registry        string
	TrustedKeys     map[string]ed25519.PublicKey
}

// CreatePackageRequest describes an upload and an optional expected archive digest.
type CreatePackageRequest struct {
	Name   string `json:"name"`
	Size   int64  `json:"size"`
	SHA256 string `json:"sha256"`
}

// Package records the upload offset and verified package summary.
type Package struct {
	ID             string                            `json:"id"`
	Name           string                            `json:"name"`
	Size           int64                             `json:"size"`
	SHA256         string                            `json:"sha256"`
	Offset         int64                             `json:"offset"`
	Status         string                            `json:"status"`
	Kind           string                            `json:"kind,omitempty"`
	Version        string                            `json:"version,omitempty"`
	Manifest       *offlinebundle.Manifest           `json:"manifest,omitempty"`
	Preview        *offlinebundle.Preview            `json:"preview,omitempty"`
	Languages      map[string][]constants.CNBVersion `json:"languages,omitempty"`
	Images         map[string]string                 `json:"images,omitempty"`
	ManifestSHA256 string                            `json:"manifest_sha256,omitempty"`
	Error          string                            `json:"error,omitempty"`
	CreatedAt      time.Time                         `json:"created_at"`
}

// Change names an existing component and its exact proposed image.
type Change struct {
	Component string `json:"component"`
	Current   string `json:"current"`
	Target    string `json:"target"`
	Action    string `json:"action"`
}

// Check explains a preflight acceptance or rejection.
type Check struct {
	Name    string `json:"name"`
	Status  string `json:"status"`
	Message string `json:"message"`
}

// Plan freezes the package and cluster baseline for a bounded validity period.
type Plan struct {
	ID                    string            `json:"id"`
	PackageID             string            `json:"package_id"`
	Action                string            `json:"action"`
	Changes               []Change          `json:"changes"`
	Checks                []Check           `json:"checks"`
	CanExecute            bool              `json:"can_execute"`
	ExpiresAt             time.Time         `json:"expires_at"`
	ActiveRevision        string            `json:"active_revision"`
	Baseline              map[string]string `json:"baseline"`
	SnapshotID            string            `json:"snapshot_id,omitempty"`
	SourceID              string            `json:"source_id"`
	SourcePlatformVersion string            `json:"source_platform_version"`
	RuntimeUsage          *RuntimeUsage     `json:"runtime_usage,omitempty"`
}

// Step records a durable completed execution phase.
type Step struct {
	Name    string `json:"name"`
	Status  string `json:"status"`
	Message string `json:"message,omitempty"`
}

// Operation reports one independently executed administrator action.
type Operation struct {
	ID        string    `json:"id"`
	PackageID string    `json:"package_id"`
	Action    string    `json:"action"`
	Status    string    `json:"status"`
	Phase     string    `json:"phase"`
	Steps     []Step    `json:"steps"`
	Error     string    `json:"error,omitempty"`
	Plan      Plan      `json:"plan"`
	CreatedAt time.Time `json:"created_at"`
	UpdatedAt time.Time `json:"updated_at"`
	Attempt   int       `json:"attempt"`
	Logs      []string  `json:"-"`
}

// Environment exposes imported language capability and its activation state.
type Environment struct {
	ID            string                            `json:"id"`
	Version       string                            `json:"version"`
	Status        string                            `json:"status"`
	PackageID     string                            `json:"package_id"`
	Languages     map[string][]constants.CNBVersion `json:"languages"`
	Architectures map[string][]string               `json:"architectures"`
}

// SnapshotAccess permits tests to exercise admission without coupling it to K8s persistence.
type SnapshotAccess interface {
	Save(context.Context, *cnbruntime.Snapshot) error
	Get(context.Context, string) (*cnbruntime.Snapshot, error)
	Active(context.Context) (*cnbruntime.Snapshot, string, error)
	Activate(context.Context, string, string) (*cnbruntime.Snapshot, error)
	List(context.Context) ([]cnbruntime.Snapshot, error)
}

// storedOperation also retains bounded log messages independently of Pod lifetime.
type storedOperation struct {
	Operation
	Entries []string `json:"log_entries,omitempty"`
}

func encode(v interface{}) (string, error) { b, e := json.Marshal(v); return string(b), e }
