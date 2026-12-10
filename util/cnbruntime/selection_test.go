package cnbruntime

import (
	"errors"
	"strings"
	"testing"

	"github.com/goodrain/rainbond/util/constants"
)

// capability_id: rainbond.cnb.api-memory-selection
func TestMemorySelectionIsAtomicAndIsolated(t *testing.T) {
	restore := EnableMemory()
	defer restore()
	if _, err := CurrentSelection(); err == nil {
		t.Fatal("unprepared environment was ready")
	}
	selected := &Selection{Images: Images{Builder: "registry.local/ns/builder:v1@sha256:" + strings.Repeat("a", 64), Run: "registry.local/ns/run:v2@sha256:" + strings.Repeat("b", 64)}, Architectures: map[string]map[string][]constants.CNBVersion{"amd64": {"nodejs": {{Version: "24.1.0", Default: true}}}, "arm64": {"nodejs": {{Version: "22.1.0", Default: true}}}}}
	if err := PublishSelection(selected); err != nil {
		t.Fatal(err)
	}
	selected.Architectures["amd64"]["nodejs"][0].Version = "999"
	current, err := CurrentSelection()
	if err != nil {
		t.Fatal(err)
	}
	if current.Architectures["amd64"]["nodejs"][0].Version != "24.1.0" {
		t.Fatal("caller mutated published inventory")
	}
	if len(CatalogVersions("nodejs")) != 2 {
		t.Fatal("catalog did not merge actual architectures")
	}
	MarkSelectionUnavailable(errors.New("builder unavailable"))
	if _, err := CurrentSelection(); err == nil || !strings.Contains(err.Error(), "builder unavailable") {
		t.Fatal("partial/failing prepare remained ready")
	}
	if len(CatalogVersions("nodejs")) != 0 {
		t.Fatal("failed prepare fell back to compiled inventory")
	}
}
