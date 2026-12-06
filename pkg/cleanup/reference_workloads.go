package cleanup

import (
	"bytes"
	"encoding/json"
	"io"
	"strings"

	"github.com/docker/distribution/reference"
	"github.com/goodrain/rainbond/db/model"

	corev1 "k8s.io/api/core/v1"
	"k8s.io/apimachinery/pkg/apis/meta/v1/unstructured"
	utilyaml "k8s.io/apimachinery/pkg/util/yaml"
)

// Inspect only the API-defined pod template fields. Unknown custom resources
// cannot provide a negative-reference proof. Raw documents are never returned.
func inspectSavedWorkload(content string, image func(string)) bool {
	if len(content) == 0 || len(content) > 1<<20 {
		return false
	}
	decoder := utilyaml.NewYAMLOrJSONDecoder(strings.NewReader(content), 1024)
	observed := false
	for documents := 0; documents < 1000; documents++ {
		var object map[string]interface{}
		err := decoder.Decode(&object)
		if err == io.EOF {
			return observed
		}
		if err == nil && object == nil {
			continue // Helm can emit comment-only documents for disabled resources.
		}
		if err != nil || len(object) == 0 || !inspectWorkloadObject(object, image, 0) {
			return false
		}
		observed = true
	}
	return false
}
func inspectWorkloadObject(object map[string]interface{}, image func(string), depth int) bool {
	if depth > 8 {
		return false
	}
	kind, _ := object["kind"].(string)
	version, _ := object["apiVersion"].(string)
	group := ""
	if slash := strings.IndexByte(version, '/'); slash >= 0 {
		group = version[:slash]
	}
	if version == "apps.kubeblocks.io/v1" && (kind == "ComponentDefinition" || kind == "ComponentVersion") {
		return inspectKubeBlocksDefinitionReferences(object, image)
	}
	validVersion := map[string]bool{"v1": true, "apps/v1": true, "batch/v1": true, "networking.k8s.io/v1": true, "rbac.authorization.k8s.io/v1": true, "policy/v1": true, "autoscaling/v1": true, "autoscaling/v2": true, "apiextensions.k8s.io/v1": true, "rainbond.io/v1alpha1": true}
	if !validVersion[version] {
		return false
	}

	expectedGroup := map[string]string{"Deployment": "apps", "StatefulSet": "apps", "DaemonSet": "apps", "ReplicaSet": "apps", "Job": "batch", "CronJob": "batch", "Ingress": "networking.k8s.io", "NetworkPolicy": "networking.k8s.io", "Role": "rbac.authorization.k8s.io", "RoleBinding": "rbac.authorization.k8s.io", "ClusterRole": "rbac.authorization.k8s.io", "ClusterRoleBinding": "rbac.authorization.k8s.io", "PodDisruptionBudget": "policy", "HorizontalPodAutoscaler": "autoscaling", "CustomResourceDefinition": "apiextensions.k8s.io", "RBDPlugin": "rainbond.io", "ServiceMesh": "rainbond.io"}
	expectedGroup["RainbondCluster"], expectedGroup["RbdComponent"] = "rainbond.io", "rainbond.io"
	if group != expectedGroup[kind] {
		return false
	}
	if kind == "List" {
		items, found, err := unstructured.NestedSlice(object, "items")
		if err != nil || !found || len(items) > 1000 {
			return false
		}
		for _, item := range items {
			child, ok := item.(map[string]interface{})
			if !ok || !inspectWorkloadObject(child, image, depth+1) {
				return false
			}
		}
		return true
	}
	var fields []string
	switch kind {
	case "RainbondCluster", "RbdComponent":
		return inspectPlatformResourceReferences(object, image)
	case "ServiceMesh":
		// Native governance uses the platform mesh/probe images collected by
		// ReadPlatformHelperReferences, not an image field on this CR. Custom
		// providers can inject other images and remain incomplete evidence.
		provider, ok := object["provisioner"].(string)
		if !ok || (provider != model.GovernanceModeBuildInServiceMesh && provider != model.GovernanceModeKubernetesNativeService) {
			return false
		}
		for key := range object {
			switch key {
			case "apiVersion", "kind", "metadata", "provisioner", "selector", "status":
			default:
				return false
			}
		}
		selector, found, err := unstructured.NestedStringMap(object, "selector")
		return err == nil && found && len(selector) > 0
	case "Pod":
		fields = []string{"spec"}
	case "Deployment", "StatefulSet", "DaemonSet", "ReplicaSet", "ReplicationController", "Job":
		fields = []string{"spec", "template", "spec"}
	case "CronJob":
		fields = []string{"spec", "jobTemplate", "spec", "template", "spec"}
	case "Namespace", "Service", "Secret", "ConfigMap", "Ingress", "PersistentVolumeClaim", "PersistentVolume", "ServiceAccount", "Role", "RoleBinding", "ClusterRole", "ClusterRoleBinding", "NetworkPolicy", "ResourceQuota", "LimitRange", "PodDisruptionBudget", "HorizontalPodAutoscaler", "CustomResourceDefinition", "RBDPlugin":
		return true
	default:
		return false
	}
	spec, found, err := unstructured.NestedMap(object, fields...)
	if err != nil || !found {
		return false
	}
	return inspectSavedPodSpec(spec, image)
}

func inspectSavedPodSpec(spec map[string]interface{}, image func(string)) bool {
	for _, field := range []string{"containers", "initContainers", "ephemeralContainers"} {
		containers, present, err := unstructured.NestedSlice(spec, field)
		if err != nil || len(containers) > 1000 || (field == "containers" && (!present || len(containers) == 0)) {
			return false
		}
		for _, container := range containers {
			values, ok := container.(map[string]interface{})
			if !ok {
				return false
			}
			name, ok := values["image"].(string)
			if !ok || !inspectLiteralImage(name, image) {
				return false
			}
		}
	}
	// Unsupported image-backed volume definitions must not be overlooked.
	volumes, _, err := unstructured.NestedSlice(spec, "volumes")
	if err != nil {
		return false
	}
	for _, volume := range volumes {
		if value, ok := volume.(map[string]interface{}); !ok {
			return false
		} else if _, found := value["image"]; found {
			return false
		}
	}
	return true
}

func inspectLiteralImage(name string, image func(string)) bool {
	if _, err := reference.ParseNormalizedNamed(name); err != nil {
		return false
	}
	image(name)
	return true
}

func onlyReferenceFields(value map[string]interface{}, fields ...string) bool {
	allowed := make(map[string]bool, len(fields))
	for _, field := range fields {
		allowed[field] = true
	}
	for field := range value {
		if !allowed[field] {
			return false
		}
	}
	return true
}

func inspectPlatformResourceReferences(object map[string]interface{}, image func(string)) bool {
	if !onlyReferenceFields(object, "apiVersion", "kind", "metadata", "spec", "status") {
		return false
	}
	spec, found, err := unstructured.NestedMap(object, "spec")
	if err != nil || !found {
		return false
	}
	if object["kind"] == "RbdComponent" {
		if !onlyReferenceFields(spec, "replicas", "image", "imagePullPolicy", "args", "priorityComponent", "env", "resources", "volumeMounts", "volumes", "affinity", "tolerations") {
			return false
		}
		name, ok := spec["image"].(string)
		if !ok || !inspectLiteralImage(name, image) {
			return false
		}
		volumes, _, err := unstructured.NestedSlice(spec, "volumes")
		if err != nil {
			return false
		}
		for _, item := range volumes {
			volume, ok := item.(map[string]interface{})
			if !ok {
				return false
			}
			if _, found := volume["image"]; found {
				return false
			}
		}
		return true
	}
	if !onlyReferenceFields(spec, "enableHA", "rainbondImageRepository", "suffixHTTPHost", "gatewayIngressIPs", "nodesForGateway", "nodesForChaos", "installMode", "imageHub", "regionDatabase", "uiDatabase", "etcdConfig", "installVersion", "ciVersion", "rainbondVolumeSpecRWX", "rainbondVolumeSpecRWO", "sentinelImage", "cacheMode") {
		return false
	}
	if declared, found := spec["sentinelImage"]; found && declared != "" {
		name, ok := declared.(string)
		return ok && inspectLiteralImage(name, image)
	}
	return true
}

// These paths are defined by KubeBlocks v1.0.1 apps/v1. Other versions,
// definitions with additional fields and unresolved image templates stay unknown.
func inspectKubeBlocksDefinitionReferences(object map[string]interface{}, image func(string)) bool {
	if !onlyReferenceFields(object, "apiVersion", "kind", "metadata", "spec", "status") {
		return false
	}
	spec, found, err := unstructured.NestedMap(object, "spec")
	if err != nil || !found {
		return false
	}
	if object["kind"] == "ComponentDefinition" {
		if !onlyReferenceFields(spec, "provider", "description", "serviceKind", "serviceVersion", "labels", "annotations", "runtime") {
			return false
		}
		runtime, found, err := unstructured.NestedMap(spec, "runtime")
		if err != nil || !found {
			return false
		}
		raw, err := json.Marshal(runtime)
		if err != nil {
			return false
		}
		decoder := json.NewDecoder(bytes.NewReader(raw))
		decoder.DisallowUnknownFields()
		if err := decoder.Decode(&corev1.PodSpec{}); err != nil {
			return false
		}
		return inspectSavedPodSpec(runtime, image)
	}
	if !onlyReferenceFields(spec, "compatibilityRules", "releases") {
		return false
	}
	rules, found, err := unstructured.NestedSlice(spec, "compatibilityRules")
	if err != nil || !found || len(rules) == 0 || len(rules) > 128 {
		return false
	}
	for _, item := range rules {
		rule, ok := item.(map[string]interface{})
		if !ok || !onlyReferenceFields(rule, "compDefs", "releases") {
			return false
		}
		for _, field := range []string{"compDefs", "releases"} {
			values, found, err := unstructured.NestedStringSlice(rule, field)
			if err != nil || !found || len(values) == 0 || len(values) > 128 {
				return false
			}
		}
	}
	releases, found, err := unstructured.NestedSlice(spec, "releases")
	if err != nil || !found || len(releases) == 0 || len(releases) > 128 {
		return false
	}
	for _, item := range releases {
		release, ok := item.(map[string]interface{})
		if !ok || !onlyReferenceFields(release, "name", "changes", "serviceVersion", "images") {
			return false
		}
		images, found, err := unstructured.NestedStringMap(release, "images")
		if err != nil || !found || len(images) == 0 || len(images) > 128 {
			return false
		}
		for _, name := range images {
			if !inspectLiteralImage(name, image) {
				return false
			}
		}
	}
	return true
}
