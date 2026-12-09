package offlineupgrade

import (
	"context"
	"encoding/json"
	"flag"
	"fmt"
	"os"
	"path/filepath"
	"sort"
	"strings"
	"time"

	"github.com/goodrain/rainbond/pkg/offlinebundle"
	"github.com/goodrain/rainbond/util/cnbruntime"
	corev1 "k8s.io/api/core/v1"
	apierrors "k8s.io/apimachinery/pkg/api/errors"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/apimachinery/pkg/types"
	"k8s.io/client-go/dynamic"
	"k8s.io/client-go/kubernetes"
	"k8s.io/client-go/rest"
)

// RunCommand handles the independent command before normal API service startup.
func RunCommand(args []string) (bool, error) {
	if len(args) == 0 {
		return false, nil
	}
	if args[0] == "offline-upgrade-node" {
		return true, runNodeCommand(args[1:])
	}
	if args[0] != "offline-upgrade" {
		return false, nil
	}
	flags := flag.NewFlagSet("offline-upgrade", flag.ContinueOnError)
	id := flags.String("operation", "", "persisted operation id")
	attempt := flags.Int("attempt", 0, "fenced execution attempt")
	if err := flags.Parse(args[1:]); err != nil {
		return true, err
	}
	if !validID(*id) || *attempt < 1 {
		return true, ErrInvalid
	}
	cfg, err := rest.InClusterConfig()
	if err != nil {
		return true, err
	}
	kube, err := kubernetes.NewForConfig(cfg)
	if err != nil {
		return true, err
	}
	dyn, err := dynamic.NewForConfig(cfg)
	if err != nil {
		return true, err
	}
	s := NewService(kube, dyn, configFromEnvironment())
	s.RESTConfig = cfg
	ctx, cancel := context.WithTimeout(context.Background(), 170*time.Minute)
	defer cancel()
	ctx = WithOperationAttempt(ctx, *id, *attempt)
	err = s.Execute(ctx, *id)
	if err != nil {
		_ = s.fail(context.WithoutCancel(ctx), *id, err)
	}
	return true, err
}

// Execute revalidates every durable input and resumes idempotently after a Pod restart.
func (s *Service) Execute(ctx context.Context, id string) error {
	op, err := s.GetOperation(ctx, id)
	if err != nil {
		return err
	}
	if op.Status == "succeeded" {
		return nil
	}
	if err = s.acquire(ctx, id); err != nil {
		return err
	}
	if op.Action == "import" {
		if err = s.validatePlan(ctx, &op.Plan); err != nil {
			return err
		}
	}
	if op.Action == "activate" {
		return s.activateEnvironment(ctx, op)
	}
	// A resumed coordinator may be launched by a newer API. Validate the package
	// against the accepted source platform, then separately verify each component's
	// observed image is either its frozen source or this operation's target.
	if op.Plan.SourcePlatformVersion == "" {
		return fmt.Errorf("operation has no frozen source platform version")
	}
	verification := *s
	verification.Config = s.Config
	verification.Config.PlatformVersion = op.Plan.SourcePlatformVersion
	b, err := verification.verify(ctx, op.PackageID)
	if err != nil {
		return err
	}
	defer os.RemoveAll(b.Directory)
	if s.Config.Claim != "" {
		if err = s.checkBundleArchitectures(ctx, &b.Manifest); err != nil {
			return err
		}
	}
	if b.ManifestSHA256 != op.Plan.SnapshotID && op.Action != "platform" {
		return ErrConflict
	}
	if err = s.progress(ctx, id, "verified", "release signature, package contents and current platform verified"); err != nil {
		return err
	}

	if err = s.importImages(ctx, b); err != nil {
		return err
	}
	if err = s.progress(ctx, id, "images_imported", "all immutable image manifests verified in the internal registry"); err != nil {
		return err
	}
	if op.Action == "import" {
		snap, err := s.prepareEnvironment(ctx, op, b)
		if err != nil {
			return err
		}
		if err = s.verifyEnvironment(ctx, op, snap); err != nil {
			return err
		}
		if err = s.Snapshots.Save(ctx, snap); err != nil {
			return err
		}
		if err = s.progress(ctx, id, "environment_imported", "node dependencies and sample builds verified; environment is not activated"); err != nil {
			return err
		}
		return s.completeOperation(ctx, id)
	}
	if err = s.switchPlatform(ctx, op); err != nil {
		return err
	}
	return s.completeOperation(ctx, id)
}
func (s *Service) completeOperation(ctx context.Context, id string) error {
	if err := s.finish(ctx, id); err != nil {
		return err
	}
	return s.release(ctx, id)
}

func (s *Service) switchPlatform(ctx context.Context, op *Operation) error {
	if s.Config.Claim != "" {
		if err := s.checkRegistryCoordination(ctx); err != nil {
			return err
		}
	}
	base, err := s.baseline(ctx)
	if err != nil {
		return err
	}
	for _, change := range op.Plan.Changes {
		if change.Component == "rbd-mq" && change.Target != base["rbd-mq"] {
			return fmt.Errorf("MQ replacement is blocked: its in-memory queues require a separately drained external maintenance transition")
		}
	}
	for name, old := range op.Plan.Baseline {
		expected := old
		for _, change := range op.Plan.Changes {
			if change.Component == name {
				expected = change.Target
			}
		}
		if base[name] != old && base[name] != expected {
			return fmt.Errorf("%w: component %s changed outside this operation", ErrConflict, name)
		}
	}
	// Do not proceed from a stale active environment after a parallel administrative change.
	active, revision, err := s.Snapshots.Active(ctx)
	if err != nil {
		return err
	}
	if revision != op.Plan.ActiveRevision {
		return ErrConflict
	}
	containsChaos := false
	for _, change := range op.Plan.Changes {
		if change.Component == "rbd-chaos" {
			containsChaos = true
		}
	}
	if containsChaos {
		if err = requireVerifiedActiveEnvironment(active); err != nil {
			return err
		}
		if s.Config.Claim != "" {
			if err = s.checkActiveEnvironmentResources(ctx, active); err != nil {
				return err
			}
		}
		if err = s.pauseBuilds(ctx, op.ID); err != nil {
			return err
		}
		if err = s.waitBuilds(ctx, op.ID); err != nil {
			return err
		}
	}
	if s.Config.Claim != "" {
		pkg, err := s.GetPackage(ctx, op.PackageID)
		if err != nil {
			return err
		}
		if err = s.checkBundleArchitectures(ctx, pkg.Manifest); err != nil {
			return err
		}
		if err = s.checkRegistryCoordination(ctx); err != nil {
			return err
		}
	}
	// The ordering is maintained by the platform, not executed from an uploaded script.
	for _, name := range []string{"rbd-mq", "rbd-worker", "rbd-chaos", "rbd-api", "rbd-app-ui"} {
		var target string
		for _, change := range op.Plan.Changes {
			if change.Component == name {
				target = change.Target
			}
		}
		if target == "" {
			continue
		}
		patch, _ := json.Marshal(map[string]interface{}{"spec": map[string]interface{}{"image": target}})
		if _, err = s.Dynamic.Resource(components).Namespace(s.Config.Namespace).Patch(ctx, name, types.MergePatchType, patch, metav1.PatchOptions{}); err != nil {
			return err
		}
		if err = s.waitComponent(ctx, name, target); err != nil {
			return err
		}
		if err = s.progress(ctx, op.ID, "component_"+name, "target image and all required replicas verified"); err != nil {
			return err
		}
	}
	if containsChaos {
		return s.unpauseBuilds(ctx, op.ID)
	}
	return nil
}
func (s *Service) pauseBuilds(ctx context.Context, id string) error {
	cm := &corev1.ConfigMap{ObjectMeta: metav1.ObjectMeta{Name: "rbd-offline-maintenance", Namespace: s.Config.Namespace}, Data: map[string]string{"operation_id": id, "paused": "true"}}
	old, err := s.Kube.CoreV1().ConfigMaps(s.Config.Namespace).Get(ctx, cm.Name, metav1.GetOptions{})
	if apierrors.IsNotFound(err) {
		_, err = s.Kube.CoreV1().ConfigMaps(s.Config.Namespace).Create(ctx, cm, metav1.CreateOptions{})
		return err
	}
	if err != nil {
		return err
	}
	if old.Data["paused"] == "true" && old.Data["operation_id"] != id {
		return ErrConflict
	}
	old.Data = cm.Data
	_, err = s.Kube.CoreV1().ConfigMaps(s.Config.Namespace).Update(ctx, old, metav1.UpdateOptions{})
	return err
}
func (s *Service) unpauseBuilds(ctx context.Context, id string) error {
	cm, err := s.Kube.CoreV1().ConfigMaps(s.Config.Namespace).Get(ctx, "rbd-offline-maintenance", metav1.GetOptions{})
	if err != nil {
		return err
	}
	if cm.Data["operation_id"] != id {
		return ErrConflict
	}
	cm.Data["paused"] = "false"
	_, err = s.Kube.CoreV1().ConfigMaps(s.Config.Namespace).Update(ctx, cm, metav1.UpdateOptions{})
	return err
}
func (s *Service) waitBuilds(ctx context.Context, id string) error {
	return waitUntil(ctx, 30*time.Minute, func() (bool, error) { return s.buildsDrained(ctx, id) })
}
func (s *Service) buildsDrained(ctx context.Context, id string) (bool, error) {
	builders, err := s.Kube.CoreV1().Pods(s.Config.Namespace).List(ctx, metav1.ListOptions{LabelSelector: "name=rbd-chaos"})
	if err != nil {
		return false, err
	}
	if len(builders.Items) == 0 {
		return false, fmt.Errorf("no build consumers are available to acknowledge maintenance")
	}
	consumers, err := s.Kube.CoreV1().ConfigMaps(s.Config.Namespace).List(ctx, metav1.ListOptions{LabelSelector: "rainbond.io/build-consumer=true"})
	if err != nil {
		return false, err
	}
	for _, pod := range builders.Items {
		if pod.DeletionTimestamp != nil {
			continue
		}
		ack := false
		for _, record := range consumers.Items {
			if record.Data["pod_uid"] == string(pod.UID) && record.Data["operation_id"] == id && record.Data["paused"] == "true" {
				ack = true
			}
		}
		if !ack {
			return false, nil
		}
	}
	active, err := s.Kube.CoreV1().ConfigMaps(s.Config.Namespace).List(ctx, metav1.ListOptions{LabelSelector: "rainbond.io/build-active=true"})
	if err != nil {
		return false, err
	}
	for _, record := range active.Items {
		pod, e := s.Kube.CoreV1().Pods(s.Config.Namespace).Get(ctx, record.Data["pod_name"], metav1.GetOptions{})
		if apierrors.IsNotFound(e) {
			continue
		}
		if e != nil {
			return false, e
		}
		if string(pod.UID) == record.Data["pod_uid"] && pod.Status.Phase != corev1.PodSucceeded && pod.Status.Phase != corev1.PodFailed {
			return false, nil
		}
	}
	pods, err := s.Kube.CoreV1().Pods("").List(ctx, metav1.ListOptions{LabelSelector: "job=codebuild"})
	if err != nil {
		return false, err
	}
	for _, pod := range pods.Items {
		if pod.Status.Phase != corev1.PodSucceeded && pod.Status.Phase != corev1.PodFailed {
			return false, nil
		}
	}
	return true, nil
}

func waitUntil(ctx context.Context, timeout time.Duration, fn func() (bool, error)) error {
	timer := time.NewTimer(timeout)
	defer timer.Stop()
	ticker := time.NewTicker(2 * time.Second)
	defer ticker.Stop()
	for {
		done, err := fn()
		if err != nil {
			return err
		}
		if done {
			return nil
		}
		select {
		case <-ctx.Done():
			return ctx.Err()
		case <-timer.C:
			return fmt.Errorf("offline update step timed out")
		case <-ticker.C:
		}
	}
}
func (s *Service) waitComponent(ctx context.Context, name, target string) error {
	return waitUntil(ctx, 20*time.Minute, func() (bool, error) {
		var selector string
		if name == "rbd-chaos" {
			ds, e := s.Kube.AppsV1().DaemonSets(s.Config.Namespace).Get(ctx, name, metav1.GetOptions{})
			if e != nil {
				return false, e
			}
			if ds.Status.ObservedGeneration < ds.Generation || ds.Status.DesiredNumberScheduled == 0 || ds.Status.NumberReady != ds.Status.DesiredNumberScheduled || ds.Status.UpdatedNumberScheduled != ds.Status.DesiredNumberScheduled {
				return false, nil
			}
			selector = metav1.FormatLabelSelector(ds.Spec.Selector)
		} else {
			d, e := s.Kube.AppsV1().Deployments(s.Config.Namespace).Get(ctx, name, metav1.GetOptions{})
			if e != nil {
				return false, e
			}
			desired := int32(1)
			if d.Spec.Replicas != nil {
				desired = *d.Spec.Replicas
			}
			if desired == 0 || d.Status.ObservedGeneration < d.Generation || d.Status.UpdatedReplicas != desired || d.Status.AvailableReplicas != desired {
				return false, nil
			}
			selector = metav1.FormatLabelSelector(d.Spec.Selector)
		}
		pods, e := s.Kube.CoreV1().Pods(s.Config.Namespace).List(ctx, metav1.ListOptions{LabelSelector: selector})
		if e != nil {
			return false, e
		}
		count := 0
		digest := strings.SplitN(target, "@", 2)[1]
		for _, pod := range pods.Items {
			if pod.DeletionTimestamp != nil {
				continue
			}
			matched := false
			for _, c := range pod.Spec.Containers {
				if c.Image == target {
					matched = true
				}
			}
			if !matched {
				return false, nil
			}
			ready := false
			for _, status := range pod.Status.ContainerStatuses {
				if status.Ready && strings.Contains(status.ImageID, digest) {
					ready = true
				}
			}
			if !ready {
				// An index reference resolves to a native child digest. Verify that child is part of the original target index.
				if !s.podMatchesTarget(ctx, &pod, target) {
					return false, nil
				}
			}
			count++
		}
		return count > 0, nil
	})
}
func (s *Service) prepareEnvironment(ctx context.Context, op *Operation, b *offlinebundle.Bundle) (*cnbruntime.Snapshot, error) {
	if b.CNB == nil {
		return nil, ErrInvalid
	}
	snap := &cnbruntime.Snapshot{SchemaVersion: 1, ID: b.ManifestSHA256, Version: b.Manifest.Version, PlatformRange: b.Manifest.PlatformRange, Protocol: b.Manifest.Protocol, ManifestSHA256: b.CNB.SemanticSHA256, LockSHA256: b.CNB.LockSHA256, Images: map[string]string{}, Languages: b.CNB.Languages, Architectures: map[string][]string{}, DependencyMirrors: map[string]string{}, NginxBuildpackVersion: b.CNB.NginxBuildpackVersion}
	allowed := map[string]bool{}
	for _, arch := range b.Manifest.Architectures {
		allowed[arch] = true
		snap.DependencyMirrors[arch] = "file://../../../../grdata/cnb/releases/" + snap.ID + "/" + arch
	}
	for role, ref := range b.CNB.Images {
		snap.Images[role] = s.internalReference(ref)
	}
	for lang, arches := range b.CNB.LanguageArchitectures {
		for _, arch := range arches {
			if allowed[arch] {
				snap.Architectures[lang] = append(snap.Architectures[lang], arch)
			}
		}
		if len(snap.Architectures[lang]) == 0 {
			delete(snap.Languages, lang)
		}
	}
	if err := snap.Validate(); err != nil {
		return nil, err
	}
	nodes, err := s.chaosNodes(ctx)
	if err != nil {
		return nil, err
	}
	for _, node := range nodes {
		var pkg *offlinebundle.CNBPackage
		for _, p := range b.CNB.Packages {
			if p.Kind == "dependencies" && p.Architecture == node.Arch {
				copy := p
				pkg = &copy
			}
		}
		if pkg == nil {
			return nil, fmt.Errorf("dependencies for node architecture %s are missing", node.Arch)
		}
		archive := filepath.Join(b.Directory, b.Manifest.DependenciesPath, pkg.Name)
		if err = s.stageNode(ctx, op, node, archive, pkg.SHA256, snap.ID); err != nil {
			return nil, err
		}
	}
	if err = s.progress(ctx, op.ID, "dependencies_staged", fmt.Sprintf("verified dependencies on %d build nodes", len(nodes))); err != nil {
		return nil, err
	}
	return snap, nil
}

type chaosNode struct {
	Name, Arch string
	Pod        corev1.Pod
}

func (s *Service) chaosNodes(ctx context.Context) ([]chaosNode, error) {
	pods, err := s.Kube.CoreV1().Pods(s.Config.Namespace).List(ctx, metav1.ListOptions{LabelSelector: "name=rbd-chaos"})
	if err != nil {
		return nil, err
	}
	out := []chaosNode{}
	seen := map[string]bool{}
	for _, p := range pods.Items {
		if p.Spec.NodeName == "" || p.DeletionTimestamp != nil || seen[p.Spec.NodeName] {
			continue
		}
		n, e := s.Kube.CoreV1().Nodes().Get(ctx, p.Spec.NodeName, metav1.GetOptions{})
		if e != nil {
			return nil, e
		}
		out = append(out, chaosNode{n.Name, n.Status.NodeInfo.Architecture, p})
		seen[n.Name] = true
	}
	sort.Slice(out, func(i, j int) bool { return out[i].Name < out[j].Name })
	if len(out) == 0 {
		return nil, fmt.Errorf("no configured build nodes available")
	}
	return out, nil
}

func (s *Service) activateEnvironment(ctx context.Context, op *Operation) error {
	snapshot, err := s.Snapshots.Get(ctx, op.Plan.SnapshotID)
	if err != nil {
		return err
	}
	if err = snapshot.Validate(); err != nil {
		return err
	}
	if err = s.validateActivationUsage(ctx, snapshot, op.Plan.RuntimeUsage); err != nil {
		return err
	}
	current, _, err := s.Snapshots.Active(ctx)
	if err != nil {
		return err
	}
	if current != nil && current.ID == snapshot.ID {
		return s.completeOperation(ctx, op.ID)
	}
	if snapshot.Bootstrap == nil {
		if err = s.environmentConfiguration(ctx); err != nil {
			return err
		}
	}
	if err = s.validatePlan(ctx, &op.Plan); err != nil {
		return err
	}
	if op.PackageID != "" {
		verification := *s
		verification.Config = s.Config
		verification.Config.PlatformVersion = op.Plan.SourcePlatformVersion
		bundle, e := verification.verify(ctx, op.PackageID)
		if e != nil {
			return e
		}
		defer os.RemoveAll(bundle.Directory)
		if bundle.ManifestSHA256 != snapshot.ID {
			return ErrConflict
		}
	} else if snapshot.Bootstrap == nil {
		return fmt.Errorf("imported environment requires its verified package")
	}
	// Recheck all retained SDKs and markers before activation; a default smoke
	// build alone cannot prove that a non-default SDK is still intact.
	if snapshot.Bootstrap == nil && s.Config.Claim != "" {
		if err = s.checkActiveEnvironmentResources(ctx, snapshot); err != nil {
			return err
		}
	}
	// Retained environments are checked against actual local resources, not merely a historical success flag.
	if err = s.verifyEnvironment(ctx, op, snapshot); err != nil {
		return err
	}
	if err = s.acquire(ctx, op.ID); err != nil {
		return err
	}
	if snapshot.Bootstrap == nil {
		if err = s.environmentConfiguration(ctx); err != nil {
			return err
		}
	}
	if _, err = s.Snapshots.Activate(ctx, snapshot.ID, op.Plan.ActiveRevision); err != nil {
		return err
	}
	if err = s.progress(ctx, op.ID, "activated", "new builds use the selected environment; accepted builds retain their frozen environment"); err != nil {
		return err
	}
	return s.completeOperation(ctx, op.ID)
}
