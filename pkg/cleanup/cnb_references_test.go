package cleanup

import (
	"strings"
	"testing"

	"github.com/goodrain/rainbond/db/model"
	"github.com/jinzhu/gorm"
)

// capability_id: rainbond.cnb.reference-protection
func TestCNBImageReferencesProtectQueuedAndHistoricalBuilds(t *testing.T) {
	for _, state := range []string{"", "building", "failure", "success"} {
		t.Run(state, func(t *testing.T) {
			database, _ := coordinationDB(t)
			if err := database.AutoMigrate(&model.VersionInfo{}, &model.TenantPluginBuildVersion{}, &model.K8sResource{}, &model.KeyValue{}).Error; err != nil {
				t.Fatal(err)
			}
			builderDigest := "sha256:" + strings.Repeat("a", 64)
			runDigest := "sha256:" + strings.Repeat("b", 64)
			version := model.VersionInfo{ServiceID: "source", BuildVersion: "one", FinalStatus: state, ImageName: "registry.example/app:one", CNBBuilderImage: "registry.example:5000/space/ubuntu-noble-builder:0.1.2@" + builderDigest, CNBRunImage: "registry.example:5000/space/ubuntu-noble-run:0.1.1@" + runDigest}
			if err := database.Create(&version).Error; err != nil {
				t.Fatal(err)
			}
			inventory, err := ReadRegionReferenceInventory(database, "store", "generation1")
			if err != nil || !inventory.Complete || len(inventory.Images) != 3 {
				t.Fatalf("selected CNB refs lost from %q inventory: %#v, %v", state, inventory, err)
			}
			for _, digest := range []string{builderDigest, runDigest} {
				selected := operation("cnb-audit-"+digest[7:8], "delete", "space/ubuntu-noble-builder")
				selected.Target = digest
				if _, err := AcquireOperation(database, selected); err != nil {
					t.Fatal(err)
				}
				result, err := AuditRegionManifestReferences(database, selected, []string{"0.1.2"})
				if err != nil || !result.Complete || !result.Referenced {
					t.Fatalf("CNB digest deletion was not protected: %#v, %v", result, err)
				}
				if err := FinishOperation(database, selected, true); err != nil {
					t.Fatal(err)
				}
			}
		})
	}
}

// capability_id: rainbond.cnb.reference-protection
func TestImportHandoffIncludesRetainedCNBImages(t *testing.T) {
	database, _ := coordinationDB(t)
	if err := database.AutoMigrate(&model.VersionInfo{}, &model.KeyValue{}).Error; err != nil {
		t.Fatal(err)
	}
	builder := "registry.example/space/ubuntu-noble-builder:0.1.2@sha256:" + strings.Repeat("a", 64)
	run := "registry.example/space/ubuntu-noble-run:0.1.1@sha256:" + strings.Repeat("b", 64)
	receipt := model.KeyValue{K: "/rainbond/tarload/cnb", V: `{"status":"success","target_images":{"builder":"` + builder + `","run":"` + run + `"}}`}
	if err := database.Create(&receipt).Error; err != nil {
		t.Fatal(err)
	}
	version := model.VersionInfo{ServiceID: "source", BuildVersion: "one", FinalStatus: "success", ImageName: "registry.example/app:one", CNBBuilderImage: builder, CNBRunImage: run}
	if err := database.Create(&version).Error; err != nil {
		t.Fatal(err)
	}
	if err := WithReferenceMutation(database, nil, func(tx *gorm.DB) error { return TransferImportedReferencesToVersions(tx) }); err != nil {
		t.Fatal(err)
	}
	var stored model.KeyValue
	if err := database.Where("k = ?", receipt.K).Take(&stored).Error; err != nil {
		t.Fatal(err)
	}
	count := 0
	if !inspectImportReceipt(receipt.K, stored.V, func(string) { count++ }) || count != 0 {
		t.Fatalf("CNB history did not take ownership of imported refs: count=%d", count)
	}
}
