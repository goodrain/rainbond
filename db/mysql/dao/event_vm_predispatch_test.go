package dao

import (
	"errors"
	"path/filepath"
	"testing"
	"time"

	"github.com/goodrain/rainbond/db/model"
	"github.com/jinzhu/gorm"
	_ "github.com/jinzhu/gorm/dialects/sqlite"
)

func vmPredispatchEventFixture(t *testing.T) (*gorm.DB, *EventDaoImpl, model.VersionInfo, model.ServiceEvent) {
	t.Helper()
	database, err := gorm.Open("sqlite3", filepath.Join(t.TempDir(), "events.db"))
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { database.Close() })
	database.LogMode(false)
	if err := database.AutoMigrate(&model.ServiceEvent{}, &model.VersionInfo{}).Error; err != nil {
		t.Fatal(err)
	}
	version := model.VersionInfo{EventID: "new-event", ServiceID: "task-vm", BuildVersion: "new-version", Kind: "build_from_vm"}
	current := model.ServiceEvent{EventID: version.EventID, ServiceID: version.ServiceID, Target: "service",
		TargetID: version.ServiceID, OptType: "build-service", SynType: model.ASYNEVENTTYPE}
	if err := database.Create(&version).Error; err != nil {
		t.Fatal(err)
	}
	if err := database.Create(&current).Error; err != nil {
		t.Fatal(err)
	}
	return database, &EventDaoImpl{DB: database}, version, current
}

// capability_id: rainbond.vm-build.durable-predispatch-event
func TestFinalizeVMPredispatchEventPersistsOnlyExactAttempt(t *testing.T) {
	database, events, version, current := vmPredispatchEventFixture(t)
	historical := current
	historical.ID, historical.EventID, historical.Status = 0, "historical-e140", "checking"
	if err := database.Create(&historical).Error; err != nil {
		t.Fatal(err)
	}
	ended := time.Date(2026, 12, 2, 4, 0, 0, 0, time.UTC)
	message := "VM build request failed before dispatch"
	if err := events.FinalizeVMPredispatchFailure(version, message, ended); err != nil {
		t.Fatal(err)
	}
	var stored model.ServiceEvent
	if err := database.Where("ID = ?", current.ID).Take(&stored).Error; err != nil {
		t.Fatal(err)
	}
	if stored.Status != "failure" || stored.FinalStatus != "complete" || stored.EndTime != ended.Format(time.RFC3339) || stored.Message != message {
		t.Fatalf("event not durably finalized: %#v", stored)
	}
	if err := events.FinalizeVMPredispatchFailure(version, message, ended.Add(time.Hour)); err != nil {
		t.Fatal("identical terminal result should be idempotent", err)
	}
	var again, old model.ServiceEvent
	database.Where("ID = ?", current.ID).Take(&again)
	database.Where("ID = ?", historical.ID).Take(&old)
	if again.EndTime != stored.EndTime || old.Status != "checking" || old.FinalStatus != "" {
		t.Fatal("retry rewrote terminal time or historical event")
	}
}

func TestFinalizeVMPredispatchEventRejectsChangedIdentityAndTerminalRows(t *testing.T) {
	for _, mutation := range []string{"version-id", "version-event", "version-service", "version-number", "version-kind",
		"event-service", "event-target", "event-operation", "event-sync", "already-success", "duplicate-event", "deleted-event", "deleted-version"} {
		t.Run(mutation, func(t *testing.T) {
			database, events, version, current := vmPredispatchEventFixture(t)
			switch mutation {
			case "version-id":
				version.ID++
			case "version-event":
				version.EventID = "foreign-event"
			case "version-service":
				version.ServiceID = "foreign-service"
			case "version-number":
				version.BuildVersion = "foreign-version"
			case "version-kind":
				version.Kind = "build_from_image"
			case "event-service":
				database.Model(&current).UpdateColumn("service_id", "foreign-service")
			case "event-target":
				database.Model(&current).UpdateColumn("target_id", "foreign-service")
			case "event-operation":
				database.Model(&current).UpdateColumn("opt_type", "upgrade")
			case "event-sync":
				database.Model(&current).UpdateColumn("syn_type", model.SYNEVENTTYPE)
			case "already-success":
				database.Model(&current).Updates(map[string]interface{}{"status": "success", "final_status": "complete"})
			case "duplicate-event":
				other := current
				other.ID = 0
				if err := database.Create(&other).Error; err != nil {
					t.Fatal(err)
				}
			case "deleted-event":
				database.Delete(&current)
			case "deleted-version":
				database.Delete(&version)
			}
			var before []model.ServiceEvent
			database.Order("ID").Find(&before)
			if err := events.FinalizeVMPredispatchFailure(version, "safe failure", time.Now()); err == nil {
				t.Fatal("changed or terminal attempt was finalized")
			}
			var after []model.ServiceEvent
			database.Order("ID").Find(&after)
			if len(after) != len(before) {
				t.Fatal("deleted event was recreated")
			}
			for i := range before {
				if after[i] != before[i] {
					t.Fatal("foreign/terminal event changed")
				}
			}
		})
	}
}

func TestFinalizeVMPredispatchEventReturnsDatabaseFailure(t *testing.T) {
	database, events, version, current := vmPredispatchEventFixture(t)
	cause := errors.New("event database unavailable")
	database.Callback().Update().Before("gorm:update").Register("event-update-failure", func(scope *gorm.Scope) {
		if scope.TableName() == current.TableName() {
			scope.Err(cause)
		}
	})
	if err := events.FinalizeVMPredispatchFailure(version, "safe failure", time.Now()); !errors.Is(err, cause) {
		t.Fatalf("lost event write error: %v", err)
	}
}
