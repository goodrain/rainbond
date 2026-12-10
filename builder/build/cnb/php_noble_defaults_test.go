package cnb

import (
	"context"
	"os"
	"path"
	"path/filepath"
	"testing"

	"github.com/goodrain/rainbond/builder"
	"github.com/goodrain/rainbond/builder/parser/code"
	"github.com/goodrain/rainbond/util/cnbruntime"
)

// capability_id: rainbond.cnb.php-noble-defaults
func TestPHPBuilderRouting(t *testing.T) {
	restore := cnbruntime.SetSnapshotSource(func(context.Context) (*cnbruntime.Snapshot, error) { return nil, nil }, nil)
	defer restore()
	t.Setenv("CNB_BUILDER_IMAGE", "")
	t.Setenv("CNB_RUN_IMAGE", "")
	previousMarker := offlineMirrorMarker
	offlineMirrorMarker = filepath.Join(t.TempDir(), "BP_DEPENDENCY_MIRROR")
	defer func() { offlineMirrorMarker = previousMarker }()
	previousRegistry := builder.REGISTRYDOMAIN
	builder.REGISTRYDOMAIN = "registry.example:5000/customer/builders"
	defer func() { builder.REGISTRYDOMAIN = previousRegistry }()
	for _, offline := range []bool{false, true} {
		if offline {
			if err := os.WriteFile(offlineMirrorMarker, []byte("file://../../../../grdata/cnb"), 0600); err != nil {
				t.Fatal(err)
			}
		}
		wantBuilder, wantRun := DefaultCNBBuilder, DefaultCNBRunImage
		if offline {
			wantBuilder = path.Join(builder.REGISTRYDOMAIN, cnbBuilderShortName)
			wantRun = path.Join(builder.REGISTRYDOMAIN, cnbRunShortName)
		}
		if got := GetCNBBuilderImageForLanguage(code.PHP); got != wantBuilder {
			t.Errorf("offline=%t: PHP builder = %q, want %q", offline, got, wantBuilder)
		}
		if got := GetCNBRunImageForLanguage(code.PHP); got != wantRun {
			t.Errorf("offline=%t: PHP run = %q, want %q", offline, got, wantRun)
		}
		gotBuilder, gotRun := defaultImagesForLanguage(code.PHP)
		if gotBuilder != wantBuilder || gotRun != wantRun {
			t.Errorf("offline=%t: compiled PHP pair = %q / %q, want %q / %q", offline, gotBuilder, gotRun, wantBuilder, wantRun)
		}
	}
}

// capability_id: rainbond.cnb.php-noble-defaults
func TestPHPBuilderRoutingKeepsImportedRolesAndExplicitOverrides(t *testing.T) {
	snapshot := importedEnvironment("a")
	snapshot.Images["php_builder"] = "registry.example/custom/php-builder:retained"
	snapshot.Images["php_run"] = "registry.example/custom/php-run:retained"
	restore := cnbruntime.SetSnapshotSource(func(context.Context) (*cnbruntime.Snapshot, error) { return snapshot, nil }, nil)
	defer restore()
	t.Setenv("CNB_BUILDER_IMAGE", "")
	t.Setenv("CNB_RUN_IMAGE", "")
	if got := GetCNBBuilderImageForLanguage(code.PHP); got != snapshot.Images["php_builder"] {
		t.Fatalf("PHP imported builder = %q", got)
	}
	if got := GetCNBRunImageForLanguage(code.PHP); got != snapshot.Images["php_run"] {
		t.Fatalf("PHP imported run = %q", got)
	}
	t.Setenv("CNB_BUILDER_IMAGE", "registry.example/explicit/php-builder:custom")
	t.Setenv("CNB_RUN_IMAGE", "registry.example/explicit/php-run:custom")
	if got := GetCNBBuilderImageForLanguage(code.PHP); got != os.Getenv("CNB_BUILDER_IMAGE") {
		t.Fatalf("PHP builder override = %q", got)
	}
	if got := GetCNBRunImageForLanguage(code.PHP); got != os.Getenv("CNB_RUN_IMAGE") {
		t.Fatalf("PHP run override = %q", got)
	}
}
