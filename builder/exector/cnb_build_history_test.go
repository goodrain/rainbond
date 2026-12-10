package exector

import (
	"strings"
	"testing"

	"github.com/goodrain/rainbond/builder/build"
	"github.com/goodrain/rainbond/db/model"
	"github.com/goodrain/rainbond/event"
)

// capability_id: rainbond.cnb.api-selected-execution
func TestSourceBuildHistoryRetainsAPISelectedImageDigests(t *testing.T) {
	fixture := fixtureExistingVM(t, "registry.example/team/output:v1")
	digest := "@sha256:" + strings.Repeat("a", 64)
	item := &SourceCodeBuildItem{ServiceID: fixture.own.ServiceID, DeployVersion: fixture.own.BuildVersion, EventID: fixture.own.EventID, BuildStrategy: "cnb", CNBBuilderImage: "registry.example/team/ubuntu-noble-builder:0.1.2" + digest, CNBRunImage: "registry.example/team/ubuntu-noble-run:0.1.1" + digest, Logger: event.GetTestLogger()}
	if err := item.UpdateBuildVersionInfo(&build.Response{MediumType: build.ImageMediumType, MediumPath: "registry.example/team/output:v1"}); err != nil {
		t.Fatal(err)
	}
	var saved model.VersionInfo
	if err := fixture.state.database.Where("service_id = ?", item.ServiceID).Take(&saved).Error; err != nil {
		t.Fatal(err)
	}
	if saved.CNBBuilderImage != item.CNBBuilderImage || saved.CNBRunImage != item.CNBRunImage {
		t.Fatalf("build history lost selected image digests: builder=%q run=%q", saved.CNBBuilderImage, saved.CNBRunImage)
	}
	if saved.DeliveredPath != "registry.example/team/output:v1" || saved.FinalStatus != "success" {
		t.Fatalf("output history changed: %#v", saved)
	}
}
