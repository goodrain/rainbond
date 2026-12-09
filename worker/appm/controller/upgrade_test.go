package controller

import (
	"context"
	"errors"
	"strings"
	"testing"
	"unicode/utf8"

	"github.com/golang/mock/gomock"
	"github.com/goodrain/rainbond/event"
	"github.com/goodrain/rainbond/worker/appm/store"
	appmtypes "github.com/goodrain/rainbond/worker/appm/types/v1"
	appsv1 "k8s.io/api/apps/v1"
	corev1 "k8s.io/api/core/v1"
	apierrors "k8s.io/apimachinery/pkg/api/errors"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/apimachinery/pkg/runtime"
	"k8s.io/apimachinery/pkg/runtime/schema"
	k8sfake "k8s.io/client-go/kubernetes/fake"
	k8stesting "k8s.io/client-go/testing"
)

type upgradeReadyStore struct {
	store.Storer
	app *appmtypes.AppService
}

func (s upgradeReadyStore) GetAppService(string) *appmtypes.AppService {
	return s.app
}

// capability_id: rainbond.upgrade.waits-for-target-version
func TestUpgradeWaitingReadyRejectsHealthyOldVersion(t *testing.T) {
	controller := gomock.NewController(t)
	logger := event.NewMockLogger(controller)
	logger.EXPECT().Info(gomock.Any(), gomock.Any()).AnyTimes()

	replicas := int32(1)
	oldApp := &appmtypes.AppService{AppServiceBase: appmtypes.AppServiceBase{ServiceID: "service-1", DeployVersion: "old", Replicas: 1}}
	oldApp.SetDeployment(&appsv1.Deployment{
		Spec:   appsv1.DeploymentSpec{Replicas: &replicas, Template: corev1.PodTemplateSpec{ObjectMeta: metav1.ObjectMeta{Labels: map[string]string{"version": "old"}}}},
		Status: appsv1.DeploymentStatus{ReadyReplicas: 1},
	})
	oldApp.SetPods(&corev1.Pod{
		ObjectMeta: metav1.ObjectMeta{Name: "old", Labels: map[string]string{"version": "old"}},
		Status:     corev1.PodStatus{Conditions: []corev1.PodCondition{{Type: corev1.PodReady, Status: corev1.ConditionTrue}}},
	})

	cancel := make(chan struct{})
	close(cancel)
	upgrader := &upgradeController{manager: &Manager{store: upgradeReadyStore{app: oldApp}}, stopChan: cancel}
	target := appmtypes.AppService{AppServiceBase: appmtypes.AppServiceBase{ServiceID: "service-1", DeployVersion: "new", Replicas: 1}, Logger: logger}
	if err := upgrader.WaitingReady(target); !errors.Is(err, ErrWaitCancel) {
		t.Fatalf("expected old healthy version to keep waiting until cancellation, got %v", err)
	}
}

func configMapForTest(name string) *corev1.ConfigMap {
	return &corev1.ConfigMap{
		ObjectMeta: metav1.ObjectMeta{Name: name, Namespace: "default"},
		Data:       map[string]string{"k": "v"},
	}
}

func serviceForTest(name string) *corev1.Service {
	return &corev1.Service{
		ObjectMeta: metav1.ObjectMeta{
			Name:      name,
			Namespace: "default",
			Labels: map[string]string{
				"creator":    "Rainbond",
				"service_id": "service-1",
			},
		},
		Spec: corev1.ServiceSpec{
			Ports: []corev1.ServicePort{{Port: 80}},
		},
	}
}

func newAppWithConfigMaps(namespace *corev1.Namespace, cms ...*corev1.ConfigMap) *appmtypes.AppService {
	app := &appmtypes.AppService{AppServiceBase: appmtypes.AppServiceBase{ServiceID: "service-1", ServiceAlias: "demo"}}
	app.SetTenant(namespace)
	for _, cm := range cms {
		app.SetConfigMap(cm)
	}
	return app
}

func newAppWithServices(namespace *corev1.Namespace, svcs ...*corev1.Service) *appmtypes.AppService {
	app := &appmtypes.AppService{AppServiceBase: appmtypes.AppServiceBase{ServiceID: "service-1", ServiceAlias: "demo"}}
	app.SetTenant(namespace)
	for _, svc := range svcs {
		app.SetService(svc)
	}
	return app
}

// capability_id: rainbond.upgrade-configmap-aggregates-create-update-errors
func TestUpgradeConfigMapErrorAggregation(t *testing.T) {
	namespace := &corev1.Namespace{ObjectMeta: metav1.ObjectMeta{Name: "default"}}

	tests := []struct {
		name        string
		setup       func(client *k8sfake.Clientset, nowApp, newApp *appmtypes.AppService)
		wantErr     bool
		wantContain []string
	}{
		{
			name: "create failure returns error",
			setup: func(client *k8sfake.Clientset, nowApp, newApp *appmtypes.AppService) {
				newApp.SetConfigMap(configMapForTest("cm-new"))
				client.PrependReactor("create", "configmaps", func(action k8stesting.Action) (bool, runtime.Object, error) {
					return true, nil, errors.New("create boom")
				})
			},
			wantErr:     true,
			wantContain: []string{"create boom"},
		},
		{
			name: "update failure returns error",
			setup: func(client *k8sfake.Clientset, nowApp, newApp *appmtypes.AppService) {
				existing := configMapForTest("cm-shared")
				nowApp.SetConfigMap(existing)
				newApp.SetConfigMap(configMapForTest("cm-shared"))
				// pre-create the configmap in the fake tracker so the failed
				// update leaves a real object behind; the best-effort delete
				// path then finds it and stays quiet (no not-found log noise).
				if _, err := client.CoreV1().ConfigMaps("default").Create(context.Background(), configMapForTest("cm-shared"), metav1.CreateOptions{}); err != nil {
					panic(err)
				}
				client.PrependReactor("update", "configmaps", func(action k8stesting.Action) (bool, runtime.Object, error) {
					return true, nil, errors.New("update boom")
				})
			},
			wantErr:     true,
			wantContain: []string{"update boom"},
		},
		{
			name: "delete failure does not return error",
			setup: func(client *k8sfake.Clientset, nowApp, newApp *appmtypes.AppService) {
				// nowApp has a stale configmap not present in newApp -> delete path
				nowApp.SetConfigMap(configMapForTest("cm-stale"))
				client.PrependReactor("delete", "configmaps", func(action k8stesting.Action) (bool, runtime.Object, error) {
					return true, nil, errors.New("delete boom")
				})
			},
			wantErr: false,
		},
		{
			name: "multiple create failures aggregate",
			setup: func(client *k8sfake.Clientset, nowApp, newApp *appmtypes.AppService) {
				newApp.SetConfigMap(configMapForTest("cm-a"))
				newApp.SetConfigMap(configMapForTest("cm-b"))
				client.PrependReactor("create", "configmaps", func(action k8stesting.Action) (bool, runtime.Object, error) {
					cm := action.(k8stesting.CreateAction).GetObject().(*corev1.ConfigMap)
					return true, nil, errors.New("create failed for " + cm.Name)
				})
			},
			wantErr:     true,
			wantContain: []string{"cm-a", "cm-b"},
		},
		{
			name: "success returns nil",
			setup: func(client *k8sfake.Clientset, nowApp, newApp *appmtypes.AppService) {
				newApp.SetConfigMap(configMapForTest("cm-ok"))
			},
			wantErr: false,
		},
	}

	for _, tt := range tests {
		t.Run(tt.name, func(t *testing.T) {
			client := k8sfake.NewSimpleClientset(namespace)
			nowApp := newAppWithConfigMaps(namespace)
			newApp := newAppWithConfigMaps(namespace)
			tt.setup(client, nowApp, newApp)

			controller := &upgradeController{
				manager: &Manager{client: client},
				ctx:     context.Background(),
			}
			err := controller.upgradeConfigMap(nowApp, *newApp)
			if tt.wantErr && err == nil {
				t.Fatalf("expected error, got nil")
			}
			if !tt.wantErr && err != nil {
				t.Fatalf("expected nil error, got %v", err)
			}
			if err != nil {
				for _, c := range tt.wantContain {
					if !strings.Contains(err.Error(), c) {
						t.Fatalf("expected error to contain %q, got %q", c, err.Error())
					}
				}
			}
		})
	}
}

// capability_id: rainbond.config-file.dependent-configmap-ownership
func TestUpgradeConfigMapLeavesExistingDependencyConfigMapToProvider(t *testing.T) {
	namespace := &corev1.Namespace{ObjectMeta: metav1.ObjectMeta{Name: "default"}}
	existing := configMapForTest("vm-cfg-provider")
	existing.Labels = map[string]string{"creator": "Rainbond", "service_id": "provider-service"}
	existing.Data = map[string]string{"application.yaml": "owner=provider\n"}
	desired := existing.DeepCopy()
	desired.Annotations = map[string]string{appmtypes.ConfigFileScopeAnnotation: appmtypes.ConfigFileScopeDependent}
	desired.Data = map[string]string{"application.yaml": "owner=consumer-rendered\n"}

	client := k8sfake.NewSimpleClientset(namespace, existing.DeepCopy())
	nowApp := newAppWithConfigMaps(namespace)
	nowApp.ServiceID = "consumer-service"
	newApp := newAppWithConfigMaps(namespace, desired)
	newApp.ServiceID = "consumer-service"
	controller := &upgradeController{manager: &Manager{client: client}, ctx: context.Background()}
	if err := controller.upgradeConfigMap(nowApp, *newApp); err != nil {
		t.Fatalf("reference existing dependency configmap: %v", err)
	}
	unchanged, err := client.CoreV1().ConfigMaps("default").Get(context.Background(), existing.Name, metav1.GetOptions{})
	if err != nil {
		t.Fatalf("get provider configmap: %v", err)
	}
	if unchanged.Data["application.yaml"] != "owner=provider\n" {
		t.Fatalf("expected consumer upgrade not to update provider configmap, got %#v", unchanged.Data)
	}
}

// capability_id: rainbond.config-file.dependent-source-key
func TestUpgradeConfigMapMigratesOnlyLegacyDependentSourceKey(t *testing.T) {
	tests := []struct {
		name                 string
		existingScope        string
		wantSourceValue      string
		wantSourceKeyPresent bool
	}{
		{
			name:                 "legacy dependent key is retained and aliased",
			existingScope:        appmtypes.ConfigFileScopeDependent,
			wantSourceValue:      "existing-rendered-content\n",
			wantSourceKeyPresent: true,
		},
		{
			name:                 "provider owned configmap is not changed by consumer",
			existingScope:        appmtypes.ConfigFileScopeOwned,
			wantSourceKeyPresent: false,
		},
	}
	for _, tt := range tests {
		t.Run(tt.name, func(t *testing.T) {
			namespace := &corev1.Namespace{ObjectMeta: metav1.ObjectMeta{Name: "default"}}
			existing := configMapForTest("vm-cfg-provider")
			existing.Labels = map[string]string{"creator": "Rainbond", "service_id": "provider-service"}
			existing.Annotations = map[string]string{appmtypes.ConfigFileScopeAnnotation: tt.existingScope}
			existing.Data = map[string]string{"test1.conf": "existing-rendered-content\n"}
			desired := configMapForTest(existing.Name)
			desired.Labels = map[string]string{"creator": "Rainbond", "service_id": "provider-service"}
			desired.Annotations = map[string]string{appmtypes.ConfigFileScopeAnnotation: appmtypes.ConfigFileScopeDependent}
			desired.Data = map[string]string{"nginx.conf": "consumer-rendered-content\n"}

			client := k8sfake.NewSimpleClientset(namespace, existing.DeepCopy())
			nowApp := newAppWithConfigMaps(namespace)
			nowApp.ServiceID = "consumer-service"
			newApp := newAppWithConfigMaps(namespace, desired)
			newApp.ServiceID = "consumer-service"
			controller := &upgradeController{manager: &Manager{client: client}, ctx: context.Background()}
			if err := controller.upgradeConfigMap(nowApp, *newApp); err != nil {
				t.Fatalf("migrate dependent configmap: %v", err)
			}
			updated, err := client.CoreV1().ConfigMaps("default").Get(context.Background(), existing.Name, metav1.GetOptions{})
			if err != nil {
				t.Fatalf("get dependent configmap: %v", err)
			}
			if updated.Data["test1.conf"] != "existing-rendered-content\n" {
				t.Fatalf("expected legacy key content to remain unchanged, got %#v", updated.Data)
			}
			sourceValue, sourceKeyPresent := updated.Data["nginx.conf"]
			if sourceKeyPresent != tt.wantSourceKeyPresent || sourceValue != tt.wantSourceValue {
				t.Fatalf("expected source key present=%v value=%q, got data=%#v",
					tt.wantSourceKeyPresent, tt.wantSourceValue, updated.Data)
			}
			if sourceValue == desired.Data["nginx.conf"] {
				t.Fatalf("expected consumer-rendered content not to overwrite provider configmap, got %#v", updated.Data)
			}
		})
	}
}

// capability_id: rainbond.config-file.dependent-source-key
func TestUpgradeConfigMapMigratesOnlyKnownLegacyConsumerConfigMap(t *testing.T) {
	tests := []struct {
		name                 string
		creator              string
		existingServiceID    string
		knownByCurrentApp    bool
		wantSourceKeyPresent bool
	}{
		{
			name:                 "pre annotation consumer configmap",
			creator:              "Rainbond",
			existingServiceID:    "consumer-service",
			knownByCurrentApp:    true,
			wantSourceKeyPresent: true,
		},
		{
			name:              "provider owned configmap without annotation",
			creator:           "Rainbond",
			existingServiceID: "provider-service",
			knownByCurrentApp: true,
		},
		{
			name:              "foreign configmap with consumer label",
			creator:           "external",
			existingServiceID: "consumer-service",
			knownByCurrentApp: true,
		},
		{
			name:              "untracked configmap with consumer label",
			creator:           "Rainbond",
			existingServiceID: "consumer-service",
		},
	}
	for _, tt := range tests {
		t.Run(tt.name, func(t *testing.T) {
			namespace := &corev1.Namespace{ObjectMeta: metav1.ObjectMeta{Name: "default"}}
			existing := configMapForTest("vm-cfg-0123456789abcdef")
			existing.Labels = map[string]string{"creator": tt.creator, "service_id": tt.existingServiceID}
			existing.Annotations = nil
			existing.Data = map[string]string{"test1.conf": "legacy-existing-content\n"}
			desired := configMapForTest(existing.Name)
			desired.Labels = map[string]string{"creator": "Rainbond", "service_id": "provider-service"}
			desired.Annotations = map[string]string{appmtypes.ConfigFileScopeAnnotation: appmtypes.ConfigFileScopeDependent}
			desired.Data = map[string]string{"nginx.conf": "consumer-rendered-content\n"}

			client := k8sfake.NewSimpleClientset(namespace, existing.DeepCopy())
			nowApp := newAppWithConfigMaps(namespace)
			nowApp.ServiceID = "consumer-service"
			if tt.knownByCurrentApp {
				nowApp.SetConfigMap(existing.DeepCopy())
			}
			newApp := newAppWithConfigMaps(namespace, desired)
			newApp.ServiceID = "consumer-service"
			controller := &upgradeController{manager: &Manager{client: client}, ctx: context.Background()}
			if err := controller.upgradeConfigMap(nowApp, *newApp); err != nil {
				t.Fatalf("reconcile legacy configmap: %v", err)
			}
			updated, err := client.CoreV1().ConfigMaps("default").Get(context.Background(), existing.Name, metav1.GetOptions{})
			if err != nil {
				t.Fatalf("get legacy configmap: %v", err)
			}
			if updated.Data["test1.conf"] != "legacy-existing-content\n" {
				t.Fatalf("expected legacy content to remain unchanged, got %#v", updated.Data)
			}
			sourceValue, sourceKeyPresent := updated.Data["nginx.conf"]
			if sourceKeyPresent != tt.wantSourceKeyPresent {
				t.Fatalf("expected source key present=%v, got %#v", tt.wantSourceKeyPresent, updated.Data)
			}
			if sourceKeyPresent && sourceValue != "legacy-existing-content\n" {
				t.Fatalf("expected source key to alias existing content, got %#v", updated.Data)
			}
		})
	}
}

// capability_id: rainbond.config-file.dependent-source-key
func TestUpgradeConfigMapRetriesDependentMigrationConflict(t *testing.T) {
	namespace := &corev1.Namespace{ObjectMeta: metav1.ObjectMeta{Name: "default"}}
	existing := configMapForTest("vm-cfg-provider")
	existing.Labels = map[string]string{"creator": "Rainbond", "service_id": "provider-service"}
	existing.Annotations = map[string]string{appmtypes.ConfigFileScopeAnnotation: appmtypes.ConfigFileScopeDependent}
	existing.Data = map[string]string{"test1.conf": "existing-rendered-content\n"}
	desired := configMapForTest(existing.Name)
	desired.Labels = map[string]string{"creator": "Rainbond", "service_id": "provider-service"}
	desired.Annotations = map[string]string{appmtypes.ConfigFileScopeAnnotation: appmtypes.ConfigFileScopeDependent}
	desired.Data = map[string]string{"nginx.conf": "consumer-rendered-content\n"}

	client := k8sfake.NewSimpleClientset(namespace, existing.DeepCopy())
	updateAttempts := 0
	client.PrependReactor("update", "configmaps", func(k8stesting.Action) (bool, runtime.Object, error) {
		updateAttempts++
		if updateAttempts == 1 {
			return true, nil, apierrors.NewConflict(
				schema.GroupResource{Resource: "configmaps"},
				existing.Name,
				errors.New("concurrent migration"),
			)
		}
		return false, nil, nil
	})
	controller := &upgradeController{manager: &Manager{client: client}, ctx: context.Background()}
	if err := controller.upgradeConfigMap(newAppWithConfigMaps(namespace), *newAppWithConfigMaps(namespace, desired)); err != nil {
		t.Fatalf("migrate dependent configmap after conflict: %v", err)
	}
	if updateAttempts != 2 {
		t.Fatalf("expected two migration update attempts, got %d", updateAttempts)
	}
	updated, err := client.CoreV1().ConfigMaps("default").Get(context.Background(), existing.Name, metav1.GetOptions{})
	if err != nil {
		t.Fatalf("get migrated configmap: %v", err)
	}
	if updated.Data["nginx.conf"] != "existing-rendered-content\n" {
		t.Fatalf("expected retried migration to preserve existing content, got %#v", updated.Data)
	}
}

// capability_id: rainbond.config-file.dependent-source-key
func TestUpgradeConfigMapHandlesDependentCreateRace(t *testing.T) {
	namespace := &corev1.Namespace{ObjectMeta: metav1.ObjectMeta{Name: "default"}}
	desired := configMapForTest("vm-cfg-provider")
	desired.Labels = map[string]string{"creator": "Rainbond", "service_id": "provider-service"}
	desired.Annotations = map[string]string{appmtypes.ConfigFileScopeAnnotation: appmtypes.ConfigFileScopeDependent}
	desired.Data = map[string]string{"nginx.conf": "provider-content\n"}

	client := k8sfake.NewSimpleClientset(namespace)
	createAttempts := 0
	client.PrependReactor("create", "configmaps", func(k8stesting.Action) (bool, runtime.Object, error) {
		createAttempts++
		if createAttempts == 1 {
			if err := client.Tracker().Add(desired.DeepCopy()); err != nil {
				t.Fatalf("add concurrently created configmap: %v", err)
			}
			return true, nil, apierrors.NewAlreadyExists(schema.GroupResource{Resource: "configmaps"}, desired.Name)
		}
		return false, nil, nil
	})
	controller := &upgradeController{manager: &Manager{client: client}, ctx: context.Background()}
	if err := controller.upgradeConfigMap(newAppWithConfigMaps(namespace), *newAppWithConfigMaps(namespace, desired)); err != nil {
		t.Fatalf("ensure dependency configmap after create race: %v", err)
	}
	if createAttempts != 1 {
		t.Fatalf("expected one create attempt before observing concurrent result, got %d", createAttempts)
	}
	created, err := client.CoreV1().ConfigMaps("default").Get(context.Background(), desired.Name, metav1.GetOptions{})
	if err != nil || created.Data["nginx.conf"] != "provider-content\n" {
		t.Fatalf("expected concurrently created provider configmap, got configmap=%#v err=%v", created, err)
	}
}

// capability_id: rainbond.config-file.dependent-configmap-ownership
func TestUpgradeConfigMapCreatesMissingDependencyConfigMapForProvider(t *testing.T) {
	namespace := &corev1.Namespace{ObjectMeta: metav1.ObjectMeta{Name: "default"}}
	desired := configMapForTest("vm-cfg-provider")
	desired.Labels = map[string]string{"creator": "Rainbond", "service_id": "provider-service"}
	desired.Annotations = map[string]string{appmtypes.ConfigFileScopeAnnotation: appmtypes.ConfigFileScopeDependent}
	client := k8sfake.NewSimpleClientset(namespace)
	nowApp := newAppWithConfigMaps(namespace)
	nowApp.ServiceID = "consumer-service"
	newApp := newAppWithConfigMaps(namespace, desired)
	newApp.ServiceID = "consumer-service"

	controller := &upgradeController{manager: &Manager{client: client}, ctx: context.Background()}
	if err := controller.upgradeConfigMap(nowApp, *newApp); err != nil {
		t.Fatalf("create missing dependency configmap: %v", err)
	}
	created, err := client.CoreV1().ConfigMaps("default").Get(context.Background(), desired.Name, metav1.GetOptions{})
	if err != nil {
		t.Fatalf("get dependency configmap created for provider: %v", err)
	}
	if created.Labels["service_id"] != "provider-service" {
		t.Fatalf("expected dependency configmap to belong to provider, got %#v", created.Labels)
	}
}

// capability_id: rainbond.config-file.dependent-configmap-ownership
func TestUpgradeConfigMapDoesNotDeleteProviderDependency(t *testing.T) {
	namespace := &corev1.Namespace{ObjectMeta: metav1.ObjectMeta{Name: "default"}}
	providerConfigMap := configMapForTest("vm-cfg-provider")
	providerConfigMap.Labels = map[string]string{"creator": "Rainbond", "service_id": "provider-service"}
	client := k8sfake.NewSimpleClientset(namespace, providerConfigMap.DeepCopy())
	nowApp := newAppWithConfigMaps(namespace, providerConfigMap.DeepCopy())
	nowApp.ServiceID = "consumer-service"
	newApp := newAppWithConfigMaps(namespace)
	newApp.ServiceID = "consumer-service"

	controller := &upgradeController{manager: &Manager{client: client}, ctx: context.Background()}
	if err := controller.upgradeConfigMap(nowApp, *newApp); err != nil {
		t.Fatalf("upgrade consumer without dependency: %v", err)
	}
	if _, err := client.CoreV1().ConfigMaps("default").Get(context.Background(), providerConfigMap.Name, metav1.GetOptions{}); err != nil {
		t.Fatalf("expected consumer not to delete provider configmap, got %v", err)
	}
}

// capability_id: rainbond.config-file.dependent-configmap-ownership
func TestUpgradeConfigMapReclaimsLegacyProviderConfigMap(t *testing.T) {
	tests := []struct {
		name              string
		existingServiceID string
	}{
		{name: "legacy consumer owned provider name", existingServiceID: "consumer-service"},
		{name: "same service cache miss", existingServiceID: "provider-service"},
	}
	for _, tt := range tests {
		t.Run(tt.name, func(t *testing.T) {
			namespace := &corev1.Namespace{ObjectMeta: metav1.ObjectMeta{Name: "default"}}
			legacy := configMapForTest("vm-cfg-provider")
			legacy.Labels = map[string]string{"creator": "Rainbond", "service_id": tt.existingServiceID}
			legacy.Data = map[string]string{"application.yaml": "owner=old\n"}
			desired := configMapForTest(legacy.Name)
			desired.Labels = map[string]string{"creator": "Rainbond", "service_id": "provider-service"}
			desired.Annotations = map[string]string{appmtypes.ConfigFileScopeAnnotation: appmtypes.ConfigFileScopeOwned}
			desired.Data = map[string]string{"application.yaml": "owner=provider\n"}

			client := k8sfake.NewSimpleClientset(namespace, legacy.DeepCopy())
			nowApp := newAppWithConfigMaps(namespace)
			newApp := newAppWithConfigMaps(namespace, desired)
			controller := &upgradeController{manager: &Manager{client: client}, ctx: context.Background()}
			if err := controller.upgradeConfigMap(nowApp, *newApp); err != nil {
				t.Fatalf("reconcile provider configmap after cache miss: %v", err)
			}
			updated, err := client.CoreV1().ConfigMaps("default").Get(context.Background(), legacy.Name, metav1.GetOptions{})
			if err != nil {
				t.Fatalf("get reconciled provider configmap: %v", err)
			}
			if updated.Labels["service_id"] != "provider-service" || updated.Data["application.yaml"] != "owner=provider\n" {
				t.Fatalf("expected provider to own updated configmap, got labels=%#v data=%#v", updated.Labels, updated.Data)
			}
		})
	}
}

// capability_id: rainbond.config-file.dependent-configmap-ownership
func TestUpgradeConfigMapDoesNotAdoptForeignCollision(t *testing.T) {
	namespace := &corev1.Namespace{ObjectMeta: metav1.ObjectMeta{Name: "default"}}
	foreign := configMapForTest("vm-cfg-provider")
	foreign.Labels = map[string]string{"creator": "external", "service_id": "other-service"}
	desired := configMapForTest(foreign.Name)
	desired.Labels = map[string]string{"creator": "Rainbond", "service_id": "provider-service"}
	desired.Annotations = map[string]string{appmtypes.ConfigFileScopeAnnotation: appmtypes.ConfigFileScopeOwned}

	client := k8sfake.NewSimpleClientset(namespace, foreign.DeepCopy())
	controller := &upgradeController{manager: &Manager{client: client}, ctx: context.Background()}
	err := controller.upgradeConfigMap(newAppWithConfigMaps(namespace), *newAppWithConfigMaps(namespace, desired))
	if err == nil {
		t.Fatal("expected foreign configmap collision to fail")
	}
	unchanged, getErr := client.CoreV1().ConfigMaps("default").Get(context.Background(), foreign.Name, metav1.GetOptions{})
	if getErr != nil {
		t.Fatalf("get foreign configmap after failed upgrade: %v", getErr)
	}
	if unchanged.Labels["service_id"] != "other-service" || unchanged.Data["k"] != "v" {
		t.Fatalf("expected foreign configmap to remain unchanged, got labels=%#v data=%#v", unchanged.Labels, unchanged.Data)
	}
}

// capability_id: rainbond.upgrade-service-aggregates-create-update-errors
func TestUpgradeServiceErrorAggregation(t *testing.T) {
	namespace := &corev1.Namespace{ObjectMeta: metav1.ObjectMeta{Name: "default"}}

	tests := []struct {
		name        string
		setup       func(client *k8sfake.Clientset, nowApp, newApp *appmtypes.AppService)
		wantErr     bool
		wantContain []string
	}{
		{
			name: "create failure returns error",
			setup: func(client *k8sfake.Clientset, nowApp, newApp *appmtypes.AppService) {
				newApp.SetService(serviceForTest("svc-new"))
				client.PrependReactor("create", "services", func(action k8stesting.Action) (bool, runtime.Object, error) {
					return true, nil, errors.New("svc create boom")
				})
			},
			wantErr:     true,
			wantContain: []string{"svc create boom"},
		},
		{
			name: "update failure returns error",
			setup: func(client *k8sfake.Clientset, nowApp, newApp *appmtypes.AppService) {
				nowApp.SetService(serviceForTest("svc-shared"))
				newApp.SetService(serviceForTest("svc-shared"))
				client.PrependReactor("update", "services", func(action k8stesting.Action) (bool, runtime.Object, error) {
					return true, nil, errors.New("svc update boom")
				})
			},
			wantErr:     true,
			wantContain: []string{"svc update boom"},
		},
		{
			name: "delete failure does not return error",
			setup: func(client *k8sfake.Clientset, nowApp, newApp *appmtypes.AppService) {
				nowApp.SetService(serviceForTest("svc-stale"))
				client.PrependReactor("delete", "services", func(action k8stesting.Action) (bool, runtime.Object, error) {
					return true, nil, errors.New("svc delete boom")
				})
			},
			wantErr: false,
		},
		{
			name: "multiple create failures aggregate",
			setup: func(client *k8sfake.Clientset, nowApp, newApp *appmtypes.AppService) {
				newApp.SetService(serviceForTest("svc-a"))
				newApp.SetService(serviceForTest("svc-b"))
				client.PrependReactor("create", "services", func(action k8stesting.Action) (bool, runtime.Object, error) {
					svc := action.(k8stesting.CreateAction).GetObject().(*corev1.Service)
					return true, nil, errors.New("create failed for " + svc.Name)
				})
			},
			wantErr:     true,
			wantContain: []string{"svc-a", "svc-b"},
		},
		{
			name: "success returns nil",
			setup: func(client *k8sfake.Clientset, nowApp, newApp *appmtypes.AppService) {
				newApp.SetService(serviceForTest("svc-ok"))
			},
			wantErr: false,
		},
	}

	for _, tt := range tests {
		t.Run(tt.name, func(t *testing.T) {
			client := k8sfake.NewSimpleClientset(namespace)
			nowApp := newAppWithServices(namespace)
			newApp := newAppWithServices(namespace)
			tt.setup(client, nowApp, newApp)

			controller := &upgradeController{
				manager: &Manager{client: client},
				ctx:     context.Background(),
			}
			err := controller.upgradeService(nowApp, *newApp)
			if tt.wantErr && err == nil {
				t.Fatalf("expected error, got nil")
			}
			if !tt.wantErr && err != nil {
				t.Fatalf("expected nil error, got %v", err)
			}
			if err != nil {
				for _, c := range tt.wantContain {
					if !strings.Contains(err.Error(), c) {
						t.Fatalf("expected error to contain %q, got %q", c, err.Error())
					}
				}
			}
		})
	}
}

func TestTruncateErr(t *testing.T) {
	if got := truncateErr(nil, 10); got != "" {
		t.Fatalf("expected empty string for nil err, got %q", got)
	}
	if got := truncateErr(errors.New("short"), 1024); got != "short" {
		t.Fatalf("expected %q, got %q", "short", got)
	}
	long := errors.New(strings.Repeat("x", 2000))
	if got := truncateErr(long, 1024); len(got) != 1024 {
		t.Fatalf("expected truncated length 1024, got %d", len(got))
	}
	// A multi-byte rune straddling the byte boundary must be trimmed so the
	// result stays valid UTF-8 and never exceeds max bytes.
	multibyte := errors.New(strings.Repeat("世", 100)) // each rune is 3 bytes
	if got := truncateErr(multibyte, 10); !utf8.ValidString(got) || len(got) > 10 {
		t.Fatalf("expected valid UTF-8 within 10 bytes, got %q (len=%d, valid=%v)", got, len(got), utf8.ValidString(got))
	}
}

// capability_id: rainbond.upgrade-configmap-preserves-resource-version
func TestUpgradeConfigMapUsesCurrentVersionAndRetriesConflicts(t *testing.T) {
	namespace := &corev1.Namespace{ObjectMeta: metav1.ObjectMeta{Name: "default"}}
	existing := configMapForTest("vm-env")
	existing.ResourceVersion = "2"
	existing.UID = "owned-configmap"
	existing.Labels = map[string]string{"service_id": "service-1"}
	desired := existing.DeepCopy()
	desired.ResourceVersion = ""
	desired.UID = ""
	desired.Data = map[string]string{"k": "new"}
	stale := existing.DeepCopy()
	stale.ResourceVersion = "1"
	client := k8sfake.NewSimpleClientset(existing)
	attempts := 0
	client.PrependReactor("update", "configmaps", func(action k8stesting.Action) (bool, runtime.Object, error) {
		attempts++
		cm := action.(k8stesting.UpdateAction).GetObject().(*corev1.ConfigMap)
		if cm.ResourceVersion != "2" || cm.UID != existing.UID {
			return true, nil, apierrors.NewConflict(schema.GroupResource{Resource: "configmaps"}, cm.Name, errors.New("resource version required"))
		}
		if attempts == 1 {
			return true, nil, apierrors.NewConflict(schema.GroupResource{Resource: "configmaps"}, cm.Name, errors.New("concurrent update"))
		}
		return false, nil, nil
	})
	controller := &upgradeController{ctx: context.Background(), manager: &Manager{client: client}}
	now := newAppWithConfigMaps(namespace, stale)
	err := controller.upgradeConfigMap(now, *newAppWithConfigMaps(namespace, desired))
	if err != nil {
		t.Fatalf("upgrade VM configmap: %v", err)
	}
	updated, err := client.CoreV1().ConfigMaps("default").Get(context.Background(), "vm-env", metav1.GetOptions{})
	if err != nil || updated.Data["k"] != "new" {
		t.Fatalf("configmap not updated: %#v %v", updated, err)
	}
	if attempts != 2 {
		t.Fatalf("expected conflict retry, got %d", attempts)
	}
}

// capability_id: rainbond.upgrade-configmap-preserves-resource-version
func TestUpgradeConfigMapUpdateFailurePreservesExistingData(t *testing.T) {
	namespace := &corev1.Namespace{ObjectMeta: metav1.ObjectMeta{Name: "default"}}
	existing := configMapForTest("vm-env")
	desired := existing.DeepCopy()
	desired.Data = map[string]string{"k": "new"}
	client := k8sfake.NewSimpleClientset(existing)
	client.PrependReactor("update", "configmaps", func(k8stesting.Action) (bool, runtime.Object, error) { return true, nil, errors.New("update denied") })
	controller := &upgradeController{ctx: context.Background(), manager: &Manager{client: client}}
	err := controller.upgradeConfigMap(newAppWithConfigMaps(namespace, existing), *newAppWithConfigMaps(namespace, desired))
	if err == nil || !strings.Contains(err.Error(), "update denied") {
		t.Fatalf("expected concrete failure, got %v", err)
	}
	current, err := client.CoreV1().ConfigMaps("default").Get(context.Background(), existing.Name, metav1.GetOptions{})
	if err != nil || current.Data["k"] != "v" {
		t.Fatalf("failed update removed original ConfigMap: %#v %v", current, err)
	}
}
