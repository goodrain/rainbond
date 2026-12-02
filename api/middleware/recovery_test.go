package middleware

import (
	"context"
	"errors"
	"io"
	"net/http"
	"net/http/httptest"
	"path/filepath"
	"strings"
	"testing"

	"github.com/go-chi/chi"
	ctxutil "github.com/goodrain/rainbond/api/util/ctx"
	"github.com/goodrain/rainbond/db"
	dbdao "github.com/goodrain/rainbond/db/dao"
	dbmodel "github.com/goodrain/rainbond/db/model"
	"github.com/goodrain/rainbond/pkg/recoveryguard"
	"github.com/jinzhu/gorm"
	_ "github.com/jinzhu/gorm/dialects/sqlite"
)

type recoveryAdmissionManager struct {
	db.Manager
	database *gorm.DB
	services dbdao.TenantServiceDao
	tenants  dbdao.TenantDao
}

func (m recoveryAdmissionManager) DB() *gorm.DB                             { return m.database }
func (m recoveryAdmissionManager) TenantServiceDao() dbdao.TenantServiceDao { return m.services }
func (m recoveryAdmissionManager) TenantDao() dbdao.TenantDao               { return m.tenants }

type recoveryAdmissionServices struct {
	dbdao.TenantServiceDao
	service *dbmodel.TenantServices
}

func (d recoveryAdmissionServices) GetServiceByTenantIDAndServiceAlias(string, string) (*dbmodel.TenantServices, error) {
	return d.service, nil
}

type recoveryAdmissionTenants struct {
	dbdao.TenantDao
	cleanupCalls *int
}

func (d recoveryAdmissionTenants) GetTenantByUUID(string) (*dbmodel.Tenants, error) {
	*d.cleanupCalls++
	return nil, errors.New("cleanup must not run before admission")
}

// capability_id: rainbond.recovery.http-admission
func TestRecoveryDeleteAdmissionRunsBeforeKubernetesCleanup(t *testing.T) {
	database, err := gorm.Open("sqlite3", filepath.Join(t.TempDir(), "http.db"))
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { database.Close(); db.SetTestManager(nil) })
	if err := database.AutoMigrate(&dbmodel.RecoveryObject{}, &dbmodel.TenantServices{}).Error; err != nil {
		t.Fatal(err)
	}
	service := &dbmodel.TenantServices{TenantID: "team", AppID: "app", ServiceID: "component", ServiceAlias: "component-alias"}
	if err := database.Create(service).Error; err != nil {
		t.Fatal(err)
	}
	if err := database.Create(&dbmodel.RecoveryObject{ObjectType: "service", ObjectID: "component", TenantID: "team", ScopeID: "scope", JobID: "job", State: "importing"}).Error; err != nil {
		t.Fatal(err)
	}
	cleanupCalls := 0
	db.SetTestManager(recoveryAdmissionManager{database: database, services: recoveryAdmissionServices{service: service}, tenants: recoveryAdmissionTenants{cleanupCalls: &cleanupCalls}})
	req := httptest.NewRequest(http.MethodDelete, "/v2/tenants/team-name/services/component-alias/", nil)
	route := chi.NewRouteContext()
	route.URLParams.Add("tenant_name", "team-name")
	route.URLParams.Add("service_alias", "component-alias")
	ctx := context.WithValue(req.Context(), chi.RouteCtxKey, route)
	ctx = context.WithValue(ctx, ctxutil.ContextKey("tenant_id"), "team")
	called := false
	response := httptest.NewRecorder()
	InitService(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) { called = true; w.WriteHeader(204) })).ServeHTTP(response, req.WithContext(ctx))
	if response.Code != http.StatusConflict || called || cleanupCalls != 0 {
		t.Fatalf("status=%d handler=%v cleanup=%d", response.Code, called, cleanupCalls)
	}
	for _, test := range []struct {
		name, state, scope, job, body, path string
		ready                               bool
		want                                int
	}{
		{name: "released-ready", state: "released", scope: "scope", job: "job", ready: true, want: 204},
		{name: "importing", state: "importing", scope: "scope", job: "job", want: 409},
		{name: "not-ready", state: "released", scope: "scope", job: "job", path: "start", want: 409},
		{name: "unknown-state", state: "unknown", scope: "scope", job: "job", want: 503},
		{name: "empty-scope", state: "released", job: "job", ready: true, want: 503},
		{name: "blank-scope", state: "released", scope: " \t", job: "job", ready: true, want: 503},
		{name: "empty-job", state: "released", scope: "scope", ready: true, want: 503},
		{name: "blank-job", state: "released", scope: "scope", job: " \t", ready: true, want: 503},
		{name: "malformed-body", state: "released", scope: "scope", job: "job", ready: true, body: `{"service_id":`, want: 400},
	} {
		t.Run(test.name, func(t *testing.T) {
			if err := database.Model(&dbmodel.RecoveryObject{}).Where("object_type = ? AND object_id = ?", "service", "component").Updates(map[string]interface{}{"state": test.state, "scope_id": test.scope, "job_id": test.job, "deployment_ready": test.ready}).Error; err != nil {
				t.Fatal(err)
			}
			called = false
			request := httptest.NewRequest(http.MethodPost, "/v2/tenants/team-name/services/component-alias/"+test.path, strings.NewReader(test.body)).WithContext(ctx)
			request.Header.Set("Content-Type", "application/json")
			result := httptest.NewRecorder()
			InitService(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) { called = true; w.WriteHeader(204) })).ServeHTTP(result, request)
			if result.Code != test.want || called != (test.want == 204) || cleanupCalls != 0 {
				t.Fatalf("status=%d want=%d handler=%v cleanup=%d", result.Code, test.want, called, cleanupCalls)
			}
		})
	}
	if err := database.DropTable(&dbmodel.RecoveryObject{}).Error; err != nil {
		t.Fatal(err)
	}
	called = false
	unavailable := httptest.NewRecorder()
	InitService(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) { called = true; w.WriteHeader(204) })).ServeHTTP(unavailable, httptest.NewRequest(http.MethodPost, "/v2/tenants/team-name/services/component-alias/start", nil).WithContext(ctx))
	if unavailable.Code != http.StatusServiceUnavailable || called || cleanupCalls != 0 {
		t.Fatalf("unreadable authority: status=%d handler=%v cleanup=%d", unavailable.Code, called, cleanupCalls)
	}
}

// capability_id: rainbond.recovery.http-admission
func TestRecoveryBatchAdmissionChecksParentsAndPreservesRequestBody(t *testing.T) {
	database, err := gorm.Open("sqlite3", filepath.Join(t.TempDir(), "batch.db"))
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { database.Close() })
	if err := database.AutoMigrate(&dbmodel.RecoveryObject{}, &dbmodel.TenantServices{}).Error; err != nil {
		t.Fatal(err)
	}
	if err := database.Create(&dbmodel.TenantServices{TenantID: "team", AppID: "app", ServiceID: "component"}).Error; err != nil {
		t.Fatal(err)
	}
	marker := dbmodel.RecoveryObject{ObjectType: "application", ObjectID: "app", TenantID: "team", ScopeID: "scope", JobID: "job", State: "released", DeploymentReady: false}
	if err := database.Create(&marker).Error; err != nil {
		t.Fatal(err)
	}
	body := `{"operation":"start","start_infos":[{"service_id":"component"}],"large_number":9007199254740993}`
	req := httptest.NewRequest(http.MethodPost, "/v2/tenants/team/batchoperation", strings.NewReader(body))
	if !errors.Is(checkRecoveryRequest(database, req, recoveryguard.Subject{TenantID: "team"}), recoveryguard.ErrDeploymentBlocked) {
		t.Fatal("batch start bypassed parent deployment readiness")
	}
	got, err := io.ReadAll(req.Body)
	if err != nil || string(got) != body {
		t.Fatal("admission altered handler request body")
	}
	stop := httptest.NewRequest(http.MethodPost, "/v2/tenants/team/batchoperation", strings.NewReader(`{"operation":"stop","stop_infos":[{"service_id":"component"}]}`))
	if err := checkRecoveryRequest(database, stop, recoveryguard.Subject{TenantID: "team"}); err != nil {
		t.Fatalf("released metadata cannot be stopped: %v", err)
	}
	read := httptest.NewRequest(http.MethodGet, "/v2/tenants/team/services", nil)
	if err := checkRecoveryRequest(nil, read, recoveryguard.Subject{TenantID: "team"}); err != nil {
		t.Fatalf("read-only inspection blocked: %v", err)
	}
	closed := false
	tracked := httptest.NewRequest(http.MethodPost, "/v2/tenants/team/event-log", nil)
	tracked.Body = recoveryTrackedBody{Reader: strings.NewReader(`{"message":"safe"}`), closed: &closed}
	if err := checkRecoveryRequest(database, tracked, recoveryguard.Subject{TenantID: "team"}); err != nil {
		t.Fatal(err)
	}
	if err := tracked.Body.Close(); err != nil || !closed {
		t.Fatal("replayed request body lost its original Close")
	}
}

type recoveryTrackedBody struct {
	io.Reader
	closed *bool
}

func (b recoveryTrackedBody) Close() error { *b.closed = true; return nil }
