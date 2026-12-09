package cnb

import (
	"context"
	"path/filepath"
	"strings"
	"testing"

	"github.com/goodrain/rainbond/builder/build"
	"github.com/goodrain/rainbond/builder/parser/code"
	"github.com/goodrain/rainbond/util/cnbruntime"
	"github.com/goodrain/rainbond/util/constants"
)

func importedEnvironment(id string) *cnbruntime.Snapshot {
	return &cnbruntime.Snapshot{SchemaVersion: 1, ID: strings.Repeat(id, 64), Version: "test-environment", PlatformRange: ">=6.12.0", Protocol: 1,
		ManifestSHA256: strings.Repeat(id, 64), LockSHA256: strings.Repeat("b", 64),
		Images:    map[string]string{"builder": "goodrain.me/test-builder@sha256:" + strings.Repeat(id, 64), "run": "goodrain.me/test-run@sha256:" + strings.Repeat(id, 64)},
		Languages: map[string][]constants.CNBVersion{"nodejs": {{Version: "24.1.0", Default: true}}}, Architectures: map[string][]string{"nodejs": {"amd64"}},
		DependencyMirrors: map[string]string{"amd64": "file://../../../../grdata/cnb/releases/" + strings.Repeat(id, 64) + "/amd64"}, NginxBuildpackVersion: "1.3.8"}
}

// capability_id: rainbond.cnb.imported-environment-build
func TestImportedEnvironmentPinsLanguageImagesAndDependencies(t *testing.T) {
	old := importedEnvironment("a")
	active := old
	restore := cnbruntime.SetSnapshotSource(func(context.Context) (*cnbruntime.Snapshot, error) { return active, nil }, func(_ context.Context, id string) (*cnbruntime.Snapshot, error) { return old, nil })
	defer restore()
	re := &build.Request{Lang: code.Nodejs, BuildStrategy: "cnb", SourceDir: t.TempDir(), Arch: "amd64", BuildEnvs: map[string]string{}}
	if err := applyVersionPolicy(re); err != nil {
		t.Fatal(err)
	}
	if re.Runtime != "24.1.0" || re.CNBSnapshot == nil || re.CNBSnapshot.ID != old.ID {
		t.Fatalf("imported language was not selected: %#v", re)
	}
	active = importedEnvironment("c")
	builderImage, runImage := imagesForRequest(re)
	if builderImage != old.Images["builder"] || runImage != old.Images["run"] {
		t.Fatal("accepted build followed changed active images")
	}
	annotations := map[string]string{}
	getLanguageConfig(re).BuildAnnotations(re, annotations)
	if annotations["cnb-bp-dependency-mirror"] != old.DependencyMirrors["amd64"] {
		t.Fatalf("accepted build followed changed dependencies: %v", annotations)
	}
	if err := guardRuntimeCapability(re, "nodejs", old.Capability().Languages["nodejs"], true); err != nil {
		t.Fatal(err)
	}
}

// capability_id: rainbond.cnb.imported-environment-build
func TestImportedEnvironmentDoesNotReplaceAnUnavailableExplicitSelection(t *testing.T) {
	re := &build.Request{Lang: code.Nodejs, BuildStrategy: "cnb", SourceDir: t.TempDir(), Arch: "amd64",
		CNBSnapshot: importedEnvironment("a"), BuildEnvs: map[string]string{"CNB_NODE_VERSION": "20.1.0"}}
	if err := applyVersionPolicy(re); err == nil {
		t.Fatal("imported environment silently replaced an explicit retired runtime with its default")
	}
}

// capability_id: rainbond.cnb.imported-environment-build
func TestImportedBuildMountsOnlyReadOnlySnapshotDependencies(t *testing.T) {
	snapshot := importedEnvironment("a")
	re := &build.Request{CNBSnapshot: snapshot, Arch: "amd64", SourceDir: "source"}
	volumes, mounts := (&Builder{}).createVolumeAndMount(re, "registry")
	wantHost := filepath.Join("/opt/rainbond/grdata/cnb/releases", snapshot.ID, "amd64")
	for _, volume := range volumes {
		if volume.Name == "grdata" && (volume.HostPath == nil || volume.HostPath.Path != wantHost) {
			t.Fatal("build receives the whole shared data tree")
		}
	}
	for _, mount := range mounts {
		if mount.Name == "grdata" && (!mount.ReadOnly || mount.MountPath != "/grdata/cnb/releases/"+snapshot.ID+"/amd64") {
			t.Fatal("imported dependencies are not mounted narrowly and read-only")
		}
	}
}

// capability_id: rainbond.cnb.imported-environment-build
func TestRuntimeCapabilitiesUsesOneLoadedEnvironment(t *testing.T) {
	reads := 0
	snapshot := importedEnvironment("a")
	restore := cnbruntime.SetSnapshotSource(func(context.Context) (*cnbruntime.Snapshot, error) { reads++; return snapshot, nil }, nil)
	defer restore()
	capability := RuntimeCapabilities()
	if reads != 1 || capability.Languages["nodejs"].State != "verified" {
		t.Fatalf("capability combined multiple environment loads: reads=%d %#v", reads, capability)
	}
}
