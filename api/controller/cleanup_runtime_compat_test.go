package controller

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"io"
	"net/http"
	"net/http/httptest"
	"path/filepath"
	"strings"
	"sync/atomic"
	"testing"
	"time"

	"github.com/go-chi/chi"
	"github.com/goodrain/rainbond/config/configs"
	"github.com/goodrain/rainbond/db/model"
	guard "github.com/goodrain/rainbond/pkg/cleanup"
	"github.com/goodrain/rainbond/pkg/component/k8s"
	"github.com/jinzhu/gorm"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/client-go/kubernetes"
	"k8s.io/client-go/rest"
	"k8s.io/client-go/util/flowcontrol"
)

type registryCompatTransport func(*http.Request) (*http.Response, error)

func (transport registryCompatTransport) RoundTrip(request *http.Request) (*http.Response, error) {
	return transport(request)
}

func TestRegistryInventoryReturnsTheReferencesUsedForCertification(t *testing.T) {
	database, err := gorm.Open("sqlite3", filepath.Join(t.TempDir(), "registry-inventory.db"))
	if err != nil {
		t.Fatal(err)
	}
	defer database.Close()
	database.LogMode(false)
	if err := database.AutoMigrate(&model.CleanupStorage{}, &model.CleanupOperation{}).Error; err != nil {
		t.Fatal(err)
	}
	binding, err := guard.ProvisionRegistryStorage(database, "owned-volume", "/owned/registry")
	if err != nil {
		t.Fatal(err)
	}
	h := &CleanupCoordinationHandler{database: func() *gorm.DB { return database }}
	installRegistryCoverageFixture(t, h, binding)
	inspect := h.inspectRegistryCoverage
	coverageCalls, separateReferenceCalls := 0, 0
	h.inspectRegistryCoverage = func(ctx context.Context, binding guard.StorageRegistration, participants []guard.ParticipantRegistration) (guard.RegistryCoverage, error) {
		coverageCalls++
		coverage, err := inspect(ctx, binding, participants)
		coverage.References.Images = []string{"example.invalid/current:v1"}
		return coverage, err
	}
	h.clusterReferences = func(context.Context) (guard.RegionReferenceInventory, error) {
		separateReferenceCalls++
		return guard.RegionReferenceInventory{Complete: true, Images: []string{"example.invalid/separate:v1"}}, nil
	}
	router := chi.NewRouter()
	router.Post("/stores/{storage_id}/reference-inventory", h.RegistryReferenceInventory)
	body, _ := json.Marshal(map[string]string{"generation": binding.Generation})
	response := httptest.NewRecorder()
	router.ServeHTTP(response, httptest.NewRequest("POST", "/stores/"+binding.StorageID+"/reference-inventory", bytes.NewReader(body)))
	var result struct {
		Bean struct {
			RegistryReady bool     `json:"registry_ready"`
			Images        []string `json:"images"`
		} `json:"bean"`
	}
	if response.Code != http.StatusOK || json.Unmarshal(response.Body.Bytes(), &result) != nil || !result.Bean.RegistryReady {
		t.Fatal("registry inventory certification failed", response.Code)
	}
	if coverageCalls != 1 || separateReferenceCalls != 0 || len(result.Bean.Images) != 1 || result.Bean.Images[0] != "example.invalid/current:v1" {
		t.Fatal("registry inventory returned a different reference observation from its certification", coverageCalls, separateReferenceCalls, result.Bean.Images)
	}
}

// capability_id: rainbond.cleanup.registry-runtime-compatibility
func TestRegistryInspectionDoesNotShareBusyPlatformLimiter(t *testing.T) {
	var requests atomic.Int32
	transport := registryCompatTransport(func(r *http.Request) (*http.Response, error) {
		if err := r.Context().Err(); err != nil {
			return nil, err
		}
		requests.Add(1)
		return &http.Response{StatusCode: http.StatusOK, Header: http.Header{"Content-Type": {"application/json"}}, Body: io.NopCloser(strings.NewReader(`{"apiVersion":"v1","kind":"NamespaceList","items":[]}`))}, nil
	})
	limiter := flowcontrol.NewFakeNeverRateLimiter()
	original := &rest.Config{Host: "http://kubernetes.invalid", Transport: transport, RateLimiter: limiter, QPS: 1, Burst: 2}
	shared, err := kubernetes.NewForConfig(original)
	if err != nil {
		t.Fatal(err)
	}
	component := k8s.Default()
	if component == nil {
		component = k8s.New()
	}
	previous := *component
	configuration := configs.Default()
	previousNamespace, previousHub := configuration.PublicConfig.RbdNamespace, configuration.ServerConfig.RbdHub
	t.Cleanup(func() {
		*component = previous
		configuration.PublicConfig.RbdNamespace, configuration.ServerConfig.RbdHub = previousNamespace, previousHub
	})
	component.RestConfig, component.Clientset = original, shared
	configuration.PublicConfig.RbdNamespace, configuration.ServerConfig.RbdHub = "rbd-system", "http://rbd-hub:5000"

	client, namespace, service, err := systemRegistryInspectionTarget()
	if err != nil || namespace != "rbd-system" || service != "rbd-hub" {
		t.Fatal("registry inspection target unavailable", err)
	}
	ctx, cancel := context.WithTimeout(context.Background(), 200*time.Millisecond)
	defer cancel()
	if _, err := client.CoreV1().Namespaces().List(ctx, metav1.ListOptions{}); err != nil {
		t.Fatal("registry readiness request inherited the saturated platform limiter", err)
	}
	if client == shared || original.RateLimiter != limiter || original.QPS != 1 || original.Burst != 2 {
		t.Fatal("registry inspection reused or mutated the shared platform REST client")
	}
	if requests.Load() != 1 {
		t.Fatal("unexpected registry inspection request count", requests.Load())
	}
	canceled, stop := context.WithCancel(context.Background())
	stop()
	if _, err := client.CoreV1().Namespaces().List(canceled, metav1.ListOptions{}); !errors.Is(err, context.Canceled) {
		t.Fatal("registry inspection ignored the caller cancellation", err)
	}
	if requests.Load() != 1 {
		t.Fatal("canceled registry inspection reached Kubernetes")
	}
}
