package offlineupgrade

import (
	"context"
	"crypto/ed25519"
	"crypto/sha256"
	"encoding/base64"
	"encoding/hex"
	"encoding/json"
	"fmt"
	"io"
	"os"
	"path/filepath"
	"regexp"
	"sort"
	"strings"
	"time"

	"github.com/Masterminds/semver/v3"
	"github.com/gofrs/flock"
	"github.com/goodrain/rainbond/pkg/offlinebundle"
	"github.com/goodrain/rainbond/util/cnbruntime"
	"github.com/google/uuid"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/apimachinery/pkg/runtime/schema"
	"k8s.io/client-go/dynamic"
	"k8s.io/client-go/kubernetes"
	"k8s.io/client-go/rest"
	runtimeclient "sigs.k8s.io/controller-runtime/pkg/client"
)

var ids = regexp.MustCompile(`^[a-f0-9]{32}$`)
var shaPattern = regexp.MustCompile(`^[a-f0-9]{64}$`)
var components = schema.GroupVersionResource{Group: "rainbond.io", Version: "v1alpha1", Resource: "rbdcomponents"}

// Service coordinates cluster-scoped package records, plans and executions.
type Service struct {
	Kube               kubernetes.Interface
	Dynamic            dynamic.Interface
	Config             Config
	Inspect            offlinebundle.Inspector
	Snapshots          SnapshotAccess
	Submit             func(context.Context, *Operation) error
	RESTConfig         *rest.Config
	CoordinationClient runtimeclient.Client
}

// NewService binds offline package operations to one installed cluster.
func NewService(kube kubernetes.Interface, dyn dynamic.Interface, cfg Config) *Service {
	if cfg.Namespace == "" {
		cfg.Namespace = "rbd-system"
	}
	if cfg.Root == "" {
		cfg.Root = "/offline-upgrades"
	}
	if cfg.Registry == "" {
		cfg.Registry = "goodrain.me"
	}
	s := &Service{Kube: kube, Dynamic: dyn, Config: cfg, Inspect: offlinebundle.Inspect}
	s.Snapshots = cnbruntime.NewSnapshotStore(kube, cfg.Namespace)
	s.Submit = s.submitJob
	return s
}
func validID(id string) bool                    { return ids.MatchString(id) }
func newID() string                             { return strings.ReplaceAll(uuid.NewString(), "-", "") }
func (s *Service) packageDir(id string) string  { return filepath.Join(s.Config.Root, "packages", id) }
func (s *Service) archivePath(id string) string { return filepath.Join(s.packageDir(id), "archive") }
func (s *Service) contentDir(id string) string  { return filepath.Join(s.packageDir(id), "content") }
func (s *Service) storageReady(ctx context.Context) error {
	if s.Config.Claim != "" {
		pvc, e := s.Kube.CoreV1().PersistentVolumeClaims(s.Config.Namespace).Get(ctx, s.Config.Claim, metav1.GetOptions{})
		if e != nil || string(pvc.Status.Phase) != "Bound" {
			return fmt.Errorf("%w: package PVC must be Bound", ErrUnavailable)
		}
		for _, mode := range pvc.Spec.AccessModes {
			if string(mode) == "ReadWriteOncePod" {
				return fmt.Errorf("%w: ReadWriteOncePod cannot be shared by the API and upgrade executor", ErrUnavailable)
			}
		}
		pod, e := s.sourcePod(ctx)
		if e != nil {
			return fmt.Errorf("%w: current API pod unavailable", ErrUnavailable)
		}
		mounted := false
		for _, container := range pod.Spec.Containers {
			for _, mount := range container.VolumeMounts {
				if filepath.Clean(mount.MountPath) != filepath.Clean(s.Config.Root) || mount.SubPath != "" {
					continue
				}
				for _, volume := range pod.Spec.Volumes {
					if volume.Name == mount.Name && volume.PersistentVolumeClaim != nil && volume.PersistentVolumeClaim.ClaimName == s.Config.Claim {
						mounted = true
					}
				}
			}
		}
		if !mounted {
			return fmt.Errorf("%w: configured package claim is not mounted at the package root", ErrUnavailable)
		}
		shared := false
		for _, mode := range pvc.Spec.AccessModes {
			shared = shared || string(mode) == "ReadWriteMany"
		}
		if !shared {
			pods, e := s.Kube.CoreV1().Pods(s.Config.Namespace).List(ctx, metav1.ListOptions{LabelSelector: "name=rbd-api"})
			if e != nil {
				return e
			}
			for _, replica := range pods.Items {
				if replica.DeletionTimestamp == nil && replica.Spec.NodeName != pod.Spec.NodeName {
					return fmt.Errorf("%w: multi-node API replicas require a shared RWX package claim", ErrUnavailable)
				}
			}
		}
	}
	return os.MkdirAll(filepath.Join(s.Config.Root, "packages"), 0700)
}

// CreatePackage reserves a persistent administrator upload without inspecting its contents.
func (s *Service) CreatePackage(ctx context.Context, input CreatePackageRequest) (*Package, error) {
	if input.Name == "" || len(input.Name) > 200 || filepath.Base(input.Name) != input.Name || strings.ContainsAny(input.Name, "\\\x00") || input.Size < 1 || input.Size > MaxPackageBytes || (input.SHA256 != "" && !shaPattern.MatchString(input.SHA256)) {
		return nil, ErrInvalid
	}
	if !strings.HasSuffix(strings.ToLower(input.Name), ".tar") && !strings.HasSuffix(strings.ToLower(input.Name), ".tar.gz") && !strings.HasSuffix(strings.ToLower(input.Name), ".tar.zst") {
		return nil, fmt.Errorf("%w: tar, tar.gz or tar.zst required", ErrInvalid)
	}
	if err := s.storageReady(ctx); err != nil {
		return nil, err
	}
	if err := s.checkSpace(uint64(input.Size) * 2); err != nil {
		return nil, err
	}
	p := &Package{ID: newID(), Name: input.Name, Size: input.Size, SHA256: input.SHA256, Status: "uploading", CreatedAt: time.Now().UTC()}
	if err := os.Mkdir(s.packageDir(p.ID), 0700); err != nil {
		return nil, err
	}
	if err := s.create(ctx, "package", p.ID, p); err != nil {
		return nil, err
	}
	return p, nil
}

// GetPackage reports the committed upload offset and resumes interrupted parsing.
func (s *Service) GetPackage(ctx context.Context, id string) (*Package, error) {
	var p Package
	if err := s.read(ctx, "package", id, &p); err != nil {
		return nil, err
	}
	if p.Status == "parsing" {
		s.launchParse(id)
	}
	return &p, nil
}
func (s *Service) launchParse(id string) {
	go func() {
		ctx, cancel := context.WithTimeout(context.Background(), 30*time.Minute)
		defer cancel()
		_ = s.parse(ctx, id)
	}()
}

// ListPackages returns bounded package metadata without reading archive payloads.
func (s *Service) ListPackages(ctx context.Context) ([]Package, error) {
	rows, err := s.list(ctx, "package")
	if err != nil {
		return nil, err
	}
	out := make([]Package, 0, len(rows))
	for _, row := range rows {
		var p Package
		if json.Unmarshal(row, &p) == nil {
			if p.Status == "parsing" {
				s.launchParse(p.ID)
			}
			out = append(out, p)
		}
	}
	return out, nil
}

// Upload commits a bounded sequential chunk at the exact persisted offset.
func (s *Service) Upload(ctx context.Context, id string, offset, size int64, body io.Reader) (*Package, error) {
	if !validID(id) || offset < 0 || size < 1 || size > MaxChunkBytes {
		return nil, ErrInvalid
	}
	lock := flock.New(filepath.Join(s.packageDir(id), "upload.lock"))
	locked, err := lock.TryLock()
	if err != nil {
		return nil, err
	}
	if !locked {
		return nil, ErrConflict
	}
	defer lock.Unlock()
	p, err := s.GetPackage(ctx, id)
	if err != nil {
		return nil, err
	}
	if p.Status != "uploading" || p.Offset != offset || offset+size > p.Size {
		return nil, ErrConflict
	}
	f, err := os.OpenFile(s.archivePath(id), os.O_CREATE|os.O_RDWR, 0600)
	if err != nil {
		return nil, err
	}
	defer f.Close()
	// Bytes written by an interrupted request are never treated as committed chunks.
	if err = f.Truncate(offset); err != nil {
		return nil, err
	}
	if _, err = f.Seek(offset, io.SeekStart); err != nil {
		return nil, err
	}
	if _, err = io.CopyN(f, body, size); err != nil {
		_ = f.Truncate(offset)
		return nil, fmt.Errorf("short upload chunk")
	}
	if err = f.Sync(); err != nil {
		return nil, err
	}
	err = s.update(ctx, "package", id, func(raw string) (interface{}, error) {
		var stored Package
		if e := json.Unmarshal([]byte(raw), &stored); e != nil {
			return nil, e
		}
		if stored.Offset != offset || stored.Status != "uploading" {
			return nil, ErrConflict
		}
		stored.Offset += size
		p = &stored
		return stored, nil
	})
	return p, err
}

// Complete starts resumable verification after every upload byte has been committed.
func (s *Service) Complete(ctx context.Context, id string) (*Package, error) {
	p, err := s.GetPackage(ctx, id)
	if err != nil {
		return nil, err
	}
	if p.Status == "ready" || p.Status == "invalid" {
		return p, nil
	}
	if p.Offset != p.Size {
		return nil, ErrConflict
	}
	if p.Status != "parsing" {
		err = s.update(ctx, "package", id, func(raw string) (interface{}, error) {
			var v Package
			if e := json.Unmarshal([]byte(raw), &v); e != nil {
				return nil, e
			}
			if v.Status != "uploading" {
				return nil, ErrConflict
			}
			v.Status = "parsing"
			p = &v
			return v, nil
		})
		if err != nil {
			return nil, err
		}
	}
	// The persisted parsing state is recoverable by repeating complete after an API restart.
	s.launchParse(id)
	return p, nil
}
func (s *Service) trusted(ctx context.Context) (map[string]ed25519.PublicKey, error) {
	if len(s.Config.TrustedKeys) > 0 {
		return s.Config.TrustedKeys, nil
	}
	cm, err := s.Kube.CoreV1().ConfigMaps(s.Config.Namespace).Get(ctx, "rbd-offline-trust", metav1.GetOptions{})
	if err != nil {
		return nil, fmt.Errorf("trusted offline release keys are not configured")
	}
	keys := map[string]ed25519.PublicKey{}
	for id, encoded := range cm.Data {
		raw, e := base64.StdEncoding.DecodeString(strings.TrimSpace(encoded))
		if e != nil || len(raw) != ed25519.PublicKeySize {
			return nil, fmt.Errorf("invalid trusted release public key")
		}
		keys[id] = ed25519.PublicKey(raw)
	}
	if len(keys) == 0 {
		return nil, fmt.Errorf("no trusted offline release keys")
	}
	return keys, nil
}
func (s *Service) verify(ctx context.Context, id string) (*offlinebundle.Bundle, error) {
	var stored Package
	if err := s.read(ctx, "package", id, &stored); err != nil {
		return nil, err
	}
	p := &stored
	keys, err := s.trusted(ctx)
	if err != nil {
		return nil, err
	}
	f, err := os.Open(s.archivePath(id))
	if err != nil {
		return nil, err
	}
	h := sha256.New()
	n, err := io.Copy(h, f)
	f.Close()
	if err != nil || n != p.Size || (p.SHA256 != "" && hex.EncodeToString(h.Sum(nil)) != p.SHA256) {
		return nil, fmt.Errorf("uploaded archive SHA256 or size mismatch")
	}
	// Inspect always verifies current bytes and the current trust root. Never trust a cached preview.
	dest := s.contentDir(id) + "-" + newID()
	available, spaceErr := freeBytes(s.Config.Root)
	if spaceErr != nil || available < freeSpaceReserve {
		return nil, fmt.Errorf("%w: insufficient space to verify package", ErrUnavailable)
	}
	b, err := s.Inspect(ctx, s.archivePath(id), dest, offlinebundle.Options{TrustedKeys: keys, PlatformVersion: s.Config.PlatformVersion, Limits: offlinebundle.Limits{MaxExpandedBytes: int64(available - freeSpaceReserve)}})
	if err != nil {
		_ = os.RemoveAll(dest)
		return nil, err
	}
	return b, nil
}
func (s *Service) parse(ctx context.Context, id string) error {
	lock := flock.New(filepath.Join(s.packageDir(id), "parse.lock"))
	locked, err := lock.TryLock()
	if err != nil || !locked {
		return err
	}
	defer lock.Unlock()
	b, inspectErr := s.verify(ctx, id)
	var preview *offlinebundle.Preview
	if inspectErr != nil {
		preview, _ = offlinebundle.PreviewArchive(ctx, s.archivePath(id), offlinebundle.Limits{})
	}
	if b != nil {
		defer os.RemoveAll(b.Directory)
	}
	return s.update(ctx, "package", id, func(raw string) (interface{}, error) {
		var p Package
		if err := json.Unmarshal([]byte(raw), &p); err != nil {
			return nil, err
		}
		if inspectErr != nil {
			p.Status = "invalid"
			p.Error = inspectErr.Error()
			p.Manifest = nil
			p.Preview = preview
			if preview != nil && preview.Kind == "platform-images" {
				p.Kind = offlinebundle.KindPlatform
			}
			return p, nil
		}
		p.Status = "ready"
		p.Preview = nil
		p.SHA256 = b.ArchiveSHA256
		p.Manifest = &b.Manifest
		p.ManifestSHA256 = b.ManifestSHA256
		p.Kind = b.Manifest.Kind
		p.Version = b.Manifest.Version
		p.Error = ""
		if b.CNB != nil {
			p.Languages = b.CNB.Languages
			p.Images = b.CNB.Images
		}
		return p, nil
	})
}
func (s *Service) baseline(ctx context.Context) (map[string]string, error) {
	if s.Dynamic == nil {
		return nil, ErrUnavailable
	}
	rows, err := s.Dynamic.Resource(components).Namespace(s.Config.Namespace).List(ctx, metav1.ListOptions{})
	if err != nil {
		return nil, err
	}
	out := map[string]string{}
	for _, row := range rows.Items {
		if _, ok := platformComponents[row.GetName()]; !ok {
			continue
		}
		spec, _ := row.Object["spec"].(map[string]interface{})
		image, _ := spec["image"].(string)
		if image != "" {
			out[row.GetName()] = image
		}
	}
	return out, nil
}

// CreatePlan binds package contents to the current component and environment baseline.
func (s *Service) CreatePlan(ctx context.Context, id, action string) (*Plan, error) {
	p, err := s.GetPackage(ctx, id)
	if err != nil {
		return nil, err
	}
	if p.Status != "ready" || p.Manifest == nil {
		return nil, ErrConflict
	}
	if action != "platform" && action != "import" && action != "activate" {
		return nil, ErrInvalid
	}
	if p.Kind == offlinebundle.KindPlatform && action != "platform" || p.Kind == offlinebundle.KindBuildEnvironment && action == "platform" {
		return nil, ErrInvalid
	}
	base, err := s.baseline(ctx)
	if err != nil {
		return nil, err
	}
	active, revision, err := s.Snapshots.Active(ctx)
	if err != nil {
		return nil, err
	}
	plan := &Plan{SourcePlatformVersion: s.Config.PlatformVersion, RuntimeUsage: runtimeUsageIn(ctx), ID: newID(), PackageID: id, Action: action, CanExecute: true, ActiveRevision: revision, Baseline: base, Changes: []Change{}, Checks: []Check{}}
	check := func(name string, ok bool, message string) {
		status := "passed"
		if !ok {
			status = "failed"
			plan.CanExecute = false
		}
		plan.Checks = append(plan.Checks, Check{name, status, message})
	}
	if s.Config.Claim != "" {
		archErr := s.checkBundleArchitectures(ctx, p.Manifest)
		archMessage := "signed package covers every native target node architecture"
		if archErr != nil {
			archMessage = archErr.Error()
		}
		check("target_architectures", archErr == nil, archMessage)
		e := s.storageReady(ctx)
		message := "persistent package storage is ready"
		if e != nil {
			message = e.Error()
		}
		check("package_storage", e == nil, message)
		source, e := s.sourcePod(ctx)
		if e == nil {
			_, e = s.runnerImage(ctx, source)
		}
		message = "independent upgrade runner is available by immutable digest"
		if e != nil {
			message = e.Error()
		}
		check("upgrade_executor", e == nil, message)
	}
	if p.Manifest.Protocol != 1 {
		check("build_protocol", false, "this package does not preserve the supported build snapshot protocol")
	}
	version, verErr := semver.NewVersion(strings.TrimSuffix(s.Config.PlatformVersion, "-release"))
	constraint, cErr := semver.NewConstraint(p.Manifest.PlatformRange)
	check("platform_compatibility", verErr == nil && cErr == nil && constraint.Check(version), "package must support the current platform version")
	if action == "platform" {
		if s.Config.Claim != "" {
			coordinationErr := s.checkRegistryCoordination(ctx)
			message := "registry coordination prerequisites are ready"
			if coordinationErr != nil {
				message = coordinationErr.Error()
			}
			check("registry_coordination", coordinationErr == nil, message)
		}
		if _, updatesAPI := p.Manifest.Components["rbd-api"]; updatesAPI && s.Config.Claim != "" {
			e := s.apiStoragePlacement(ctx)
			message := "API replacement and coordinator can safely share package storage"
			if e != nil {
				message = e.Error()
			}
			check("api_storage_placement", e == nil, message)
		}
		names := make([]string, 0, len(p.Manifest.Components))
		for name := range p.Manifest.Components {
			names = append(names, name)
		}
		sort.Strings(names)
		for _, name := range names {
			img := p.Manifest.Components[name]
			current, exists := base[name]
			check("component_"+name, exists, "component must already be installed")
			if name == "rbd-mq" {
				check("mq_queue_durability", current == s.internalReference(img.Reference), "MQ uses an in-memory queue; replacing it requires the external maintenance procedure with all queues drained, and is not supported by this entry")
			}
			plan.Changes = append(plan.Changes, Change{name, current, s.internalReference(img.Reference), "update"})
		}
		if _, changesChaos := p.Manifest.Components["rbd-chaos"]; changesChaos {
			resourceErr := requireVerifiedActiveEnvironment(active)
			message := "active snapshot metadata is valid; the independent executor must verify images, SDKs, mirrors, hashes and node space before any replacement"
			if resourceErr != nil {
				message = resourceErr.Error()
			}
			check("active_environment", resourceErr == nil, message)
		}
		if active != nil {
			target, e := semver.NewVersion(strings.TrimSuffix(p.Manifest.Version, "-release"))
			constraint, e2 := semver.NewConstraint(active.PlatformRange)
			// The signed platform version is authoritative even for image references that contain only a digest.
			ok := e == nil && e2 == nil
			if ok {
				stable, _ := semver.NewVersion(fmt.Sprintf("%d.%d.%d", target.Major(), target.Minor(), target.Patch()))
				ok = constraint.Check(stable)
			}
			check("environment_target", ok, "the signed target platform version must support the active environment and build protocol")
		}
	} else {
		plan.SnapshotID = p.ManifestSHA256
		plan.Changes = append(plan.Changes, Change{Component: "build-environment", Current: activeID(active), Target: p.Version, Action: action})
		if action == "activate" {
			configErr := s.environmentConfiguration(ctx)
			configMessage := "imported environment configuration has no legacy overrides"
			if configErr != nil {
				configMessage = configErr.Error()
			}
			check("environment_configuration", configErr == nil, configMessage)
			snap, e := s.Snapshots.Get(ctx, plan.SnapshotID)
			check("imported", e == nil && snap != nil, "build environment must be imported before activation")
			if e == nil && snap != nil {
				useErr := s.validateActivationUsage(ctx, snap, plan.RuntimeUsage)
				message := "current language inventory remains supported"
				if useErr != nil {
					message = useErr.Error()
				}
				check("language_constraints", useErr == nil, message)
			}
		}
	}
	plan.SourceID = fingerprint(struct {
		Base     map[string]string
		Revision string
		Manifest string
	}{base, revision, p.ManifestSHA256})
	// The review window starts after preflight metadata checks have completed.
	plan.ExpiresAt = time.Now().UTC().Add(15 * time.Minute)
	if err := s.create(ctx, "plan", plan.ID, plan); err != nil {
		return nil, err
	}
	return plan, nil
}
func activeID(s *cnbruntime.Snapshot) string {
	if s == nil {
		return "bootstrap"
	}
	return s.ID
}
func imageVersion(image string) string {
	before := strings.SplitN(image, "@", 2)[0]
	last := before[strings.LastIndex(before, "/")+1:]
	parts := strings.SplitN(last, ":", 2)
	if len(parts) != 2 {
		return ""
	}
	v, err := semver.NewVersion(strings.TrimSuffix(parts[1], "-release"))
	if err != nil {
		return ""
	}
	return v.String()
}
func (s *Service) internalReference(image string) string {
	last := image[strings.LastIndex(image, "/")+1:]
	return strings.TrimSuffix(s.Config.Registry, "/") + "/" + last
}

// packageForSnapshot searches retained metadata independently of the bounded
// public history. Old active environments remain reusable after newer uploads.
func (s *Service) packageForSnapshot(ctx context.Context, id string) (*Package, error) {
	rows, err := s.listRecords(ctx, "package", 0)
	if err != nil {
		return nil, err
	}
	for _, raw := range rows {
		var pkg Package
		if json.Unmarshal(raw, &pkg) == nil && pkg.Status == "ready" && pkg.Kind == offlinebundle.KindBuildEnvironment && pkg.ManifestSHA256 == id {
			return &pkg, nil
		}
	}
	return nil, fmt.Errorf("retained signed build environment package is unavailable")
}
