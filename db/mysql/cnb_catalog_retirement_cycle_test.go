package mysql

import (
	"fmt"
	"testing"

	"github.com/goodrain/rainbond/db/model"
)

// capability_id: rainbond.cnb-runtime.catalog-policy-preservation
func TestCNBCatalogUpgradeRollbackUpgradePreservesAdministratorPolicy(t *testing.T) {
	for _, language := range []struct{ lang, old, current string }{{"node", "24.13.0", "24.23.0"}, {"golang", "1.25", "1.26"}} {
		for _, disabled := range []bool{false, true} {
			t.Run(language.lang+"/manual-disabled="+fmt.Sprint(disabled), func(t *testing.T) {
				database := newLongVersionPatchTestDB(t)
				defer database.Close()
				for phase, version := range []string{language.old, language.current, language.old, language.current} {
					seed := []*model.EnterpriseLanguageVersion{{Lang: language.lang, Version: version, BuildStrategy: "cnb", System: true, Show: true, IsAllowed: true, FirstChoice: true}}
					if err := syncCNBLanguageVersions(database, seed); err != nil {
						t.Fatal(err)
					}
					var rows []model.EnterpriseLanguageVersion
					if err := database.Order("version").Find(&rows).Error; err != nil {
						t.Fatal(err)
					}
					defaults := 0
					for _, row := range rows {
						allowed := !(disabled && phase >= 2 && row.Version == language.current)
						if row.Show != allowed || row.IsAllowed != allowed {
							t.Fatalf("phase %d lost administrator policy: %+v", phase, row)
						}
						if row.FirstChoice {
							defaults++
							if row.Version != version || !row.Show || !row.IsAllowed {
								t.Fatalf("phase %d has an inactive or forbidden default: %+v", phase, row)
							}
						}
					}
					wantDefaults := 1
					if disabled && phase == 3 {
						wantDefaults = 0
					}
					if defaults != wantDefaults {
						t.Fatalf("phase %d has %d eligible defaults, want %d", phase, defaults, wantDefaults)
					}
					if disabled && phase == 1 {
						if err := database.Model(&model.EnterpriseLanguageVersion{}).Where("lang = ? AND version = ? AND build_strategy = ?", language.lang, language.current, "cnb").Updates(map[string]interface{}{"is_show": false, "is_allowed": false, "first_choice": false}).Error; err != nil {
							t.Fatal(err)
						}
					}
				}
			})
		}
	}
}

func TestCNBCatalogInvalidStoredDefaultCannotBlockAnAllowedDeclaredDefault(t *testing.T) {
	database := newLongVersionPatchTestDB(t)
	defer database.Close()
	old := &model.EnterpriseLanguageVersion{Lang: "golang", Version: "1.25", BuildStrategy: "cnb", System: true, Show: true, IsAllowed: false, FirstChoice: true}
	if err := database.Create(old).Error; err != nil {
		t.Fatal(err)
	}
	seeds := []*model.EnterpriseLanguageVersion{{Lang: "golang", Version: "1.25", BuildStrategy: "cnb", System: true, Show: true, IsAllowed: true}, {Lang: "golang", Version: "1.26", BuildStrategy: "cnb", System: true, Show: true, IsAllowed: true, FirstChoice: true}}
	if err := syncCNBLanguageVersions(database, seeds); err != nil {
		t.Fatal(err)
	}
	var rows []model.EnterpriseLanguageVersion
	if err := database.Order("version").Find(&rows).Error; err != nil {
		t.Fatal(err)
	}
	if len(rows) != 2 || rows[0].IsAllowed || !rows[0].Show || rows[0].FirstChoice || !rows[1].FirstChoice {
		t.Fatalf("invalid default blocked or changed policy: %+v", rows)
	}
}
