package code

import (
	"os"
	"path/filepath"
	"testing"

	"github.com/goodrain/rainbond/util/constants"
)

// capability_id: rainbond.cnb.api-detection-inventory
func TestCNBDetectionUsesSuppliedInventory(t *testing.T) {
	dir := t.TempDir()
	if err := os.WriteFile(filepath.Join(dir, "package.json"), []byte(`{"engines":{"node":">=40 <41"}}`), 0600); err != nil {
		t.Fatal(err)
	}
	inventory := map[string][]constants.CNBVersion{"nodejs": {{Version: "40.2.3", Default: true}}}
	got, err := CheckRuntimeByInventory(dir, Nodejs, "cnb", inventory)
	if err != nil || got["RUNTIMES"] != "40.2.3" {
		t.Fatal(got, err)
	}
	if _, err := CheckRuntimeByInventory(dir, Nodejs, "cnb", nil); err == nil {
		t.Fatal("missing API inventory accepted")
	}
}

// capability_id: rainbond.cnb.api-detection-inventory
func TestCNBDetectionRejectsProjectVersionsMissingFromLabels(t *testing.T) {
	for _, tc := range []struct {
		lang                     Lang
		key, file, body, version string
	}{{JavaMaven, "java", "system.properties", "java.runtime.version=99", "17"}, {Golang, "golang", "go.mod", "module test\ngo 1.99\n", "1.26"}, {NetCore, "dotnet", "test.csproj", "<Project><TargetFramework>net99.0</TargetFramework></Project>", "10.0"}} {
		t.Run(tc.key, func(t *testing.T) {
			dir := t.TempDir()
			if err := os.WriteFile(filepath.Join(dir, tc.file), []byte(tc.body), 0600); err != nil {
				t.Fatal(err)
			}
			catalog := map[string][]constants.CNBVersion{tc.key: {{Version: tc.version, Default: true}}}
			if got, err := CheckRuntimeByInventory(dir, tc.lang, "cnb", catalog); err == nil {
				t.Fatal("unsupported project accepted", got)
			}
		})
	}
	if _, err := CheckRuntimeByInventory(t.TempDir(), PHP, "cnb", map[string][]constants.CNBVersion{"nodejs": {{Version: "24.1.0", Default: true}}}); err == nil {
		t.Fatal("language absent from Labels accepted")
	}
}
