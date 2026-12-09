package offlineupgrade

import (
	"context"
	"encoding/json"
	"errors"
	"net/http"
	"net/http/httptest"
	"strings"
	"sync/atomic"
	"testing"

	"github.com/goodrain/rainbond/pkg/offlinebundle"
	"github.com/goodrain/rainbond/pkg/upgradepreflight"
	appsv1 "k8s.io/api/apps/v1"
	corev1 "k8s.io/api/core/v1"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/apimachinery/pkg/apis/meta/v1/unstructured"
	"k8s.io/apimachinery/pkg/runtime"
	"k8s.io/apimachinery/pkg/runtime/schema"
	dynamicfake "k8s.io/client-go/dynamic/fake"
	"k8s.io/client-go/rest"
	ktesting "k8s.io/client-go/testing"
	"sigs.k8s.io/controller-runtime/pkg/client"
	clientfake "sigs.k8s.io/controller-runtime/pkg/client/fake"
)

func offlineCoordinationClient(t *testing.T, objects ...client.Object) client.Client {
	t.Helper()
	scheme := runtime.NewScheme()
	if err := corev1.AddToScheme(scheme); err != nil {
		t.Fatal(err)
	}
	if err := appsv1.AddToScheme(scheme); err != nil {
		t.Fatal(err)
	}
	scheme.AddKnownTypeWithName(schema.GroupVersionKind{Group: "rainbond.io", Version: "v1alpha1", Kind: "RbdComponent"}, &unstructured.Unstructured{})
	return clientfake.NewClientBuilder().WithScheme(scheme).WithObjects(objects...).Build()
}
func unmanagedCoordinator() *appsv1.Deployment {
	return &appsv1.Deployment{ObjectMeta: metav1.ObjectMeta{Name: "rbd-hub", Namespace: "rbd-system"}, Spec: appsv1.DeploymentSpec{Template: corev1.PodTemplateSpec{Spec: corev1.PodSpec{Containers: []corev1.Container{{Name: "registry-coordinator"}}}}}}
}

// capability_id: rainbond.offline.registry-coordination
func TestOfflineRegistryCoordinationRequiresInspectionAndPreservesRefusal(t *testing.T) {
	ctx := context.Background()
	for _, scenario := range []string{"missing client", "invalid REST config", "standard installation", "unmanaged coordinator"} {
		t.Run(scenario, func(t *testing.T) {
			s := testService(t)
			switch scenario {
			case "invalid REST config":
				s.RESTConfig = &rest.Config{Host: "https://invalid.example", TLSClientConfig: rest.TLSClientConfig{CAFile: "/nonexistent/offline-test-ca.pem"}}
			case "standard installation":
				s.CoordinationClient = offlineCoordinationClient(t)
			case "unmanaged coordinator":
				s.CoordinationClient = offlineCoordinationClient(t, unmanagedCoordinator())
			}
			err := s.checkRegistryCoordination(ctx)
			switch scenario {
			case "standard installation":
				if err != nil {
					t.Fatal(err)
				}
			case "unmanaged coordinator":
				var refusal *upgradepreflight.RegistryCoordinationError
				if !errors.As(err, &refusal) || refusal.Code != "COORDINATION_DECLARATION_REQUIRED" {
					t.Fatalf("unsafe coordinator was not refused: %v", err)
				}
			default:
				if !errors.Is(err, ErrUnavailable) {
					t.Fatalf("missing inspection client did not fail closed: %v", err)
				}
			}
			if err != nil && strings.Contains(err.Error(), "offline-test-ca.pem") {
				t.Fatal("REST client diagnostic exposed local configuration")
			}
		})
	}
}

// capability_id: rainbond.offline.registry-coordination
func TestOfflineRegistryCoordinationRefusalPreventsEveryPlatformPatch(t *testing.T) {
	s := testService(t)
	s.Config.Claim = "offline-packages"
	s.CoordinationClient = offlineCoordinationClient(t, unmanagedCoordinator())
	patches := 0
	s.Dynamic.(*dynamicfake.FakeDynamicClient).PrependReactor("patch", "rbdcomponents", func(ktesting.Action) (bool, runtime.Object, error) {
		patches++
		return true, nil, errors.New("unexpected platform mutation")
	})
	op := &Operation{ID: newID(), Plan: Plan{Changes: []Change{{Component: "rbd-worker", Target: "goodrain.me/worker@sha256:" + strings.Repeat("a", 64)}}}}
	err := s.switchPlatform(context.Background(), op)
	var refusal *upgradepreflight.RegistryCoordinationError
	if !errors.As(err, &refusal) || refusal.Code != "COORDINATION_DECLARATION_REQUIRED" || patches != 0 {
		t.Fatalf("coordination refusal did not stop mutation: patches=%d, err=%v", patches, err)
	}
}

// capability_id: rainbond.offline.registry-coordination
func TestOfflineRegistryCoordinationBuildsRunnerClientFromRESTConfig(t *testing.T) {
	var requests atomic.Int64
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		requests.Add(1)
		w.Header().Set("Content-Type", "application/json")
		write := func(value interface{}) { _ = json.NewEncoder(w).Encode(value) }
		switch r.URL.Path {
		case "/api":
			write(metav1.APIVersions{Versions: []string{"v1"}})
		case "/apis":
			write(metav1.APIGroupList{Groups: []metav1.APIGroup{{Name: "rainbond.io", Versions: []metav1.GroupVersionForDiscovery{{GroupVersion: "rainbond.io/v1alpha1", Version: "v1alpha1"}}, PreferredVersion: metav1.GroupVersionForDiscovery{GroupVersion: "rainbond.io/v1alpha1", Version: "v1alpha1"}}, {Name: "apps", Versions: []metav1.GroupVersionForDiscovery{{GroupVersion: "apps/v1", Version: "v1"}}, PreferredVersion: metav1.GroupVersionForDiscovery{GroupVersion: "apps/v1", Version: "v1"}}}})
		case "/api/v1":
			write(metav1.APIResourceList{GroupVersion: "v1", APIResources: []metav1.APIResource{{Name: "pods", Kind: "Pod", Namespaced: true}}})
		case "/apis/apps/v1":
			write(metav1.APIResourceList{GroupVersion: "apps/v1", APIResources: []metav1.APIResource{{Name: "deployments", Kind: "Deployment", Namespaced: true}, {Name: "daemonsets", Kind: "DaemonSet", Namespaced: true}}})
		case "/apis/rainbond.io/v1alpha1":
			write(metav1.APIResourceList{GroupVersion: "rainbond.io/v1alpha1", APIResources: []metav1.APIResource{{Name: "rbdcomponents", Kind: "RbdComponent", Namespaced: true}}})
		case "/api/v1/namespaces/rbd-system/pods":
			write(&corev1.PodList{TypeMeta: metav1.TypeMeta{APIVersion: "v1", Kind: "PodList"}})
		default:
			w.WriteHeader(http.StatusNotFound)
			write(metav1.Status{TypeMeta: metav1.TypeMeta{APIVersion: "v1", Kind: "Status"}, Status: "Failure", Reason: metav1.StatusReasonNotFound, Code: 404})
		}
	}))
	defer server.Close()
	s := testService(t)
	s.RESTConfig = &rest.Config{Host: server.URL}
	if err := s.checkRegistryCoordination(context.Background()); err != nil {
		t.Fatalf("runner REST client could not inspect a standard installation: %v", err)
	}
	if requests.Load() == 0 {
		t.Fatal("runner bypassed the Kubernetes inspection")
	}
}

type lateCoordinationClient struct {
	client.Client
	hubReads int
}

func (c *lateCoordinationClient) Get(ctx context.Context, key client.ObjectKey, object client.Object, options ...client.GetOption) error {
	if hub, ok := object.(*unstructured.Unstructured); ok && key.Name == "rbd-hub" {
		c.hubReads++
		if c.hubReads > 1 {
			hub.Object = map[string]interface{}{"apiVersion": "rainbond.io/v1alpha1", "kind": "RbdComponent", "metadata": map[string]interface{}{"name": key.Name, "namespace": key.Namespace}, "spec": map[string]interface{}{"registryCoordination": map[string]interface{}{}}}
			return nil
		}
	}
	return c.Client.Get(ctx, key, object, options...)
}

// capability_id: rainbond.offline.registry-coordination
func TestOfflineRegistryCoordinationIsRecheckedImmediatelyBeforeMutation(t *testing.T) {
	s := testService(t)
	s.Config.Claim = "offline-packages"
	late := &lateCoordinationClient{Client: offlineCoordinationClient(t)}
	s.CoordinationClient = late
	node := &corev1.Node{ObjectMeta: metav1.ObjectMeta{Name: "node"}, Status: corev1.NodeStatus{NodeInfo: corev1.NodeSystemInfo{OperatingSystem: "linux", Architecture: "amd64"}}}
	if _, err := s.Kube.CoreV1().Nodes().Create(context.Background(), node, metav1.CreateOptions{}); err != nil {
		t.Fatal(err)
	}
	id := newID()
	manifest := &offlinebundle.Manifest{Architectures: []string{"amd64"}, Components: map[string]offlinebundle.Image{"rbd-worker": {Architectures: []string{"amd64"}}}}
	if err := s.create(context.Background(), "package", id, Package{ID: id, Status: "ready", Manifest: manifest}); err != nil {
		t.Fatal(err)
	}
	patches := 0
	s.Dynamic.(*dynamicfake.FakeDynamicClient).PrependReactor("patch", "rbdcomponents", func(ktesting.Action) (bool, runtime.Object, error) {
		patches++
		return true, nil, errors.New("unexpected platform mutation")
	})
	op := &Operation{ID: newID(), PackageID: id, Plan: Plan{Changes: []Change{{Component: "rbd-worker", Target: "goodrain.me/worker@sha256:" + strings.Repeat("a", 64)}}}}
	err := s.switchPlatform(context.Background(), op)
	var refusal *upgradepreflight.RegistryCoordinationError
	if !errors.As(err, &refusal) || refusal.Code != "COORDINATION_CONFIGURATION_INVALID" || patches != 0 || late.hubReads < 2 {
		t.Fatalf("late coordination change reached mutation: reads=%d, patches=%d, err=%v", late.hubReads, patches, err)
	}
}

// capability_id: rainbond.offline.registry-coordination
func TestOfflineRegistryCoordinationRefusalAppearsInPlatformPlan(t *testing.T) {
	s := testService(t)
	s.Config.Claim = "offline-packages"
	s.CoordinationClient = offlineCoordinationClient(t, unmanagedCoordinator())
	id := newID()
	manifest := &offlinebundle.Manifest{Kind: offlinebundle.KindPlatform, Protocol: 1, Version: "v6.13.0", PlatformRange: ">=6.12.0 <7.0.0", Architectures: []string{"amd64"}, Components: map[string]offlinebundle.Image{"rbd-worker": {Reference: "goodrain.me/worker@sha256:" + strings.Repeat("a", 64), Architectures: []string{"amd64"}}}}
	if err := s.create(context.Background(), "package", id, Package{ID: id, Status: "ready", Kind: offlinebundle.KindPlatform, Manifest: manifest, ManifestSHA256: strings.Repeat("b", 64)}); err != nil {
		t.Fatal(err)
	}
	plan, err := s.CreatePlan(context.Background(), id, "platform")
	if err != nil {
		t.Fatal(err)
	}
	for _, check := range plan.Checks {
		if check.Name == "registry_coordination" {
			if check.Status != "failed" || !strings.Contains(check.Message, "durable registryCoordination declaration") || plan.CanExecute {
				t.Fatalf("unsafe plan check: %+v", check)
			}
			return
		}
	}
	t.Fatal("coordination refusal was not visible in the platform plan")
}
