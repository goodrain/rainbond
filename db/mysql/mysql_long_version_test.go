package mysql

import (
	"context"
	"fmt"
	"path/filepath"
	"strings"
	"testing"

	"github.com/goodrain/rainbond/util/cnbruntime"

	"github.com/DATA-DOG/go-sqlmock"
	"github.com/goodrain/rainbond/db/config"
	"github.com/goodrain/rainbond/db/model"
	"github.com/goodrain/rainbond/util/constants"
	"github.com/jinzhu/gorm"
	_ "github.com/jinzhu/gorm/dialects/sqlite"
)

func newLongVersionPatchTestDB(t *testing.T) *gorm.DB {
	t.Helper()

	db, err := gorm.Open("sqlite3", filepath.Join(t.TempDir(), "patch-long-version.db"))
	if err != nil {
		t.Fatalf("open sqlite db: %v", err)
	}
	db.LogMode(false)

	if err := db.AutoMigrate(&model.EnterpriseLanguageVersion{}).Error; err != nil {
		db.Close()
		t.Fatalf("auto migrate enterprise language version: %v", err)
	}

	return db
}

func newMySQLDialectPatchTestDB(t *testing.T) *gorm.DB {
	t.Helper()

	db, _ := newMySQLDialectPatchTestDBWithMock(t)
	return db
}

func newMySQLDialectPatchTestDBWithMock(t *testing.T) (*gorm.DB, sqlmock.Sqlmock) {
	t.Helper()

	sqlDB, mock, err := sqlmock.New()
	if err != nil {
		t.Fatalf("create sqlmock db: %v", err)
	}
	db, err := gorm.Open("mysql", sqlDB)
	if err != nil {
		sqlDB.Close()
		t.Fatalf("open gorm mysql db: %v", err)
	}
	db.LogMode(false)
	t.Cleanup(func() {
		_ = db.Close()
	})
	return db, mock
}

func TestLongVersionSeedDefaultsKeepSlugVersions(t *testing.T) {
	versions := []*model.EnterpriseLanguageVersion{
		{
			Lang:    "golang",
			Version: "go1.23.12",
		},
		{
			Lang:    "python",
			Version: "python-3.6.15",
		},
	}

	applySeedLongVersionDefaults(versions)

	for _, version := range versions {
		if version.BuildStrategy != model.LongVersionBuildStrategySlug {
			t.Fatalf("expected slug build strategy for %s, got %q", version.Version, version.BuildStrategy)
		}
		if !version.IsAllowed {
			t.Fatalf("expected is_allowed=true for %s", version.Version)
		}
	}
	if versions[0].Version != "go1.23.12" {
		t.Fatalf("expected slug seed version to remain unchanged, got %q", versions[0].Version)
	}
	if versions[1].Version != "python-3.6.15" {
		t.Fatalf("expected slug seed version to remain unchanged, got %q", versions[1].Version)
	}
}

// capability_id: rainbond.database.language-seed-isolation
func TestLanguageSeedsInitializeIndependentDatabasesWithoutReusingIDs(t *testing.T) {
	restoreSource := cnbruntime.SetSnapshotSource(func(context.Context) (*cnbruntime.Snapshot, error) { return nil, nil }, nil)
	defer restoreSource()
	for _, initializer := range []struct {
		name       string
		initialize func(*Manager) error
	}{
		{"initial", (*Manager).initLanguageVersion},
		{"update", (*Manager).updateLanguageVersions},
	} {
		t.Run(initializer.name, func(t *testing.T) {
			for _, existingRows := range []int{1, 3} {
				database := newLongVersionPatchTestDB(t)
				defer database.Close()
				for i := 0; i < existingRows; i++ {
					existing := &model.EnterpriseLanguageVersion{Lang: "fixture", Version: fmt.Sprintf("existing-%d", i), BuildStrategy: model.LongVersionBuildStrategySlug}
					if err := database.Create(existing).Error; err != nil {
						t.Fatal(err)
					}
				}
				manager := &Manager{db: database, config: config.Config{DBType: "sqlite"}}
				if err := initializer.initialize(manager); err != nil {
					t.Fatalf("initialize database with %d existing rows: %v", existingRows, err)
				}
				seed := GolangInitVersion[0]
				var got model.EnterpriseLanguageVersion
				if err := database.Where("lang = ? AND version = ? AND build_strategy = ?", seed.Lang, seed.Version, model.LongVersionBuildStrategySlug).First(&got).Error; err != nil {
					t.Fatal(err)
				}
				if got.ID <= uint(existingRows) {
					t.Fatalf("seed reused an existing database identity: %d", got.ID)
				}
			}
		})
	}
}

// capability_id: rainbond.cnb-release.catalog-seeds
func TestCNBSeedVersionsUseCNBStrategy(t *testing.T) {
	expected := make(map[string]constants.CNBVersion)
	for _, language := range []struct{ key, database string }{
		{"java", "openJDK"}, {"nodejs", "node"}, {"python", "python"},
		{"golang", "golang"}, {"dotnet", "dotnet"}, {"php", "php"},
	} {
		catalog := constants.CNBVersions(language.key)
		if len(catalog) == 0 {
			t.Fatalf("empty generated catalog for %s", language.key)
		}
		defaults := 0
		for _, version := range catalog {
			key := language.database + "/" + version.Version
			if _, duplicate := expected[key]; duplicate {
				t.Fatalf("duplicate generated capability %s", key)
			}
			expected[key] = version
			if version.Default {
				defaults++
			}
		}
		if defaults != 1 {
			t.Fatalf("generated %s catalog has %d defaults, want one", language.key, defaults)
		}
	}
	versions := cnbSeedLanguageVersions()
	if len(versions) != len(expected) {
		t.Fatalf("CNB seed has %d records; generated inventory has %d", len(versions), len(expected))
	}
	seen := make(map[string]bool)
	for _, version := range versions {
		key := version.Lang + "/" + version.Version
		declared, present := expected[key]
		if !present || seen[key] {
			t.Fatalf("unexpected or duplicate CNB seed record %s", key)
		}
		seen[key] = true
		if version.BuildStrategy != model.LongVersionBuildStrategyCNB || !version.IsAllowed || !version.Show || !version.System {
			t.Errorf("CNB seed %s must be a visible, allowed system CNB record: %+v", key, version)
		}
		if version.FirstChoice != declared.Default {
			t.Errorf("CNB seed %s default=%v; generated inventory declares %v", key, version.FirstChoice, declared.Default)
		}
	}
	for key := range expected {
		if !seen[key] {
			t.Errorf("generated capability %s is missing from database seeds", key)
		}
	}
}

func TestLongVersionBackfillLegacyStrategy(t *testing.T) {
	db := newLongVersionPatchTestDB(t)
	defer db.Close()

	legacy := &model.EnterpriseLanguageVersion{
		Lang:        "python",
		Version:     "python-3.6.15",
		FirstChoice: true,
		FileName:    "Python3.6.15.tar.gz",
		System:      true,
		Show:        true,
	}
	cnb := &model.EnterpriseLanguageVersion{
		Lang:          "python",
		Version:       "3.11",
		BuildStrategy: model.LongVersionBuildStrategyCNB,
		IsAllowed:     false,
		Show:          true,
	}
	if err := db.Create(legacy).Error; err != nil {
		t.Fatalf("create legacy version: %v", err)
	}
	if err := db.Create(cnb).Error; err != nil {
		t.Fatalf("create cnb version: %v", err)
	}

	if err := backfillLegacyLongVersionStrategy(db); err != nil {
		t.Fatalf("backfill legacy strategy: %v", err)
	}

	var gotLegacy model.EnterpriseLanguageVersion
	if err := db.Where("lang = ? AND version = ?", "python", "python-3.6.15").First(&gotLegacy).Error; err != nil {
		t.Fatalf("query legacy version: %v", err)
	}
	if gotLegacy.BuildStrategy != model.LongVersionBuildStrategySlug {
		t.Fatalf("expected legacy build strategy slug, got %q", gotLegacy.BuildStrategy)
	}
	if !gotLegacy.IsAllowed {
		t.Fatal("expected legacy version to backfill is_allowed=true")
	}

	var gotCNB model.EnterpriseLanguageVersion
	if err := db.Where("lang = ? AND version = ?", "python", "3.11").First(&gotCNB).Error; err != nil {
		t.Fatalf("query cnb version: %v", err)
	}
	if gotCNB.BuildStrategy != model.LongVersionBuildStrategyCNB {
		t.Fatalf("expected cnb build strategy to remain cnb, got %q", gotCNB.BuildStrategy)
	}
	if gotCNB.IsAllowed {
		t.Fatal("expected non-legacy cnb version to keep is_allowed=false")
	}
}

// capability_id: rainbond.cnb-release.catalog-seeds
func TestUpdateLanguageVersionsDisablesRetiredCNBGolangSeedVersions(t *testing.T) {
	db := newLongVersionPatchTestDB(t)
	defer db.Close()
	current := constants.CNBVersions("golang")
	keepDefault := constants.DefaultCNBVersion("golang")
	if len(current) == 0 || keepDefault == "" {
		t.Fatal("missing generated Go catalog/default")
	}
	// Retired records are historical fixtures, deliberately outside supplier
	// versions. A new Go release must not turn this test's retired fixture
	// into a newly supported release.
	retired, olderRetired := "99.99", "98.98"
	for _, version := range current {
		if version.Version == retired || version.Version == olderRetired {
			t.Fatal("retired test fixtures unexpectedly overlap generated Go catalog")
		}
	}
	rows := []*model.EnterpriseLanguageVersion{
		{Lang: "golang", Version: olderRetired, BuildStrategy: model.LongVersionBuildStrategyCNB, Show: true, System: true, IsAllowed: true},
		{Lang: "golang", Version: keepDefault, BuildStrategy: model.LongVersionBuildStrategyCNB, FirstChoice: true, Show: true, System: true, IsAllowed: true},
		{Lang: "golang", Version: retired, BuildStrategy: model.LongVersionBuildStrategyCNB, FirstChoice: true, Show: true, System: true, IsAllowed: true},
		{Lang: "golang", Version: retired, BuildStrategy: model.LongVersionBuildStrategyCNB, Show: true, System: false, IsAllowed: true},
	}
	for _, row := range rows {
		if err := db.Create(row).Error; err != nil {
			t.Fatalf("create language version %s-%s: %v", row.Lang, row.Version, err)
		}
	}
	manager := &Manager{db: db, config: config.Config{DBType: "sqlite"}}
	restoreSource := cnbruntime.SetSnapshotSource(func(context.Context) (*cnbruntime.Snapshot, error) { return nil, nil }, nil)
	defer restoreSource()
	if err := manager.updateLanguageVersions(); err != nil {
		t.Fatal(err)
	}
	for _, version := range []string{retired, olderRetired} {
		var got model.EnterpriseLanguageVersion
		if err := db.Where("lang = ? AND version = ? AND build_strategy = ? AND system = ?", "golang", version, model.LongVersionBuildStrategyCNB, true).First(&got).Error; err != nil {
			t.Fatalf("query retired system CNB version %s: %v", version, err)
		}
		if !got.Show || !got.IsAllowed || got.FirstChoice {
			t.Errorf("retired system CNB version %s lost policy or remains default: %+v", version, got)
		}
	}
	// The retained default and every other currently declared release must be
	// kept or newly seeded, with the default copied from this release catalog.
	for _, version := range current {
		var got model.EnterpriseLanguageVersion
		if err := db.Where("lang = ? AND version = ? AND build_strategy = ? AND system = ?", "golang", version.Version, model.LongVersionBuildStrategyCNB, true).First(&got).Error; err != nil {
			t.Fatalf("query current generated Go version %s: %v", version.Version, err)
		}
		if !got.Show || !got.IsAllowed || got.FirstChoice != version.Default {
			t.Errorf("current generated Go version %s lost its visible/allowed/default policy: %+v", version.Version, got)
		}
	}
	var custom model.EnterpriseLanguageVersion
	if err := db.Where("lang = ? AND version = ? AND build_strategy = ? AND system = ?", "golang", retired, model.LongVersionBuildStrategyCNB, false).First(&custom).Error; err != nil {
		t.Fatalf("query custom CNB version: %v", err)
	}
	if !custom.Show || !custom.IsAllowed || custom.FirstChoice {
		t.Fatalf("non-system CNB version must keep its existing policy: %+v", custom)
	}
}

func TestDeduplicateLanguageVersionsRemovesHistoricalDuplicates(t *testing.T) {
	db := newLongVersionPatchTestDB(t)
	defer db.Close()

	versions := []*model.EnterpriseLanguageVersion{
		{
			Lang:          "openJDK",
			Version:       "1.8",
			BuildStrategy: model.LongVersionBuildStrategySlug,
			FirstChoice:   false,
			Show:          true,
			System:        true,
			IsAllowed:     true,
			FileName:      "OpenJDK1.8.tar.gz",
		},
		{
			Lang:          "openJDK",
			Version:       "1.8",
			BuildStrategy: "",
			FirstChoice:   true,
			Show:          true,
			System:        true,
			IsAllowed:     true,
			FileName:      "OpenJDK1.8.tar.gz",
		},
		{
			Lang:          "openJDK",
			Version:       "1.8",
			BuildStrategy: model.LongVersionBuildStrategySlug,
			FirstChoice:   false,
			Show:          true,
			System:        true,
			IsAllowed:     true,
			FileName:      "OpenJDK1.8.tar.gz",
		},
		{
			Lang:          "openJDK",
			Version:       "1.8",
			BuildStrategy: model.LongVersionBuildStrategySlug,
			FirstChoice:   false,
			Show:          true,
			System:        true,
			IsAllowed:     true,
			FileName:      "OpenJDK1.8.tar.gz",
		},
	}
	for _, version := range versions {
		if err := db.Create(version).Error; err != nil {
			t.Fatalf("create duplicate version: %v", err)
		}
	}

	if err := backfillLegacyLongVersionStrategy(db); err != nil {
		t.Fatalf("backfill legacy strategy before dedup: %v", err)
	}
	if err := deduplicateLanguageVersions(db); err != nil {
		t.Fatalf("deduplicate language versions: %v", err)
	}

	var rows []model.EnterpriseLanguageVersion
	if err := db.Where("lang = ? AND version = ?", "openJDK", "1.8").Find(&rows).Error; err != nil {
		t.Fatalf("query deduplicated rows: %v", err)
	}
	if len(rows) != 1 {
		t.Fatalf("expected 1 historical row after deduplication, got %d", len(rows))
	}
	if rows[0].BuildStrategy != model.LongVersionBuildStrategySlug {
		t.Fatalf("expected deduplicated row to use slug strategy, got %q", rows[0].BuildStrategy)
	}
	if !rows[0].FirstChoice {
		t.Fatal("expected deduplicated row to preserve first_choice=true")
	}

	manager := &Manager{
		db:     db,
		config: config.Config{DBType: "sqlite"},
	}
	if err := manager.patchLanguageVersionUniqueIndex(); err != nil {
		t.Fatalf("patch unique index after deduplication: %v", err)
	}
	if err := db.Create(&model.EnterpriseLanguageVersion{
		Lang:          "openJDK",
		Version:       "1.8",
		BuildStrategy: model.LongVersionBuildStrategySlug,
		Show:          true,
		IsAllowed:     true,
	}).Error; err == nil {
		t.Fatal("expected unique index to reject duplicate openJDK slug row")
	}
}

func TestLongVersionDeduplicationOrderClausesQuoteReservedColumnsForMySQL(t *testing.T) {
	db := newMySQLDialectPatchTestDB(t)

	clauses := longVersionDeduplicationOrderClauses(db)

	joined := strings.Join(clauses, ",")
	if strings.Contains(joined, "system DESC") && !strings.Contains(joined, "`system` DESC") {
		t.Fatalf("expected quoted system order clause, got %q", joined)
	}
	if !strings.Contains(joined, "`system` DESC") {
		t.Fatalf("expected mysql deduplication order clause to quote system column, got %q", joined)
	}
}

func TestRetireMissingSystemCNBVersionsQuotesSystemWhereForMySQL(t *testing.T) {
	db, mock := newMySQLDialectPatchTestDBWithMock(t)

	mock.ExpectQuery("SELECT \\* FROM `enterprise_language_version` WHERE \\(build_strategy = \\? AND `system` = \\?\\)").
		WithArgs(model.LongVersionBuildStrategyCNB, true).
		WillReturnRows(sqlmock.NewRows([]string{"ID", "lang", "version", "build_strategy", "system", "is_show", "is_allowed", "first_choice"}))

	if err := retireMissingSystemCNBVersions(db, cnbSeedLanguageVersions()); err != nil {
		t.Fatalf("retire missing system cnb versions: %v", err)
	}
	if err := mock.ExpectationsWereMet(); err != nil {
		t.Fatalf("mysql expectations: %v", err)
	}
}

func TestCNBCatalogRefreshPreservesAdministratorDisabledVersion(t *testing.T) {
	db := newLongVersionPatchTestDB(t)
	defer db.Close()
	version := constants.DefaultCNBVersion("golang")
	row := &model.EnterpriseLanguageVersion{Lang: "golang", Version: version, BuildStrategy: model.LongVersionBuildStrategyCNB, System: true, Show: false, IsAllowed: false, FirstChoice: false}
	if err := db.Create(row).Error; err != nil {
		t.Fatal(err)
	}
	manager := &Manager{db: db, config: config.Config{DBType: "sqlite"}}
	restoreSource := cnbruntime.SetSnapshotSource(func(context.Context) (*cnbruntime.Snapshot, error) { return nil, nil }, nil)
	defer restoreSource()
	if err := manager.updateLanguageVersions(); err != nil {
		t.Fatal(err)
	}
	var got model.EnterpriseLanguageVersion
	if err := db.First(&got, row.ID).Error; err != nil {
		t.Fatal(err)
	}
	if got.IsAllowed || got.Show || got.FirstChoice {
		t.Fatalf("catalog refresh overwrote administrator policy: %+v", got)
	}
}

func TestCNBCatalogRefreshDoesNotIntroduceSecondDefault(t *testing.T) {
	db := newLongVersionPatchTestDB(t)
	defer db.Close()
	row := &model.EnterpriseLanguageVersion{Lang: "golang", Version: "1.25", BuildStrategy: "cnb", FirstChoice: true, Show: true, IsAllowed: true, System: true}
	if err := db.Create(row).Error; err != nil {
		t.Fatal(err)
	}
	seeds := []*model.EnterpriseLanguageVersion{
		{Lang: "golang", Version: "1.25", BuildStrategy: "cnb", Show: true, IsAllowed: true, System: true},
		{Lang: "golang", Version: "1.26", BuildStrategy: "cnb", FirstChoice: true, Show: true, IsAllowed: true, System: true},
	}
	if err := syncCNBLanguageVersions(db, seeds); err != nil {
		t.Fatal(err)
	}
	var rows []model.EnterpriseLanguageVersion
	db.Where("lang = ? AND build_strategy = ? AND first_choice = ?", "golang", "cnb", true).Find(&rows)
	if len(rows) != 1 || rows[0].Version != "1.25" {
		t.Fatalf("admin default must stay unambiguous: %+v", rows)
	}
}

func TestCNBCatalogRetiredDefaultMovesOnlyToAllowedVisibleDeclaredDefault(t *testing.T) {
	for _, allowed := range []bool{true, false} {
		t.Run(fmt.Sprint(allowed), func(t *testing.T) {
			db := newLongVersionPatchTestDB(t)
			defer db.Close()
			for _, row := range []*model.EnterpriseLanguageVersion{
				{Lang: "golang", Version: "1.25", BuildStrategy: "cnb", FirstChoice: true, Show: true, IsAllowed: true, System: true},
				{Lang: "golang", Version: "1.26", BuildStrategy: "cnb", Show: true, IsAllowed: allowed, System: true},
			} {
				if err := db.Create(row).Error; err != nil {
					t.Fatal(err)
				}
			}
			seeds := []*model.EnterpriseLanguageVersion{{Lang: "golang", Version: "1.26", BuildStrategy: "cnb", FirstChoice: true, Show: true, IsAllowed: true, System: true}}
			if err := syncCNBLanguageVersions(db, seeds); err != nil {
				t.Fatal(err)
			}
			var row model.EnterpriseLanguageVersion
			if err := db.Where("version = ?", "1.26").First(&row).Error; err != nil {
				t.Fatal(err)
			}
			if row.FirstChoice != allowed || row.IsAllowed != allowed {
				t.Fatalf("retired default replacement bypassed policy: %+v", row)
			}
		})
	}
}
