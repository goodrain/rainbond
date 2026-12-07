package recoveryguard

import (
	"errors"
	"path/filepath"
	"testing"

	dbmodel "github.com/goodrain/rainbond/db/model"
	"github.com/jinzhu/gorm"
	_ "github.com/jinzhu/gorm/dialects/sqlite"
)

type admissionFixtureObject struct {
	ID              uint `gorm:"primary_key"`
	ObjectType      string
	ObjectID        string
	TenantID        string
	ScopeID         string
	JobID           string
	State           string
	DeploymentReady bool
}

func (admissionFixtureObject) TableName() string { return "rbd_recovery_objects" }

func admissionDatabase(t *testing.T) *gorm.DB {
	t.Helper()
	database, err := gorm.Open("sqlite3", filepath.Join(t.TempDir(), "admission.db"))
	if err != nil {
		t.Fatal(err)
	}
	database.LogMode(false)
	t.Cleanup(func() { database.Close() })
	if err := database.AutoMigrate(&admissionFixtureObject{}, &dbmodel.TenantServices{}).Error; err != nil {
		t.Fatal(err)
	}
	return database
}

// capability_id: rainbond.recovery.scoped-admission
func TestAdmissionBlocksImportingObjectsAndInheritedScopes(t *testing.T) {
	for _, kind := range []string{"tenant", "application", "service"} {
		t.Run(kind, func(t *testing.T) {
			database := admissionDatabase(t)
			subject := Subject{TenantID: "team", ApplicationID: "app", ServiceID: "component"}
			id := map[string]string{"tenant": "team", "application": "app", "service": "component"}[kind]
			if err := database.Create(&admissionFixtureObject{ObjectType: kind, ObjectID: id, TenantID: "team", ScopeID: "scope", JobID: "job", State: "importing"}).Error; err != nil {
				t.Fatal(err)
			}
			if !errors.Is(CheckMutation(database, subject), ErrMutationBlocked) {
				t.Fatal("importing object allowed ordinary mutation")
			}
			if !errors.Is(CheckDeployment(database, subject), ErrDeploymentBlocked) {
				t.Fatal("importing scope allowed deployment")
			}
			if !errors.Is(CheckTenantMutation(database, "team"), ErrMutationBlocked) {
				t.Fatal("namespace-wide cleanup ignored an importing descendant")
			}
			if err := CheckDeployment(database, Subject{TenantID: "other", ApplicationID: "other-app", ServiceID: "other-component"}); err != nil {
				t.Fatalf("unrelated target was blocked: %v", err)
			}
		})
	}
}

// capability_id: rainbond.recovery.scoped-admission
func TestAdmissionDistinguishesReleasedMetadataFromDeploymentReadiness(t *testing.T) {
	database := admissionDatabase(t)
	subject := Subject{TenantID: "team", ServiceID: "component"}
	if err := CheckDeployment(database, subject); err != nil {
		t.Fatalf("ordinary unmarked object: %v", err)
	}
	marker := admissionFixtureObject{ObjectType: "service", ObjectID: "component", TenantID: "team", ScopeID: "scope", JobID: "job", State: "released"}
	if err := database.Create(&marker).Error; err != nil {
		t.Fatal(err)
	}
	if err := CheckMutation(database, subject); err != nil {
		t.Fatalf("released metadata cannot be configured: %v", err)
	}
	if err := CheckTenantMutation(database, "team"); err != nil {
		t.Fatalf("released child blocked ordinary tenant cleanup: %v", err)
	}
	if !errors.Is(CheckDeployment(database, subject), ErrDeploymentBlocked) {
		t.Fatal("released but unresolved dependencies allowed deployment")
	}
	if err := database.Model(&marker).Update("deployment_ready", true).Error; err != nil {
		t.Fatal(err)
	}
	if err := CheckDeployment(database, subject); err != nil {
		t.Fatalf("ready released object blocked: %v", err)
	}
}

// capability_id: rainbond.recovery.scoped-admission
func TestAdmissionFailsClosedForUnknownStateOwnershipAndDatabaseErrors(t *testing.T) {
	for _, mode := range []string{"unknown-state", "wrong-tenant", "database-unavailable", "empty-scope", "blank-scope", "empty-job", "blank-job"} {
		t.Run(mode, func(t *testing.T) {
			database := admissionDatabase(t)
			marker := admissionFixtureObject{ObjectType: "service", ObjectID: "component", TenantID: "team", ScopeID: "scope", JobID: "job", State: "released", DeploymentReady: true}
			if mode == "unknown-state" {
				marker.State = "unexpected"
			}
			if mode == "wrong-tenant" {
				marker.TenantID = "another-team"
			}
			switch mode {
			case "empty-scope":
				marker.ScopeID = ""
			case "blank-scope":
				marker.ScopeID = " \t\n"
			case "empty-job":
				marker.JobID = ""
			case "blank-job":
				marker.JobID = " \t\n"
			}
			if err := database.Create(&marker).Error; err != nil {
				t.Fatal(err)
			}
			if mode == "database-unavailable" {
				if err := database.DropTable(&admissionFixtureObject{}).Error; err != nil {
					t.Fatal(err)
				}
			}
			subject := Subject{TenantID: "team", ServiceID: "component"}
			if CheckMutation(database, subject) == nil || CheckDeployment(database, subject) == nil {
				t.Fatal("invalid or unreadable recovery authority failed open")
			}
			if mode != "wrong-tenant" && CheckTenantMutation(database, "team") == nil {
				t.Fatal("namespace-wide cleanup ignored invalid authority")
			}
		})
	}
	if CheckMutation(nil, Subject{TenantID: "team"}) == nil {
		t.Fatal("missing database failed open")
	}
	if CheckTenantMutation(nil, "team") == nil {
		t.Fatal("missing namespace authority failed open")
	}
	database := admissionDatabase(t)
	if CheckMutation(database, Subject{}) == nil || CheckMutation(database, Subject{TenantID: " "}) == nil || CheckTenantMutation(database, "") == nil {
		t.Fatal("empty object identities failed open")
	}
}

// capability_id: rainbond.recovery.scoped-admission
func TestServiceAdmissionReadsCurrentParentScopeOnEveryCall(t *testing.T) {
	database := admissionDatabase(t)
	if CheckServiceDeployment(database, "missing-component") == nil {
		t.Fatal("stale queued deployment accepted a missing service")
	}
	if err := CheckServiceMutation(database, "missing-component"); err != nil {
		t.Fatalf("ordinary deleted-component cleanup blocked: %v", err)
	}
	service := dbmodel.TenantServices{TenantID: "team", ServiceID: "component", AppID: "app"}
	if err := database.Create(&service).Error; err != nil {
		t.Fatal(err)
	}
	if err := CheckServiceDeployment(database, "component"); err != nil {
		t.Fatal(err)
	}
	marker := admissionFixtureObject{ObjectType: "application", ObjectID: "app", TenantID: "team", ScopeID: "scope", JobID: "job", State: "importing"}
	if err := database.Create(&marker).Error; err != nil {
		t.Fatal(err)
	}
	if !errors.Is(CheckServiceDeployment(database, "component"), ErrDeploymentBlocked) {
		t.Fatal("queued service used stale parent state")
	}
	if !errors.Is(CheckServiceMutation(database, "component"), ErrMutationBlocked) {
		t.Fatal("parent scope did not block service mutation")
	}
	if err := database.Model(&marker).Updates(map[string]interface{}{"state": "released", "deployment_ready": true}).Error; err != nil {
		t.Fatal(err)
	}
	if err := CheckServiceDeployment(database, "component"); err != nil {
		t.Fatalf("released parent not re-read: %v", err)
	}
	if _, err := ServiceSubject(nil, "component"); err == nil {
		t.Fatal("missing live service database failed open")
	}
	if _, err := ServiceSubject(database, ""); err == nil {
		t.Fatal("empty service identity failed open")
	}
	if err := database.DropTable(&dbmodel.TenantServices{}).Error; err != nil {
		t.Fatal(err)
	}
	if CheckServiceMutation(database, "component") == nil {
		t.Fatal("failed parent read was accepted")
	}
}
