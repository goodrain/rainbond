package cnb

import (
	"context"
	"fmt"
	"io"
	"os"
	"path/filepath"
	"strings"
	"testing"

	"github.com/eapache/channels"
	"github.com/goodrain/rainbond/builder/build"
	"github.com/goodrain/rainbond/builder/parser/code"
	"github.com/goodrain/rainbond/event"
	"github.com/goodrain/rainbond/util/constants"
	corev1 "k8s.io/api/core/v1"
)

// capability_id: rainbond.cnb-runtime.retired-selection-default
// capability_id: rainbond.cnb-runtime.default-consistency
func TestRetiredConfiguredVersionUsesCurrentDefaultAndRecordsActualRuntime(t *testing.T) {
	want := constants.DefaultCNBVersion("golang")
	re := &build.Request{Lang: code.Golang, BuildStrategy: "cnb", SourceDir: t.TempDir(), Arch: "amd64", BuildEnvs: map[string]string{"BP_GO_VERSION": "1.0", "BUILD_GOVERSION": "1.0", "GOVERSION": "1.0"}}
	err := applyVersionPolicy(re)
	if assertUnknownDefaultRejected(t, re, err) {
		return
	}
	if err != nil {
		t.Fatalf("retired setting should resolve to the current default: %v", err)
	}
	for _, key := range []string{"BP_GO_VERSION", "BUILD_GOVERSION", "GOVERSION"} {
		if re.BuildEnvs[key] != want {
			t.Errorf("%s=%q, want actual %q", key, re.BuildEnvs[key], want)
		}
	}
	if re.Runtime != want || re.BuildEnvs["CNB_RUNTIME_RESOLVED"] != want || re.BuildEnvs["CNB_RUNTIME_REQUESTED"] != "1.0" {
		t.Fatalf("runtime metadata must retain requested and actual: Runtime=%q envs=%v", re.Runtime, re.BuildEnvs)
	}
}

// capability_id: rainbond.cnb-runtime.retired-selection-default
func TestCanonicalRuntimeSelectionWinsOverStaleLegacyAliases(t *testing.T) {
	re := &build.Request{Lang: code.JavaMaven, BuildStrategy: "cnb", SourceDir: t.TempDir(), BuildEnvs: map[string]string{"BP_JVM_VERSION": "17", "BUILD_RUNTIMES": "7", "RUNTIMES": "7"}}
	if err := applyVersionPolicy(re); err != nil {
		t.Fatal(err)
	}
	for _, key := range []string{"BP_JVM_VERSION", "BUILD_RUNTIMES", "RUNTIMES"} {
		if re.BuildEnvs[key] != "17" {
			t.Errorf("canonical selected 17 must replace stale %s=%q", key, re.BuildEnvs[key])
		}
	}
}

// capability_id: rainbond.cnb-runtime.retired-selection-default
func TestSupportedVersionForbiddenByPolicyDoesNotFallBack(t *testing.T) {
	re := &build.Request{Lang: code.JavaMaven, BuildStrategy: "cnb", SourceDir: t.TempDir(), BuildEnvs: map[string]string{"BP_JVM_VERSION": "11"}, CNBVersionPolicy: &build.CNBVersionPolicy{Languages: map[string]build.CNBLanguagePolicy{"java": {AllowedVersions: []string{"17"}, DefaultVersion: "17"}}}}
	if err := applyVersionPolicy(re); err == nil || !strings.Contains(err.Error(), "not allowed") {
		t.Fatalf("supported administrator-forbidden version must remain rejected, got %v", err)
	}
	if re.BuildEnvs["BP_JVM_VERSION"] != "11" {
		t.Fatal("a forbidden selection must not be rewritten to bypass policy")
	}
}

// capability_id: rainbond.cnb-runtime.retired-selection-default
func TestRetiredVersionRequiresAnActualAllowedDeclaredDefault(t *testing.T) {
	for _, test := range []struct {
		name   string
		policy build.CNBLanguagePolicy
	}{
		{"no default", build.CNBLanguagePolicy{AllowedVersions: []string{"17"}}},
		{"default absent from inventory", build.CNBLanguagePolicy{AllowedVersions: []string{"999"}, DefaultVersion: "999"}},
		{"default administratively denied", build.CNBLanguagePolicy{AllowedVersions: []string{"11"}, DefaultVersion: "17"}},
		{"explicit empty allowed set", build.CNBLanguagePolicy{AllowedVersions: []string{}, DefaultVersion: "17"}},
	} {
		t.Run(test.name, func(t *testing.T) {
			re := &build.Request{Lang: code.JavaMaven, BuildStrategy: "cnb", SourceDir: t.TempDir(), BuildEnvs: map[string]string{"BP_JVM_VERSION": "7"}, CNBVersionPolicy: &build.CNBVersionPolicy{Languages: map[string]build.CNBLanguagePolicy{"java": test.policy}}}
			if err := applyVersionPolicy(re); err == nil {
				t.Fatal("retired selection must not invent an unavailable or forbidden default")
			}
		})
	}
}

// capability_id: rainbond.cnb-runtime.retired-selection-default
func TestRetiredPHPVersionCannotBypassUnsupportedArchitecture(t *testing.T) {
	re := &build.Request{Lang: code.PHP, BuildStrategy: "cnb", Arch: "arm64", SourceDir: t.TempDir(), BuildEnvs: map[string]string{"BP_PHP_VERSION": "7.4"}}
	if err := applyVersionPolicy(re); err == nil || !strings.Contains(err.Error(), "architecture") {
		t.Fatalf("PHP arm64 capability must remain rejected, got %v", err)
	}
}

// capability_id: rainbond.cnb-runtime.retired-selection-default
func TestRetiredGoSelectionManagedCurrentInventory(t *testing.T) {
	re := &build.Request{Lang: code.Golang, BuildStrategy: "cnb", SourceDir: t.TempDir(), BuildEnvs: map[string]string{"BP_GO_VERSION": "1.25"}}
	inventory := []code.CNBVersion{{Version: "1.26", Default: true}, {Version: "1.27"}}
	result, err := resolveVersionWithInventory(re, versionPolicyRules[code.Golang], inventory)
	if err != nil || result.requested != "1.25" || result.actual != "1.26" || !result.fallback {
		t.Fatalf("old 1.25 must select the declared available 1.26, got %+v %v", result, err)
	}
	re.BuildEnvs["BP_GO_VERSION"] = "1.27"
	result, err = resolveVersionWithInventory(re, versionPolicyRules[code.Golang], inventory)
	if err != nil || result.actual != "1.27" || result.fallback {
		t.Fatalf("an available manual 1.27 must remain selected, got %+v %v", result, err)
	}
}

// capability_id: rainbond.cnb-runtime.retired-selection-default
func TestRetiredNodeSelectionUsesDeclaredPolicyDefaultWithoutRelaxingProjectParser(t *testing.T) {
	re := &build.Request{Lang: code.Nodejs, BuildStrategy: "cnb", SourceDir: t.TempDir(), BuildEnvs: map[string]string{"CNB_NODE_VERSION": "16.20.2"}}
	err := applyVersionPolicy(re)
	if !assertUnknownDefaultRejected(t, re, err) {
		if err != nil {
			t.Fatal(err)
		}
		if re.Runtime != constants.DefaultCNBVersion("nodejs") {
			t.Fatalf("retired setting did not use current Node default: %q", re.Runtime)
		}
	}
	dir := t.TempDir()
	if err := os.WriteFile(filepath.Join(dir, "package.json"), []byte(`{"engines":{"node":"16.x"}}`), 0644); err != nil {
		t.Fatal(err)
	}
	if _, err := code.CheckRuntimeByStrategy(dir, code.Nodejs, "cnb"); err != code.ErrRuntimeNotSupport {
		t.Fatalf("project constraint checking must remain strict, got %v", err)
	}
}

// capability_id: rainbond.cnb-runtime.retired-selection-default
func TestBuilderBuildUsesResolvedVersionInJobRuntimeAliasesAndUserLog(t *testing.T) {
	usePackageWorkspaceTestDB(t)
	dir := t.TempDir()
	source := []byte("module example.invalid/fallback\n\ngo 1.23.0\n")
	if err := os.WriteFile(filepath.Join(dir, "go.mod"), source, 0644); err != nil {
		t.Fatal(err)
	}
	if _, err := code.CheckRuntimeByStrategy(dir, code.Golang, "cnb"); err != nil {
		t.Fatalf("early parser unexpectedly blocked compatible Go source: %v", err)
	}
	logs := make(chan []byte, 200)
	want := constants.DefaultCNBVersion("golang")
	observed := false
	ctrl := &mockJobCtrl{execJobFn: func(_ context.Context, pod *corev1.Pod, _ io.Writer, _ *channels.RingChannel) error {
		observed = true
		if got := pod.Annotations["cnb-bp-go-version"]; got != want {
			t.Errorf("job actual Go annotation=%q, want %q", got, want)
		}
		return fmt.Errorf("fixture stops after observing the real build job inputs")
	}}
	request := &build.Request{Lang: code.Golang, BuildStrategy: "cnb", SourceDir: dir, Arch: "amd64", ServiceID: "fallback", DeployVersion: "test", RbdNamespace: "ns", BuildEnvs: map[string]string{"BP_GO_VERSION": "1.0", "BUILD_GOVERSION": "1.0", "GOVERSION": "1.0"}, Logger: event.NewLogger("fallback-test", logs)}
	_, err := newTestBuilder(ctrl).Build(request)
	if RuntimeCapabilities().Languages["golang"].State != "verified" {
		assertUnknownDefaultRejected(t, request, err)
		if observed {
			t.Fatal("unknown fallback reached the build job")
		}
		if got, readErr := os.ReadFile(filepath.Join(dir, "go.mod")); readErr != nil || string(got) != string(source) {
			t.Fatal("unknown fallback changed project requirements")
		}
		return
	}
	if err == nil || !observed {
		t.Fatalf("expected the controlled actual-job stop after policy, observed=%v err=%v", observed, err)
	}
	if request.Runtime != want || request.BuildEnvs["BP_GO_VERSION"] != want || request.BuildEnvs["GOVERSION"] != want {
		t.Fatalf("build info/envs did not keep actual version: runtime=%q envs=%v", request.Runtime, request.BuildEnvs)
	}
	if got, err := os.ReadFile(filepath.Join(dir, "go.mod")); err != nil || string(got) != string(source) {
		t.Fatalf("fallback must not rewrite repository requirements: %q %v", got, err)
	}
	found := false
	human := false
	for _, entry := range readCNBMessages(t, logs) {
		if entry["requested_version"] == "1.0" && entry["actual_version"] == want && strings.Contains(entry["message"], "actual="+want) {
			found = true
		}
		if strings.Contains(entry["message"], "不在当前构建环境，已自动使用默认版本 "+want) {
			human = true
			t.Logf("actual user build log: %s", entry["message"])
		}
	}
	if !human {
		t.Fatal("retired fallback must explain the reason and actual default in user-facing build logs")
	}
	if !found {
		t.Fatal("user build log did not preserve the original requested and actual resolved version")
	}
}

// capability_id: rainbond.cnb-runtime.retired-selection-default
func TestRuntimeNormalizationIsNotLoggedAsRetirement(t *testing.T) {
	logs := make(chan []byte, 10)
	re := &build.Request{Lang: code.Python, BuildStrategy: "cnb", SourceDir: t.TempDir(), BuildEnvs: map[string]string{"BP_CPYTHON_VERSION": "python-3.11.9"}, Logger: event.NewLogger("normalization", logs)}
	if err := applyVersionPolicy(re); err != nil {
		t.Fatal(err)
	}
	if re.Runtime != "3.11" {
		t.Fatalf("patch normalization changed supported minor: %q", re.Runtime)
	}
	for _, entry := range readCNBMessages(t, logs) {
		if strings.Contains(entry["message"], "已自动使用默认版本") {
			t.Fatal("supported patch normalization must not be described as retirement")
		}
	}
}

// capability_id: rainbond.cnb-runtime.retired-selection-default
func TestRetiredVersionCannotInventDefaultFromInventoryWithoutOne(t *testing.T) {
	re := &build.Request{Lang: code.Golang, BuildStrategy: "cnb", SourceDir: t.TempDir(), BuildEnvs: map[string]string{"BP_GO_VERSION": "1.25"}}
	_, err := resolveVersionWithInventory(re, versionPolicyRules[code.Golang], []code.CNBVersion{{Version: "1.26"}, {Version: "1.27"}})
	if err == nil || !strings.Contains(err.Error(), "environment") {
		t.Fatalf("inventory without declared default must report capability failure, got %v", err)
	}
}

// capability_id: rainbond.cnb-runtime.retired-selection-default
func TestCombinedNodeCNBTypeUsesTheSameInventoryAndPolicy(t *testing.T) {
	for _, requested := range []string{"16.20.2", "20"} {
		t.Run(requested, func(t *testing.T) {
			re := &build.Request{Lang: code.Lang("Node.js,static"), BuildStrategy: "cnb", SourceDir: t.TempDir(), BuildEnvs: map[string]string{"CNB_NODE_VERSION": requested}}
			err := applyVersionPolicy(re)
			if code.MatchCNBVersion("nodejs", requested) == "" && assertUnknownDefaultRejected(t, re, err) {
				return
			}
			if err != nil {
				t.Fatal(err)
			}
			want := constants.DefaultCNBVersion("nodejs")
			if available := code.MatchCNBVersion("nodejs", requested); available != "" {
				want = available
			}
			if re.Runtime != want || re.BuildEnvs["BP_NODE_VERSION"] != want {
				t.Fatalf("combined actual Node entry did not select %q: runtime=%q env=%v", want, re.Runtime, re.BuildEnvs)
			}
		})
	}
	forbidden := ""
	for _, runtime := range code.GetCNBVersions("nodejs") {
		if runtime.Version != constants.DefaultCNBVersion("nodejs") {
			forbidden = runtime.Version
			break
		}
	}
	if forbidden == "" {
		t.Fatal("administrator denial test requires a real current non-default runtime")
	}
	re := &build.Request{Lang: code.Lang("Node.js,static"), BuildStrategy: "cnb", SourceDir: t.TempDir(), BuildEnvs: map[string]string{"CNB_NODE_VERSION": forbidden}, CNBVersionPolicy: &build.CNBVersionPolicy{Languages: map[string]build.CNBLanguagePolicy{"nodejs": {AllowedVersions: []string{constants.DefaultCNBVersion("nodejs")}, DefaultVersion: constants.DefaultCNBVersion("nodejs")}}}}
	if err := applyVersionPolicy(re); err == nil || !strings.Contains(err.Error(), "not allowed") {
		t.Fatalf("combined Node language must reject a forbidden current version: %v", err)
	}
	if re.BuildEnvs["CNB_NODE_VERSION"] != forbidden {
		t.Fatal("a forbidden current selection must not be silently rewritten")
	}
	for _, allowed := range [][]string{nil, {}, {forbidden}} {
		denied := &build.Request{Lang: code.Lang("Node.js,static"), BuildStrategy: "cnb", SourceDir: t.TempDir(), BuildEnvs: map[string]string{"CNB_NODE_VERSION": "16.20.2"}, CNBVersionPolicy: &build.CNBVersionPolicy{Languages: map[string]build.CNBLanguagePolicy{"nodejs": {AllowedVersions: allowed, DefaultVersion: constants.DefaultCNBVersion("nodejs")}}}}
		if err := applyVersionPolicy(denied); err == nil {
			t.Fatal("retired Node selection must reject absent, empty, or default-denying administrator allow lists")
		}
	}
	permitted := &build.Request{Lang: code.Lang("Node.js,static"), BuildStrategy: "cnb", SourceDir: t.TempDir(), BuildEnvs: map[string]string{"CNB_NODE_VERSION": "16.20.2"}, CNBVersionPolicy: &build.CNBVersionPolicy{Languages: map[string]build.CNBLanguagePolicy{"nodejs": {AllowedVersions: []string{constants.DefaultCNBVersion("nodejs")}, DefaultVersion: constants.DefaultCNBVersion("nodejs")}}}}
	err := applyVersionPolicy(permitted)
	if assertUnknownDefaultRejected(t, permitted, err) {
		return
	}
	if err != nil || permitted.Runtime != constants.DefaultCNBVersion("nodejs") {
		t.Fatalf("retired version must use the administrator-permitted actual default: %q %v", permitted.Runtime, err)
	}
}

func TestPresentPolicyCannotOmitCurrentLanguageOrAllowSet(t *testing.T) {
	for _, languages := range []map[string]build.CNBLanguagePolicy{{"python": {AllowedVersions: []string{"3.11"}}}, {"golang": {DefaultVersion: constants.DefaultCNBVersion("golang")}}} {
		re := &build.Request{Lang: code.Golang, BuildStrategy: "cnb", SourceDir: t.TempDir(), BuildEnvs: map[string]string{"BP_GO_VERSION": "1.0"}, CNBVersionPolicy: &build.CNBVersionPolicy{Version: 1, Languages: languages}}
		if err := applyVersionPolicy(re); err == nil {
			t.Fatal("incomplete administrator policy must fail closed")
		}
	}
}
