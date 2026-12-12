package mysql

import (
	"strings"
	"testing"

	"github.com/goodrain/rainbond/db/model"
	"github.com/goodrain/rainbond/util/cnbruntime"
	"github.com/goodrain/rainbond/util/constants"
)

// capability_id: rainbond.cnb.api-selection-policy
func TestCNBSelectionPreservesAdministratorDefaultIntent(t *testing.T) {
	for _, test := range []struct {
		name   string
		stored []*model.EnterpriseLanguageVersion
		want   string
	}{
		{name: "fresh inventory receives declared default", want: "24.23.0"},
		{name: "cleared active default stays cleared", stored: []*model.EnterpriseLanguageVersion{
			{Lang: "node", Version: "24.23.0", BuildStrategy: "cnb", Show: true, IsAllowed: true, System: true},
		}},
		{name: "cleared retired default stays cleared", stored: []*model.EnterpriseLanguageVersion{
			{Lang: "node", Version: "20.20.0", BuildStrategy: "cnb", Show: true, IsAllowed: true, System: true},
		}},
		{name: "retired preference permits new declared default", want: "24.23.0", stored: []*model.EnterpriseLanguageVersion{
			{Lang: "node", Version: "20.20.0", BuildStrategy: "cnb", FirstChoice: true, Show: true, IsAllowed: true, System: true},
		}},
		{name: "active administrator preference wins", want: "22.22.0", stored: []*model.EnterpriseLanguageVersion{
			{Lang: "node", Version: "22.22.0", BuildStrategy: "cnb", FirstChoice: true, Show: true, IsAllowed: true, System: true},
		}},
		{name: "slug rows do not suppress a fresh CNB default", want: "24.23.0", stored: []*model.EnterpriseLanguageVersion{
			{Lang: "node", Version: "20.20.0", BuildStrategy: "slug", Show: true, IsAllowed: true, System: true},
		}},
		{name: "hidden denied version is not restored", stored: []*model.EnterpriseLanguageVersion{
			{Lang: "node", Version: "24.23.0", BuildStrategy: "cnb", Show: false, IsAllowed: false, System: true},
		}},
	} {
		t.Run(test.name, func(t *testing.T) {
			database := newLongVersionPatchTestDB(t)
			defer database.Close()
			for _, row := range test.stored {
				if err := database.Create(row).Error; err != nil {
					t.Fatal(err)
				}
			}
			selection := &cnbruntime.Selection{
				Images:        cnbruntime.Images{Builder: "registry.example/ubuntu-noble-builder:0.0.80@sha256:" + strings.Repeat("a", 64), Run: "registry.example/ubuntu-noble-run:0.0.72@sha256:" + strings.Repeat("b", 64)},
				Architectures: map[string]map[string][]constants.CNBVersion{"amd64": {"nodejs": {{Version: "22.22.0"}, {Version: "24.23.0", Default: true}}, "golang": {{Version: "1.26", Default: true}}}},
			}
			for restart := 0; restart < 2; restart++ {
				if err := SyncCNBSelection(database, selection); err != nil {
					t.Fatal(err)
				}
				var defaults []model.EnterpriseLanguageVersion
				if err := database.Where("lang = ? AND build_strategy = ? AND first_choice = ?", "node", "cnb", true).Find(&defaults).Error; err != nil {
					t.Fatal(err)
				}
				if test.want == "" {
					if len(defaults) != 0 {
						t.Fatalf("restart %d restored cleared default: %+v", restart, defaults)
					}
				} else if len(defaults) != 1 || defaults[0].Version != test.want {
					t.Fatalf("restart %d defaults = %+v, want %s", restart, defaults, test.want)
				}
				for _, stored := range test.stored {
					var after model.EnterpriseLanguageVersion
					if err := database.First(&after, stored.ID).Error; err != nil {
						t.Fatal(err)
					}
					if after.Show != stored.Show || after.IsAllowed != stored.IsAllowed {
						t.Fatalf("administrator visibility or allowance changed: %+v", after)
					}
				}
				var goDefault model.EnterpriseLanguageVersion
				if err := database.Where("lang = ? AND build_strategy = ? AND first_choice = ?", "golang", "cnb", true).First(&goDefault).Error; err != nil {
					t.Fatal("one language's cleared default affected another language: ", err)
				}
			}
		})
	}
}

func TestSyncCNBSelectionUpgradeMigrationAndAllDisabledPolicy(t *testing.T) {
	selection := &cnbruntime.Selection{
		Images: cnbruntime.Images{
			Builder: "registry.example/ubuntu-noble-builder:0.0.238@sha256:" + strings.Repeat("a", 64),
			Run:     "registry.example/ubuntu-noble-run:0.0.170@sha256:" + strings.Repeat("b", 64),
		},
		Architectures: map[string]map[string][]constants.CNBVersion{
			"amd64": {
				"golang": {{Version: "1.26", Default: true}, {Version: "1.27", Default: false}},
			},
		},
	}

	t.Run("migrates default smoothly when all legacy allowed versions retire on upgrade", func(t *testing.T) {
		database := newLongVersionPatchTestDB(t)
		defer database.Close()
		for _, row := range []*model.EnterpriseLanguageVersion{
			{Lang: "golang", Version: "1.24", BuildStrategy: "cnb", FirstChoice: false, Show: true, IsAllowed: true, System: true},
			{Lang: "golang", Version: "1.25", BuildStrategy: "cnb", FirstChoice: true, Show: true, IsAllowed: true, System: true},
		} {
			if err := database.Create(row).Error; err != nil {
				t.Fatal(err)
			}
		}
		for restart := 0; restart < 2; restart++ {
			if err := SyncCNBSelection(database, selection); err != nil {
				t.Fatalf("restart %d: %v", restart, err)
			}
			byVersion := map[string]model.EnterpriseLanguageVersion{}
			var rows []model.EnterpriseLanguageVersion
			if err := database.Where("lang = ? AND build_strategy = ?", "golang", "cnb").Find(&rows).Error; err != nil {
				t.Fatal(err)
			}
			for _, r := range rows {
				byVersion[r.Version] = r
			}
			if v := byVersion["1.26"]; !v.Show || !v.IsAllowed || !v.FirstChoice {
				t.Fatalf("restart %d: expected golang 1.26 auto-enabled as default, got %+v", restart, v)
			}
			if v := byVersion["1.27"]; !v.Show || !v.IsAllowed || v.FirstChoice {
				t.Fatalf("restart %d: expected golang 1.27 enabled non-default, got %+v", restart, v)
			}
			if v := byVersion["1.25"]; v.FirstChoice {
				t.Fatalf("restart %d: expected retired golang 1.25 to lose first_choice, got %+v", restart, v)
			}
		}
	})

	t.Run("keeps language disabled when administrator explicitly disallowed all stored versions", func(t *testing.T) {
		database := newLongVersionPatchTestDB(t)
		defer database.Close()
		for _, row := range []*model.EnterpriseLanguageVersion{
			{Lang: "golang", Version: "1.24", BuildStrategy: "cnb", FirstChoice: false, Show: false, IsAllowed: false, System: true},
			{Lang: "golang", Version: "1.25", BuildStrategy: "cnb", FirstChoice: false, Show: false, IsAllowed: false, System: true},
		} {
			if err := database.Create(row).Error; err != nil {
				t.Fatal(err)
			}
		}
		for restart := 0; restart < 2; restart++ {
			if err := SyncCNBSelection(database, selection); err != nil {
				t.Fatalf("restart %d: %v", restart, err)
			}
			var rows []model.EnterpriseLanguageVersion
			if err := database.Where("lang = ? AND build_strategy = ?", "golang", "cnb").Find(&rows).Error; err != nil {
				t.Fatal(err)
			}
			if len(rows) != 4 {
				t.Fatalf("restart %d: expected 4 golang rows, got %d", restart, len(rows))
			}
			for _, r := range rows {
				if r.Show || r.IsAllowed || r.FirstChoice {
					t.Fatalf("restart %d: expected disabled language policy preserved for %s, got %+v", restart, r.Version, r)
				}
			}
		}
	})
}
