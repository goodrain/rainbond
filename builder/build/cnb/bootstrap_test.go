package cnb

import (
	"context"
	"os"
	"path/filepath"
	"testing"

	"github.com/goodrain/rainbond/builder/build"
	"github.com/goodrain/rainbond/builder/parser/code"
	"github.com/goodrain/rainbond/util/cnbruntime"
)

// capability_id: rainbond.cnb.frozen-bootstrap-build
func TestAcceptedBootstrapBuildKeepsOriginalPHPImagesAndMirror(t *testing.T) {
	restore := cnbruntime.SetSnapshotSource(func(context.Context) (*cnbruntime.Snapshot, error) { return nil, nil }, nil)
	defer restore()
	t.Setenv("CNB_BUILDER_IMAGE", "")
	t.Setenv("CNB_RUN_IMAGE", "")
	t.Setenv("BP_DEPENDENCY_MIRROR", "file://../../../../grdata/cnb")
	frozen, err := CaptureBootstrap()
	if err != nil {
		t.Fatal(err)
	}
	if frozen == nil {
		t.Fatal("bootstrap was not captured")
	}
	re := &build.Request{Lang: code.PHP, BuildStrategy: "cnb", CNBLegacySnapshot: true, CNBBootstrap: frozen}
	wantBuilder, wantRun := imagesForRequest(re)
	active := importedEnvironment("a")
	active.Images["php_builder"] = "goodrain.me/php-builder@sha256:" + active.ID
	active.Images["php_run"] = "goodrain.me/php-run@sha256:" + active.ID
	active.Languages["php"] = frozen.Catalog["php"].Versions
	active.Architectures["php"] = []string{"amd64"}
	changed := cnbruntime.SetSnapshotSource(func(context.Context) (*cnbruntime.Snapshot, error) { return active, nil }, nil)
	defer changed()
	t.Setenv("BP_DEPENDENCY_MIRROR", "https://changed.example/dependencies")
	gotBuilder, gotRun := imagesForRequest(re)
	if gotBuilder != wantBuilder || gotRun != wantRun {
		t.Fatal("accepted legacy PHP build followed active images")
	}
	annotations := map[string]string{}
	applyRequestDependencyMirrorAnnotation(re, annotations)
	if annotations["cnb-bp-dependency-mirror"] != frozen.DependencyMirror {
		t.Fatal("accepted legacy build followed changed dependency mirror")
	}
	if got := GetCNBBuilderImageForLanguage(code.PHP); got != active.Images["php_builder"] {
		t.Fatalf("active PHP builder = %q", got)
	}
}

// capability_id: rainbond.cnb.frozen-bootstrap-build
func TestBootstrapRejectsEmptyOfflineMarkerInsteadOfPublicFallback(t *testing.T) {
	restore := cnbruntime.SetSnapshotSource(func(context.Context) (*cnbruntime.Snapshot, error) { return nil, nil }, nil)
	defer restore()
	t.Setenv("BP_DEPENDENCY_MIRROR", "")
	previous := offlineMirrorMarker
	offlineMirrorMarker = filepath.Join(t.TempDir(), "BP_DEPENDENCY_MIRROR")
	defer func() { offlineMirrorMarker = previous }()
	if err := os.WriteFile(offlineMirrorMarker, []byte(" \n"), 0600); err != nil {
		t.Fatal(err)
	}
	if _, err := CaptureBootstrap(); err == nil {
		t.Fatal("empty offline marker silently used the public dependency mirror")
	}
	if err := os.Remove(offlineMirrorMarker); err != nil {
		t.Fatal(err)
	}
	if err := os.Mkdir(offlineMirrorMarker, 0700); err != nil {
		t.Fatal(err)
	}
	if _, err := CaptureBootstrap(); err == nil {
		t.Fatal("unreadable offline marker silently used the public dependency mirror")
	}
}
