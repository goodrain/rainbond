package exector

import (
	"strings"
	"testing"

	"github.com/goodrain/rainbond/util/cnbruntime"
)

// capability_id: rainbond.cnb.bootstrap-worker-admission
func TestAcceptedBootstrapTaskRejectsMissingOrMalformedFrozenConfiguration(t *testing.T) {
	item := &SourceCodeBuildItem{CNBSnapshotID: cnbruntime.LegacyRelease, BuildStrategy: "cnb"}
	if err := item.validateCNBVersionPolicy(); err == nil || !strings.Contains(err.Error(), "resubmit") {
		t.Fatal("legacy marker without frozen configuration accepted")
	}
	if _, err := parseCNBBootstrap([]byte(`{"cnb_bootstrap":{"schema_version":99}}`)); err == nil {
		t.Fatal("malformed frozen bootstrap accepted")
	}
	if got, err := parseCNBBootstrap([]byte(`{}`)); err != nil || got != nil {
		t.Fatal("historical task with no bootstrap field became malformed")
	}
}
