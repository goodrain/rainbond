package mysql

import (
	"context"
	"errors"
	"path/filepath"
	"regexp"
	"strings"
	"testing"

	"github.com/goodrain/rainbond/util/cnbruntime"

	"github.com/DATA-DOG/go-sqlmock"

	"github.com/goodrain/rainbond/db/config"
	"github.com/goodrain/rainbond/db/model"
	"github.com/goodrain/rainbond/util/constants"
	"github.com/jinzhu/gorm"
)

// capability_id: rainbond.database.required-language-migration
func TestRequiredSchemaFailureIsRetainedUntilManagerRecreated(t *testing.T) {
	database, err := gorm.Open("sqlite3", filepath.Join(t.TempDir(), "required.db"))
	if err != nil {
		t.Fatal(err)
	}
	defer database.Close()
	database.DB().SetMaxOpenConns(1)
	database.Exec("PRAGMA query_only = ON")
	manager := &Manager{db: database, config: config.Config{DBType: "sqlite"}, models: []model.Interface{&model.EnterpriseLanguageVersion{}}}
	if err := manager.CheckTable(); err == nil || !strings.Contains(err.Error(), "enterprise_language_version") {
		t.Fatalf("required table creation must fail: %v", err)
	}
	database.Exec("PRAGMA query_only = OFF")
	if err := manager.CheckTable(); err == nil {
		t.Fatal("same failed manager must not report initialization success")
	}
	retry := &Manager{db: database, config: config.Config{DBType: "sqlite"}, models: manager.models}
	if err := retry.CheckTable(); err != nil {
		t.Fatalf("new initialization after recovery: %v", err)
	}
}

// capability_id: rainbond.database.required-language-migration
func TestRequiredLegacyLanguageMigrationIsReentrant(t *testing.T) {
	// Kubernetes source registration precedes post-start catalog synchronization.
	restore := cnbruntime.SetSnapshotSource(func(context.Context) (*cnbruntime.Snapshot, error) { return nil, nil }, nil)
	defer restore()
	database, err := gorm.Open("sqlite3", filepath.Join(t.TempDir(), "legacy.db"))
	if err != nil {
		t.Fatal(err)
	}
	defer database.Close()
	// Representative pre-build_strategy layout, without the composite unique index.
	if err := database.Exec(`CREATE TABLE enterprise_language_version (ID integer PRIMARY KEY, lang varchar(255), version varchar(255), first_choice bool, file_name varchar(255), system bool, is_show bool)`).Error; err != nil {
		t.Fatal(err)
	}
	for i := 0; i < 2; i++ {
		if err := database.Exec("INSERT INTO enterprise_language_version (lang,version,first_choice,file_name,system,is_show) VALUES (?,?,?,?,?,?)", "python", "python-legacy", true, "legacy.tar.gz", true, true).Error; err != nil {
			t.Fatal(err)
		}
	}
	for i := 0; i < 2; i++ {
		manager := &Manager{db: database, config: config.Config{DBType: "sqlite"}, models: []model.Interface{&model.EnterpriseLanguageVersion{}}}
		if err := manager.CheckTable(); err != nil {
			t.Fatal(err)
		}
		var rows []model.EnterpriseLanguageVersion
		if err := database.Where("version = ?", "python-legacy").Find(&rows).Error; err != nil {
			t.Fatal(err)
		}
		if len(rows) != 1 || rows[0].BuildStrategy != "slug" || !rows[0].FirstChoice || !rows[0].IsAllowed || rows[0].FileName != "legacy.tar.gz" {
			t.Fatalf("legacy data not preserved: %+v", rows)
		}
		current := constants.DefaultCNBVersion("golang")
		if i == 0 {
			if err := database.Model(&model.EnterpriseLanguageVersion{}).Where("lang = ? AND version = ? AND build_strategy = ?", "golang", current, "cnb").Updates(map[string]interface{}{"is_allowed": false, "is_show": false, "first_choice": false}).Error; err != nil {
				t.Fatal(err)
			}
		} else {
			var row model.EnterpriseLanguageVersion
			if err := database.Where("lang = ? AND version = ? AND build_strategy = ?", "golang", current, "cnb").First(&row).Error; err != nil {
				t.Fatal(err)
			}
			if row.IsAllowed || row.Show || row.FirstChoice {
				t.Fatalf("administrator policy overwritten: %+v", row)
			}
		}
	}
	if err := database.Create(&model.EnterpriseLanguageVersion{Lang: "python", Version: "python-legacy", BuildStrategy: "slug"}).Error; err == nil {
		t.Fatal("required unique index must reject duplicate language")
	}
}

// capability_id: rainbond.database.required-language-migration
func TestRequiredLanguageBackfillFailureStopsInitialization(t *testing.T) {
	database := newLongVersionPatchTestDB(t)
	defer database.Close()
	if err := database.Create(&model.EnterpriseLanguageVersion{Lang: "python", Version: "old"}).Error; err != nil {
		t.Fatal(err)
	}
	if err := database.Exec(`CREATE TRIGGER reject_backfill BEFORE UPDATE ON enterprise_language_version BEGIN SELECT RAISE(FAIL, 'injected required migration failure'); END`).Error; err != nil {
		t.Fatal(err)
	}
	manager := &Manager{db: database, config: config.Config{DBType: "sqlite"}, models: []model.Interface{&model.EnterpriseLanguageVersion{}}}
	if err := manager.CheckTable(); err == nil || !strings.Contains(err.Error(), "backfill") {
		t.Fatalf("backfill failure was hidden: %v", err)
	}
	var count int
	database.Model(&model.EnterpriseLanguageVersion{}).Count(&count)
	if count != 1 {
		t.Fatalf("seeding continued after failed migration: %d rows", count)
	}
	database.Exec("DROP TRIGGER reject_backfill")
	retry := &Manager{db: database, config: config.Config{DBType: "sqlite"}, models: manager.models}
	if err := retry.CheckTable(); err != nil {
		t.Fatalf("recovered migration: %v", err)
	}
}

// capability_id: rainbond.database.required-language-migration
func TestRequiredLanguageDeduplicationAndSeedingFailuresStopInitialization(t *testing.T) {
	for _, stage := range []string{"deduplicate", "initialize"} {
		t.Run(stage, func(t *testing.T) {
			database := newLongVersionPatchTestDB(t)
			defer database.Close()
			if stage == "deduplicate" {
				for i := 0; i < 2; i++ {
					if err := database.Create(&model.EnterpriseLanguageVersion{Lang: "test", Version: "legacy", BuildStrategy: "slug"}).Error; err != nil {
						t.Fatal(err)
					}
				}
				if err := database.Exec(`CREATE TRIGGER reject_dedup BEFORE DELETE ON enterprise_language_version BEGIN SELECT RAISE(FAIL, 'injected dedup failure'); END`).Error; err != nil {
					t.Fatal(err)
				}
			} else {
				if err := database.Exec(`CREATE TRIGGER reject_seed BEFORE INSERT ON enterprise_language_version BEGIN SELECT RAISE(FAIL, 'injected seed failure'); END`).Error; err != nil {
					t.Fatal(err)
				}
			}
			manager := &Manager{db: database, config: config.Config{DBType: "sqlite"}, models: []model.Interface{&model.EnterpriseLanguageVersion{}}}
			if err := manager.CheckTable(); err == nil || !strings.Contains(err.Error(), stage) {
				t.Fatalf("%s failure hidden: %v", stage, err)
			}
		})
	}
}

// capability_id: rainbond.database.required-language-migration
func TestRequiredMySQLLanguageColumnDDLFailureIsReturned(t *testing.T) {
	database, mock := newMySQLDialectPatchTestDBWithMock(t)
	mock.MatchExpectationsInOrder(false)
	mock.ExpectQuery(regexp.QuoteMeta("SELECT DATABASE()")).WillReturnRows(sqlmock.NewRows([]string{"database"}).AddRow("region"))
	mock.ExpectQuery(regexp.QuoteMeta("SHOW TABLES FROM `region` WHERE `Tables_in_region` = ?")).WithArgs("enterprise_language_version").WillReturnRows(sqlmock.NewRows([]string{"table"}).AddRow("enterprise_language_version"))
	for _, field := range database.NewScope(&model.EnterpriseLanguageVersion{}).GetStructFields() {
		if !field.IsNormal {
			continue
		}
		mock.ExpectQuery(regexp.QuoteMeta("SELECT DATABASE()")).WillReturnRows(sqlmock.NewRows([]string{"database"}).AddRow("region"))
		rows := sqlmock.NewRows([]string{"Field"})
		if field.DBName != "build_strategy" {
			rows.AddRow(field.DBName)
		}
		mock.ExpectQuery(regexp.QuoteMeta("SHOW COLUMNS FROM `enterprise_language_version` FROM `region` WHERE Field = ?")).WithArgs(field.DBName).WillReturnRows(rows)
	}
	injected := errors.New("injected DDL permission denied")
	mock.ExpectExec(regexp.QuoteMeta("ALTER TABLE `enterprise_language_version` ADD `build_strategy` varchar(32);")).WillReturnError(injected)
	manager := &Manager{db: database, config: config.Config{DBType: "mysql"}, models: []model.Interface{&model.EnterpriseLanguageVersion{}}}
	if err := manager.CheckTable(); !errors.Is(err, injected) {
		t.Fatalf("required MySQL DDL failure hidden: %v", err)
	}
	if err := mock.ExpectationsWereMet(); err != nil {
		t.Fatal(err)
	}
}

// capability_id: rainbond.database.required-language-migration
func TestRequiredMySQLUniqueIndexDDLFailureStopsPatch(t *testing.T) {
	database, mock := newMySQLDialectPatchTestDBWithMock(t)
	mock.ExpectBegin()
	mock.ExpectExec("UPDATE `enterprise_language_version`").WillReturnResult(sqlmock.NewResult(0, 0))
	mock.ExpectCommit()
	mock.ExpectQuery("SELECT \\* FROM `enterprise_language_version`").WillReturnRows(sqlmock.NewRows([]string{"ID", "lang", "version", "build_strategy"}))
	mock.ExpectQuery("SELECT GROUP_CONCAT").WillReturnRows(sqlmock.NewRows([]string{"columns"}).AddRow("lang,version"))
	injected := errors.New("injected index DDL failure")
	mock.ExpectExec("alter table enterprise_language_version drop index lang_version_unique").WillReturnError(injected)
	manager := &Manager{db: database, config: config.Config{DBType: "mysql"}}
	if err := manager.patchTable(); !errors.Is(err, injected) {
		t.Fatalf("required MySQL index failure hidden: %v", err)
	}
	if err := mock.ExpectationsWereMet(); err != nil {
		t.Fatal(err)
	}
}
