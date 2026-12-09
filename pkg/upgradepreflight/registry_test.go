package upgradepreflight

import (
	"bytes"
	"context"
	"encoding/base64"
	"encoding/json"
	"errors"
	"strings"
	"testing"

	appsv1 "k8s.io/api/apps/v1"
	corev1 "k8s.io/api/core/v1"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/apimachinery/pkg/apis/meta/v1/unstructured"
	"k8s.io/apimachinery/pkg/runtime"
	"k8s.io/apimachinery/pkg/runtime/schema"
	"k8s.io/apimachinery/pkg/types"
	"sigs.k8s.io/controller-runtime/pkg/client"
	"sigs.k8s.io/controller-runtime/pkg/client/fake"
)

const testNamespace = "system"

func component(name string, spec map[string]interface{}) *unstructured.Unstructured {
	return &unstructured.Unstructured{Object: map[string]interface{}{
		"apiVersion": "rainbond.io/v1alpha1", "kind": "RbdComponent",
		"metadata": map[string]interface{}{"name": name, "namespace": testNamespace}, "spec": spec,
	}}
}

func registryFixture(t *testing.T) (client.Client, []client.Object) {
	t.Helper()
	key, permit := bytes.Repeat([]byte{'c'}, 64), bytes.Repeat([]byte{'p'}, 64)
	document, err := json.Marshal(map[string]string{"enterprise": "enterprise", "region": "region", "key": base64.StdEncoding.EncodeToString(key)})
	if err != nil {
		t.Fatal(err)
	}
	cfg := map[string]interface{}{"enterpriseID": "enterprise", "regionName": "region", "controlSecret": "control", "permitSecret": "permit", "storageID": "store", "generation": "one", "volumeUID": "volume", "registryPath": "/var/lib/registry"}
	sidecar := corev1.Container{Name: "registry-coordinator", Command: []string{"/registry-coordinator"}, Args: []string{"--console-system-identity=true", "--console-enterprise=enterprise", "--console-region=region", "--storage-id=store", "--storage-generation=one", "--volume-uid=volume", "--registry-path=/var/lib/registry", "--credential-file=/control/key", "--permit-key-file=/permit/key"}, VolumeMounts: []corev1.VolumeMount{{Name: "control", MountPath: "/control", ReadOnly: true}, {Name: "permit", MountPath: "/permit", ReadOnly: true}}}
	volumes := []corev1.Volume{secretVolume("control", "control", "key"), secretVolume("permit", "permit", "key")}
	hub := &appsv1.Deployment{ObjectMeta: metav1.ObjectMeta{Name: "rbd-hub", Namespace: testNamespace}, Spec: appsv1.DeploymentSpec{Template: corev1.PodTemplateSpec{Spec: corev1.PodSpec{Containers: []corev1.Container{{Name: "rbd-hub"}, sidecar}, Volumes: volumes}}}}
	console := corev1.Container{Name: "rbd-app-ui", Env: []corev1.EnvVar{{Name: "CLEANUP_SYSTEM_COORDINATION_FILE", Value: "/identity/console.json"}}, VolumeMounts: []corev1.VolumeMount{{Name: "identity", MountPath: "/identity", ReadOnly: true}}}
	consoleVolumes := []corev1.Volume{secretVolume("identity", "control", "console.json")}
	api := corev1.Container{Name: "rbd-api", Env: []corev1.EnvVar{{Name: "CLEANUP_REGISTRY_PERMIT_KEY_FILE", Value: "/permit/key"}}, VolumeMounts: []corev1.VolumeMount{{Name: "permit", MountPath: "/permit", ReadOnly: true}}}
	apiVolumes := []corev1.Volume{secretVolume("permit", "permit", "key")}
	projectionSpec := func(c corev1.Container, vols []corev1.Volume) map[string]interface{} {
		raw, e := json.Marshal(map[string]interface{}{"env": c.Env, "volumeMounts": c.VolumeMounts, "volumes": vols})
		if e != nil {
			t.Fatal(e)
		}
		var spec map[string]interface{}
		if e = json.Unmarshal(raw, &spec); e != nil {
			t.Fatal(e)
		}
		return spec
	}
	yes := true
	objects := []client.Object{component("rbd-hub", map[string]interface{}{"registryCoordination": cfg}), hub,
		component("rbd-app-ui", projectionSpec(console, consoleVolumes)), component("rbd-api", projectionSpec(api, apiVolumes)),
		&corev1.Secret{ObjectMeta: metav1.ObjectMeta{Name: "control", Namespace: testNamespace}, Immutable: &yes, Data: map[string][]byte{"key": key, "console.json": document}},
		&corev1.Secret{ObjectMeta: metav1.ObjectMeta{Name: "permit", Namespace: testNamespace}, Immutable: &yes, Data: map[string][]byte{"key": permit}},
		&appsv1.Deployment{ObjectMeta: metav1.ObjectMeta{Name: "rbd-app-ui", Namespace: testNamespace}, Spec: appsv1.DeploymentSpec{Template: corev1.PodTemplateSpec{Spec: corev1.PodSpec{Containers: []corev1.Container{console}, Volumes: consoleVolumes}}}},
		&appsv1.Deployment{ObjectMeta: metav1.ObjectMeta{Name: "rbd-api", Namespace: testNamespace}, Spec: appsv1.DeploymentSpec{Template: corev1.PodTemplateSpec{Spec: corev1.PodSpec{Containers: []corev1.Container{api}, Volumes: apiVolumes}}}},
	}
	return newClient(t, objects...), objects
}

func secretVolume(name, secret, key string) corev1.Volume {
	return corev1.Volume{Name: name, VolumeSource: corev1.VolumeSource{Secret: &corev1.SecretVolumeSource{SecretName: secret, Items: []corev1.KeyToPath{{Key: key, Path: key}}}}}
}

func newClient(t *testing.T, objects ...client.Object) client.Client {
	t.Helper()
	scheme := runtime.NewScheme()
	if err := corev1.AddToScheme(scheme); err != nil {
		t.Fatal(err)
	}
	if err := appsv1.AddToScheme(scheme); err != nil {
		t.Fatal(err)
	}
	scheme.AddKnownTypeWithName(schema.GroupVersionKind{Group: "rainbond.io", Version: "v1alpha1", Kind: "RbdComponent"}, &unstructured.Unstructured{})
	return fake.NewClientBuilder().WithScheme(scheme).WithObjects(objects...).Build()
}

// capability_id: rainbond.upgrade.registry-coordination-preflight
func TestRegistryCoordinationStandardInstallNeedsNoIdentity(t *testing.T) {
	for _, objects := range [][]client.Object{nil, {component("rbd-hub", map[string]interface{}{}), &appsv1.Deployment{ObjectMeta: metav1.ObjectMeta{Name: "rbd-hub", Namespace: testNamespace}, Spec: appsv1.DeploymentSpec{Template: corev1.PodTemplateSpec{Spec: corev1.PodSpec{Containers: []corev1.Container{{Name: "rbd-hub"}}}}}}}} {
		if err := CheckRegistryCoordination(context.Background(), newClient(t, objects...), testNamespace); err != nil {
			t.Fatal(err)
		}
	}
}

func TestRegistryCoordinationAcceptsExistingImmutableIdentities(t *testing.T) {
	c, _ := registryFixture(t)
	if err := CheckRegistryCoordination(context.Background(), c, testNamespace); err != nil {
		t.Fatal(err)
	}
}

func TestRegistryCoordinationRejectsUnsafeExistingInstallations(t *testing.T) {
	for _, scenario := range []string{"legacy-deployment", "legacy-daemonset", "legacy-pod", "missing-console-file", "missing-mount", "writable-mount", "projection-exposes-key", "wrong-scope", "control-mismatch", "shared-permit", "legacy-system-mode", "wrong-binding", "missing-control", "missing-permit", "missing-api-permit", "unreconciled-coordinator", "bad-json"} {
		t.Run(scenario, func(t *testing.T) {
			_, objects := registryFixture(t)
			hubCR := objects[0].(*unstructured.Unstructured)
			hub := objects[1].(*appsv1.Deployment)
			console := objects[2].(*unstructured.Unstructured)
			api := objects[3].(*unstructured.Unstructured)
			control := objects[4].(*corev1.Secret)
			permit := objects[5].(*corev1.Secret)
			switch scenario {
			case "legacy-deployment":
				delete(hubCR.Object["spec"].(map[string]interface{}), "registryCoordination")
			case "legacy-daemonset":
				delete(hubCR.Object["spec"].(map[string]interface{}), "registryCoordination")
				objects[1] = &appsv1.DaemonSet{ObjectMeta: hub.ObjectMeta, Spec: appsv1.DaemonSetSpec{Template: hub.Spec.Template}}
			case "legacy-pod":
				delete(hubCR.Object["spec"].(map[string]interface{}), "registryCoordination")
				objects[1] = &corev1.Pod{ObjectMeta: metav1.ObjectMeta{Name: "rbd-hub-old", Namespace: testNamespace, Labels: map[string]string{"name": "rbd-hub"}}, Spec: hub.Spec.Template.Spec}
			case "missing-console-file":
				delete(console.Object["spec"].(map[string]interface{}), "env")
			case "missing-mount":
				delete(console.Object["spec"].(map[string]interface{}), "volumeMounts")
			case "writable-mount":
				_ = unstructured.SetNestedSlice(console.Object, []interface{}{map[string]interface{}{"name": "identity", "mountPath": "/identity", "readOnly": false}}, "spec", "volumeMounts")
			case "projection-exposes-key":
				_ = unstructured.SetNestedSlice(console.Object, []interface{}{map[string]interface{}{"name": "identity", "secret": map[string]interface{}{"secretName": "control"}}}, "spec", "volumes")
			case "wrong-scope":
				control.Data["console.json"] = []byte(`{"enterprise":"other","region":"region","key":""}`)
			case "control-mismatch":
				control.Data["key"] = bytes.Repeat([]byte{'z'}, 64)
			case "shared-permit":
				permit.Data["key"] = append([]byte(nil), control.Data["key"]...)
			case "legacy-system-mode":
				hub.Spec.Template.Spec.Containers[1].Args[0] = "--console-system-identity=false"
			case "wrong-binding":
				hub.Spec.Template.Spec.Containers[1].Args[4] = "--storage-id=changed"
			case "missing-control":
				objects = append(objects[:4], objects[5:]...)
			case "missing-permit":
				objects = append(objects[:5], objects[6:]...)
			case "missing-api-permit":
				delete(api.Object["spec"].(map[string]interface{}), "env")
			case "unreconciled-coordinator":
				hub.Spec.Template.Spec.Containers = hub.Spec.Template.Spec.Containers[:1]
			case "bad-json":
				control.Data["console.json"] = []byte("invalid document")
			}
			err := CheckRegistryCoordination(context.Background(), newClient(t, objects...), testNamespace)
			var refusal *RegistryCoordinationError
			if !errors.As(err, &refusal) || refusal.Code == "" || refusal.Message == "" {
				t.Fatalf("expected structured refusal, got %v", err)
			}
			if strings.Contains(err.Error(), string(control.Data["key"])) || strings.Contains(err.Error(), string(permit.Data["key"])) {
				t.Fatal("credential leaked in refusal")
			}
		})
	}
}

type deniedClient struct{ client.Client }

func (c deniedClient) Get(context.Context, types.NamespacedName, client.Object, ...client.GetOption) error {
	return errors.New("private upstream failure")
}
func TestRegistryCoordinationCannotTreatInspectionFailureAsDisabled(t *testing.T) {
	err := CheckRegistryCoordination(context.Background(), deniedClient{newClient(t)}, testNamespace)
	if err == nil || strings.Contains(err.Error(), "private upstream failure") {
		t.Fatalf("unsafe inspection failure: %v", err)
	}
}

type changingClient struct {
	client.Client
	reads map[string]int
}

func (c *changingClient) Get(ctx context.Context, key types.NamespacedName, obj client.Object, options ...client.GetOption) error {
	if err := c.Client.Get(ctx, key, obj, options...); err != nil {
		return err
	}
	if _, ok := obj.(*corev1.Secret); ok {
		c.reads[key.Name]++
		if c.reads[key.Name] > 1 {
			obj.SetResourceVersion("changed")
		}
	}
	return nil
}
func TestRegistryCoordinationRejectsConcurrentIdentityChange(t *testing.T) {
	c, _ := registryFixture(t)
	err := CheckRegistryCoordination(context.Background(), &changingClient{Client: c, reads: map[string]int{}}, testNamespace)
	var refusal *RegistryCoordinationError
	if !errors.As(err, &refusal) || refusal.Code != "COORDINATION_CONFIGURATION_CHANGED" {
		t.Fatalf("expected conflict refusal, got %v", err)
	}
}

type deniedListClient struct{ client.Client }

func (c deniedListClient) List(context.Context, client.ObjectList, ...client.ListOption) error {
	return errors.New("private pod list failure")
}
func TestRegistryCoordinationCannotTreatPodListFailureAsDisabled(t *testing.T) {
	err := CheckRegistryCoordination(context.Background(), deniedListClient{newClient(t)}, testNamespace)
	var refusal *RegistryCoordinationError
	if !errors.As(err, &refusal) || refusal.Code != "COORDINATION_INSPECTION_FAILED" || strings.Contains(err.Error(), "private pod list failure") {
		t.Fatalf("unsafe inspection failure: %v", err)
	}
}

func TestRegistryCoordinationNormalizesOriginalControlKey(t *testing.T) {
	_, objects := registryFixture(t)
	control := objects[4].(*corev1.Secret)
	control.Data["key"] = append(append([]byte("\n"), control.Data["key"]...), []byte("\n")...)
	if err := CheckRegistryCoordination(context.Background(), newClient(t, objects...), testNamespace); err != nil {
		t.Fatal(err)
	}
}

func TestRegistryCoordinationRejectsAmbiguousOrUnsafeProjections(t *testing.T) {
	for _, scenario := range []string{"duplicate-env", "env-reference", "relative-file", "subpath", "optional-secret", "duplicate-args", "separate-arg-value", "missing-binding", "duplicate-coordinator", "missing-workload", "invalid-scope", "same-secret-reference", "missing-component", "wrong-base64", "long-json", "wrong-json-fields", "wrong-secret-type"} {
		t.Run(scenario, func(t *testing.T) {
			_, objects := registryFixture(t)
			hubCR := objects[0].(*unstructured.Unstructured)
			cfg := hubCR.Object["spec"].(map[string]interface{})["registryCoordination"].(map[string]interface{})
			hub := objects[1].(*appsv1.Deployment)
			console := objects[2].(*unstructured.Unstructured)
			spec := console.Object["spec"].(map[string]interface{})
			control := objects[4].(*corev1.Secret)
			switch scenario {
			case "duplicate-env":
				env := spec["env"].([]interface{})
				spec["env"] = append(env, env[0])
			case "env-reference":
				spec["env"] = []interface{}{map[string]interface{}{"name": "CLEANUP_SYSTEM_COORDINATION_FILE", "valueFrom": map[string]interface{}{"secretKeyRef": map[string]interface{}{"name": "control", "key": "console.json"}}}}
			case "relative-file":
				spec["env"].([]interface{})[0].(map[string]interface{})["value"] = "identity/console.json"
			case "subpath":
				spec["volumeMounts"].([]interface{})[0].(map[string]interface{})["subPath"] = "console.json"
			case "optional-secret":
				spec["volumes"].([]interface{})[0].(map[string]interface{})["secret"].(map[string]interface{})["optional"] = true
			case "duplicate-args":
				hub.Spec.Template.Spec.Containers[1].Args = append(hub.Spec.Template.Spec.Containers[1].Args, "--console-enterprise=other")
			case "separate-arg-value":
				hub.Spec.Template.Spec.Containers[1].Args[0] = "--console-system-identity"
			case "missing-binding":
				delete(cfg, "volumeUID")
			case "duplicate-coordinator":
				hub.Spec.Template.Spec.Containers = append(hub.Spec.Template.Spec.Containers, hub.Spec.Template.Spec.Containers[1])
			case "missing-workload":
				objects = append(objects[:1], objects[2:]...)
			case "invalid-scope":
				cfg["enterpriseID"] = "../enterprise"
			case "same-secret-reference":
				cfg["permitSecret"] = "control"
			case "missing-component":
				objects = append(objects[:2], objects[3:]...)
			case "wrong-base64":
				control.Data["console.json"] = []byte(`{"enterprise":"enterprise","region":"region","key":"!"}`)
			case "long-json":
				control.Data["console.json"] = bytes.Repeat([]byte{' '}, 16385)
			case "wrong-json-fields":
				control.Data["console.json"] = []byte(`{"enterprise":"enterprise","region":"region","key":"","extra":true}`)
			case "wrong-secret-type":
				spec["volumes"] = []interface{}{map[string]interface{}{"name": "identity", "hostPath": map[string]interface{}{"path": "/identity"}}}
			}
			err := CheckRegistryCoordination(context.Background(), newClient(t, objects...), testNamespace)
			var refusal *RegistryCoordinationError
			if !errors.As(err, &refusal) {
				t.Fatalf("expected refusal, got %v", err)
			}
		})
	}
}

func TestRegistryCoordinationWaitsForActualIdentityProjection(t *testing.T) {
	for _, scenario := range []string{"console-workload-missing", "console-not-reconciled", "api-workload-missing", "api-not-reconciled"} {
		t.Run(scenario, func(t *testing.T) {
			_, objects := registryFixture(t)
			switch scenario {
			case "console-workload-missing":
				objects = append(objects[:6], objects[7:]...)
			case "console-not-reconciled":
				objects[6].(*appsv1.Deployment).Spec.Template.Spec.Volumes = nil
			case "api-workload-missing":
				objects = objects[:7]
			case "api-not-reconciled":
				objects[7].(*appsv1.Deployment).Spec.Template.Spec.Containers[0].Env = nil
			}
			err := CheckRegistryCoordination(context.Background(), newClient(t, objects...), testNamespace)
			var refused *RegistryCoordinationError
			if !errors.As(err, &refused) || refused.Code != "COORDINATION_RECONCILE_REQUIRED" {
				t.Fatalf("expected reconcile refusal, got %v", err)
			}
		})
	}
}

func TestRegistryCoordinationSupportsExistingDaemonSetProjections(t *testing.T) {
	_, objects := registryFixture(t)
	for _, idx := range []int{1, 6, 7} {
		deployment := objects[idx].(*appsv1.Deployment)
		objects[idx] = &appsv1.DaemonSet{ObjectMeta: deployment.ObjectMeta, Spec: appsv1.DaemonSetSpec{Template: deployment.Spec.Template}}
	}
	if err := CheckRegistryCoordination(context.Background(), newClient(t, objects...), testNamespace); err != nil {
		t.Fatal(err)
	}
}
