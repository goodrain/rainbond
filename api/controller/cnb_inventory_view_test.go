package controller

import (
	"context"
	"testing"

	dbmodel "github.com/goodrain/rainbond/db/model"
	"github.com/goodrain/rainbond/util/cnbruntime"
	"github.com/goodrain/rainbond/util/constants"
)

// capability_id: rainbond.cnb.consistent-inventory-response
func TestLanguageInventoryResponseUsesOneEnvironmentView(t *testing.T) {
	reads := 0
	snapshot := &cnbruntime.Snapshot{Languages: map[string][]constants.CNBVersion{"nodejs": {{Version: "24.1.0", Default: true}}}, Architectures: map[string][]string{"nodejs": {"amd64"}}}
	restore := cnbruntime.SetSnapshotSource(func(context.Context) (*cnbruntime.Snapshot, error) { reads++; return snapshot, nil }, nil)
	defer restore()
	rows := []*dbmodel.EnterpriseLanguageVersion{}
	for i := 0; i < 8; i++ {
		rows = append(rows, &dbmodel.EnterpriseLanguageVersion{Lang: "node", Version: "24.1.0", BuildStrategy: dbmodel.LongVersionBuildStrategyCNB})
	}
	response := languageVersionResponses(rows)
	if reads != 1 {
		t.Fatalf("one response mixed %d independently loaded environment views", reads)
	}
	for _, row := range response {
		if row.IsAvailable == nil || !*row.IsAvailable {
			t.Fatal("active runtime missing from consistent response")
		}
	}
}
