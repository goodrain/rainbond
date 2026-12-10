package cnbruntime

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"reflect"
	"sort"
	"strings"
	"sync"
	"time"

	"github.com/Masterminds/semver/v3"
	"github.com/goodrain/rainbond/util/constants"
	"github.com/google/uuid"
	corev1 "k8s.io/api/core/v1"
	apierrors "k8s.io/apimachinery/pkg/api/errors"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/client-go/kubernetes"
	"k8s.io/client-go/util/retry"
)

// ErrInitialActivationPending identifies a recoverable first pointer commit.
// Its reserved snapshot id is read from history, never inferred from new defaults.
var ErrInitialActivationPending = errors.New("initial CNB environment activation is pending")

// ActiveSnapshotConfigMap stores the explicitly activated environment pointer.
const (
	ActiveSnapshotConfigMap  = "rbd-cnb-active-environment"
	snapshotHistoryConfigMap = "rbd-cnb-environment-history"
	snapshotLabel            = "rainbond.io/cnb-environment"
)

// Snapshot binds the existing generated inventory to one imported environment.
// Its image digests and dependency paths remain immutable for accepted builds.
type Snapshot struct {
	SchemaVersion         int                               `json:"schema_version"`
	ID                    string                            `json:"id"`
	Version               string                            `json:"version"`
	PlatformRange         string                            `json:"platform_range"`
	Protocol              int                               `json:"protocol"`
	ManifestSHA256        string                            `json:"manifest_sha256"`
	LockSHA256            string                            `json:"lock_sha256"`
	Images                map[string]string                 `json:"images"`
	Languages             map[string][]constants.CNBVersion `json:"languages"`
	Architectures         map[string][]string               `json:"architectures"`
	DependencyMirrors     map[string]string                 `json:"dependency_mirrors"`
	NginxBuildpackVersion string                            `json:"nginx_buildpack_version"`
	Bootstrap             *Bootstrap                        `json:"bootstrap,omitempty"`
}

// Validate checks environment identity, compatibility and complete runtime inputs.
func (s *Snapshot) Validate() error {
	if s == nil || s.SchemaVersion != 1 || s.Protocol != 1 || !validSHA(s.ID) || s.Version == "" {
		return fmt.Errorf("invalid CNB environment identity or unsupported protocol")
	}
	if _, err := semver.NewConstraint(s.PlatformRange); err != nil || s.PlatformRange == "" {
		return fmt.Errorf("invalid CNB platform compatibility range")
	}
	if s.Bootstrap != nil {
		expected, err := bootstrapSnapshot(s.Bootstrap, s.PlatformRange)
		if err != nil {
			return err
		}
		if !reflect.DeepEqual(s, expected) {
			return fmt.Errorf("bootstrap snapshot fields differ from its original frozen environment")
		}
		return nil
	}
	if !validSHA(s.ManifestSHA256) || !validSHA(s.LockSHA256) {
		return fmt.Errorf("imported CNB environment requires verified release identities")
	}
	for _, role := range []string{"builder", "run"} {
		if digest(s.Images[role]) == "" {
			return fmt.Errorf("CNB %s image must be pinned by digest", role)
		}
	}
	if len(s.Languages) == 0 {
		return fmt.Errorf("CNB language catalog is empty")
	}
	for lang, versions := range s.Languages {
		switch lang {
		case "java", "nodejs", "python", "golang", "dotnet", "php":
		default:
			return fmt.Errorf("unsupported CNB language %q", lang)
		}
		if lang == "php" {
			for _, role := range []string{"php_builder", "php_run"} {
				if digest(s.Images[role]) == "" {
					return fmt.Errorf("CNB %s image must be pinned", role)
				}
			}
		}
		defaults := 0
		seen := map[string]bool{}
		for _, v := range versions {
			if _, err := semver.NewVersion(v.Version); err != nil || seen[v.Version] {
				return fmt.Errorf("invalid or duplicate CNB %s version", lang)
			}
			seen[v.Version] = true
			if v.Default {
				defaults++
			}
		}
		if defaults != 1 || len(s.Architectures[lang]) == 0 {
			return fmt.Errorf("CNB %s needs one default and supported architectures", lang)
		}
		for _, arch := range s.Architectures[lang] {
			if arch != "amd64" && arch != "arm64" {
				return fmt.Errorf("unsupported CNB architecture %q", arch)
			}
			mirror := s.DependencyMirrors[arch]
			if !strings.HasPrefix(mirror, "file://../../../../grdata/cnb/releases/") || strings.ContainsAny(strings.TrimPrefix(mirror, "file://../../../../"), "\x00\r\n") || strings.Contains(strings.TrimPrefix(mirror, "file://../../../../"), "..") {
				return fmt.Errorf("missing or unsafe CNB %s offline dependency path", arch)
			}
		}
	}
	if _, err := semver.NewVersion(s.NginxBuildpackVersion); err != nil {
		return fmt.Errorf("invalid Nginx buildpack version")
	}
	return nil
}

// Catalog returns a copy of the environment language capabilities.
func (s *Snapshot) Catalog() map[string]Language {
	result := map[string]Language{}
	for key, versions := range s.Languages {
		result[key] = Language{Versions: append([]constants.CNBVersion{}, versions...), SupportedArchitectures: append([]string{}, s.Architectures[key]...)}
	}
	return result
}

// Capability preserves imported or original bootstrap verification state.
func (s *Snapshot) Capability() Capabilities {
	if s.Bootstrap != nil {
		return s.Bootstrap.Capability()
	}
	images := map[string]Images{}
	for lang := range s.Languages {
		builder, run := "builder", "run"
		if lang == "php" {
			builder, run = "php_builder", "php_run"
		}
		images[lang] = Images{Builder: s.Images[builder], Run: s.Images[run]}
	}
	return New(s.Version, s.ManifestSHA256, s.LockSHA256, s.Catalog(), images, images)
}

// SnapshotStore persists immutable environments and their active pointer in Kubernetes.
type SnapshotStore struct {
	client    kubernetes.Interface
	namespace string
}

// NewSnapshotStore binds environment records to one cluster namespace.
func NewSnapshotStore(client kubernetes.Interface, namespace string) *SnapshotStore {
	return &SnapshotStore{client: client, namespace: namespace}
}
func snapshotName(id string) (string, error) {
	if !validSHA(id) {
		return "", fmt.Errorf("invalid environment id")
	}
	return "rbd-cnb-env-" + id[:40], nil
}

// Save creates an immutable record or verifies an identical existing import.
func (s *SnapshotStore) Save(ctx context.Context, snapshot *Snapshot) error {
	if err := snapshot.Validate(); err != nil {
		return err
	}
	name, _ := snapshotName(snapshot.ID)
	data, err := json.Marshal(snapshot)
	if err != nil {
		return err
	}
	if len(data) > 700*1024 {
		return fmt.Errorf("CNB snapshot exceeds metadata limit")
	}
	immutable := true
	cm := &corev1.ConfigMap{ObjectMeta: metav1.ObjectMeta{Name: name, Namespace: s.namespace, Labels: map[string]string{snapshotLabel: "true"}}, Immutable: &immutable, Data: map[string]string{"snapshot.json": string(data)}}
	_, err = s.client.CoreV1().ConfigMaps(s.namespace).Create(ctx, cm, metav1.CreateOptions{})
	if apierrors.IsAlreadyExists(err) {
		existing, e := s.Get(ctx, snapshot.ID)
		if e != nil {
			return e
		}
		if !reflect.DeepEqual(existing, snapshot) {
			return fmt.Errorf("environment id already contains different immutable content")
		}
		return nil
	}
	return err
}

// Get loads and validates one retained environment.
func (s *SnapshotStore) Get(ctx context.Context, id string) (*Snapshot, error) {
	name, err := snapshotName(id)
	if err != nil {
		return nil, err
	}
	cm, err := s.client.CoreV1().ConfigMaps(s.namespace).Get(ctx, name, metav1.GetOptions{})
	if err != nil {
		return nil, err
	}
	var result Snapshot
	if err = json.Unmarshal([]byte(cm.Data["snapshot.json"]), &result); err != nil {
		return nil, err
	}
	if result.ID != id {
		return nil, fmt.Errorf("environment id mismatch")
	}
	if err = result.Validate(); err != nil {
		return nil, err
	}
	return &result, nil
}

// Active returns the selected environment and revision, rejecting lost historical state.
func (s *SnapshotStore) Active(ctx context.Context) (*Snapshot, string, error) {
	cm, err := s.client.CoreV1().ConfigMaps(s.namespace).Get(ctx, ActiveSnapshotConfigMap, metav1.GetOptions{})
	if apierrors.IsNotFound(err) {
		history, historyErr := s.client.CoreV1().ConfigMaps(s.namespace).Get(ctx, snapshotHistoryConfigMap, metav1.GetOptions{})
		if apierrors.IsNotFound(historyErr) {
			return nil, "", nil
		}
		if historyErr != nil {
			return nil, "", historyErr
		}
		if history.Data["initial_activation"] == "pending" && validSHA(history.Data["pending_id"]) {
			return nil, "", ErrInitialActivationPending
		}
		return nil, "", fmt.Errorf("previously activated CNB environment pointer is missing")
	}
	if err != nil {
		return nil, "", err
	}
	if cm.Data["revision"] == "" {
		return nil, "", fmt.Errorf("CNB environment revision is missing")
	}
	snapshot, err := s.Get(ctx, cm.Data["snapshot_id"])
	return snapshot, cm.Data["revision"], err
}

// Activate changes the pointer only when its revision still matches the reviewed plan.
func (s *SnapshotStore) Activate(ctx context.Context, id, expectedRevision string) (*Snapshot, error) {
	snapshot, err := s.Get(ctx, id)
	if err != nil {
		return nil, err
	}
	client := s.client.CoreV1().ConfigMaps(s.namespace)
	cm, err := client.Get(ctx, ActiveSnapshotConfigMap, metav1.GetOptions{})
	missing := apierrors.IsNotFound(err)
	if err != nil && !missing {
		return nil, err
	}
	if missing {
		if expectedRevision != "" {
			return nil, fmt.Errorf("active CNB environment changed; recheck activation")
		}
		if err := s.reserveInitialActivation(ctx, id); err != nil {
			return nil, err
		}
		cm = &corev1.ConfigMap{ObjectMeta: metav1.ObjectMeta{Name: ActiveSnapshotConfigMap, Namespace: s.namespace}, Data: map[string]string{"snapshot_id": id, "revision": uuid.NewString()}}
		if _, err = client.Create(ctx, cm, metav1.CreateOptions{}); err != nil {
			if !apierrors.IsAlreadyExists(err) {
				return nil, err
			}
			current, e := client.Get(ctx, ActiveSnapshotConfigMap, metav1.GetOptions{})
			if e != nil {
				return nil, e
			}
			if current.Data["snapshot_id"] != id || current.Data["revision"] == "" {
				return nil, fmt.Errorf("active CNB environment changed; recheck activation")
			}
		}
		if err = s.commitInitialActivation(ctx, id); err != nil {
			return nil, err
		}
		return snapshot, nil
	}
	if cm.Data["revision"] == "" || cm.Data["revision"] != expectedRevision {
		return nil, fmt.Errorf("active CNB environment changed; recheck activation")
	}
	// Finalize the original initialization before allowing a later environment
	// switch. The initial target must not be rewritten as the new target.
	if err = s.commitInitialActivation(ctx, cm.Data["snapshot_id"]); err != nil {
		return nil, err
	}
	cm.Data = map[string]string{"snapshot_id": id, "revision": uuid.NewString()}
	_, err = client.Update(ctx, cm, metav1.UpdateOptions{})
	return snapshot, err
}

func (s *SnapshotStore) reserveInitialActivation(ctx context.Context, id string) error {
	client := s.client.CoreV1().ConfigMaps(s.namespace)
	history, err := client.Get(ctx, snapshotHistoryConfigMap, metav1.GetOptions{})
	if apierrors.IsNotFound(err) {
		pending := &corev1.ConfigMap{ObjectMeta: metav1.ObjectMeta{Name: snapshotHistoryConfigMap, Namespace: s.namespace}, Data: map[string]string{"initialized": "true", "initial_activation": "pending", "pending_id": id}}
		if _, err = client.Create(ctx, pending, metav1.CreateOptions{}); err == nil {
			return nil
		}
		if !apierrors.IsAlreadyExists(err) {
			return err
		}
		history, err = client.Get(ctx, snapshotHistoryConfigMap, metav1.GetOptions{})
	}
	if err != nil {
		return err
	}
	if history.Data["initial_activation"] != "pending" {
		return fmt.Errorf("previously activated CNB environment pointer is missing")
	}
	if !validSHA(history.Data["pending_id"]) {
		return fmt.Errorf("pending CNB initial target is invalid")
	}
	if history.Data["pending_id"] != id {
		return ErrInitialActivationPending
	}
	return nil
}

func (s *SnapshotStore) commitInitialActivation(ctx context.Context, observedID string) error {
	if _, err := s.Get(ctx, observedID); err != nil {
		return err
	}
	return retry.RetryOnConflict(retry.DefaultRetry, func() error {
		client := s.client.CoreV1().ConfigMaps(s.namespace)
		history, err := client.Get(ctx, snapshotHistoryConfigMap, metav1.GetOptions{})
		if apierrors.IsNotFound(err) {
			_, err = client.Create(ctx, &corev1.ConfigMap{ObjectMeta: metav1.ObjectMeta{Name: snapshotHistoryConfigMap, Namespace: s.namespace}, Data: map[string]string{"initialized": "true", "initial_activation": "committed", "initial_id": observedID}}, metav1.CreateOptions{})
			if apierrors.IsAlreadyExists(err) {
				return apierrors.NewConflict(corev1.Resource("configmaps"), snapshotHistoryConfigMap, err)
			}
			return err
		}
		if err != nil {
			return err
		}
		switch history.Data["initial_activation"] {
		case "committed":
			return nil
		case "":
			if history.Data["initialized"] == "true" {
				return nil
			}
			return fmt.Errorf("CNB initialization history is invalid")
		case "pending":
			if history.Data["pending_id"] != observedID {
				return fmt.Errorf("pending CNB target differs from the current active environment")
			}
		default:
			return fmt.Errorf("CNB initialization history state is invalid")
		}
		history.Data["initial_activation"] = "committed"
		history.Data["initial_id"] = observedID
		delete(history.Data, "pending_id")
		_, err = client.Update(ctx, history, metav1.UpdateOptions{})
		return err
	})
}

func (s *SnapshotStore) resumeInitialActivation(ctx context.Context) (*Snapshot, string, error) {
	history, err := s.client.CoreV1().ConfigMaps(s.namespace).Get(ctx, snapshotHistoryConfigMap, metav1.GetOptions{})
	if err != nil {
		return nil, "", err
	}
	id := history.Data["pending_id"]
	if history.Data["initial_activation"] != "pending" || !validSHA(id) {
		return nil, "", fmt.Errorf("no recoverable CNB initial activation")
	}
	if _, err := s.Get(ctx, id); err != nil {
		return nil, "", err
	}
	if _, err = s.Activate(ctx, id, ""); err != nil {
		// A concurrent initializer may have already committed this original target.
		current, revision, currentErr := s.Active(ctx)
		if currentErr == nil && current != nil {
			if err := s.commitInitialActivation(ctx, current.ID); err == nil {
				return current, revision, nil
			}
		}
		return nil, "", err
	}
	return s.Active(ctx)
}

// List returns validated retained environments.
func (s *SnapshotStore) List(ctx context.Context) ([]Snapshot, error) {
	list, err := s.client.CoreV1().ConfigMaps(s.namespace).List(ctx, metav1.ListOptions{LabelSelector: snapshotLabel + "=true"})
	if err != nil {
		return nil, err
	}
	result := make([]Snapshot, 0, len(list.Items))
	for _, cm := range list.Items {
		var snapshot Snapshot
		if err = json.Unmarshal([]byte(cm.Data["snapshot.json"]), &snapshot); err != nil {
			return nil, err
		}
		if err = snapshot.Validate(); err != nil {
			return nil, err
		}
		result = append(result, snapshot)
	}
	sort.Slice(result, func(i, j int) bool { return result[i].Version < result[j].Version })
	return result, nil
}

var snapshotSource struct {
	sync.RWMutex
	active func(context.Context) (*Snapshot, error)
	byID   func(context.Context, string) (*Snapshot, error)
}

// SetSnapshotSource registers the cluster source at Kubernetes initialization.
// The returned function restores the previous source for isolated tests.
func SetSnapshotSource(active func(context.Context) (*Snapshot, error), byID func(context.Context, string) (*Snapshot, error)) func() {
	snapshotSource.Lock()
	oldActive, oldByID := snapshotSource.active, snapshotSource.byID
	snapshotSource.active, snapshotSource.byID = active, byID
	snapshotSource.Unlock()
	return func() {
		snapshotSource.Lock()
		snapshotSource.active, snapshotSource.byID = oldActive, oldByID
		snapshotSource.Unlock()
	}
}

// CurrentSnapshot loads the effective cluster environment with a bounded deadline.
func CurrentSnapshot() (*Snapshot, error) {
	snapshotSource.RLock()
	load := snapshotSource.active
	snapshotSource.RUnlock()
	if load == nil {
		return nil, nil
	}
	ctx, cancel := context.WithTimeout(context.Background(), 5*time.Second)
	defer cancel()
	return load(ctx)
}

// SnapshotByID loads the immutable environment retained by an accepted build.
func SnapshotByID(id string) (*Snapshot, error) {
	snapshotSource.RLock()
	load := snapshotSource.byID
	snapshotSource.RUnlock()
	if load == nil {
		return nil, fmt.Errorf("CNB snapshot source is unavailable")
	}
	ctx, cancel := context.WithTimeout(context.Background(), 5*time.Second)
	defer cancel()
	return load(ctx, id)
}

// CatalogVersions returns active choices, preserving bootstrap compatibility for new clusters.
func CatalogVersions(language string) []constants.CNBVersion {
	if MemoryEnabled() {
		selection, err := CurrentSelection()
		if err != nil {
			return nil
		}
		return selection.Catalog()[language].Versions
	}
	snapshot, err := CurrentSnapshot()
	if err != nil {
		return nil
	}
	if snapshot != nil {
		return append([]constants.CNBVersion{}, snapshot.Languages[language]...)
	}
	return constants.CNBVersions(language)
}

// CatalogArchitectures returns the active language target architectures.
func CatalogArchitectures(language string) []string {
	if MemoryEnabled() {
		selection, err := CurrentSelection()
		if err != nil {
			return nil
		}
		return selection.Catalog()[language].SupportedArchitectures
	}
	snapshot, err := CurrentSnapshot()
	if err != nil {
		return nil
	}
	if snapshot != nil {
		return append([]string{}, snapshot.Architectures[language]...)
	}
	return constants.CNBArchitectures(language)
}
