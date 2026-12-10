package dao

import (
	"errors"
	"fmt"
	"strings"
	"testing"

	"github.com/DATA-DOG/go-sqlmock"
	"github.com/goodrain/rainbond/db/model"
	cleanupguard "github.com/goodrain/rainbond/pkg/cleanup"
	"github.com/jinzhu/gorm"
)

// capability_id: rainbond.cnb.reference-protection
func TestCNBVersionReservationCannotRaceImageDeletion(t *testing.T) {
	for _, role := range []string{"builder", "run"} {
		for _, update := range []bool{false, true} {
			t.Run(fmt.Sprintf("%s/update=%v", role, update), func(t *testing.T) {
				raw, mock, err := sqlmock.New()
				if err != nil {
					t.Fatal(err)
				}
				database, err := gorm.Open("mysql", raw)
				if err != nil {
					t.Fatal(err)
				}
				defer database.Close()
				database.LogMode(false)
				mock.ExpectBegin()
				mock.ExpectExec("UPDATE .*cleanup_storage").WillReturnResult(sqlmock.NewResult(0, 1))
				mock.ExpectQuery("SELECT .*cleanup_storage.*FOR UPDATE$").WillReturnRows(sqlmock.NewRows([]string{"storage_id", "generation", "mode"}).AddRow("hub", "one", "ready"))
				scope := "team/ubuntu-noble-" + role
				mock.ExpectQuery("SELECT .*cleanup_operations.*FOR UPDATE$").WillReturnRows(sqlmock.NewRows([]string{"storage_id", "generation", "kind", "scope", "state"}).AddRow("hub", "one", "delete", scope, "executing"))
				mock.ExpectRollback()
				record := &model.VersionInfo{Model: model.Model{ID: 7}, ServiceID: "service", BuildVersion: "new", ImageName: "registry.example/team/unrelated-output:v1"}
				selected := "registry.example/" + scope + ":0.1.2@sha256:" + strings.Repeat("a", 64)
				if role == "builder" {
					record.CNBBuilderImage = selected
				} else {
					record.CNBRunImage = selected
				}
				if update {
					err = (&VersionInfoDaoImpl{DB: database}).UpdateModel(record)
				} else {
					err = (&VersionInfoDaoImpl{DB: database}).AddModel(record)
				}
				if !errors.Is(err, cleanupguard.ErrCoordinationBusy) {
					t.Fatalf("CNB %s reservation raced admitted image deletion: %v", role, err)
				}
				if err := mock.ExpectationsWereMet(); err != nil {
					t.Fatal(err)
				}
			})
		}
	}
}
