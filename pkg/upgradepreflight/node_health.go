package upgradepreflight

import (
	"context"
	"errors"
	"fmt"
	"os"
	"path/filepath"
	"sort"
	"strings"

	"github.com/distribution/reference"
	v1alpha1 "github.com/goodrain/rainbond-operator/api/v1alpha1"
	appsv1 "k8s.io/api/apps/v1"
	corev1 "k8s.io/api/core/v1"
	apierrors "k8s.io/apimachinery/pkg/api/errors"
	"k8s.io/apimachinery/pkg/types"
	"sigs.k8s.io/controller-runtime/pkg/client"
)

const (
	PreflightStatusPass    = "pass"
	PreflightStatusFail    = "fail"
	PreflightStatusUnknown = "unknown"

	defaultSQLiteHeadroomBytes uint64 = 8 * 1024 * 1024
)

// PreflightCheckResult records one read-only preflight check outcome.
// Status explicitly distinguishes "pass", "fail", and "unknown" (unable to verify).
type PreflightCheckResult struct {
	Name    string `json:"name"`
	Status  string `json:"status"`
	Code    string `json:"code,omitempty"`
	Message string `json:"message,omitempty"`
}

// PreflightReport summarizes all read-only upgrade preflight checks for a cluster.
type PreflightReport struct {
	Ready   bool                   `json:"ready"`
	Status  string                 `json:"status"`
	Code    string                 `json:"code,omitempty"`
	Message string                 `json:"message,omitempty"`
	Checks  []PreflightCheckResult `json:"checks"`
}

// CheckUpgradePreflight runs prerequisite checks at execution time before any
// component image is patched.
func CheckUpgradePreflight(ctx context.Context, cli client.Client, namespace string) error {
	if err := CheckRegistryCoordination(ctx, cli, namespace); err != nil {
		return err
	}
	return CheckClusterNodeHealth(ctx, cli)
}

// EvaluateClusterNodeHealth inspects cluster nodes and separates pass, fail,
// and unknown (for example when RBAC prevents listing cluster-scoped nodes).
func EvaluateClusterNodeHealth(ctx context.Context, cli client.Client) PreflightCheckResult {
	if cli == nil {
		return PreflightCheckResult{
			Name:    "node_health",
			Status:  PreflightStatusUnknown,
			Code:    "NODE_HEALTH_UNCHECKED",
			Message: "Kubernetes client unavailable; node readiness and disk pressure were not checked.",
		}
	}
	var nodes corev1.NodeList
	if err := cli.List(ctx, &nodes); err != nil {
		if apierrors.IsForbidden(err) || apierrors.IsNotFound(err) {
			return PreflightCheckResult{
				Name:    "node_health",
				Status:  PreflightStatusUnknown,
				Code:    "NODE_LIST_FORBIDDEN",
				Message: "Cluster RBAC does not permit listing nodes; node readiness and disk pressure could not be verified.",
			}
		}
		return PreflightCheckResult{
			Name:    "node_health",
			Status:  PreflightStatusFail,
			Code:    "NODE_HEALTH_CHECK_FAILED",
			Message: fmt.Sprintf("Failed to query cluster nodes for upgrade preflight: %v", err),
		}
	}
	if len(nodes.Items) == 0 {
		return PreflightCheckResult{
			Name:    "node_health",
			Status:  PreflightStatusUnknown,
			Code:    "NODE_LIST_EMPTY",
			Message: "No cluster nodes were returned by the API server; node health could not be confirmed.",
		}
	}

	readyNodes := 0
	healthyDiskNodes := 0
	archSet := make(map[string]struct{})
	for i := range nodes.Items {
		node := &nodes.Items[i]
		if node.Spec.Unschedulable {
			continue
		}
		ready := false
		diskPressure := false
		for _, cond := range node.Status.Conditions {
			if cond.Type == corev1.NodeReady && cond.Status == corev1.ConditionTrue {
				ready = true
			}
			if cond.Type == corev1.NodeDiskPressure && cond.Status == corev1.ConditionTrue {
				diskPressure = true
			}
		}
		if ready {
			readyNodes++
			if !diskPressure {
				healthyDiskNodes++
				osName := node.Status.NodeInfo.OperatingSystem
				arch := node.Status.NodeInfo.Architecture
				if osName != "" && arch != "" {
					archSet[osName+"/"+arch] = struct{}{}
				} else if arch != "" {
					archSet[arch] = struct{}{}
				}
			}
		}
	}
	if readyNodes == 0 {
		return PreflightCheckResult{
			Name:    "node_health",
			Status:  PreflightStatusFail,
			Code:    "CLUSTER_NODES_NOT_READY",
			Message: "No schedulable Ready cluster nodes are available; restore node health before upgrading.",
		}
	}
	if healthyDiskNodes == 0 {
		return PreflightCheckResult{
			Name:    "node_health",
			Status:  PreflightStatusFail,
			Code:    "NODE_DISK_PRESSURE",
			Message: "All schedulable Ready cluster nodes report DiskPressure; free node disk space before upgrading.",
		}
	}
	arches := make([]string, 0, len(archSet))
	for a := range archSet {
		arches = append(arches, a)
	}
	sort.Strings(arches)
	archSuffix := ""
	if len(arches) > 0 {
		archSuffix = " (" + strings.Join(arches, ", ") + ")"
	}
	return PreflightCheckResult{
		Name:    "node_health",
		Status:  PreflightStatusPass,
		Message: fmt.Sprintf("%d/%d schedulable Ready node(s) have healthy disk capacity%s.", healthyDiskNodes, readyNodes, archSuffix),
	}
}

// CheckClusterNodeHealth refuses an upgrade when node query fails with a hard
// error or when observed schedulable cluster nodes are all unready/DiskPressure.
func CheckClusterNodeHealth(ctx context.Context, cli client.Client) error {
	res := EvaluateClusterNodeHealth(ctx, cli)
	if res.Status == PreflightStatusFail {
		return refusal(res.Code, res.Message)
	}
	return nil
}

// CheckSQLiteStorageHealth checks that the standalone SQLite directory is
// writable and has headroom above the current database + WAL size.
func CheckSQLiteStorageHealth(dbPath string, minHeadroomBytes uint64) PreflightCheckResult {
	if strings.TrimSpace(dbPath) == "" {
		return PreflightCheckResult{
			Name:    "database_writable",
			Status:  PreflightStatusUnknown,
			Code:    "SQLITE_PATH_UNSET",
			Message: "SQLite database path is not configured.",
		}
	}
	if minHeadroomBytes == 0 {
		minHeadroomBytes = defaultSQLiteHeadroomBytes
	}
	dir := filepath.Dir(dbPath)
	probe, err := os.CreateTemp(dir, ".rbd-preflight-write-*")
	if err != nil {
		return PreflightCheckResult{
			Name:    "database_writable",
			Status:  PreflightStatusFail,
			Code:    "DATABASE_NOT_WRITABLE",
			Message: fmt.Sprintf("SQLite data directory %s is not writable: %v", dir, err),
		}
	}
	probeName := probe.Name()
	_ = probe.Close()
	_ = os.Remove(probeName)

	var dbSize uint64
	if info, statErr := os.Stat(dbPath); statErr == nil {
		dbSize += uint64(info.Size())
	}
	if walInfo, walErr := os.Stat(dbPath + "-wal"); walErr == nil {
		dbSize += uint64(walInfo.Size())
	}
	freeBytes, freeErr := availableDiskBytes(dir)
	if freeErr != nil {
		return PreflightCheckResult{
			Name:    "database_writable",
			Status:  PreflightStatusUnknown,
			Code:    "DISK_SPACE_UNCHECKED",
			Message: fmt.Sprintf("Could not read available disk space for %s: %v", dir, freeErr),
		}
	}
	required := dbSize + minHeadroomBytes
	if freeBytes < required {
		return PreflightCheckResult{
			Name:    "database_writable",
			Status:  PreflightStatusFail,
			Code:    "DATABASE_DISK_LOW",
			Message: fmt.Sprintf("Insufficient disk space on %s for SQLite upgrade headroom (free=%dB, required=%dB).", dir, freeBytes, required),
		}
	}
	return PreflightCheckResult{
		Name:    "database_writable",
		Status:  PreflightStatusPass,
		Message: fmt.Sprintf("SQLite directory %s is writable with %d MiB free.", dir, freeBytes/(1024*1024)),
	}
}

func sameImageRef(current, target string) bool {
	a, err := reference.ParseNormalizedNamed(current)
	if err != nil {
		return false
	}
	b, err := reference.ParseNormalizedNamed(target)
	if err != nil {
		return false
	}
	if digest, ok := a.(reference.Digested); ok {
		other, ok := b.(reference.Digested)
		return ok && reference.TrimNamed(a).String() == reference.TrimNamed(b).String() && digest.Digest() == other.Digest()
	}
	return reference.TagNameOnly(a).String() == reference.TagNameOnly(b).String()
}

func evaluateMQGuard(ctx context.Context, cli client.Client, namespace string, targets map[string]string) *PreflightCheckResult {
	requested, ok := targets["rbd-mq"]
	if !ok || strings.TrimSpace(requested) == "" {
		return nil
	}
	if cli == nil {
		return &PreflightCheckResult{
			Name:    "mq_guard",
			Status:  PreflightStatusUnknown,
			Code:    "MQ_INSPECTION_UNCHECKED",
			Message: "Kubernetes client unavailable; rbd-mq replacement guard could not be checked.",
		}
	}
	var current v1alpha1.RbdComponent
	if err := cli.Get(ctx, types.NamespacedName{Namespace: namespace, Name: "rbd-mq"}, &current); err != nil {
		return &PreflightCheckResult{
			Name:    "mq_guard",
			Status:  PreflightStatusFail,
			Code:    "MQ_INSPECTION_FAILED",
			Message: "Cannot inspect the current rbd-mq image during preflight; no component images were changed.",
		}
	}
	if !sameImageRef(current.Spec.Image, requested) {
		return &PreflightCheckResult{
			Name:    "mq_guard",
			Status:  PreflightStatusFail,
			Code:    "MQ_REPLACEMENT_REQUIRES_MAINTENANCE",
			Message: "Online replacement of in-memory rbd-mq is blocked; keep the current rbd-mq image or exclude rbd-mq from online upgrade.",
		}
	}
	return &PreflightCheckResult{
		Name:    "mq_guard",
		Status:  PreflightStatusPass,
		Message: "rbd-mq image matches currently installed image and will not be restarted.",
	}
}

func evaluateOperatorCapability(ctx context.Context, cli client.Client, namespace string) PreflightCheckResult {
	if cli == nil {
		return PreflightCheckResult{
			Name:    "operator_capability",
			Status:  PreflightStatusUnknown,
			Code:    "OPERATOR_UNCHECKED",
			Message: "Kubernetes client unavailable; rainbond-operator capability could not be checked.",
		}
	}
	var opDeploy appsv1.Deployment
	if err := cli.Get(ctx, types.NamespacedName{Namespace: namespace, Name: "rainbond-operator"}, &opDeploy); err != nil {
		if apierrors.IsNotFound(err) {
			return PreflightCheckResult{
				Name:    "operator_capability",
				Status:  PreflightStatusUnknown,
				Code:    "OPERATOR_NOT_FOUND",
				Message: "rainbond-operator deployment not found in namespace; online upgrade will not upgrade Operator/CRDs.",
			}
		}
		return PreflightCheckResult{
			Name:    "operator_capability",
			Status:  PreflightStatusFail,
			Code:    "OPERATOR_CHECK_FAILED",
			Message: fmt.Sprintf("Failed to inspect rainbond-operator: %v", err),
		}
	}
	if opDeploy.Status.ReadyReplicas < 1 {
		return PreflightCheckResult{
			Name:    "operator_capability",
			Status:  PreflightStatusFail,
			Code:    "OPERATOR_NOT_READY",
			Message: "rainbond-operator has no Ready replicas; component spec patches will not reconcile.",
		}
	}
	opImage := ""
	if len(opDeploy.Spec.Template.Spec.Containers) > 0 {
		opImage = opDeploy.Spec.Template.Spec.Containers[0].Image
	}
	// Check whether rbd-app-ui already has StartupProbe + MaxUnavailable=0 RollingUpdate from newer Operator.
	var uiDeploy appsv1.Deployment
	if err := cli.Get(ctx, types.NamespacedName{Namespace: namespace, Name: "rbd-app-ui"}, &uiDeploy); err == nil {
		hasStartup := len(uiDeploy.Spec.Template.Spec.Containers) > 0 && uiDeploy.Spec.Template.Spec.Containers[0].StartupProbe != nil
		keepsOldOnline := uiDeploy.Spec.Strategy.Type != appsv1.RecreateDeploymentStrategyType &&
			uiDeploy.Spec.Strategy.RollingUpdate != nil &&
			uiDeploy.Spec.Strategy.RollingUpdate.MaxUnavailable != nil &&
			uiDeploy.Spec.Strategy.RollingUpdate.MaxUnavailable.IntVal == 0
		if !hasStartup || !keepsOldOnline {
			return PreflightCheckResult{
				Name:    "operator_capability",
				Status:  PreflightStatusUnknown,
				Code:    "LEGACY_OPERATOR_LIMITED_PROTECTION",
				Message: fmt.Sprintf("rainbond-operator (%s) is Ready, but rbd-app-ui lacks StartupProbe or MaxUnavailable=0 RollingUpdate (legacy Operator); online upgrade will not upgrade Operator automatically.", opImage),
			}
		}
	}
	return PreflightCheckResult{
		Name:    "operator_capability",
		Status:  PreflightStatusPass,
		Message: fmt.Sprintf("rainbond-operator (%s) is Ready with upgraded startup probe and keep-old-online rollout settings.", opImage),
	}
}

func evaluateTargetImagesPreflight(targets map[string]string, nodeRes PreflightCheckResult) PreflightCheckResult {
	if len(targets) == 0 {
		return PreflightCheckResult{
			Name:    "target_images",
			Status:  PreflightStatusUnknown,
			Code:    "TARGET_IMAGES_UNSPECIFIED",
			Message: "No target images provided for preflight validation.",
		}
	}
	for name, img := range targets {
		if _, err := reference.ParseNormalizedNamed(img); err != nil {
			return PreflightCheckResult{
				Name:    "target_images",
				Status:  PreflightStatusFail,
				Code:    "INVALID_TARGET_IMAGE",
				Message: fmt.Sprintf("Invalid target image reference for %s: %s", name, img),
			}
		}
	}
	// Remote registry reachability & multi-arch manifest pullability cannot be proven
	// offline without executing a node pull; explicitly report unknown rather than pass.
	return PreflightCheckResult{
		Name:    "target_images",
		Status:  PreflightStatusUnknown,
		Code:    "IMAGE_PULL_NOT_PREPULLED",
		Message: fmt.Sprintf("Validated %d target image reference(s). Actual registry pullability and architecture match will be verified during candidate check/rollout (%s).", len(targets), nodeRes.Message),
	}
}

// EvaluateReadOnlyPreflight executes all read-only prerequisite checks for the
// multi-cluster planning phase before any cluster is mutated.
func EvaluateReadOnlyPreflight(
	ctx context.Context,
	cli client.Client,
	namespace string,
	targets map[string]string,
	dbCheck func(context.Context) PreflightCheckResult,
) *PreflightReport {
	checks := make([]PreflightCheckResult, 0, 6)

	// 1. Registry coordination check
	if cli == nil {
		checks = append(checks, PreflightCheckResult{
			Name:    "registry_coordination",
			Status:  PreflightStatusUnknown,
			Code:    "REGISTRY_UNCHECKED",
			Message: "Kubernetes client unavailable; registry coordination was not checked.",
		})
	} else if err := CheckRegistryCoordination(ctx, cli, namespace); err != nil {
		code := "REGISTRY_COORDINATION_FAILED"
		msg := err.Error()
		var coordErr *RegistryCoordinationError
		if errors.As(err, &coordErr) {
			code = coordErr.Code
			msg = coordErr.Message
		}
		checks = append(checks, PreflightCheckResult{
			Name:    "registry_coordination",
			Status:  PreflightStatusFail,
			Code:    code,
			Message: msg,
		})
	} else {
		checks = append(checks, PreflightCheckResult{
			Name:    "registry_coordination",
			Status:  PreflightStatusPass,
			Message: "Registry coordination configuration passed preflight.",
		})
	}

	// 2. Node health & disk pressure check
	nodeRes := EvaluateClusterNodeHealth(ctx, cli)
	checks = append(checks, nodeRes)

	// 3. Database health / writability check
	if dbCheck != nil {
		checks = append(checks, dbCheck(ctx))
	}

	// 4. Operator readiness & protection capability check
	checks = append(checks, evaluateOperatorCapability(ctx, cli, namespace))

	// 5. Target image reference & pullability transparency check
	if len(targets) > 0 {
		checks = append(checks, evaluateTargetImagesPreflight(targets, nodeRes))
	}

	// 6. MQ replacement guard (when rbd-mq is included in targets)
	if mqRes := evaluateMQGuard(ctx, cli, namespace, targets); mqRes != nil {
		checks = append(checks, *mqRes)
	}

	report := &PreflightReport{
		Ready:  true,
		Status: PreflightStatusPass,
		Checks: checks,
	}
	hasUnknown := false
	for _, check := range checks {
		if check.Status == PreflightStatusFail {
			report.Ready = false
			report.Status = PreflightStatusFail
			if report.Code == "" {
				report.Code = check.Code
				report.Message = check.Message
			}
		} else if check.Status == PreflightStatusUnknown {
			hasUnknown = true
		}
	}
	if report.Status == PreflightStatusPass && hasUnknown {
		report.Status = PreflightStatusUnknown
	}
	return report
}
