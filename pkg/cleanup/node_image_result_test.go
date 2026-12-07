package cleanup

import (
	"encoding/json"
	"testing"
)

func TestNodeImageResultDoesNotInventFilesystemMeasurement(t *testing.T) {
	var image NodeExecutionResult
	if err := json.Unmarshal([]byte(`{"state":"deleted","resourceType":"images"}`), &image); err != nil {
		t.Fatal(err)
	}
	if !validNodeResult(image) {
		t.Fatal("confirmed CRI deletion needs a receipt without invented filesystem counters")
	}
	if validNodeResult(NodeExecutionResult{State: "deleted"}) {
		t.Fatal("directory deletion still requires actual measurements")
	}
}
