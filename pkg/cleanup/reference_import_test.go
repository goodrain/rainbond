package cleanup

import (
	"testing"

	"github.com/goodrain/rainbond/db/model"
)

// capability_id: rainbond.cleanup.pending-import-references
func TestImportedImagesRemainReferencedUntilTheirRecordsAreReleased(t *testing.T) {
	database, _ := coordinationDB(t)
	if err := database.AutoMigrate(&model.VersionInfo{}, &model.TenantPluginBuildVersion{}, &model.K8sResource{}, &model.KeyValue{}).Error; err != nil {
		t.Fatal(err)
	}
	rows := []model.KeyValue{
		{K: "/rainbond/tarload/owned", V: `{"status":"success","target_images":{"nginx:one":"goodrain.me/team/nginx:one"}}`},
		{K: "/servicecheck/owned", V: `{"check_status":"Success","service_info":[{"tar_images":[{"name":"source.test/team/app:two","prefix":"goodrain.me/team"}]}]}`},
	}
	for i := range rows {
		if err := database.Create(&rows[i]).Error; err != nil {
			t.Fatal(err)
		}
	}
	result, err := collectRegionReferenceImages(database)
	if err != nil || !result.Complete || len(result.Images) != 2 {
		t.Fatal("import references omitted", result, err)
	}
	found := map[string]bool{}
	for _, image := range result.Images {
		found[image] = true
	}
	if !found["goodrain.me/team/nginx:one"] || !found["goodrain.me/team/app:two"] {
		t.Fatal(result)
	}
	if err := database.Delete(&rows[0]).Error; err != nil {
		t.Fatal(err)
	}
	result, err = collectRegionReferenceImages(database)
	if err != nil || len(result.Images) != 1 {
		t.Fatal("released reference retained", result, err)
	}
}
func TestIncompleteImportRecordsCannotProveAbsence(t *testing.T) {
	for _, value := range []string{`{"status":"success"}`, `{"status":"partial_success","target_images":{"one":"goodrain.me/a:v1"}}`, `broken`, `{"status":"success","target_images":{"one":"invalid image"}}`} {
		database, _ := coordinationDB(t)
		if err := database.AutoMigrate(&model.VersionInfo{}, &model.TenantPluginBuildVersion{}, &model.K8sResource{}, &model.KeyValue{}).Error; err != nil {
			t.Fatal(err)
		}
		if err := database.Create(&model.KeyValue{K: "/rainbond/tarload/owned", V: value}).Error; err != nil {
			t.Fatal(err)
		}
		result, err := collectRegionReferenceImages(database)
		if err == nil && result.Complete {
			t.Fatal("incomplete import treated as empty", value)
		}
	}
}

func TestRejectedAndNonImageChecksDoNotInventReferences(t *testing.T) {
	for _, record := range []struct{ key, value string }{
		{"/rainbond/tarload/rejected", `{"status":"failure"}`},
		{"/servicecheck/source", `{"check_status":"Success","service_info":[{"language":"Go"}]}`},
	} {
		images := []string{}
		if !inspectImportReceipt(record.key, record.value, func(image string) { images = append(images, image) }) || len(images) != 0 {
			t.Fatal("non-published images invented", record.key)
		}
	}
}

func TestFailedImportWithCompleteTargetMappingRemainsProtected(t *testing.T) {
	images := []string{}
	value := `{"status":"failure","images":["source/app:v1"],"target_images":{"source/app:v1":"goodrain.me/team/app:v1"}}`
	if !inspectImportReceipt("/rainbond/tarload/failed", value, func(image string) { images = append(images, image) }) {
		t.Fatal("complete failed-import target mapping remained unknown")
	}
	if len(images) != 1 || images[0] != "goodrain.me/team/app:v1" {
		t.Fatal("failed import target was not protected", images)
	}
}

func TestFailedServiceCheckWithCompleteTargetsRemainsProtected(t *testing.T) {
	database, _ := coordinationDB(t)
	if err := database.AutoMigrate(&model.VersionInfo{}, &model.TenantPluginBuildVersion{}, &model.K8sResource{}, &model.KeyValue{}).Error; err != nil {
		t.Fatal(err)
	}
	receipt := model.KeyValue{K: "/servicecheck/failed", V: `{"check_status":"Failure","service_info":[{"tar_images":[{"name":"source.test/team/app:v1","prefix":"goodrain.me/team"}]}]}`}
	if err := database.Create(&receipt).Error; err != nil {
		t.Fatal(err)
	}
	result, err := collectRegionReferenceImages(database)
	if err != nil || !result.Complete || len(result.Images) != 1 || result.Images[0] != "goodrain.me/team/app:v1" {
		t.Fatal("terminal failed check lost its known image protection", result, err)
	}
	for _, invalid := range []string{
		`{"check_status":"Failure","service_info":[{"tar_images":[{"name":"app:v1"}]}]}`,
		`{"check_status":"Checking","service_info":[{"tar_images":[{"name":"app:v1","prefix":"goodrain.me/team"}]}]}`,
	} {
		if inspectImportReceipt(receipt.K, invalid, func(string) {}) {
			t.Fatal("incomplete or active check treated as complete", invalid)
		}
	}
}

func TestMalformedServiceCheckCannotProveEmptyReferences(t *testing.T) {
	for _, value := range []string{`null`, `{}`, `{"check_status":"unknown"}`} {
		if inspectImportReceipt("/servicecheck/owned", value, func(string) {}) {
			t.Fatal("missing check status treated as complete")
		}
	}
}

func TestRejectedNestedTarImageNeverInventsRegistryDestination(t *testing.T) {
	failed := `{"check_status":"Failure","service_info":[{"tar_images":[{"name":"registry.test/a/b/c/app:v1","prefix":"goodrain.me/team"}]}]}`
	images := []string{}
	if !inspectImportReceipt("/servicecheck/rejected", failed, func(image string) { images = append(images, image) }) {
		t.Fatal("legacy parser rejection was treated as an unfinished import")
	}
	if len(images) != 0 {
		t.Fatal("a destination was invented for an image the legacy parser could not tag", images)
	}
	succeeded := `{"check_status":"Success","service_info":[{"tar_images":[{"name":"registry.test/a/b/c/app:v1","prefix":"goodrain.me/team"}]}]}`
	if inspectImportReceipt("/servicecheck/inconsistent", succeeded, func(string) {}) {
		t.Fatal("unsupported successful import was assumed complete")
	}
}
