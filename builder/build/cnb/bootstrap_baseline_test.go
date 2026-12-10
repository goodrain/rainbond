package cnb

import (
	"context"
	"testing"

	"github.com/goodrain/rainbond/builder/build"
	"github.com/goodrain/rainbond/builder/parser/code"
	"github.com/goodrain/rainbond/util/cnbruntime"
	"github.com/goodrain/rainbond/util/constants"
)

// capability_id: rainbond.cnb.persistent-bootstrap-build
func TestPersistentBootstrapUsesStoredCatalogImagesAndDependencyPaths(t *testing.T) {
	// These stored values deliberately differ from this process's current
	// compiled defaults, as they would after a standalone platform upgrade.
	frozen := &cnbruntime.Bootstrap{SchemaVersion: 1, ReleaseVersion: cnbruntime.LegacyRelease,
		Catalog:        map[string]cnbruntime.Language{"nodejs": {Versions: []constants.CNBVersion{{Version: "20.1.0", Default: true}}, SupportedArchitectures: []string{"amd64"}}, "php": {Versions: []constants.CNBVersion{{Version: "8.1", Default: true}}, SupportedArchitectures: []string{"amd64"}}},
		ExpectedImages: map[string]cnbruntime.Images{"nodejs": {Builder: "goodrain.me/original-builder:v1", Run: "goodrain.me/original-run:v1"}, "php": {Builder: "goodrain.me/original-php-builder:v1", Run: "goodrain.me/original-php-run:v1"}},
		ActualImages:   map[string]cnbruntime.Images{"nodejs": {Builder: "goodrain.me/original-builder:v1", Run: "goodrain.me/original-run:v1"}, "php": {Builder: "goodrain.me/original-php-builder:v1", Run: "goodrain.me/original-php-run:v1"}}, DependencyMirror: "file://../../../../grdata/cnb/original", NginxBuildpackVersion: "1.2.3"}
	baseline, err := cnbruntime.SnapshotFromBootstrap(frozen, "*")
	if err != nil {
		t.Fatal(err)
	}
	restore := cnbruntime.SetSnapshotSource(func(context.Context) (*cnbruntime.Snapshot, error) { return baseline, nil }, nil)
	defer restore()
	t.Setenv("CNB_BUILDER_IMAGE", "")
	t.Setenv("CNB_RUN_IMAGE", "")
	t.Setenv("BP_DEPENDENCY_MIRROR", "https://different.example/new-defaults")
	for _, language := range []code.Lang{code.Nodejs, code.PHP} {
		re := &build.Request{Lang: language, BuildStrategy: "cnb", CNBSnapshot: baseline, Arch: "amd64", SourceDir: t.TempDir(), BuildEnvs: map[string]string{}}
		if err := applyVersionPolicy(re); err != nil {
			t.Fatal(err)
		}
		key := "nodejs"
		if language == code.PHP {
			key = "php"
		}
		if re.Runtime != frozen.Catalog[key].Versions[0].Version {
			t.Fatal("build selected newer compiled language version")
		}
		b, r := imagesForRequest(re)
		if b != frozen.ActualImages[key].Builder || r != frozen.ActualImages[key].Run {
			t.Fatal("build followed newer process image defaults")
		}
		annotations := map[string]string{}
		applyRequestDependencyMirrorAnnotation(re, annotations)
		if annotations["cnb-bp-dependency-mirror"] != frozen.DependencyMirror {
			t.Fatal("build followed newer dependency defaults")
		}
		if RuntimeCapabilities().Languages[key].Identity != frozen.Capability().Languages[key].Identity {
			t.Fatal("runtime endpoint changed persisted legacy capability identity")
		}
	}
}
