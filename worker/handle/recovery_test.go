package handle

import (
	"errors"
	"path/filepath"
	"testing"

	"github.com/goodrain/rainbond/db"
	dbmodel "github.com/goodrain/rainbond/db/model"
	"github.com/goodrain/rainbond/pkg/recoveryguard"
	"github.com/goodrain/rainbond/worker/discover/model"
	"github.com/jinzhu/gorm"
	_ "github.com/jinzhu/gorm/dialects/sqlite"
)

type recoveryTaskManager struct {
	db.Manager
	database *gorm.DB
}

func (m recoveryTaskManager) DB() *gorm.DB { return m.database }

// capability_id: rainbond.recovery.worker-live-admission
func TestQueuedRecoveryWorkResolvesCurrentParentsBeforeConsumption(t *testing.T) {
	database, err := gorm.Open("sqlite3", filepath.Join(t.TempDir(), "consume.db"))
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { database.Close() })
	if err := database.AutoMigrate(&dbmodel.RecoveryObject{}, &dbmodel.TenantServices{}, &dbmodel.Tenants{}).Error; err != nil {
		t.Fatal(err)
	}
	if err := database.Create(&dbmodel.TenantServices{TenantID: "team", AppID: "app", ServiceID: "component"}).Error; err != nil {
		t.Fatal(err)
	}
	marker := dbmodel.RecoveryObject{ObjectType: "application", ObjectID: "app", TenantID: "team", ScopeID: "scope", JobID: "job", State: "importing"}
	if err := database.Create(&marker).Error; err != nil {
		t.Fatal(err)
	}
	m := &Manager{dbmanager: recoveryTaskManager{database: database}}
	if err := database.Create(&dbmodel.Tenants{UUID: "team", Name: "team", Namespace: "team-ns"}).Error; err != nil {
		t.Fatal(err)
	}
	if !errors.Is(m.checkRecoveryResource("team-ns"), recoveryguard.ErrMutationBlocked) {
		t.Fatal("raw manifest deletion bypassed namespace admission")
	}
	for _, task := range []*model.Task{
		{Type: "start", Body: model.StartTaskBody{TenantID: "team", ServiceID: "component"}},
		{Type: "rolling_upgrade", Body: model.RollingUpgradeTaskBody{TenantID: "team", ServiceID: "component"}},
		{Type: "apply_rule", Body: &model.ApplyRuleTaskBody{ServiceID: "component"}},
	} {
		if !errors.Is(m.checkRecoveryTask(task), recoveryguard.ErrDeploymentBlocked) {
			t.Fatalf("%s bypassed importing parent", task.Type)
		}
	}
	if !errors.Is(m.checkRecoveryTask(&model.Task{Type: "delete_tenant", Body: &model.DeleteTenantTaskBody{TenantID: "team"}}), recoveryguard.ErrMutationBlocked) {
		t.Fatal("tenant cleanup deleted an importing child")
	}
	if err := database.Model(&marker).Updates(map[string]interface{}{"state": "released", "deployment_ready": true}).Error; err != nil {
		t.Fatal(err)
	}
	if err := m.checkRecoveryTask(&model.Task{Type: "start", Body: model.StartTaskBody{TenantID: "team", ServiceID: "component"}}); err != nil {
		t.Fatalf("released queued work blocked: %v", err)
	}
	if err := database.Model(&marker).Update("scope_id", " \t").Error; err != nil {
		t.Fatal(err)
	}
	if !errors.Is(m.checkRecoveryResource(""), recoveryguard.ErrAdmissionState) {
		t.Fatal("cluster-scoped deletion accepted a released marker without ownership")
	}
}
