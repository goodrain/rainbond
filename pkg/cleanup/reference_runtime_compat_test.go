package cleanup

import (
	"reflect"
	"sort"
	"strings"
	"testing"
)

func TestRegistryReferenceInventoryIncludesNestedPlatformImages(t *testing.T) {
	content := `# a disabled Helm resource
---
apiVersion: rainbond.io/v1alpha1
kind: RbdComponent
spec:
  image: example.invalid/api:v1
---
apiVersion: rainbond.io/v1alpha1
kind: RainbondCluster
spec:
  sentinelImage: example.invalid/sentinel:v3
---
apiVersion: apps.kubeblocks.io/v1
kind: ComponentDefinition
spec:
  runtime:
    containers:
    - image: example.invalid/database:v4
    initContainers:
    - image: example.invalid/sidecar:v2
---
apiVersion: apps.kubeblocks.io/v1
kind: ComponentVersion
spec:
  compatibilityRules:
  - compDefs: [database]
    releases: [v1]
  releases:
  - name: v1
    images:
      exporter: example.invalid/exporter:v5
`
	var images []string
	if !inspectSavedWorkload(content, func(image string) { images = append(images, image) }) {
		t.Fatal("known nested platform references were treated as unknown")
	}
	sort.Strings(images)
	expected := []string{"example.invalid/api:v1", "example.invalid/database:v4", "example.invalid/exporter:v5", "example.invalid/sentinel:v3", "example.invalid/sidecar:v2"}
	if !reflect.DeepEqual(images, expected) {
		t.Fatal("nested image references were omitted", images)
	}
}

func TestRegistryReferencesRejectUnverifiedKindsAndUnresolvedImages(t *testing.T) {
	for _, content := range []string{
		"apiVersion: apps.kubeblocks.io/v1\nkind: UnverifiedDefinition\nspec:\n  toolImage: example.invalid/tool:v1\n",
		"apiVersion: apps.kubeblocks.io/v2\nkind: ComponentDefinition\nspec:\n  runtime:\n    containers:\n    - image: example.invalid/database:v1\n",
		"apiVersion: apps.kubeblocks.io/v1\nkind: ComponentDefinition\nspec:\n  toolImage: example.invalid/tool:v1\n  runtime:\n    containers:\n    - image: example.invalid/database:v1\n",
		"apiVersion: apps.kubeblocks.io/v1\nkind: ComponentDefinition\nspec:\n  runtime:\n    toolImage: example.invalid/tool:v1\n    containers:\n    - image: example.invalid/database:v1\n",
		"apiVersion: apps.kubeblocks.io/v1\nkind: ComponentDefinition\nspec:\n  runtime:\n    containers:\n    - image: ${REGISTRY}/database:v1\n",
		"apiVersion: apps.kubeblocks.io/v1\nkind: ComponentVersion\nspec:\n  releases:\n  - name: v1\n    images:\n      database: $(IMAGE)\n",
		"apiVersion: rainbond.io/v1alpha1\nkind: RainbondCluster\nspec:\n  sentinelImage: ${REGISTRY}/sentinel:v1\n",
	} {
		if inspectSavedWorkload(content, func(string) {}) {
			t.Fatal("unverified schema or unresolved image was accepted as complete evidence")
		}
	}
}

func TestRegistryNestedReferencesRejectUnknownInvalidAndUnboundedObjects(t *testing.T) {
	for _, content := range []string{
		"apiVersion: unknown.example/v1\nkind: Untrusted\nspec:\n  image: example.invalid/unknown:v1\n",
		"apiVersion: rainbond.io/v1alpha1\nkind: RbdComponent\nspec:\n  image: 123\n",
		"apiVersion: apps.kubeblocks.io/v1\nkind: ComponentDefinition\nspec:\n  images:\n    invalid: 123\n",
		"apiVersion: apps.kubeblocks.io/v1\nkind: ComponentDefinition\nspec: " + strings.Repeat("[", 20) + "{}" + strings.Repeat("]", 20) + "\n",
	} {
		if inspectSavedWorkload(content, func(string) {}) {
			t.Fatal("unknown, invalid or unbounded references certified complete")
		}
	}
}
