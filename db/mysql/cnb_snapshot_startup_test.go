package mysql

import (
	"context"
	"errors"
	"strings"
	"testing"

	"github.com/goodrain/rainbond/db/config"
	"github.com/goodrain/rainbond/db/model"
	"github.com/goodrain/rainbond/util/cnbruntime"
	"github.com/goodrain/rainbond/util/constants"
)

// capability_id: rainbond.cnb.imported-catalog-startup-policy
func TestCNBStartupWaitsForActiveInventoryAndPreservesAdministratorDefault(t *testing.T) {
	database := newLongVersionPatchTestDB(t)
	defer database.Close()
	admin := &model.EnterpriseLanguageVersion{Lang: "golang", Version: "1.27", BuildStrategy: "cnb", System: true, Show: true, IsAllowed: true, FirstChoice: true}
	if err := database.Create(admin).Error; err != nil {
		t.Fatal(err)
	}
	restore := cnbruntime.SetSnapshotSource(nil, nil)
	defer restore()
	manager := &Manager{db: database, config: config.Config{DBType: "sqlite"}}
	manager.updateLanguageVersions()
	var after model.EnterpriseLanguageVersion
	if err := database.First(&after, admin.ID).Error; err != nil {
		t.Fatal(err)
	}
	if !after.FirstChoice {
		t.Fatal("database startup retired an imported administrator default before loading active inventory")
	}
	sha := strings.Repeat("a", 64)
	snapshot := &cnbruntime.Snapshot{SchemaVersion: 1, ID: sha, Version: "imported", PlatformRange: ">=6.12.0", Protocol: 1, ManifestSHA256: sha, LockSHA256: sha,
		Images:    map[string]string{"builder": "goodrain.me/builder@sha256:" + sha, "run": "goodrain.me/run@sha256:" + sha},
		Languages: map[string][]constants.CNBVersion{"golang": {{Version: "1.26", Default: true}, {Version: "1.27"}}}, Architectures: map[string][]string{"golang": {"amd64"}}, DependencyMirrors: map[string]string{"amd64": "file://../../../../grdata/cnb/releases/" + sha + "/amd64"}, NginxBuildpackVersion: "1.3.8"}
	ready := cnbruntime.SetSnapshotSource(func(context.Context) (*cnbruntime.Snapshot, error) { return snapshot, nil }, nil)
	defer ready()
	if err := SyncCurrentCNBLanguageVersions(database); err != nil {
		t.Fatal(err)
	}
	if err := database.First(&after, admin.ID).Error; err != nil {
		t.Fatal(err)
	}
	if !after.FirstChoice || !after.IsAllowed || !after.Show {
		t.Fatal("active catalog synchronization overwrote administrator policy")
	}
	var count int
	if err := database.Model(&model.EnterpriseLanguageVersion{}).Where("lang = ? AND build_strategy = ? AND first_choice = ?", "golang", "cnb", true).Count(&count).Error; err != nil || count != 1 {
		t.Fatalf("default count = %d, %v", count, err)
	}
}

// capability_id: rainbond.cnb.imported-catalog-startup-policy
func TestCNBStartupDoesNotFallBackAfterActiveSourceFailure(t *testing.T) {
	database := newLongVersionPatchTestDB(t)
	defer database.Close()
	restore := cnbruntime.SetSnapshotSource(func(context.Context) (*cnbruntime.Snapshot, error) {
		return nil, errors.New("missing active environment")
	}, nil)
	defer restore()
	if err := SyncCurrentCNBLanguageVersions(database); err == nil {
		t.Fatal("unavailable active environment fell back to compiled catalog")
	}
	var count int
	if err := database.Model(&model.EnterpriseLanguageVersion{}).Count(&count).Error; err != nil || count != 0 {
		t.Fatalf("unavailable inventory changed database: %d %v", count, err)
	}
}
