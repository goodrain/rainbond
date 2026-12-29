package handler

import (
	"context"
	"fmt"
	"sort"
	"strings"

	"github.com/distribution/reference"
	operator "github.com/goodrain/rainbond-operator/api/v1alpha1"
	"github.com/goodrain/rainbond/api/model"
	digest "github.com/opencontainers/go-digest"
	appsv1 "k8s.io/api/apps/v1"
	corev1 "k8s.io/api/core/v1"
	apierrors "k8s.io/apimachinery/pkg/api/errors"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/apimachinery/pkg/types"
)

// ListUpgradeStatus accepts the original target images so a failed CR patch can
// never be mistaken for a completed rollout of the previously installed image.
// Calls without targets retain the legacy inventory and verify current CR images.
func (c *clusterAction) ListUpgradeStatus(targets ...map[string]string) ([]model.ComponentStatus, error) {
	components := []string{ComponentRainbondOperator, ComponentRBDAPI, ComponentRBDWorker, ComponentRBDAPPUI, ComponentRBDChaos, ComponentRBDMQ}
	requested := map[string]string{}
	if len(targets) > 0 && len(targets[0]) > 0 {
		requested = targets[0]
		components = make([]string, 0, len(requested))
		for name := range requested {
			components = append(components, name)
		}
		sort.Strings(components)
	}
	statuses := make([]model.ComponentStatus, 0, len(components))
	for _, name := range components {
		var status model.ComponentStatus
		var err error
		if name == ComponentRBDChaos {
			status, err = c.checkDaemonSetStatus(name, requested[name])
		} else {
			status, err = c.checkDeploymentStatus(name, requested[name])
		}
		if err != nil {
			if name == ComponentRBDAPPUI && requested[name] == "" && apierrors.IsNotFound(err) {
				continue
			}
			status.Name = name
			if status.TargetImage == "" {
				status.TargetImage = requested[name]
			}
			status.Status = "Failed"
			status.Message = err.Error()
			if status.PodImages == nil {
				status.PodImages = []model.UpgradePodImage{}
			}
		}
		statuses = append(statuses, status)
	}
	return statuses, nil
}

func (c *clusterAction) upgradeDesiredImage(name, requested, template string) (string, string, bool, error) {
	if name == ComponentRainbondOperator {
		if requested != "" {
			return requested, template, true, nil
		}
		return template, template, true, nil
	}
	if c.client == nil {
		return requested, template, false, fmt.Errorf("cannot read component %s desired image", name)
	}
	var component operator.RbdComponent
	if err := c.client.Get(context.Background(), types.NamespacedName{Namespace: c.namespace, Name: name}, &component); err != nil {
		return requested, template, false, fmt.Errorf("read component %s desired image: %w", name, err)
	}
	currentImage := component.Spec.Image
	if currentImage == "" {
		currentImage = template
	}
	if requested != "" {
		return requested, currentImage, upgradeImagesMatch(component.Spec.Image, requested), nil
	}
	if component.Spec.Image == "" {
		return "", currentImage, false, fmt.Errorf("component %s has no desired image", name)
	}
	return component.Spec.Image, currentImage, true, nil
}

func upgradeImagesMatch(actual, target string) bool {
	if actual == "" || target == "" {
		return false
	}
	actualRef, actualErr := reference.ParseNormalizedNamed(actual)
	targetRef, targetErr := reference.ParseNormalizedNamed(target)
	if actualErr != nil || targetErr != nil {
		return false
	}
	actualDigest, actualHasDigest := actualRef.(reference.Digested)
	targetDigest, targetHasDigest := targetRef.(reference.Digested)
	if actualHasDigest && targetHasDigest {
		return actualRef.Name() == targetRef.Name() && actualDigest.Digest() == targetDigest.Digest()
	}
	return reference.TagNameOnly(actualRef).String() == reference.TagNameOnly(targetRef).String()
}

func upgradeContainer(containers []corev1.Container, component string) (corev1.Container, bool) {
	for _, container := range containers {
		if container.Name == component {
			return container, true
		}
	}
	// Older operator installations may use a different container name. A single
	// container is unambiguous; never pick a sidecar from a multi-container Pod.
	if len(containers) == 1 {
		return containers[0], true
	}
	return corev1.Container{}, false
}

func upgradeProgress(updated, available, desired int32) int64 {
	if desired <= 0 {
		return 0
	}
	progress := (int64(updated) + int64(available)) * 50 / int64(desired)
	if progress > 99 {
		return 99
	}
	if progress < 0 {
		return 0
	}
	return progress
}

func (c *clusterAction) checkDeploymentStatus(name string, requested ...string) (model.ComponentStatus, error) {
	return c.checkDeploymentStatusEvidence(name, false, requested...)
}

// checkDeploymentStatusEvidence keeps current-installation health private to planning.
func (c *clusterAction) checkDeploymentStatusEvidence(name string, currentHealth bool, requested ...string) (model.ComponentStatus, error) {
	deployment, err := c.clientset.AppsV1().Deployments(c.namespace).Get(context.Background(), name, metav1.GetOptions{})
	if err != nil {
		return model.ComponentStatus{}, fmt.Errorf("get deployment %s: %w", name, err)
	}
	container, found := upgradeContainer(deployment.Spec.Template.Spec.Containers, name)
	target := ""
	if len(requested) > 0 {
		target = requested[0]
	}
	target, currentImage, desiredMatches, err := c.upgradeDesiredImage(name, target, container.Image)
	if err != nil {
		return model.ComponentStatus{}, err
	}
	status := model.ComponentStatus{Name: name, TargetImage: target, CurrentImage: currentImage, Generation: deployment.Generation, ObservedGeneration: deployment.Status.ObservedGeneration, Status: "Upgrading", Message: "Waiting for target image rollout", PodImages: []model.UpgradePodImage{}}
	if !desiredMatches {
		status.Status = "Failed"
		status.Message = "Component desired image does not match the requested upgrade target"
		return status, nil
	}
	// Conditions may still describe the previous rollout until the Deployment
	// controller observes this template generation.
	if deployment.Status.ObservedGeneration < deployment.Generation {
		status.Message = "Waiting for deployment controller to observe the current generation"
		return status, nil
	}
	for _, condition := range deployment.Status.Conditions {
		if (condition.Type == appsv1.DeploymentProgressing && condition.Status == corev1.ConditionFalse && condition.Reason == "ProgressDeadlineExceeded") || (condition.Type == appsv1.DeploymentReplicaFailure && condition.Status == corev1.ConditionTrue) {
			status.Status = "Failed"
			status.Message = condition.Reason + ": " + condition.Message
			return status, nil
		}
	}
	if !found || !upgradeImagesMatch(container.Image, target) {
		status.Message = "Waiting for operator to reconcile the target image"
		return status, nil
	}
	if deployment.Spec.Replicas == nil || *deployment.Spec.Replicas <= 0 {
		status.Message = "No desired replicas to verify"
		return status, nil
	}
	desired := *deployment.Spec.Replicas
	status.Progress = upgradeProgress(deployment.Status.UpdatedReplicas, deployment.Status.AvailableReplicas, desired)
	ready, message, failed, err := c.verifyUpgradePods(name, container.Name, target, deployment.Spec.Selector, "Deployment", deployment.UID, desired, &status, currentHealth)
	if err != nil {
		return status, err
	}
	if message != "" {
		status.Message = message
	}
	if failed {
		status.Status = "Failed"
		return status, nil
	}
	if deployment.DeletionTimestamp == nil && deployment.Generation > 0 && deployment.Status.ObservedGeneration >= deployment.Generation &&
		deployment.Status.Replicas == desired && deployment.Status.UpdatedReplicas == desired && deployment.Status.ReadyReplicas == desired &&
		deployment.Status.AvailableReplicas == desired && deployment.Status.UnavailableReplicas == 0 && ready {
		status.Status = "Completed"
		status.Progress = 100
		status.Message = "Target image rollout completed"
	}
	return status, nil
}

func (c *clusterAction) checkDaemonSetStatus(name string, requested ...string) (model.ComponentStatus, error) {
	return c.checkDaemonSetStatusEvidence(name, false, requested...)
}

// checkDaemonSetStatusEvidence keeps current-installation health private to planning.
func (c *clusterAction) checkDaemonSetStatusEvidence(name string, currentHealth bool, requested ...string) (model.ComponentStatus, error) {
	daemonSet, err := c.clientset.AppsV1().DaemonSets(c.namespace).Get(context.Background(), name, metav1.GetOptions{})
	if err != nil {
		return model.ComponentStatus{}, fmt.Errorf("get daemonset %s: %w", name, err)
	}
	container, found := upgradeContainer(daemonSet.Spec.Template.Spec.Containers, name)
	target := ""
	if len(requested) > 0 {
		target = requested[0]
	}
	target, currentImage, desiredMatches, err := c.upgradeDesiredImage(name, target, container.Image)
	if err != nil {
		return model.ComponentStatus{}, err
	}
	status := model.ComponentStatus{Name: name, TargetImage: target, CurrentImage: currentImage, Generation: daemonSet.Generation, ObservedGeneration: daemonSet.Status.ObservedGeneration, Status: "Upgrading", Message: "Waiting for target image rollout", PodImages: []model.UpgradePodImage{}}
	if !desiredMatches {
		status.Status = "Failed"
		status.Message = "Component desired image does not match the requested upgrade target"
		return status, nil
	}
	if !found || !upgradeImagesMatch(container.Image, target) {
		status.Message = "Waiting for operator to reconcile the target image"
		return status, nil
	}
	desired := daemonSet.Status.DesiredNumberScheduled
	if desired <= 0 {
		status.Message = "No scheduled nodes to verify"
		return status, nil
	}
	status.Progress = upgradeProgress(daemonSet.Status.UpdatedNumberScheduled, daemonSet.Status.NumberAvailable, desired)
	ready, message, failed, err := c.verifyUpgradePods(name, container.Name, target, daemonSet.Spec.Selector, "DaemonSet", daemonSet.UID, desired, &status, currentHealth)
	if err != nil {
		return status, err
	}
	if message != "" {
		status.Message = message
	}
	if failed {
		status.Status = "Failed"
		return status, nil
	}
	if daemonSet.DeletionTimestamp == nil && daemonSet.Generation > 0 && daemonSet.Status.ObservedGeneration >= daemonSet.Generation &&
		daemonSet.Status.CurrentNumberScheduled == desired && daemonSet.Status.UpdatedNumberScheduled == desired && daemonSet.Status.NumberReady == desired &&
		daemonSet.Status.NumberAvailable == desired && daemonSet.Status.NumberUnavailable == 0 && daemonSet.Status.NumberMisscheduled == 0 && ready {
		status.Status = "Completed"
		status.Progress = 100
		status.Message = "Target image rollout completed"
	} else if daemonSet.Status.ObservedGeneration < daemonSet.Generation {
		status.Message = "Waiting for daemonset controller to observe the current generation"
	}
	return status, nil
}

func (c *clusterAction) verifyUpgradePods(component, container, target string, selector *metav1.LabelSelector, kind string, uid types.UID, desired int32, status *model.ComponentStatus, currentHealth ...bool) (bool, string, bool, error) {
	if selector == nil || uid == "" {
		return false, "Workload selector or identity is unavailable", false, nil
	}
	labelSelector, err := metav1.LabelSelectorAsSelector(selector)
	if err != nil {
		return false, "", false, fmt.Errorf("invalid selector for %s: %w", component, err)
	}
	pods, err := c.clientset.CoreV1().Pods(c.namespace).List(context.Background(), metav1.ListOptions{LabelSelector: labelSelector.String()})
	if err != nil {
		return false, "", false, fmt.Errorf("list pods for %s: %w", component, err)
	}
	active, ready := int32(0), int32(0)
	message := "Waiting for target image Pods"
	replicaSets := map[string]*appsv1.ReplicaSet{}
	for _, pod := range pods.Items {
		if terminalComponentPod(pod) {
			continue
		}
		owned, err := c.upgradePodOwnedBy(pod, kind, component, uid, replicaSets)
		if err != nil {
			return false, "", false, err
		}
		if !owned {
			continue
		}
		active++
		podReady, podMessage, failed, evidence := upgradePodImage(pod, container, target, currentHealth...)
		status.PodImages = append(status.PodImages, evidence)
		if failed {
			return false, podMessage, true, nil
		}
		if podReady {
			ready++
		} else {
			message = podMessage
		}
	}
	return active == desired && ready == desired, message, false, nil
}

func (c *clusterAction) upgradePodOwnedBy(pod corev1.Pod, kind, name string, uid types.UID, replicaSets map[string]*appsv1.ReplicaSet) (bool, error) {
	if pod.Namespace != c.namespace {
		return false, nil
	}
	if kind == "DaemonSet" {
		owner := componentControllerOwner(pod.OwnerReferences, kind)
		return owner != nil && owner.Name == name && owner.UID == uid, nil
	}
	owner := componentControllerOwner(pod.OwnerReferences, "ReplicaSet")
	if owner == nil {
		return false, nil
	}
	rs, found := replicaSets[owner.Name]
	if !found {
		var err error
		rs, err = c.clientset.AppsV1().ReplicaSets(c.namespace).Get(context.Background(), owner.Name, metav1.GetOptions{})
		if err != nil {
			return false, fmt.Errorf("get pod %s replica set: %w", pod.Name, err)
		}
		replicaSets[owner.Name] = rs
	}
	controller := componentControllerOwner(rs.OwnerReferences, "Deployment")
	return rs.Namespace == c.namespace && rs.UID == owner.UID && controller != nil && controller.Name == name && controller.UID == uid, nil
}

func upgradePodImage(pod corev1.Pod, container, target string, currentHealth ...bool) (bool, string, bool, model.UpgradePodImage) {
	evidence := model.UpgradePodImage{PodName: pod.Name, ContainerName: container}
	for _, spec := range pod.Spec.Containers {
		if spec.Name == container {
			evidence.Image = spec.Image
			break
		}
	}
	var selected *corev1.ContainerStatus
	for i := range pod.Status.ContainerStatuses {
		cs := &pod.Status.ContainerStatuses[i]
		if cs.Name == container {
			selected = cs
			evidence.RuntimeImage = cs.Image
			evidence.ImageID = cs.ImageID
			evidence.Ready = cs.Ready
			break
		}
	}
	// An old-image Pod can still be failing while its replacement is rolling
	// out. Attribute runtime failures only to Pods requesting this target.
	if !upgradeImagesMatch(evidence.Image, target) {
		return false, fmt.Sprintf("Pod %s is not running the target image", pod.Name), false, evidence
	}
	for _, cs := range append(pod.Status.InitContainerStatuses, pod.Status.ContainerStatuses...) {
		if cs.State.Waiting != nil && (strings.Contains(cs.State.Waiting.Reason, "BackOff") || cs.State.Waiting.Reason == "ErrImagePull" || cs.State.Waiting.Reason == "InvalidImageName" || cs.State.Waiting.Reason == "CreateContainerConfigError" || cs.State.Waiting.Reason == "RunContainerError") {
			detail := formatWaitingDiagnostic(cs)
			if detail != "" {
				return false, fmt.Sprintf("Pod %s container %s: %s (%s)", pod.Name, cs.Name, cs.State.Waiting.Reason, detail), true, evidence
			}
			return false, fmt.Sprintf("Pod %s container %s: %s", pod.Name, cs.Name, cs.State.Waiting.Reason), true, evidence
		}
		if cs.State.Terminated != nil && cs.State.Terminated.ExitCode != 0 {
			detail := formatTerminatedDiagnostic(cs.State.Terminated)
			if detail != "" {
				return false, fmt.Sprintf("Pod %s container %s exited with code %d (%s)", pod.Name, cs.Name, cs.State.Terminated.ExitCode, detail), true, evidence
			}
			return false, fmt.Sprintf("Pod %s container %s exited with code %d", pod.Name, cs.Name, cs.State.Terminated.ExitCode), true, evidence
		}
	}

	if pod.Status.Phase == corev1.PodPending {
		for _, cond := range pod.Status.Conditions {
			if cond.Type == corev1.PodScheduled && cond.Status == corev1.ConditionFalse && cond.Reason == corev1.PodReasonUnschedulable {
				msg := sanitizeUpgradeDiagnostic(cond.Message)
				if msg != "" {
					return false, fmt.Sprintf("Pod %s unschedulable: %s", pod.Name, msg), false, evidence
				}
				return false, fmt.Sprintf("Pod %s is unschedulable", pod.Name), false, evidence
			}
		}
	}

	if !upgradeContainerRunning(selected) {
		return false, fmt.Sprintf("Pod %s has no verifiable running container identity", pod.Name), false, evidence
	}
	planningHealth := len(currentHealth) > 0 && currentHealth[0]
	if matched, message := upgradeRuntimeImageEvidence(evidence.RuntimeImage, evidence.ImageID, target, planningHealth); !matched {
		return false, fmt.Sprintf("Pod %s: %s", pod.Name, message), false, evidence
	}
	if pod.DeletionTimestamp != nil || !podReadyForOverview(pod) || !evidence.Ready {
		return false, fmt.Sprintf("Pod %s is not ready", pod.Name), false, evidence
	}
	return true, "", false, evidence
}

// upgradeContainerRunning requires positive running-state evidence; Ready alone
// can outlive the status update that removed or replaced a container.
func upgradeContainerRunning(container *corev1.ContainerStatus) bool {
	if container == nil || container.State.Running == nil || container.State.Waiting != nil || container.State.Terminated != nil {
		return false
	}
	runtime, id, ok := strings.Cut(container.ContainerID, "://")
	return ok && runtime != "" && id != "" && !strings.ContainsAny(container.ContainerID, " \t\r\n") && !strings.Contains(id, "://")
}

// upgradeRuntimeImageID accepts a named pull digest or a recognized content ID.
// It does not equate an index/manifest digest with a child/config digest.
func upgradeRuntimeImageID(value string) (reference.Named, bool) {
	if value == "" || strings.TrimSpace(value) != value {
		return nil, false
	}
	if scheme, identifier, hasScheme := strings.Cut(value, "://"); hasScheme {
		switch scheme {
		case "docker-pullable", "docker", "containerd", "cri-o", "crio":
			value = identifier
		default:
			return nil, false
		}
	}
	// Parse a bare digest first: a Docker name parser can interpret sha256:... as
	// the repository "sha256" and an arbitrary tag instead of an image ID.
	if _, err := digest.Parse(value); err == nil {
		return nil, true
	}
	named, err := reference.ParseNormalizedNamed(value)
	if err != nil {
		return nil, false
	}
	resolved, ok := named.(reference.Digested)
	return named, ok && resolved.Digest().Validate() == nil
}

func upgradeRuntimeImageEvidence(runtimeImage, imageID, target string, currentHealth bool) (bool, string) {
	identity, valid := upgradeRuntimeImageID(imageID)
	if !valid {
		return false, "has no verifiable runtime image ID"
	}
	expected, err := reference.ParseNormalizedNamed(target)
	if err != nil {
		return false, "has an invalid target image"
	}
	if identity != nil && identity.Name() != expected.Name() {
		return false, "runtime image ID does not match the target image repository"
	}
	if _, err := digest.Parse(runtimeImage); err == nil {
		// Some CRI implementations expose the config ID as Image when no RepoTag is
		// available. Only the named ImageID can bind that container to a pull ref.
		if identity == nil {
			return false, "bare runtime image has no named image ID binding"
		}
		if currentHealth {
			// Planning asks whether the owned, running current installation is healthy;
			// it does not certify a future tag or an unresolved index/child mapping.
			return true, ""
		}
		pinned, ok := expected.(reference.Digested)
		if !ok || pinned.Digest() != identity.(reference.Digested).Digest() {
			return false, "runtime image ID cannot prove the requested target digest"
		}
		return true, ""
	}
	if !upgradeImagesMatch(runtimeImage, target) {
		return false, "is not running the target image"
	}
	// A matching named runtime ref identifies the requested image. The associated
	// valid image ID may still identify an index, child manifest, or config blob.
	return true, ""
}

func formatWaitingDiagnostic(cs corev1.ContainerStatus) string {
	if cs.State.Waiting == nil {
		return ""
	}
	if cs.State.Waiting.Reason == "CrashLoopBackOff" && cs.LastTerminationState.Terminated != nil {
		last := cs.LastTerminationState.Terminated
		if last.Reason != "" {
			return fmt.Sprintf("last exit code %d: %s", last.ExitCode, sanitizeUpgradeDiagnostic(last.Reason))
		}
		return fmt.Sprintf("last exit code %d", last.ExitCode)
	}
	return sanitizeUpgradeDiagnostic(cs.State.Waiting.Message)
}

func formatTerminatedDiagnostic(term *corev1.ContainerStateTerminated) string {
	if term == nil {
		return ""
	}
	reason := sanitizeUpgradeDiagnostic(term.Reason)
	msg := sanitizeUpgradeDiagnostic(term.Message)
	if reason != "" && msg != "" && reason != msg {
		return reason + ": " + msg
	}
	if reason != "" {
		return reason
	}
	return msg
}

// sanitizeUpgradeDiagnostic collapses whitespace, strips URL userinfo/bearer
// credentials, and bounds length so Pod diagnostics stay safe and readable.
func sanitizeUpgradeDiagnostic(raw string) string {
	cleaned := strings.Join(strings.Fields(raw), " ")
	if cleaned == "" {
		return ""
	}
	lower := strings.ToLower(cleaned)
	for _, scheme := range []string{"https://", "http://"} {
		start := 0
		for {
			idx := strings.Index(lower[start:], scheme)
			if idx < 0 {
				break
			}
			schemeEnd := start + idx + len(scheme)
			rest := cleaned[schemeEnd:]
			at := strings.Index(rest, "@")
			slash := strings.IndexAny(rest, "/ ")
			if at >= 0 && (slash < 0 || at < slash) {
				cleaned = cleaned[:schemeEnd] + "***@" + rest[at+1:]
				lower = strings.ToLower(cleaned)
				start = schemeEnd + 4
				continue
			}
			start = schemeEnd
		}
	}
	if idx := strings.Index(strings.ToLower(cleaned), "bearer "); idx >= 0 {
		rest := cleaned[idx+7:]
		end := strings.IndexAny(rest, " ,;\t\r\n")
		if end < 0 {
			cleaned = cleaned[:idx+7] + "***"
		} else {
			cleaned = cleaned[:idx+7] + "***" + rest[end:]
		}
	}
	const maxLen = 200
	if len(cleaned) > maxLen {
		return cleaned[:maxLen-3] + "..."
	}
	return cleaned
}
