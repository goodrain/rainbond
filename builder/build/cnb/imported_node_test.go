package cnb

import (
	"os"
	"path/filepath"
	"strings"
	"testing"

	"github.com/goodrain/rainbond/builder/build"
)

// capability_id: rainbond.cnb.imported-environment-node-readiness
func TestImportedEnvironmentRejectsUnprovisionedNewNode(t *testing.T) {
	old := importedNodeRoot
	importedNodeRoot = t.TempDir()
	t.Cleanup(func() { importedNodeRoot = old })
	snapshot := importedEnvironment("a")
	request := &build.Request{CNBSnapshot: snapshot, Arch: "amd64"}
	if err := validateImportedNode(request); err == nil {
		t.Fatal("unprovisioned node accepted imported environment")
	}
	dir := filepath.Join(importedNodeRoot, "releases", snapshot.ID, "amd64")
	if err := os.MkdirAll(dir, 0755); err != nil {
		t.Fatal(err)
	}
	sha := strings.Repeat("b", 64)
	if err := os.WriteFile(filepath.Join(dir, ".offline-sha256"), []byte(sha), 0644); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(importedNodeRoot, ".ready-"+snapshot.ID+"-amd64"), []byte(sha), 0644); err != nil {
		t.Fatal(err)
	}
	if err := validateImportedNode(request); err != nil {
		t.Fatal(err)
	}
}
