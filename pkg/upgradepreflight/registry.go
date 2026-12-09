// Package upgradepreflight checks prerequisites without modifying an installation.
package upgradepreflight

import (
	"bytes"
	"context"
	"crypto/hmac"
	"encoding/base64"
	"encoding/json"
	"path"
	"strings"

	cleanup "github.com/goodrain/rainbond/pkg/cleanup"
	appsv1 "k8s.io/api/apps/v1"
	corev1 "k8s.io/api/core/v1"
	apierrors "k8s.io/apimachinery/pkg/api/errors"
	"k8s.io/apimachinery/pkg/apis/meta/v1/unstructured"
	"k8s.io/apimachinery/pkg/util/validation"
	"sigs.k8s.io/controller-runtime/pkg/client"
)

// RegistryCoordinationError is safe to return to an upgrade caller. It never
// contains credential contents or errors returned by the Kubernetes API.
type RegistryCoordinationError struct {
	Code    string `json:"code"`
	Message string `json:"message"`
}

func (e *RegistryCoordinationError) Error() string { return e.Message }
func refusal(code, message string) error {
	return &RegistryCoordinationError{Code: code, Message: message}
}

// CheckRegistryCoordination must run before any component image is patched.
// Standard installations need no coordination identity. Existing customized
// installations must already declare a supported coordinator and its identities;
// this check never provisions, rotates, or migrates a Secret or storage binding.
func CheckRegistryCoordination(ctx context.Context, cli client.Client, namespace string) error {
	if cli == nil || namespace == "" {
		return refusal("COORDINATION_INSPECTION_FAILED", "Cannot inspect registry coordination; verify the Kubernetes client and namespace before retrying.")
	}
	check := &inspection{ctx: ctx, cli: cli, namespace: namespace}
	hub, err := check.component("rbd-hub", true)
	if err != nil {
		return err
	}
	templates, err := check.hubTemplates()
	if err != nil {
		return err
	}
	cfg, configured, err := unstructured.NestedMap(hub.Object, "spec", "registryCoordination")
	if err != nil {
		return refusal("COORDINATION_CONFIGURATION_INVALID", "Registry coordination declaration is invalid; repair the existing Operator configuration before upgrading.")
	}
	enabled := configured
	for _, pod := range templates {
		if hasCoordinator(pod) {
			enabled = true
		}
	}
	if !enabled {
		return nil
	}
	if !configured {
		return refusal("COORDINATION_DECLARATION_REQUIRED", "Registry coordinator is enabled without a durable registryCoordination declaration. Preserve the existing identities and storage binding, install a compatible Operator/CRD, and reconcile the declaration before retrying the upgrade.")
	}
	scope := cleanup.ConsoleCoordinationScope{Enterprise: stringField(cfg, "enterpriseID"), Region: stringField(cfg, "regionName"), System: true}
	controlName, permitName := stringField(cfg, "controlSecret"), stringField(cfg, "permitSecret")
	if !scope.ValidIdentity() || !secretName(controlName) || !secretName(permitName) || controlName == permitName {
		return refusal("COORDINATION_CONFIGURATION_INVALID", "Registry coordination scope or independent Secret references are invalid; repair the existing declaration before upgrading.")
	}
	if len(templates) == 0 {
		return refusal("COORDINATION_RECONCILE_REQUIRED", "Registry coordinator declaration has no observed workload. Reconcile the compatible Operator and verify the existing coordinator before upgrading.")
	}
	for _, pod := range templates {
		if err = checkCoordinator(pod, cfg, controlName, permitName); err != nil {
			return err
		}
	}
	console, err := check.component("rbd-app-ui", false)
	if err != nil {
		return err
	}
	projection, err := componentProjection(console)
	if err != nil {
		return err
	}
	if !projectionFile(projection, "CLEANUP_SYSTEM_COORDINATION_FILE", controlName, "console.json", true) {
		return refusal("COORDINATION_CONSOLE_PROJECTION_REQUIRED", "Console must declare CLEANUP_SYSTEM_COORDINATION_FILE with a dedicated read-only console.json projection from the existing control Secret in rbd-app-ui. Reconcile it before retrying; do not replace the control key.")
	}
	api, err := check.component("rbd-api", false)
	if err != nil {
		return err
	}
	apiProjection, err := componentProjection(api)
	if err != nil {
		return err
	}
	if !projectionFile(apiProjection, "CLEANUP_REGISTRY_PERMIT_KEY_FILE", permitName, "key", true) {
		return refusal("COORDINATION_PERMIT_PROJECTION_REQUIRED", "Core API must declare CLEANUP_REGISTRY_PERMIT_KEY_FILE with a read-only projection of the existing independent permit Secret in rbd-api. Reconcile it before retrying.")
	}

	if err = check.workloadProjection("rbd-app-ui", "CLEANUP_SYSTEM_COORDINATION_FILE", controlName, "console.json"); err != nil {
		return err
	}
	if err = check.workloadProjection("rbd-api", "CLEANUP_REGISTRY_PERMIT_KEY_FILE", permitName, "key"); err != nil {
		return err
	}
	control, err := check.secret(controlName)
	if err != nil {
		return err
	}
	permit, err := check.secret(permitName)
	if err != nil {
		return err
	}
	key, permitKey := bytes.TrimSpace(control.Data["key"]), bytes.TrimSpace(permit.Data["key"])
	if !validKey(key) || !validKey(permitKey) || hmac.Equal(key, permitKey) {
		return refusal("COORDINATION_IDENTITY_INVALID", "Existing control and permit identities must be valid and independent. Verify the original platform Secrets without rotating them before retrying.")
	}
	raw := control.Data["console.json"]
	var document map[string]json.RawMessage
	if len(raw) > 16384 || json.Unmarshal(raw, &document) != nil || len(document) != 3 {
		return invalidProjection()
	}
	var enterprise, region, encoded string
	if json.Unmarshal(document["enterprise"], &enterprise) != nil || json.Unmarshal(document["region"], &region) != nil || json.Unmarshal(document["key"], &encoded) != nil || enterprise != scope.Enterprise || region != scope.Region || len(encoded) > 8192 {
		return invalidProjection()
	}
	projectedKey, err := base64.StdEncoding.Strict().DecodeString(encoded)
	if err != nil || !validKey(projectedKey) || !hmac.Equal(key, projectedKey) {
		return invalidProjection()
	}
	// Reject a change observed while checking related resources. Immutable Secrets
	// work normally: this path only reads and never attempts an in-place update.
	return check.unchanged()
}

func invalidProjection() error {
	return refusal("COORDINATION_IDENTITY_PROJECTION_INVALID", "Existing control Secret console.json does not match the coordinator scope and control identity. Restore a projection of the original key for the correct enterprise and region before retrying; do not rotate identities.")
}
func stringField(cfg map[string]interface{}, key string) string {
	value, _ := cfg[key].(string)
	return value
}
func secretName(name string) bool { return name != "" && len(validation.IsDNS1123Subdomain(name)) == 0 }
func validKey(key []byte) bool {
	return len(key) >= 32 && len(key) <= 4096 && !bytes.ContainsAny(key, " \t\r\n\x00")
}

type inspection struct {
	ctx       context.Context
	cli       client.Client
	namespace string
	observed  []client.Object
}

func (i *inspection) get(name string, object client.Object, optional bool) error {
	err := i.cli.Get(i.ctx, client.ObjectKey{Namespace: i.namespace, Name: name}, object)
	if apierrors.IsNotFound(err) && optional {
		return nil
	}
	if err != nil {
		return refusal("COORDINATION_INSPECTION_FAILED", "Cannot inspect registry coordination prerequisites. Verify resource existence and read permissions, then retry before changing component images.")
	}
	i.observed = append(i.observed, object.DeepCopyObject().(client.Object))
	return nil
}
func (i *inspection) component(name string, optional bool) (*unstructured.Unstructured, error) {
	object := &unstructured.Unstructured{}
	object.SetAPIVersion("rainbond.io/v1alpha1")
	object.SetKind("RbdComponent")
	err := i.get(name, object, optional)
	return object, err
}
func (i *inspection) secret(name string) (*corev1.Secret, error) {
	object := &corev1.Secret{}
	err := i.get(name, object, false)
	return object, err
}
func (i *inspection) hubTemplates() ([]corev1.PodTemplateSpec, error) {
	var result []corev1.PodTemplateSpec
	deployment := &appsv1.Deployment{}
	if err := i.get("rbd-hub", deployment, true); err != nil {
		return nil, err
	}
	if deployment.Name != "" {
		result = append(result, deployment.Spec.Template)
	}
	daemonset := &appsv1.DaemonSet{}
	if err := i.get("rbd-hub", daemonset, true); err != nil {
		return nil, err
	}
	if daemonset.Name != "" {
		result = append(result, daemonset.Spec.Template)
	}
	pods := &corev1.PodList{}
	if err := i.cli.List(i.ctx, pods, client.InNamespace(i.namespace)); err != nil {
		return nil, refusal("COORDINATION_INSPECTION_FAILED", "Cannot inspect running registry Pods; verify Pod list permission and retry before changing component images.")
	}
	for idx := range pods.Items {
		pod := &pods.Items[idx]
		if pod.Labels["name"] != "rbd-hub" && !strings.HasPrefix(pod.Name, "rbd-hub-") {
			continue
		}
		if pod.Status.Phase == corev1.PodSucceeded || pod.Status.Phase == corev1.PodFailed {
			continue
		}
		result = append(result, corev1.PodTemplateSpec{ObjectMeta: pod.ObjectMeta, Spec: pod.Spec})
		i.observed = append(i.observed, pod.DeepCopy())
	}
	return result, nil
}

// A declaration alone is insufficient: an older or paused Operator may not yet
// have rendered it. Require each observed workload to carry the same projection.
func (i *inspection) workloadProjection(name, env, secret, key string) error {
	var templates []corev1.PodTemplateSpec
	deployment := &appsv1.Deployment{}
	if err := i.get(name, deployment, true); err != nil {
		return err
	}
	if deployment.Name != "" {
		templates = append(templates, deployment.Spec.Template)
	}
	daemonset := &appsv1.DaemonSet{}
	if err := i.get(name, daemonset, true); err != nil {
		return err
	}
	if daemonset.Name != "" {
		templates = append(templates, daemonset.Spec.Template)
	}
	if len(templates) == 0 {
		return projectionReconcileRequired()
	}
	for _, template := range templates {
		found := false
		for _, container := range template.Spec.Containers {
			if container.Name != name {
				continue
			}
			if found || !projectionFile(podProjection{Container: container, Volumes: template.Spec.Volumes}, env, secret, key, true) {
				return projectionReconcileRequired()
			}
			found = true
		}
		if !found {
			return projectionReconcileRequired()
		}
	}
	return nil
}
func projectionReconcileRequired() error {
	return refusal("COORDINATION_RECONCILE_REQUIRED", "Console or Core API workload is missing the declared read-only coordination identity projection. Reconcile the compatible Operator and verify its workload mounts before retrying the upgrade.")
}

func (i *inspection) unchanged() error {
	for _, old := range i.observed {
		current := old.DeepCopyObject().(client.Object)
		if err := i.cli.Get(i.ctx, client.ObjectKeyFromObject(old), current); err != nil {
			return refusal("COORDINATION_INSPECTION_FAILED", "Cannot recheck registry coordination resources; retry before changing component images.")
		}
		if current.GetUID() != old.GetUID() || current.GetResourceVersion() != old.GetResourceVersion() {
			return refusal("COORDINATION_CONFIGURATION_CHANGED", "Registry coordination configuration changed during preflight. Wait for reconciliation to settle and retry; no component images were changed by this check.")
		}
	}
	return nil
}
func hasCoordinator(pod corev1.PodTemplateSpec) bool {
	if pod.Annotations["rainbond.io/registry-gc-executor"] == "v1" {
		return true
	}
	for _, container := range pod.Spec.Containers {
		if coordinator(container) {
			return true
		}
	}
	return false
}
func coordinator(c corev1.Container) bool {
	return c.Name == "registry-coordinator" || (len(c.Command) > 0 && path.Base(c.Command[0]) == "registry-coordinator")
}
func checkCoordinator(pod corev1.PodTemplateSpec, cfg map[string]interface{}, control, permit string) error {
	count := 0
	for _, container := range pod.Spec.Containers {
		if !coordinator(container) {
			continue
		}
		count++
		args := map[string]string{}
		for _, arg := range container.Args {
			parts := strings.SplitN(strings.TrimPrefix(arg, "--"), "=", 2)
			if len(parts) != 2 || !strings.HasPrefix(arg, "--") {
				return coordinatorMismatch()
			}
			if _, exists := args[parts[0]]; exists {
				return coordinatorMismatch()
			}
			args[parts[0]] = parts[1]
		}
		required := map[string]string{"console-system-identity": "true", "console-enterprise": stringField(cfg, "enterpriseID"), "console-region": stringField(cfg, "regionName"), "storage-id": stringField(cfg, "storageID"), "storage-generation": stringField(cfg, "generation"), "volume-uid": stringField(cfg, "volumeUID"), "registry-path": stringField(cfg, "registryPath")}
		for key, value := range required {
			if value == "" || args[key] != value {
				return coordinatorMismatch()
			}
		}
		projection := podProjection{Container: container, Volumes: pod.Spec.Volumes}
		if !projectedFile(projection, args["credential-file"], control, "key", true) || !projectedFile(projection, args["permit-key-file"], permit, "key", true) {
			return coordinatorMismatch()
		}
	}
	if count != 1 {
		return coordinatorMismatch()
	}
	return nil
}
func coordinatorMismatch() error {
	return refusal("COORDINATION_RECONCILE_REQUIRED", "Observed registry coordinator does not match its declared system scope, storage binding, or separate read-only control/permit projections. Reconcile the compatible Operator without replacing identities or storage, then retry.")
}

type podProjection struct {
	corev1.Container
	Volumes []corev1.Volume `json:"volumes,omitempty"`
}

func componentProjection(object *unstructured.Unstructured) (podProjection, error) {
	var projection podProjection
	spec, found, err := unstructured.NestedMap(object.Object, "spec")
	if err != nil || !found {
		return projection, coordinatorMismatch()
	}
	// Decode the existing core Pod fields, without depending on a newer vendored
	// RbdComponent type that could discard custom registryCoordination fields.
	raw, err := json.Marshal(spec)
	if err != nil || json.Unmarshal(raw, &projection) != nil {
		return projection, coordinatorMismatch()
	}
	return projection, nil
}
func projectionFile(projection podProjection, env, secret, key string, onlyEntry bool) bool {
	file := ""
	found := false
	for _, entry := range projection.Env {
		if entry.Name == env {
			if found || entry.ValueFrom != nil {
				return false
			}
			found = true
			file = entry.Value
		}
	}
	return found && projectedFile(projection, file, secret, key, onlyEntry)
}
func projectedFile(projection podProjection, file, secret, key string, onlyEntry bool) bool {
	if file == "" || !path.IsAbs(file) || path.Clean(file) != file {
		return false
	}
	var selected *corev1.VolumeMount
	for idx := range projection.VolumeMounts {
		mount := &projection.VolumeMounts[idx]
		if file == mount.MountPath || strings.HasPrefix(file, strings.TrimSuffix(mount.MountPath, "/")+"/") {
			if selected != nil && len(selected.MountPath) == len(mount.MountPath) {
				return false
			}
			if selected == nil || len(mount.MountPath) > len(selected.MountPath) {
				selected = mount
			}
		}
	}
	if selected == nil || !selected.ReadOnly || selected.SubPath != "" || selected.SubPathExpr != "" {
		return false
	}
	for _, volume := range projection.Volumes {
		if volume.Name != selected.Name {
			continue
		}
		source := volume.Secret
		if source == nil || source.SecretName != secret || (source.Optional != nil && *source.Optional) {
			return false
		}
		relative := strings.TrimPrefix(file, strings.TrimSuffix(selected.MountPath, "/")+"/")
		if onlyEntry && len(source.Items) != 1 {
			return false
		}
		for _, item := range source.Items {
			if item.Key == key && item.Path == relative {
				return true
			}
		}
		return false
	}
	return false
}
