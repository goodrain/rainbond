package mysql

import (
	"errors"
	"fmt"
	"path/filepath"
	"reflect"
	"testing"

	mysqldriver "github.com/go-sql-driver/mysql"
	"github.com/goodrain/rainbond/db/model"
	"github.com/jinzhu/gorm"
	"github.com/lib/pq"
	"github.com/mattn/go-sqlite3"
)

// Both connections use a real composite unique index. The callback schedules
// the other connection's insert after First reports missing and before Create.
func TestCNBCatalogConcurrentInsertPreservesWinnerPolicyAndContinues(t *testing.T) {
	for _, winnerDefault := range []bool{false, true} {
		t.Run(map[bool]string{false: "disabled default", true: "administrator default"}[winnerDefault], func(t *testing.T) {
			path := filepath.Join(t.TempDir(), "cnb-race.db")
			db, err := gorm.Open("sqlite3", path)
			if err != nil {
				t.Fatal(err)
			}
			defer db.Close()
			db.LogMode(false)
			if err := db.AutoMigrate(&model.EnterpriseLanguageVersion{}).Error; err != nil {
				t.Fatal(err)
			}
			if err := db.Model(&model.EnterpriseLanguageVersion{}).AddUniqueIndex("test_cnb_version_unique", "lang", "version", "build_strategy").Error; err != nil {
				t.Fatal(err)
			}
			other, err := gorm.Open("sqlite3", path)
			if err != nil {
				t.Fatal(err)
			}
			defer other.Close()
			other.LogMode(false)
			retired := &model.EnterpriseLanguageVersion{Lang: "golang", Version: "1.25", BuildStrategy: "cnb", System: true, Show: true, IsAllowed: true, FirstChoice: true}
			if err := db.Create(retired).Error; err != nil {
				t.Fatal(err)
			}
			seeds := []*model.EnterpriseLanguageVersion{
				{Lang: "golang", Version: "1.26", BuildStrategy: "cnb", System: true, Show: true, IsAllowed: true, FirstChoice: !winnerDefault},
				{Lang: "golang", Version: "1.27", BuildStrategy: "cnb", System: true, Show: true, IsAllowed: true, FirstChoice: winnerDefault},
			}
			injected := false
			db.Callback().Create().Before("gorm:begin_transaction").Register("test:other-instance-insert", func(scope *gorm.Scope) {
				row, ok := scope.Value.(*model.EnterpriseLanguageVersion)
				if !ok || row.Version != "1.26" || injected {
					return
				}
				injected = true
				winner := *row
				winner.ID = 0
				winner.IsAllowed = winnerDefault
				winner.Show = winnerDefault
				winner.FirstChoice = winnerDefault
				if err := other.Create(&winner).Error; err != nil {
					t.Fatal(err)
				}
			})
			if err := syncCNBLanguageVersions(db, seeds); err != nil {
				t.Fatalf("same-row insert race must continue: %v", err)
			}
			if !injected {
				t.Fatal("race was not injected")
			}
			var rows []model.EnterpriseLanguageVersion
			if err := db.Order("version").Find(&rows).Error; err != nil {
				t.Fatal(err)
			}
			if len(rows) != 3 {
				t.Fatalf("later catalog row was skipped or duplicate inserted: %+v", rows)
			}
			if !rows[0].Show || !rows[0].IsAllowed || rows[0].FirstChoice {
				t.Fatalf("retirement was skipped: %+v", rows[0])
			}
			if rows[1].IsAllowed != winnerDefault || rows[1].Show != winnerDefault || rows[1].FirstChoice != winnerDefault {
				t.Fatalf("winner administrator policy overwritten: %+v", rows[1])
			}
			if rows[2].FirstChoice {
				t.Fatalf("new seed introduced a second administrator default: %+v", rows[2])
			}
			for i := 0; i < 2; i++ {
				if err := syncCNBLanguageVersions(db, seeds); err != nil {
					t.Fatal(err)
				}
			}
			var rerun []model.EnterpriseLanguageVersion
			if err := db.Order("version").Find(&rerun).Error; err != nil {
				t.Fatal(err)
			}
			if !reflect.DeepEqual(rows, rerun) {
				t.Fatalf("rerun changed policy: before=%+v after=%+v", rows, rerun)
			}
		})
	}
}

func TestCNBCatalogCreateFailureDoesNotMasqueradeAsInsertRace(t *testing.T) {
	for _, insertMatchingRow := range []bool{false, true} {
		t.Run(map[bool]string{false: "no winner", true: "matching row exists"}[insertMatchingRow], func(t *testing.T) {
			db := newLongVersionPatchTestDB(t)
			defer db.Close()
			failure := errors.New("database connection unavailable")
			injected := false
			db.Callback().Create().Before("gorm:begin_transaction").Register("test:create-failure", func(scope *gorm.Scope) {
				if injected {
					return
				}
				injected = true
				if insertMatchingRow {
					if err := db.Exec("INSERT INTO enterprise_language_version (lang,version,build_strategy,is_show,is_allowed,first_choice) VALUES (?,?,?,?,?,?)", "golang", "1.26", "cnb", false, false, false).Error; err != nil {
						t.Fatal(err)
					}
				}
				scope.Err(failure)
			})
			seeds := []*model.EnterpriseLanguageVersion{{Lang: "golang", Version: "1.26", BuildStrategy: "cnb", Show: true, IsAllowed: true, FirstChoice: true}, {Lang: "golang", Version: "1.27", BuildStrategy: "cnb"}}
			if err := syncCNBLanguageVersions(db, seeds); !errors.Is(err, failure) {
				t.Fatalf("real create failure was hidden: %v", err)
			}
			var count int
			if err := db.Model(&model.EnterpriseLanguageVersion{}).Where("version = ?", "1.27").Count(&count).Error; err != nil {
				t.Fatal(err)
			}
			if count != 0 {
				t.Fatal("database failure must stop later catalog writes")
			}
		})
	}
}

func TestCNBCatalogDuplicateWithoutMatchingCompositeKeyFails(t *testing.T) {
	db := newLongVersionPatchTestDB(t)
	defer db.Close()
	duplicate := &mysqldriver.MySQLError{Number: 1062, Message: "duplicate key on another constraint"}
	db.Callback().Create().Before("gorm:begin_transaction").Register("test:unrelated-duplicate", func(scope *gorm.Scope) { scope.Err(duplicate) })
	seeds := []*model.EnterpriseLanguageVersion{{Lang: "golang", Version: "1.26", BuildStrategy: "cnb"}}
	if err := syncCNBLanguageVersions(db, seeds); !errors.Is(err, duplicate) {
		t.Fatalf("duplicate without the exact composite row must fail: %v", err)
	}
}

func TestCNBCatalogInterruptedDefaultRetirementRecoversIdempotently(t *testing.T) {
	db := newLongVersionPatchTestDB(t)
	defer db.Close()
	retired := &model.EnterpriseLanguageVersion{Lang: "golang", Version: "1.25", BuildStrategy: "cnb", System: true, Show: true, IsAllowed: true, FirstChoice: true}
	current := &model.EnterpriseLanguageVersion{Lang: "golang", Version: "1.26", BuildStrategy: "cnb", System: true, Show: true, IsAllowed: true}
	for _, row := range []*model.EnterpriseLanguageVersion{retired, current} {
		if err := db.Create(row).Error; err != nil {
			t.Fatal(err)
		}
	}
	failure := errors.New("retirement write interrupted")
	failRetirement := true
	db.Callback().Update().Before("gorm:update").Register("test:retirement-failure", func(scope *gorm.Scope) {
		row, ok := scope.Value.(*model.EnterpriseLanguageVersion)
		if ok && row.ID == retired.ID && failRetirement {
			scope.Err(failure)
		}
	})
	seeds := []*model.EnterpriseLanguageVersion{{Lang: "golang", Version: "1.26", BuildStrategy: "cnb", System: true, Show: true, IsAllowed: true, FirstChoice: true}}
	if err := syncCNBLanguageVersions(db, seeds); !errors.Is(err, failure) {
		t.Fatalf("interrupted cleanup must report failure: %v", err)
	}
	var during []model.EnterpriseLanguageVersion
	if err := db.Order("version").Find(&during).Error; err != nil {
		t.Fatal(err)
	}
	// The old default is outside the active inventory; Region marks it
	// unavailable and Console excludes it even before retirement is retried.
	if len(during) != 2 || !during[0].FirstChoice || !during[1].FirstChoice {
		t.Fatalf("fixture did not interrupt between promotion and retirement: %+v", during)
	}
	failRetirement = false
	if err := syncCNBLanguageVersions(db, seeds); err != nil {
		t.Fatal(err)
	}
	var after []model.EnterpriseLanguageVersion
	if err := db.Order("version").Find(&after).Error; err != nil {
		t.Fatal(err)
	}
	if after[0].FirstChoice || !after[0].IsAllowed || !after[0].Show || !after[1].FirstChoice || !after[1].IsAllowed || !after[1].Show {
		t.Fatalf("retry did not complete safe default switch: %+v", after)
	}
	if err := syncCNBLanguageVersions(db, seeds); err != nil {
		t.Fatal(err)
	}
	var rerun []model.EnterpriseLanguageVersion
	if err := db.Order("version").Find(&rerun).Error; err != nil {
		t.Fatal(err)
	}
	if !reflect.DeepEqual(after, rerun) {
		t.Fatalf("completed default switch is not idempotent: %+v -> %+v", after, rerun)
	}
}

func TestCNBCatalogOnlyUniqueViolationsPermitReload(t *testing.T) {
	cases := []struct {
		name string
		err  error
		want bool
	}{
		{"nil", nil, false},
		{"arbitrary duplicate text", errors.New("duplicate key"), false},
		{"mysql unique", &mysqldriver.MySQLError{Number: 1062}, true},
		{"wrapped mysql unique", fmt.Errorf("insert: %w", &mysqldriver.MySQLError{Number: 1062}), true},
		{"mysql not-null", &mysqldriver.MySQLError{Number: 1048}, false},
		{"postgres unique", &pq.Error{Code: "23505"}, true},
		{"postgres serialization failure", &pq.Error{Code: "40001"}, false},
		{"sqlite unique", sqlite3.Error{Code: sqlite3.ErrConstraint, ExtendedCode: sqlite3.ErrConstraintUnique}, true},
		{"sqlite not-null", sqlite3.Error{Code: sqlite3.ErrConstraint, ExtendedCode: sqlite3.ErrConstraintNotNull}, false},
		{"duplicate plus rollback failure", gorm.Errors{&mysqldriver.MySQLError{Number: 1062}, errors.New("rollback failed")}, false},
	}
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			if got := isCNBCatalogUniqueConflict(tc.err); got != tc.want {
				t.Fatalf("can reload=%v, want %v for %v", got, tc.want, tc.err)
			}
		})
	}
}

func TestCNBCatalogDuplicateReloadDatabaseFailureIsReported(t *testing.T) {
	db := newLongVersionPatchTestDB(t)
	defer db.Close()
	duplicate := &mysqldriver.MySQLError{Number: 1062, Message: "composite key conflict"}
	reloadFailure := errors.New("database unavailable during reload")
	attempted := false
	db.Callback().Create().Before("gorm:begin_transaction").Register("test:duplicate-create", func(scope *gorm.Scope) { attempted = true; scope.Err(duplicate) })
	db.Callback().Query().Before("gorm:query").Register("test:reload-failure", func(scope *gorm.Scope) {
		if attempted {
			scope.Err(reloadFailure)
		}
	})
	seeds := []*model.EnterpriseLanguageVersion{{Lang: "golang", Version: "1.26", BuildStrategy: "cnb"}}
	err := syncCNBLanguageVersions(db, seeds)
	if !errors.Is(err, duplicate) || !errors.Is(err, reloadFailure) {
		t.Fatalf("duplicate and re-read failures must both remain inspectable: %v", err)
	}
}
