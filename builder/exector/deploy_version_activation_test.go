package exector

import (
	"encoding/json"
	"testing"

	"github.com/goodrain/rainbond/db/model"
	"github.com/goodrain/rainbond/mq/api/grpc/pb"
	guard "github.com/goodrain/rainbond/pkg/cleanup"
)

func TestShouldActivateBuildVersion(t *testing.T) {
	f := fixtureExistingVM(t, "team:source")

	// Brand-new component (empty DeployVersion) activates even when action != "upgrade".
	activate, err := shouldActivateBuildVersion("deploy", "own-vm")
	if err != nil {
		t.Fatalf("unexpected error for new component: %v", err)
	}
	if !activate {
		t.Fatal("expected first build with empty DeployVersion to activate")
	}

	// Already-deployed component with action="deploy" (build_upgrade=false) must keep current DeployVersion.
	if err := f.state.database.Model(&model.TenantServices{}).Where("service_id = ?", "own-vm").Update("deploy_version", "20261231000001").Error; err != nil {
		t.Fatal(err)
	}
	activate, err = shouldActivateBuildVersion("deploy", "own-vm")
	if err != nil {
		t.Fatalf("unexpected error for deployed component: %v", err)
	}
	if activate {
		t.Fatal("expected build with action=deploy not to overwrite existing DeployVersion")
	}

	// Auto-upgrade enabled (action="upgrade") always activates new DeployVersion.
	activate, err = shouldActivateBuildVersion("upgrade", "own-vm")
	if err != nil {
		t.Fatalf("unexpected error for upgrade action: %v", err)
	}
	if !activate {
		t.Fatal("expected build with action=upgrade to activate new DeployVersion")
	}
}

func TestManualBuildDoesNotOverwriteDeployedVersion(t *testing.T) {
	f := fixtureExistingVM(t, "team:source")
	const liveVersion = "20261231000001"
	if err := f.state.database.Model(&model.TenantServices{}).Where("service_id = ?", "own-vm").Update("deploy_version", liveVersion).Error; err != nil {
		t.Fatal(err)
	}

	body, _ := json.Marshal(map[string]interface{}{
		"service_id":     "own-vm",
		"event_id":       "own-event",
		"deploy_version": "own-build",
		"tenant_id":      "tenant",
		"image":          "team:source",
		"action":         "deploy",
		"arch":           "amd64",
	})
	task := &pb.TaskMessage{TaskId: "manual-build-task", TaskType: "build_from_vm", TaskBody: body}
	if err := guard.ReserveQueuedNativeTask(f.state.database, "vm", task.TaskId, body); err != nil {
		t.Fatal(err)
	}

	f.executor.buildFromVM(task)

	var svc model.TenantServices
	if err := f.state.database.Where("service_id = ?", "own-vm").Take(&svc).Error; err != nil {
		t.Fatal(err)
	}
	if svc.DeployVersion != liveVersion {
		t.Fatalf("expected live DeployVersion %q to stay unchanged on action=deploy, got %q", liveVersion, svc.DeployVersion)
	}
	if own := f.ownVersion(t); own.FinalStatus != "success" {
		t.Fatalf("expected built VersionInfo FinalStatus=success, got %q", own.FinalStatus)
	}
	if f.state.dispatched != 0 {
		t.Fatalf("expected zero rolling_upgrade dispatches on action=deploy, got %d", f.state.dispatched)
	}
	if okCount, failCount := f.callbackCounts(); okCount != 1 || failCount != 0 {
		t.Fatalf("expected 1 success callback and 0 failure callbacks, got ok=%d fail=%d", okCount, failCount)
	}
}
