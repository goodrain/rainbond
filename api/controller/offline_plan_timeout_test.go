package controller

import (
	"bytes"
	"context"
	"crypto/ed25519"
	"encoding/json"
	"errors"
	"net/http"
	"net/http/httptest"
	"strings"
	"sync/atomic"
	"testing"
	"time"

	"github.com/go-chi/chi"
	"github.com/goodrain/rainbond/pkg/interceptors"
	"github.com/goodrain/rainbond/pkg/offlinebundle"
	"github.com/goodrain/rainbond/pkg/offlineupgrade"
	"github.com/goodrain/rainbond/util/cnbruntime"
	"github.com/goodrain/rainbond/util/constants"
	appsv1 "k8s.io/api/apps/v1"
	corev1 "k8s.io/api/core/v1"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/apimachinery/pkg/apis/meta/v1/unstructured"
	"k8s.io/apimachinery/pkg/runtime"
	"k8s.io/apimachinery/pkg/runtime/schema"
	dynamicfake "k8s.io/client-go/dynamic/fake"
	"k8s.io/client-go/kubernetes/fake"
	ktesting "k8s.io/client-go/testing"
	clientfake "sigs.k8s.io/controller-runtime/pkg/client/fake"
)

// capability_id: rainbond.offline.plan-http-budget
func TestOfflinePlanReturnsMetadataWithinHTTPBudgetWithoutResourceInspection(t *testing.T) {
	ctx := context.Background()
	namespace, claim, podName := "rbd-system", "offline-packages", "api"
	root := t.TempDir()
	activeID := strings.Repeat("a", 64)
	currentImage := "goodrain.me/chaos@sha256:" + strings.Repeat("b", 64)
	targetImage := "goodrain.me/chaos@sha256:" + strings.Repeat("c", 64)
	kube := fake.NewSimpleClientset(
		&corev1.Node{ObjectMeta: metav1.ObjectMeta{Name: "build-node"}, Status: corev1.NodeStatus{NodeInfo: corev1.NodeSystemInfo{OperatingSystem: "linux", Architecture: "amd64"}}},
		&corev1.PersistentVolumeClaim{ObjectMeta: metav1.ObjectMeta{Name: claim, Namespace: namespace}, Spec: corev1.PersistentVolumeClaimSpec{AccessModes: []corev1.PersistentVolumeAccessMode{corev1.ReadWriteMany}}, Status: corev1.PersistentVolumeClaimStatus{Phase: corev1.ClaimBound}},
		&corev1.Pod{ObjectMeta: metav1.ObjectMeta{Name: podName, Namespace: namespace, Labels: map[string]string{"name": "rbd-api"}}, Spec: corev1.PodSpec{NodeName: "build-node", Containers: []corev1.Container{{Name: "api", Image: "goodrain.me/api@sha256:" + strings.Repeat("d", 64), VolumeMounts: []corev1.VolumeMount{{Name: "packages", MountPath: root}}}}, Volumes: []corev1.Volume{{Name: "packages", VolumeSource: corev1.VolumeSource{PersistentVolumeClaim: &corev1.PersistentVolumeClaimVolumeSource{ClaimName: claim}}}}}},
	)
	componentResource := schema.GroupVersionResource{Group: "rainbond.io", Version: "v1alpha1", Resource: "rbdcomponents"}
	chaos := &unstructured.Unstructured{Object: map[string]interface{}{"apiVersion": "rainbond.io/v1alpha1", "kind": "RbdComponent", "metadata": map[string]interface{}{"name": "rbd-chaos", "namespace": namespace}, "spec": map[string]interface{}{"image": currentImage}}}
	dynamic := dynamicfake.NewSimpleDynamicClientWithCustomListKinds(runtime.NewScheme(), map[schema.GroupVersionResource]string{componentResource: "RbdComponentList"}, chaos)
	service := offlineupgrade.NewService(kube, dynamic, offlineupgrade.Config{Namespace: namespace, Root: root, Claim: claim, PodName: podName, PlatformVersion: "v6.12.0", Registry: "goodrain.me", TrustedKeys: map[string]ed25519.PublicKey{"test": make([]byte, ed25519.PublicKeySize)}})
	scheme := runtime.NewScheme()
	if err := corev1.AddToScheme(scheme); err != nil {
		t.Fatal(err)
	}
	if err := appsv1.AddToScheme(scheme); err != nil {
		t.Fatal(err)
	}
	scheme.AddKnownTypeWithName(schema.GroupVersionKind{Group: "rainbond.io", Version: "v1alpha1", Kind: "RbdComponent"}, &unstructured.Unstructured{})
	service.CoordinationClient = clientfake.NewClientBuilder().WithScheme(scheme).Build()
	active := &cnbruntime.Snapshot{SchemaVersion: 1, ID: activeID, Version: "retained-environment-A", PlatformRange: ">=6.12.0 <7.0.0", Protocol: 1, ManifestSHA256: activeID, LockSHA256: strings.Repeat("e", 64),
		Images:    map[string]string{"builder": "goodrain.me/builder@sha256:" + activeID, "run": "goodrain.me/run@sha256:" + activeID, "php_builder": "goodrain.me/php-builder@sha256:" + activeID, "php_run": "goodrain.me/php-run@sha256:" + activeID, "buildkit": "goodrain.me/buildkit@sha256:" + activeID},
		Languages: map[string][]constants.CNBVersion{"nodejs": {{Version: "22.1.0", Default: true}}}, Architectures: map[string][]string{"nodejs": {"amd64"}}, DependencyMirrors: map[string]string{"amd64": "file://../../../../grdata/cnb/releases/" + activeID + "/amd64"}, NginxBuildpackVersion: "1.3.8"}
	if err := service.Snapshots.Save(ctx, active); err != nil {
		t.Fatal(err)
	}
	if _, err := service.Snapshots.Activate(ctx, active.ID, ""); err != nil {
		t.Fatal(err)
	}
	readyPackage := func(filename string, manifest *offlinebundle.Manifest, manifestSHA string) string {
		t.Helper()
		pkg, err := service.CreatePackage(ctx, offlineupgrade.CreatePackageRequest{Name: filename, Size: 3})
		if err != nil {
			t.Fatal(err)
		}
		if _, err := service.Upload(ctx, pkg.ID, 0, 3, strings.NewReader("tar")); err != nil {
			t.Fatal(err)
		}
		pkg.Offset, pkg.Status, pkg.Kind, pkg.Version, pkg.Manifest, pkg.ManifestSHA256 = 3, "ready", manifest.Kind, manifest.Version, manifest, manifestSHA
		raw, err := json.Marshal(pkg)
		if err != nil {
			t.Fatal(err)
		}
		cm, err := kube.CoreV1().ConfigMaps(namespace).Get(ctx, "rbd-offline-package-"+pkg.ID, metav1.GetOptions{})
		if err != nil {
			t.Fatal(err)
		}
		cm.Data["record"] = string(raw)
		if _, err := kube.CoreV1().ConfigMaps(namespace).Update(ctx, cm, metav1.UpdateOptions{}); err != nil {
			t.Fatal(err)
		}
		return pkg.ID
	}
	readyPackage("environment.tar", &offlinebundle.Manifest{SchemaVersion: 1, Kind: offlinebundle.KindBuildEnvironment, Protocol: 1, Version: active.Version, PlatformRange: active.PlatformRange, Architectures: []string{"amd64"}}, active.ID)
	packageID := readyPackage("platform.tar", &offlinebundle.Manifest{SchemaVersion: 1, Kind: offlinebundle.KindPlatform, Protocol: 1, Version: "v6.13.0-release", PlatformRange: ">=6.12.0 <7.0.0", Architectures: []string{"amd64"}, Components: map[string]offlinebundle.Image{"rbd-chaos": {Reference: targetImage, Architectures: []string{"amd64"}}}}, strings.Repeat("f", 64))
	var inspections, nodeJobs atomic.Int64
	service.Inspect = func(ctx context.Context, _, _ string, _ offlinebundle.Options) (*offlinebundle.Bundle, error) {
		inspections.Add(1)
		<-ctx.Done()
		return nil, ctx.Err()
	}
	kube.PrependReactor("create", "jobs", func(ktesting.Action) (bool, runtime.Object, error) {
		nodeJobs.Add(1)
		return true, nil, errors.New("HTTP plan must not launch resource jobs")
	})
	originalFactory := offlineServiceFactory
	offlineServiceFactory = func() (*offlineupgrade.Service, error) { return service, nil }
	defer func() { offlineServiceFactory = originalFactory }()
	// Use the actual production interceptor, with a shorter request budget to
	// make a synchronous archive/node check fail quickly and deterministically.
	const requestBudget = 500 * time.Millisecond
	router := chi.NewRouter()
	router.Use(interceptors.Timeout(requestBudget))
	deadlineObserved := false
	router.Use(func(next http.Handler) http.Handler {
		return http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
			deadline, ok := r.Context().Deadline()
			deadlineObserved = ok && time.Until(deadline) > 0 && time.Until(deadline) <= requestBudget
			next.ServeHTTP(w, r)
		})
	})
	router.Mount("/v2/cluster/offline", OfflineUpgradeRoutes())
	request := httptest.NewRequest(http.MethodPost, "/v2/cluster/offline/packages/"+packageID+"/plans", bytes.NewBufferString(`{"action":"platform"}`))
	response := httptest.NewRecorder()
	router.ServeHTTP(response, request)
	if !deadlineObserved {
		t.Fatal("actual HTTP timeout context was not applied")
	}
	var reply struct {
		Bean offlineupgrade.Plan `json:"bean"`
	}
	if err := json.Unmarshal(response.Body.Bytes(), &reply); err != nil {
		t.Fatalf("invalid plan reply: %d %s", response.Code, response.Body.String())
	}
	if response.Code != http.StatusOK || !reply.Bean.CanExecute || reply.Bean.Action != "platform" || len(reply.Bean.Changes) != 1 || reply.Bean.Changes[0].Target != targetImage || inspections.Load() != 0 || nodeJobs.Load() != 0 {
		t.Fatalf("metadata plan blocked on HTTP resource work: status=%d can_execute=%v inspections=%d jobs=%d body=%s", response.Code, reply.Bean.CanExecute, inspections.Load(), nodeJobs.Load(), response.Body.String())
	}
	if !reply.Bean.ExpiresAt.After(time.Now()) {
		t.Fatal("returned plan has no remaining review window")
	}
}
