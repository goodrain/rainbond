package offlineupgrade

import (
	"context"
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"fmt"
	"io"
	"os"
	"path/filepath"
	"strings"

	"github.com/goodrain/rainbond/pkg/offlinebundle"
	"github.com/goodrain/rainbond/util/cnbruntime"
	"github.com/google/go-containerregistry/pkg/name"
	"github.com/google/go-containerregistry/pkg/v1/remote"
	batchv1 "k8s.io/api/batch/v1"
	corev1 "k8s.io/api/core/v1"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
)

func (s *Service) checkBundleArchitectures(ctx context.Context, manifest *offlinebundle.Manifest) error {
	if manifest == nil || s.Kube == nil {
		return fmt.Errorf("target node architectures are unavailable")
	}
	nodes, err := s.Kube.CoreV1().Nodes().List(ctx, metav1.ListOptions{})
	if err != nil {
		return err
	}
	count := 0
	for _, node := range nodes.Items {
		if node.DeletionTimestamp != nil {
			continue
		}
		count++
		arch := node.Status.NodeInfo.Architecture
		if (arch != "amd64" && arch != "arm64") || node.Status.NodeInfo.OperatingSystem != "linux" {
			return fmt.Errorf("node %s has an unknown or unsupported native platform", node.Name)
		}
		if label := node.Labels[corev1.LabelArchStable]; label != "" && label != arch {
			return fmt.Errorf("node %s architecture label disagrees with its native architecture", node.Name)
		}
		if !containsArchitecture(manifest.Architectures, arch) {
			return fmt.Errorf("package is missing node %s architecture %s", node.Name, arch)
		}
		for component, image := range manifest.Components {
			if !containsArchitecture(image.Architectures, arch) {
				return fmt.Errorf("component %s is missing node architecture %s", component, arch)
			}
		}
	}
	if count == 0 {
		return fmt.Errorf("no target nodes available for architecture preflight")
	}
	return nil
}
func containsArchitecture(arches []string, want string) bool {
	for _, arch := range arches {
		if arch == want {
			return true
		}
	}
	return false
}

func requireVerifiedActiveEnvironment(snapshot *cnbruntime.Snapshot) error {
	if snapshot == nil || snapshot.Bootstrap != nil {
		return fmt.Errorf("import and activate a verified offline build environment before upgrading chaos; frozen bootstrap metadata does not prove image or SDK availability")
	}
	return snapshot.Validate()
}

// checkActiveEnvironmentResources revalidates retained signed metadata, registry
// identities and every build node's actual immutable dependency directory.
func (s *Service) checkActiveEnvironmentResources(ctx context.Context, snapshot *cnbruntime.Snapshot) error {
	if err := requireVerifiedActiveEnvironment(snapshot); err != nil {
		return err
	}
	pkg, err := s.packageForSnapshot(ctx, snapshot.ID)
	if err != nil {
		return err
	}
	bundle, err := s.verify(ctx, pkg.ID)
	if err != nil {
		return fmt.Errorf("active environment source package: %w", err)
	}
	defer os.RemoveAll(bundle.Directory)
	if bundle.CNB == nil || bundle.ManifestSHA256 != snapshot.ID || bundle.CNB.SemanticSHA256 != snapshot.ManifestSHA256 || bundle.CNB.LockSHA256 != snapshot.LockSHA256 || len(snapshot.Images) != len(bundle.CNB.Images) {
		return fmt.Errorf("active environment differs from its signed source package")
	}
	nodes, err := s.chaosNodes(ctx)
	if err != nil {
		return err
	}
	expected := map[string]string{}
	for _, pkg := range bundle.CNB.Packages {
		if pkg.Kind == "dependencies" {
			if !shaPattern.MatchString(pkg.SHA256) || expected[pkg.Architecture] != "" {
				return fmt.Errorf("active environment dependency identities are invalid")
			}
			expected[pkg.Architecture] = pkg.SHA256
		}
	}
	options, err := s.registryOptions(ctx)
	if err != nil {
		return err
	}
	for role, reference := range snapshot.Images {
		if reference != s.internalReference(bundle.CNB.Images[role]) {
			return fmt.Errorf("active %s image differs from its signed source package", role)
		}
		ref, err := name.NewDigest(reference)
		if err != nil {
			return fmt.Errorf("active %s image is not immutable", role)
		}
		desc, err := remote.Get(ref, options...)
		if err != nil || desc.Digest.String() != ref.DigestStr() {
			return fmt.Errorf("active %s image is unavailable or has an unexpected digest", role)
		}
		for _, node := range nodes {
			if strings.HasPrefix(role, "php_") && !containsArchitecture(snapshot.Architectures["php"], node.Arch) {
				continue
			}
			if index, e := desc.ImageIndex(); e == nil {
				inventory, e := index.IndexManifest()
				if e != nil {
					return e
				}
				found := false
				for _, entry := range inventory.Manifests {
					if entry.Platform != nil && entry.Platform.OS == "linux" && entry.Platform.Architecture == node.Arch {
						image, e := index.Image(entry.Digest)
						if e != nil {
							return fmt.Errorf("active %s native image is unavailable: %w", role, e)
						}
						cfg, e := image.ConfigFile()
						if e != nil {
							return e
						}
						if cfg.OS != "linux" || cfg.Architecture != node.Arch {
							return fmt.Errorf("active %s image configuration disagrees with its architecture descriptor", role)
						}
						found = true
					}
				}
				if !found {
					return fmt.Errorf("active %s image has no linux/%s manifest", role, node.Arch)
				}
			} else {
				image, e := desc.Image()
				if e != nil {
					return e
				}
				cfg, e := image.ConfigFile()
				if e != nil {
					return e
				}
				if cfg.OS != "linux" || cfg.Architecture != node.Arch {
					return fmt.Errorf("active %s image has no linux/%s content", role, node.Arch)
				}
			}
		}
	}
	for _, node := range nodes {
		if expected[node.Arch] == "" || snapshot.DependencyMirrors[node.Arch] != "file://../../../../grdata/cnb/releases/"+snapshot.ID+"/"+node.Arch {
			return fmt.Errorf("active environment mirror or verified SDK for architecture %s is missing", node.Arch)
		}
		if err := s.preflightNodeDependencies(ctx, snapshot, node, expected[node.Arch]); err != nil {
			return err
		}
	}
	return nil
}
func (s *Service) preflightNodeDependencies(ctx context.Context, snapshot *cnbruntime.Snapshot, node chaosNode, sum string) error {
	source, err := s.sourcePod(ctx)
	if err != nil {
		return err
	}
	runner, err := s.runnerImage(ctx, source)
	if err != nil {
		return err
	}
	pullSecrets, err := s.registryPullSecrets(ctx, source)
	if err != nil {
		return err
	}
	aliases, err := s.hostAliases(ctx)
	if err != nil {
		return err
	}
	hostRoot := ""
	for _, container := range node.Pod.Spec.Containers {
		for _, mount := range container.VolumeMounts {
			if mount.MountPath != "/grdata" || mount.SubPath != "" {
				continue
			}
			for _, volume := range node.Pod.Spec.Volumes {
				if volume.Name == mount.Name && volume.HostPath != nil {
					hostRoot = filepath.Join(volume.HostPath.Path, "cnb")
				}
			}
		}
	}
	if !filepath.IsAbs(hostRoot) {
		return fmt.Errorf("build node %s has no supported dependency mount", node.Name)
	}
	jobName := "rbd-offline-check-" + newID()
	zero := int32(0)
	deadline := int64(20 * 60)
	ttl := int32(10 * 60)
	no := false
	directory := corev1.HostPathDirectory
	job := &batchv1.Job{ObjectMeta: metav1.ObjectMeta{Name: jobName, Namespace: s.Config.Namespace, Labels: map[string]string{"rainbond.io/offline-preflight": "true"}}, Spec: batchv1.JobSpec{BackoffLimit: &zero, ActiveDeadlineSeconds: &deadline, TTLSecondsAfterFinished: &ttl, Template: corev1.PodTemplateSpec{Spec: corev1.PodSpec{NodeName: node.Name, RestartPolicy: corev1.RestartPolicyNever, AutomountServiceAccountToken: &no, HostAliases: aliases, ImagePullSecrets: pullSecrets, Containers: []corev1.Container{{Name: "verify", Image: runner, Command: []string{"/run/rainbond-api"}, Args: []string{"offline-upgrade-node", "--verify", snapshot.ID, "--arch", node.Arch, "--sha256", sum}, VolumeMounts: []corev1.VolumeMount{{Name: "cnb", MountPath: "/node-cnb", ReadOnly: true}}}}, Volumes: []corev1.Volume{{Name: "cnb", VolumeSource: corev1.VolumeSource{HostPath: &corev1.HostPathVolumeSource{Path: hostRoot, Type: &directory}}}}}}}}
	if _, err = s.Kube.BatchV1().Jobs(s.Config.Namespace).Create(ctx, job, metav1.CreateOptions{}); err != nil {
		return err
	}
	if err = s.waitJob(ctx, jobName); err != nil {
		return fmt.Errorf("node %s dependency/mirror/hash/space preflight failed: %w", node.Name, err)
	}
	return nil
}

type dependencyInventory struct {
	SchemaVersion int                           `json:"schema_version"`
	ArchiveSHA256 string                        `json:"archive_sha256"`
	Files         map[string]offlinebundle.File `json:"files"`
}

const dependencyInventoryName = ".offline-files.json"
const maxDependencyInventoryBytes = 16 << 20

// writeDependencyInventory runs only after safe extraction of a verified archive,
// before its staging directory is atomically committed. Payload metadata is refused.
func writeDependencyInventory(root, sum string) error {
	if !shaPattern.MatchString(sum) {
		return ErrInvalid
	}
	inventory := dependencyInventory{SchemaVersion: 1, ArchiveSHA256: sum, Files: map[string]offlinebundle.File{}}
	err := filepath.WalkDir(root, func(path string, entry os.DirEntry, err error) error {
		if err != nil {
			return err
		}
		if entry.IsDir() {
			return nil
		}
		relative, e := filepath.Rel(root, path)
		if e != nil {
			return e
		}
		if relative == dependencyInventoryName || relative == ".offline-sha256" {
			return fmt.Errorf("dependency archive contains reserved metadata")
		}
		if !entry.Type().IsRegular() {
			return fmt.Errorf("dependency archive contains non-regular content")
		}
		file, e := hashDependencyFile(path)
		if e != nil {
			return e
		}
		inventory.Files[filepath.ToSlash(relative)] = file
		if len(inventory.Files) > 100000 {
			return fmt.Errorf("dependency inventory is too large")
		}
		return nil
	})
	if err != nil {
		return err
	}
	if len(inventory.Files) == 0 {
		return fmt.Errorf("dependency archive is empty")
	}
	raw, err := json.Marshal(inventory)
	if err != nil {
		return err
	}
	if len(raw) > maxDependencyInventoryBytes {
		return fmt.Errorf("dependency inventory is too large")
	}
	file, err := os.OpenFile(filepath.Join(root, dependencyInventoryName), os.O_WRONLY|os.O_CREATE|os.O_EXCL, 0644)
	if err != nil {
		return err
	}
	_, writeErr := file.Write(raw)
	if writeErr == nil {
		writeErr = file.Sync()
	}
	closeErr := file.Close()
	if writeErr != nil {
		return writeErr
	}
	return closeErr
}
func hashDependencyFile(path string) (offlinebundle.File, error) {
	file, err := os.Open(path)
	if err != nil {
		return offlinebundle.File{}, err
	}
	defer file.Close()
	h := sha256.New()
	size, err := io.Copy(h, file)
	return offlinebundle.File{SHA256: hex.EncodeToString(h.Sum(nil)), Size: size}, err
}
func verifyNodeDependencies(root, id, arch, expectedSHA string) error {
	return verifyNodeDependenciesWithSpace(root, id, arch, expectedSHA, freeBytes)
}
func verifyNodeDependenciesWithSpace(root, id, arch, expectedSHA string, space func(string) (uint64, error)) error {
	if !filepath.IsAbs(root) || !shaPattern.MatchString(id) || !shaPattern.MatchString(expectedSHA) || (arch != "amd64" && arch != "arm64") {
		return ErrInvalid
	}
	target := filepath.Join(root, "releases", id, arch)
	for _, directory := range []string{root, filepath.Join(root, "releases"), filepath.Join(root, "releases", id), target} {
		info, err := os.Lstat(directory)
		if err != nil || !info.IsDir() {
			return fmt.Errorf("verified dependency directory is unavailable for %s", arch)
		}
	}
	for _, marker := range []string{filepath.Join(root, ".ready-"+id+"-"+arch), filepath.Join(target, ".offline-sha256")} {
		raw, err := readDependencyMetadata(marker, 128)
		if err != nil || strings.TrimSpace(string(raw)) != expectedSHA {
			return fmt.Errorf("dependency readiness marker is missing, empty or differs from the signed archive")
		}
	}
	raw, err := readDependencyMetadata(filepath.Join(target, dependencyInventoryName), maxDependencyInventoryBytes)
	if err != nil {
		return fmt.Errorf("dependency content inventory is unavailable: %w", err)
	}
	var inventory dependencyInventory
	if err = json.Unmarshal(raw, &inventory); err != nil || inventory.SchemaVersion != 1 || inventory.ArchiveSHA256 != expectedSHA || len(inventory.Files) == 0 || len(inventory.Files) > 100000 {
		return fmt.Errorf("dependency content inventory is invalid")
	}
	checked := 0
	if err = filepath.WalkDir(target, func(path string, entry os.DirEntry, err error) error {
		if err != nil {
			return err
		}
		if entry.IsDir() {
			return nil
		}
		relative, e := filepath.Rel(target, path)
		if e != nil {
			return e
		}
		if !entry.Type().IsRegular() {
			return fmt.Errorf("dependency path is not a regular file")
		}
		if relative == dependencyInventoryName || relative == ".offline-sha256" {
			return nil
		}
		expected, ok := inventory.Files[filepath.ToSlash(relative)]
		if !ok || !shaPattern.MatchString(expected.SHA256) || expected.Size < 0 {
			return fmt.Errorf("unexpected dependency content")
		}
		actual, e := hashDependencyFile(path)
		if e != nil {
			return e
		}
		if actual != expected {
			return fmt.Errorf("dependency file hash or size mismatch: %s", relative)
		}
		checked++
		return nil
	}); err != nil {
		return err
	}
	if checked != len(inventory.Files) {
		return fmt.Errorf("dependency files are missing")
	}
	available, err := space(root)
	if err != nil || available < freeSpaceReserve {
		return fmt.Errorf("insufficient build node disk space")
	}
	return nil
}
func readDependencyMetadata(path string, limit int64) ([]byte, error) {
	info, err := os.Lstat(path)
	if err != nil {
		return nil, err
	}
	if !info.Mode().IsRegular() || info.Size() > limit {
		return nil, fmt.Errorf("dependency metadata is not a bounded regular file")
	}
	file, err := os.Open(path)
	if err != nil {
		return nil, err
	}
	defer file.Close()
	raw, err := io.ReadAll(io.LimitReader(file, limit+1))
	if int64(len(raw)) > limit {
		return nil, fmt.Errorf("dependency metadata exceeds its limit")
	}
	return raw, err
}
