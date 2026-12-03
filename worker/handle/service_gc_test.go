package handle

import (
	"context"
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"os"
	"strings"
	"sync/atomic"
	"testing"
	"time"

	eventutil "github.com/goodrain/rainbond/api/eventlog/util"
	"github.com/goodrain/rainbond/config/configs"
	"github.com/goodrain/rainbond/db"
	"github.com/goodrain/rainbond/db/dao"
	dbmodel "github.com/goodrain/rainbond/db/model"
	"github.com/goodrain/rainbond/pkg/component/k8s"
	"github.com/goodrain/rainbond/worker/discover/model"
	"github.com/goodrain/rainbond/worker/gc"
	corev1 "k8s.io/api/core/v1"
	apierrors "k8s.io/apimachinery/pkg/api/errors"
	"k8s.io/apimachinery/pkg/api/meta"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/apimachinery/pkg/labels"
	"k8s.io/apimachinery/pkg/runtime"
	"k8s.io/apimachinery/pkg/runtime/schema"
	"k8s.io/apimachinery/pkg/types"
	"k8s.io/client-go/dynamic"
	"k8s.io/client-go/kubernetes"
	"k8s.io/client-go/kubernetes/fake"
	"k8s.io/client-go/rest"
)

type serviceGCTenantDAO struct{ dao.TenantDao }

func (serviceGCTenantDAO) GetTenantByUUID(string) (*dbmodel.Tenants, error) {
	return &dbmodel.Tenants{Namespace: "gc-target-namespace"}, nil
}

type serviceGCDB struct{ db.Manager }

func (serviceGCDB) TenantDao() dao.TenantDao { return serviceGCTenantDAO{} }

// capability_id: rainbond.worker.service-gc-target-only
func TestServiceGCDeletesTargetResourcesWithoutTouchingForeignShells(t *testing.T) {
	const namespace, serviceID = "gc-target-namespace", "gc-target-fixture-c482d3"
	ctx := context.Background()
	t.Setenv("RBD_NAMESPACE", "rbd-system")
	// Exercise the real task, including its filesystem cleanup, only when the
	// uniquely named local fixture paths do not already belong to anyone.
	for _, path := range []string{
		eventutil.DockerLogFilePath("/grdata/logs", serviceID),
		"/grdata/tenant/gc-target-tenant/service/" + serviceID,
		"/grdata/package_build/components/" + serviceID,
	} {
		if _, err := os.Lstat(path); !os.IsNotExist(err) {
			t.Fatalf("local GC fixture path must not exist: %v", err)
		}
	}
	metadata := func(name, ns, sid string) metav1.ObjectMeta {
		return metav1.ObjectMeta{Name: name, Namespace: ns, UID: types.UID(name + "-uid"),
			Labels: map[string]string{"creator": "Rainbond", "service_id": sid}}
	}
	objects := []runtime.Object{
		&corev1.Service{ObjectMeta: metadata("target-service", namespace, serviceID)},
		&corev1.Service{ObjectMeta: metadata("foreign-service", namespace, "foreign-service")},
		&corev1.ConfigMap{ObjectMeta: metadata("target-config", namespace, serviceID)},
		&corev1.ConfigMap{ObjectMeta: metadata("foreign-config", namespace, "foreign-service")},
		&corev1.PersistentVolumeClaim{ObjectMeta: metadata("target-disk", namespace, serviceID)},
		&corev1.PersistentVolumeClaim{ObjectMeta: metadata("foreign-disk", namespace, "foreign-service")},
		&corev1.PersistentVolume{ObjectMeta: metadata("target-pv", "", serviceID)},
		&corev1.PersistentVolume{ObjectMeta: metadata("foreign-pv", "", "foreign-service")},
	}
	for name, phase := range map[string]corev1.PodPhase{"foreign-running-shell": corev1.PodRunning,
		"foreign-completed-shell": corev1.PodSucceeded, "foreign-other-team-shell": corev1.PodRunning} {
		objects = append(objects, &corev1.Pod{ObjectMeta: metav1.ObjectMeta{Name: name, Namespace: "rbd-system",
			UID: types.UID(name + "-uid"), CreationTimestamp: metav1.NewTime(time.Now().Add(-12 * time.Hour)),
			Labels: map[string]string{"app.kubernetes.io/part-of": "shell-tool", "service_id": "foreign-service"}},
			Status: corev1.PodStatus{Phase: phase}})
	}
	client := fake.NewSimpleClientset(objects...)
	tracker := client.Tracker()
	var podRequests atomic.Int32
	kinds := map[string]string{"pods": "Pod", "services": "Service", "configmaps": "ConfigMap",
		"persistentvolumes": "PersistentVolume", "persistentvolumeclaims": "PersistentVolumeClaim"}
	// A local API adapter connects the production typed client to the genuine
	// Kubernetes fake tracker. Collection deletes implement API label selection;
	// the test asserts actual objects/UIDs, rather than source or call strings.
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Content-Type", "application/json")
		parts := strings.Split(strings.Trim(r.URL.Path, "/"), "/")
		if len(parts) < 3 || parts[0] != "api" {
			_ = json.NewEncoder(w).Encode(&metav1.Status{Status: "Success", Code: 200})
			return
		}
		parts = parts[2:]
		ns := ""
		if len(parts) >= 3 && parts[0] == "namespaces" {
			ns, parts = parts[1], parts[2:]
		}
		resource := parts[0]
		if resource == "pods" {
			podRequests.Add(1)
		}
		kind, supported := kinds[resource]
		if !supported {
			_ = json.NewEncoder(w).Encode(&metav1.Status{Status: "Success", Code: 200})
			return
		}
		gvr := schema.GroupVersionResource{Version: "v1", Resource: resource}
		if r.Method == http.MethodDelete && len(parts) == 2 {
			if err := tracker.Delete(gvr, ns, parts[1]); err != nil {
				t.Errorf("fake API delete: %v", err)
			}
		} else {
			list, err := tracker.List(gvr, schema.GroupVersionKind{Version: "v1", Kind: kind}, ns)
			if err != nil {
				t.Errorf("fake API list: %v", err)
				w.WriteHeader(500)
				return
			}
			selector, err := labels.Parse(r.URL.Query().Get("labelSelector"))
			if err != nil {
				t.Errorf("fake API selector: %v", err)
				w.WriteHeader(400)
				return
			}
			items, _ := meta.ExtractList(list)
			selected := []runtime.Object{}
			for _, item := range items {
				object, _ := meta.Accessor(item)
				if !selector.Matches(labels.Set(object.GetLabels())) {
					continue
				}
				if r.Method == http.MethodDelete {
					if err := tracker.Delete(gvr, ns, object.GetName()); err != nil {
						t.Errorf("fake API collection delete: %v", err)
					}
				} else {
					selected = append(selected, item)
				}
			}
			if r.Method == http.MethodGet {
				_ = meta.SetList(list, selected)
				list.GetObjectKind().SetGroupVersionKind(schema.GroupVersionKind{Version: "v1", Kind: kind + "List"})
				_ = json.NewEncoder(w).Encode(list)
				return
			}
		}
		_ = json.NewEncoder(w).Encode(&metav1.Status{Status: "Success", Code: 200})
	}))
	defer server.Close()
	component := k8s.Default()
	if component == nil {
		component = k8s.New()
	}
	previousCore, previousVM, previousDynamic := component.Clientset, component.KubevirtCli, component.DynamicClient
	previousDB := db.GetManager()
	previousPersistence := configs.Default().FilePersistenceConfig.FilePersistenceType
	t.Cleanup(func() {
		component.Clientset, component.KubevirtCli, component.DynamicClient = previousCore, previousVM, previousDynamic
		db.SetTestManager(previousDB)
		configs.Default().FilePersistenceConfig.FilePersistenceType = previousPersistence
	})
	component.Clientset = kubernetes.NewForConfigOrDie(&rest.Config{Host: server.URL})
	component.KubevirtCli = nil
	component.DynamicClient = dynamic.NewForConfigOrDie(&rest.Config{Host: server.URL})
	db.SetTestManager(serviceGCDB{})
	configs.Default().FilePersistenceConfig.FilePersistenceType = ""
	manager := &Manager{garbageCollector: gc.NewGarbageCollector()}
	if err := manager.ExecServiceGCTask(&model.Task{Body: model.ServiceGCTaskBody{
		TenantID: "gc-target-tenant", ServiceID: serviceID, ServiceAlias: "gc-target-alias"}}); err != nil {
		t.Fatal(err)
	}
	for _, name := range []string{"foreign-running-shell", "foreign-completed-shell", "foreign-other-team-shell"} {
		pod, err := client.CoreV1().Pods("rbd-system").Get(ctx, name, metav1.GetOptions{})
		if err != nil || pod.UID != types.UID(name+"-uid") {
			t.Errorf("foreign shell changed by component deletion: %s, %v", name, err)
		}
	}
	if podRequests.Load() != 0 {
		t.Errorf("service GC reached unrelated shell API: %d requests", podRequests.Load())
	}
	for resource, kind := range kinds {
		if resource == "pods" {
			continue
		}
		ns, target, foreign := namespace, "target-", "foreign-"
		switch kind {
		case "Service":
			target, foreign = target+"service", foreign+"service"
		case "ConfigMap":
			target, foreign = target+"config", foreign+"config"
		case "PersistentVolumeClaim":
			target, foreign = target+"disk", foreign+"disk"
		case "PersistentVolume":
			ns, target, foreign = "", target+"pv", foreign+"pv"
		}
		gvr := schema.GroupVersionResource{Version: "v1", Resource: resource}
		if _, err := tracker.Get(gvr, ns, target); !apierrors.IsNotFound(err) {
			t.Errorf("target %s not deleted: %v", kind, err)
		}
		object, err := tracker.Get(gvr, ns, foreign)
		if err != nil {
			t.Errorf("foreign %s removed: %v", kind, err)
			continue
		}
		metadata, _ := meta.Accessor(object)
		if metadata.GetUID() != types.UID(foreign+"-uid") {
			t.Errorf("foreign %s UID changed", kind)
		}
	}
}
