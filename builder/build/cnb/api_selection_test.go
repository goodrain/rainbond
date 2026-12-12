package cnb

import (
	"context"
	"errors"
	"io"
	"os"
	"path/filepath"
	"strings"
	"testing"

	"github.com/eapache/channels"
	"github.com/goodrain/rainbond/builder/build"
	"github.com/goodrain/rainbond/builder/parser/code"
	"github.com/goodrain/rainbond/event"
	"github.com/goodrain/rainbond/util/cnbruntime"
	"github.com/goodrain/rainbond/util/constants"
	corev1 "k8s.io/api/core/v1"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
)

func selectedExecution(re *build.Request) *build.Request {
	re.CNBBuilderImage = "registry.example:5443/team/ubuntu-noble-builder:0.1.2@sha256:" + strings.Repeat("a", 64)
	re.CNBRunImage = "registry.example:5443/team/ubuntu-noble-run:0.1.1@sha256:" + strings.Repeat("b", 64)
	if re.Runtime == "" {
		re.Runtime = "99.1.2"
	}
	return re
}

// capability_id: rainbond.cnb.api-selected-execution
func TestAPISelectedBuildIgnoresWorkerCatalogImagesAndPolicy(t *testing.T) {
	usePackageWorkspaceTestDB(t)
	t.Setenv("CNB_BUILDER_IMAGE", "wrong.example/builder:latest")
	t.Setenv("CNB_RUN_IMAGE", "wrong.example/run:latest")
	t.Setenv("BP_DEPENDENCY_MIRROR", "https://dependencies.example/resources")
	restore := cnbruntime.SetSnapshotSource(func(context.Context) (*cnbruntime.Snapshot, error) { return nil, errors.New("old CM must not be read") }, nil)
	defer restore()
	for _, lang := range []code.Lang{code.Nodejs, code.PHP, code.Golang, code.Python, code.JavaMaven, code.NetCore} {
		t.Run(string(lang), func(t *testing.T) {
			re := selectedExecution(&build.Request{Lang: lang, BuildStrategy: "cnb", SourceDir: t.TempDir(), Arch: "arm64", ServiceID: "api-selected", DeployVersion: "v1", RbdNamespace: "ns", Logger: event.GetTestLogger(), BuildEnvs: map[string]string{"BP_GO_VERSION": "1.0", "CNB_NODE_VERSION": "1.0"}, CNBVersionPolicy: &build.CNBVersionPolicy{Languages: map[string]build.CNBLanguagePolicy{}}})
			stopped := errors.New("observed exact job")
			observed := false
			ctrl := &mockJobCtrl{execJobFn: func(_ context.Context, pod *corev1.Pod, _ io.Writer, _ *channels.RingChannel) error {
				observed = true
				if len(pod.Spec.ImagePullSecrets) != 1 || pod.Spec.ImagePullSecrets[0].Name != "existing-registry-auth" {
					t.Errorf("builder pull does not use existing registry auth: %v", pod.Spec.ImagePullSecrets)
				}
				if got := pod.Spec.Containers[0].Image; got != re.CNBBuilderImage {
					t.Errorf("builder=%q", got)
				}
				if !strings.Contains(strings.Join(pod.Spec.Containers[0].Args, " "), "-run-image="+re.CNBRunImage) {
					t.Errorf("run image not preserved: %v", pod.Spec.Containers[0].Args)
				}
				if got := pod.Annotations["cnb-bp-dependency-mirror"]; got != "https://dependencies.example/resources" {
					t.Errorf("mirror=%q", got)
				}
				return stopped
			}}
			b := newTestBuilder(ctrl)
			b.createAuthSecret = func(*build.Request) (corev1.Secret, error) {
				return corev1.Secret{ObjectMeta: metav1.ObjectMeta{Name: "existing-registry-auth"}}, nil
			}
			_, err := b.Build(re)
			if !observed || !errors.Is(err, stopped) {
				t.Fatalf("job=%v error=%v", observed, err)
			}
			rule := versionPolicyRules[lang]
			if re.Runtime != "99.1.2" || re.BuildEnvs[rule.bpKey] != "99.1.2" {
				t.Fatalf("API version was changed: runtime=%q env=%v", re.Runtime, re.BuildEnvs)
			}
		})
	}
}

// capability_id: rainbond.cnb.api-selected-execution
func TestAPIImageFieldsDoNotReplaceNodeDependencyMarker(t *testing.T) {
	t.Setenv("BP_DEPENDENCY_MIRROR", "")
	prior := offlineMirrorMarker
	offlineMirrorMarker = filepath.Join(t.TempDir(), "BP_DEPENDENCY_MIRROR")
	defer func() { offlineMirrorMarker = prior }()
	want := "file://../../../../grdata/cnb/releases/local/arm64"
	if err := os.WriteFile(offlineMirrorMarker, []byte(want), 0600); err != nil {
		t.Fatal(err)
	}
	re := selectedExecution(&build.Request{Lang: code.Nodejs, Arch: "arm64", BuildEnvs: map[string]string{}})
	annotations := map[string]string{}
	applyRequestDependencyMirrorAnnotation(re, annotations)
	if annotations["cnb-bp-dependency-mirror"] != want {
		t.Fatalf("node dependency marker was overridden: %v", annotations)
	}
}

// capability_id: rainbond.cnb.api-selected-execution
func TestAPISelectedStaticOrderUsesSelectedBuilderBuildpack(t *testing.T) {
	t.Setenv("CNB_NGINX_BUILDPACK_VERSION", "old-buildpack-version")

	t.Run("uses API-selected builder nginx buildpack version and writes valid order.toml", func(t *testing.T) {
		dir := t.TempDir()
		re := selectedExecution(&build.Request{
			Lang:                     code.Static,
			SourceDir:                dir,
			CNBNginxBuildpackVersion: "1.5.0",
		})
		order := (&staticConfig{}).CustomOrder(re)
		if len(order) != 1 || order[0].ID != "paketo-buildpacks/nginx" || order[0].Version != "1.5.0" {
			t.Fatalf("selected Builder did not use selected nginx buildpack version: %#v", order)
		}
		flag := (&Builder{}).writeCustomOrder(re, order, "static")
		if flag != "-order=/workspace/.cnb-order.toml" {
			t.Fatalf("unexpected order flag: %q", flag)
		}
		content, err := os.ReadFile(filepath.Join(dir, ".cnb-order.toml"))
		if err != nil {
			t.Fatalf("read .cnb-order.toml: %v", err)
		}
		text := string(content)
		if !strings.Contains(text, `id = "paketo-buildpacks/nginx"`) || !strings.Contains(text, `version = "1.5.0"`) {
			t.Fatalf("order.toml missing id or version for CNB detector:\n%s", text)
		}
	})

	t.Run("falls back to compiled release nginx buildpack version without inheriting stale env", func(t *testing.T) {
		dir := t.TempDir()
		re := selectedExecution(&build.Request{Lang: code.Static, SourceDir: dir})
		order := (&staticConfig{}).CustomOrder(re)
		if len(order) != 1 || order[0].ID != "paketo-buildpacks/nginx" || order[0].Version != constants.CNBNginxBuildpackVersion {
			t.Fatalf("selected Builder fell back to wrong nginx buildpack version: %#v (want %q)", order, constants.CNBNginxBuildpackVersion)
		}
		if order[0].Version == "" {
			t.Fatal("static custom order.toml must never omit paketo-buildpacks/nginx version")
		}
		flag := (&Builder{}).writeCustomOrder(re, order, "static")
		if flag != "-order=/workspace/.cnb-order.toml" {
			t.Fatalf("unexpected order flag: %q", flag)
		}
		content, err := os.ReadFile(filepath.Join(dir, ".cnb-order.toml"))
		if err != nil {
			t.Fatalf("read .cnb-order.toml: %v", err)
		}
		if !strings.Contains(string(content), `version = "`+constants.CNBNginxBuildpackVersion+`"`) {
			t.Fatalf("order.toml missing fallback nginx buildpack version:\n%s", string(content))
		}
	})
}

// capability_id: rainbond.cnb.api-selected-execution
func TestAPISelectedBuildRejectsInvalidNodeDependencyMarker(t *testing.T) {
	t.Setenv("BP_DEPENDENCY_MIRROR", "")
	previous := offlineMirrorMarker
	offlineMirrorMarker = filepath.Join(t.TempDir(), "BP_DEPENDENCY_MIRROR")
	defer func() { offlineMirrorMarker = previous }()
	for _, invalid := range []string{"empty", "unreadable"} {
		t.Run(invalid, func(t *testing.T) {
			if invalid == "empty" {
				if err := os.WriteFile(offlineMirrorMarker, []byte(" \n"), 0600); err != nil {
					t.Fatal(err)
				}
			} else {
				if err := os.Remove(offlineMirrorMarker); err != nil {
					t.Fatal(err)
				}
				if err := os.Mkdir(offlineMirrorMarker, 0700); err != nil {
					t.Fatal(err)
				}
			}
			re := selectedExecution(&build.Request{Lang: code.Nodejs, BuildStrategy: "cnb"})
			if err := applyAPISelection(re); err == nil || !strings.Contains(err.Error(), "dependency mirror") {
				t.Fatalf("invalid offline marker enabled dependency egress: %v", err)
			}
		})
	}
}

// capability_id: rainbond.cnb.static-runtime-free
func TestAPISelectedCompositeStaticBuildNeedsNoLanguageRuntime(t *testing.T) {
	re := selectedExecution(&build.Request{Lang: code.Lang("dockerfile,static"), SourceDir: newNodeDir(t), BuildStrategy: "cnb"})
	re.Runtime = ""
	if err := applyAPISelection(re); err != nil {
		t.Fatal(err)
	}
	if _, ok := getLanguageConfig(re).(*staticConfig); !ok {
		t.Fatal("pure-static composite language selected a runtime buildpack")
	}
}
