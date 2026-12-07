package controller

import (
	"context"
	"errors"
	"path/filepath"
	"testing"

	"github.com/goodrain/rainbond/db"
	dbmodel "github.com/goodrain/rainbond/db/model"
	"github.com/goodrain/rainbond/pkg/recoveryguard"
	v1 "github.com/goodrain/rainbond/worker/appm/types/v1"
	"github.com/jinzhu/gorm"
	_ "github.com/jinzhu/gorm/dialects/sqlite"
	corev1 "k8s.io/api/core/v1"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	kubefake "k8s.io/client-go/kubernetes/fake"
)

// prepareRecoveryAuthority gives controller unit tests an empty, readable
// admission authority. Production code always fails closed without that DB.
func prepareRecoveryAuthority(t *testing.T) *gorm.DB {
	t.Helper()
	database, err := gorm.Open("sqlite3", filepath.Join(t.TempDir(), "worker-admission.db"))
	if err != nil {
		t.Fatal(err)
	}
	database.LogMode(false)
	if err := database.AutoMigrate(&dbmodel.RecoveryObject{}, &dbmodel.TenantServices{}, &dbmodel.Tenants{}, &dbmodel.ComponentK8sAttributes{}).Error; err != nil {
		t.Fatal(err)
	}
	if err := database.Create(&dbmodel.Tenants{UUID: "tenant", Name: "vm-team", Namespace: "rbd-test"}).Error; err != nil {
		t.Fatal(err)
	}
	if err := database.Create(&dbmodel.TenantServices{TenantID: "tenant", ServiceID: "vm-service", ExtendMethod: "vm"}).Error; err != nil {
		t.Fatal(err)
	}
	previous := db.GetManager()
	db.SetTestManager(restoreGuardDB{database: database})
	t.Cleanup(func() { db.SetTestManager(previous); database.Close() })
	return database
}

// capability_id: rainbond.recovery.worker-live-admission
func TestRecoveryStartRechecksPersistedAdmissionBeforeKubernetesSideEffects(t *testing.T) {
	database := prepareRecoveryAuthority(t)
	if err := database.Create(&dbmodel.TenantServices{TenantID: "team", AppID: "app", ServiceID: "component"}).Error; err != nil {
		t.Fatal(err)
	}
	client := kubefake.NewSimpleClientset(&corev1.Namespace{ObjectMeta: metav1.ObjectMeta{Name: "team"}})
	app := v1.AppService{AppServiceBase: v1.AppServiceBase{TenantID: "team", AppID: "app", ServiceID: "component"}}
	app.SetTenant(&corev1.Namespace{ObjectMeta: metav1.ObjectMeta{Name: "team"}})
	worker := &startController{manager: &Manager{client: client, store: &vmFailureTestStore{}}, ctx: context.Background()}
	marker := dbmodel.RecoveryObject{ObjectType: "application", ObjectID: "app", TenantID: "team", ScopeID: "scope", JobID: "job", State: "importing"}
	if err := database.Create(&marker).Error; err != nil {
		t.Fatal(err)
	}
	if !errors.Is(worker.startOne(app), recoveryguard.ErrDeploymentBlocked) {
		t.Fatal("queued start bypassed the current importing parent")
	}
	if len(client.Actions()) != 0 {
		t.Fatal("worker touched Kubernetes before recovery admission")
	}
	if err := database.Model(&marker).Updates(map[string]interface{}{"state": "released", "deployment_ready": true}).Error; err != nil {
		t.Fatal(err)
	}
	if err := worker.startOne(app); err != nil {
		t.Fatalf("released, ready app blocked: %v", err)
	}
}
