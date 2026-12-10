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
