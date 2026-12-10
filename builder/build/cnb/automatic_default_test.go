package cnb

import (
	"context"
	"encoding/json"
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
	"github.com/goodrain/rainbond/util/cnbruntime"
	"github.com/goodrain/rainbond/util/constants"
	corev1 "k8s.io/api/core/v1"
)

func TestUnknownCapabilityGuardsServerResolvedDefaultsInRealBuildChain(t *testing.T) {
	usePackageWorkspaceTestDB(t)
	t.Setenv("CNB_BUILDER_IMAGE", "custom.example/unverified:mutable")
	for _, tc := range []struct {
		name                 string
		envs                 map[string]string
		hasPackage, allowJob bool
	}{
		{"old-empty-env-no-project", map[string]string{}, false, false},
		{"old-empty-env-empty-package", map[string]string{}, true, false},
		{"retired-explicit-no-marker", map[string]string{"CNB_NODE_VERSION": "0.0.1"}, true, false},
		{"user-marker-without-version", map[string]string{"CNB_RUNTIME_VERSION_SOURCE": "user"}, true, false},
		{"supported-explicit-no-marker", map[string]string{"CNB_NODE_VERSION": constants.DefaultCNBVersion("nodejs")}, true, true},
	} {
		t.Run(tc.name, func(t *testing.T) {
			dir := t.TempDir()
			if tc.hasPackage {
				if err := os.WriteFile(filepath.Join(dir, "package.json"), []byte(`{}`), 0600); err != nil {
					t.Fatal(err)
				}
			}
			observed := false
			ctrl := &mockJobCtrl{execJobFn: func(_ context.Context, _ *corev1.Pod, _ io.Writer, _ *channels.RingChannel) error {
				observed = true
				return fmt.Errorf("fixture stopped at real Job boundary")
			}}
			request := &build.Request{Lang: code.Nodejs, BuildStrategy: "cnb", SourceDir: dir, Arch: "amd64", ServiceID: "unknown", DeployVersion: "test", RbdNamespace: "ns", BuildEnvs: tc.envs, Logger: event.NewLogger("unknown-default", make(chan []byte, 200))}
			_, err := newTestBuilder(ctrl).Build(request)
			if tc.allowJob {
				if request.CNBDefaultUsed {
					t.Fatal("explicit available request was classified as a default")
				}
				if !observed || err == nil || !strings.Contains(err.Error(), "fixture stopped") {
					t.Fatalf("explicit available legacy request lost compatibility: observed=%v err=%v", observed, err)
				}
				return
			}
			if observed || err == nil || !strings.Contains(err.Error(), "capability is unknown") {
				t.Fatalf("server-resolved default escaped unknown capability: observed=%v err=%v", observed, err)
			}
		})
	}
}

func TestDefaultUseFlagIsWorkerOnly(t *testing.T) {
	var request build.Request
	if err := json.Unmarshal([]byte(`{"CNBDefaultUsed":true}`), &request); err != nil {
		t.Fatal(err)
	}
	if request.CNBDefaultUsed {
		t.Fatal("client payload populated the server resolution flag")
	}
	request.CNBDefaultUsed = true
	body, err := json.Marshal(request)
	if err != nil {
		t.Fatal(err)
	}
	if strings.Contains(string(body), "CNBDefaultUsed") {
		t.Fatal("worker-only resolution leaked into request JSON")
	}
}

func TestUnknownCapabilityKeepsAllSixExplicitAvailableVersionsCompatible(t *testing.T) {
	t.Setenv("CNB_BUILDER_IMAGE", "custom.example/unverified:mutable")
	for _, lang := range []code.Lang{code.JavaMaven, code.Nodejs, code.Python, code.Golang, code.NetCore, code.PHP} {
		rule := versionPolicyRules[lang]
		version := constants.DefaultCNBVersion(rule.policyKey)
		request := &build.Request{Lang: lang, BuildStrategy: "cnb", SourceDir: t.TempDir(), BuildEnvs: map[string]string{rule.explicitKeys[0]: version}}
		if err := applyVersionPolicy(request); err != nil || request.Runtime != version || request.CNBDefaultUsed {
			t.Fatalf("explicit %s/%s must remain compatible: runtime=%q default=%v err=%v", lang, version, request.Runtime, request.CNBDefaultUsed, err)
		}
	}
}

func TestSavedAvailableVersionsSurviveDefaultChangesAcrossSixLanguages(t *testing.T) {
	for _, tc := range []struct {
		lang        code.Lang
		saved, next string
	}{
		{code.JavaMaven, "8", "17"}, {code.Nodejs, "22.22.0", "24.13.0"},
		{code.Golang, "1.24", "1.25"}, {code.Python, "3.13", "3.14"},
		{code.NetCore, "8.0", "10.0"}, {code.PHP, "8.2", "8.3"},
	} {
		for _, source := range []string{"default", "user", ""} {
			t.Run(string(tc.lang)+"/"+source, func(t *testing.T) {
				rule := versionPolicyRules[tc.lang]
				request := &build.Request{Lang: tc.lang, SourceDir: t.TempDir(), BuildEnvs: map[string]string{rule.explicitKeys[0]: tc.saved, "CNB_RUNTIME_VERSION_SOURCE": source}, CNBVersionPolicy: &build.CNBVersionPolicy{Languages: map[string]build.CNBLanguagePolicy{rule.policyKey: {AllowedVersions: []string{tc.saved, tc.next}, DefaultVersion: tc.next}}}}
				result, err := resolveVersionWithInventory(request, rule, []code.CNBVersion{{Version: tc.saved}, {Version: tc.next, Default: true}})
				if err != nil || result.actual != tc.saved || result.usesDefault || result.fallback {
					t.Fatalf("default provenance must not mean permanent tracking: %+v %v", result, err)
				}
			})
		}
	}
}

// Legacy builds must assert rejection of inferred defaults; the same tests run
// their alias/log assertions with real generated release inputs in the overlay.
func assertUnknownDefaultRejected(t *testing.T, request *build.Request, err error) bool {
	t.Helper()
	rule := versionPolicyRules[effectiveVersionPolicyLanguage(request.Lang)]
	if RuntimeCapabilities().Languages[rule.policyKey].State == "verified" {
		return false
	}
	if err == nil || !strings.Contains(err.Error(), "capability is unknown") {
		t.Fatalf("unverified default must be rejected, got %v", err)
	}
	if request.Runtime != "" || request.BuildEnvs["CNB_RUNTIME_RESOLVED"] != "" {
		t.Fatal("unknown default must not be recorded as an actual resolved runtime")
	}
	return true
}

// capability_id: rainbond.cnb.php-noble-defaults
func TestGeneratedRuntimeCapabilitiesDriveActualAutomaticSelection(t *testing.T) {
	t.Setenv("CNB_BUILDER_IMAGE", "")
	t.Setenv("CNB_RUN_IMAGE", "")
	capabilities := RuntimeCapabilities()
	for _, lang := range []code.Lang{code.JavaMaven, code.Nodejs, code.Python, code.Golang, code.NetCore, code.PHP} {
		rule := versionPolicyRules[lang]
		capability := capabilities.Languages[rule.policyKey]
		current := constants.DefaultCNBVersion(rule.policyKey)
		request := &build.Request{Lang: lang, BuildStrategy: "cnb", Arch: "amd64", SourceDir: t.TempDir(), BuildEnvs: map[string]string{rule.explicitKeys[0]: "0.0.1", "CNB_RUNTIME_VERSION_SOURCE": "default"}, CNBVersionPolicy: &build.CNBVersionPolicy{Languages: map[string]build.CNBLanguagePolicy{rule.policyKey: {AllowedVersions: []string{current}, DefaultVersion: current, RuntimeIdentity: capability.Identity}}}}
		if lang == code.PHP && (constants.PHPCNBBuilderImage != DefaultPHPCNBBuilder || constants.PHPCNBRunImage != DefaultPHPCNBRunImage) {
			// The checked-in pre-migration catalog describes a Jammy pair. Until
			// real Noble output regenerates it, those SDK claims must not be
			// promoted to verified capability for the new shared default.
			if capability.State != "unknown" || capability.Identity != "" {
				t.Fatalf("new PHP default inherited stale generated capability: %+v", capability)
			}
			if !assertUnknownDefaultRejected(t, request, applyVersionPolicy(request)) {
				t.Fatal("stale PHP inventory allowed automatic Noble selection")
			}
			continue
		}
		if capability.State != "verified" || capability.Identity == "" {
			t.Fatalf("generated release %s not bound to final chaos configuration: %+v", rule.policyKey, capability)
		}
		if err := applyVersionPolicy(request); err != nil || request.Runtime != current || request.BuildEnvs["CNB_RUNTIME_REQUESTED"] != "0.0.1" || !request.CNBDefaultUsed {
			t.Fatalf("actual %s automatic selection: %+v %v", lang, request, err)
		}
		jobCapability := runtimeCapabilityForImages(rule.policyKey, GetCNBBuilderImageForLanguage(lang), GetCNBRunImageForLanguage(lang))
		if jobCapability.Identity != capability.Identity {
			t.Fatalf("endpoint and final Job disagree for %s", lang)
		}
	}
	snapshot := capabilities.Languages["nodejs"]
	t.Setenv("CNB_BUILDER_IMAGE", "custom.example/changed:mutable")
	if err := guardRuntimeCapability(&build.Request{CNBVersionPolicy: &build.CNBVersionPolicy{Languages: map[string]build.CNBLanguagePolicy{"nodejs": {RuntimeIdentity: snapshot.Identity}}}}, "nodejs", RuntimeCapabilities().Languages["nodejs"], false); err == nil {
		t.Fatal("post-snapshot configuration change must reject the queued identity")
	}
}

// capability_id: rainbond.cnb-runtime.default-consistency
func TestRuntimeCapabilityGuardPreservesExplicitLegacyAndRejectsStaleOfficialIdentity(t *testing.T) {
	request := &build.Request{BuildEnvs: map[string]string{"CNB_NODE_VERSION": "24.13.0"}}
	if err := guardRuntimeCapability(request, "nodejs", cnbruntime.Language{State: "unknown"}, false); err != nil {
		t.Fatalf("missing old release hashes must not block explicit legacy builds: %v", err)
	}
	request.BuildEnvs["CNB_RUNTIME_VERSION_SOURCE"] = "default"
	if err := guardRuntimeCapability(request, "nodejs", cnbruntime.Language{State: "unknown"}, true); err == nil {
		t.Fatal("unknown capability must not auto-correct a default")
	}
	request.CNBVersionPolicy = &build.CNBVersionPolicy{Languages: map[string]build.CNBLanguagePolicy{"nodejs": {RuntimeIdentity: "old"}}}
	if err := guardRuntimeCapability(request, "nodejs", cnbruntime.Language{State: "verified", Identity: "new"}, true); err == nil {
		t.Fatal("queued old identity must not build against another Builder")
	}
	if err := guardRuntimeCapability(request, "nodejs", cnbruntime.Language{State: "verified", Identity: "old"}, true); err != nil {
		t.Fatal(err)
	}
}

func TestRetiredDetectedNodeVersionUsesCurrentAllowedDefault(t *testing.T) {
	for _, tc := range []struct{ name, cached, current string }{
		{"upgrade-while-old-version-still-supported", "24.13.0", "24.23.0"},
		{"rollback-cached-new-default", "24.23.0", "24.13.0"},
	} {
		t.Run(tc.name, func(t *testing.T) {
			request := &build.Request{Lang: code.Nodejs, SourceDir: t.TempDir(), BuildEnvs: map[string]string{
				"CNB_NODE_VERSION": tc.cached, "BUILD_NODE_VERSION_SOURCE": "default"},
				CNBVersionPolicy: &build.CNBVersionPolicy{Languages: map[string]build.CNBLanguagePolicy{
					"nodejs": {AllowedVersions: []string{tc.current}, DefaultVersion: tc.current}}}}
			inventory := []code.CNBVersion{{Version: tc.current, Default: true}}
			actual, err := resolveVersionWithInventory(request, versionPolicyRules[code.Nodejs], inventory)
			if err != nil || actual.actual != tc.current || actual.requested != tc.cached || !actual.fallback || !actual.usesDefault {
				t.Fatalf("automatic value is not a user pin: actual=%+v error=%v", actual, err)
			}
		})
	}
}

func TestAutomaticDefaultReconcilesAllSixLanguageAliases(t *testing.T) {
	for _, tc := range []struct {
		lang         code.Lang
		old, current string
	}{
		{code.JavaMaven, "11", "17"}, {code.Nodejs, "24.13.0", "24.23.0"}, {code.Golang, "1.24", "1.25"},
		{code.Python, "3.13", "3.14"}, {code.NetCore, "8.0", "10.0"}, {code.PHP, "8.2", "8.3"},
	} {
		t.Run(string(tc.lang), func(t *testing.T) {
			rule := versionPolicyRules[tc.lang]
			request := &build.Request{Lang: tc.lang, SourceDir: t.TempDir(), BuildEnvs: map[string]string{rule.explicitKeys[0]: tc.old, "CNB_RUNTIME_VERSION_SOURCE": "default"},
				CNBVersionPolicy: &build.CNBVersionPolicy{Languages: map[string]build.CNBLanguagePolicy{rule.policyKey: {AllowedVersions: []string{tc.current}, DefaultVersion: tc.current}}}}
			actual, err := resolveVersionWithInventory(request, rule, []code.CNBVersion{{Version: tc.current, Default: true}})
			if err != nil || actual.actual != tc.current || actual.requested != tc.old || !actual.usesDefault {
				t.Fatalf("automatic %s selection: %+v %v", tc.lang, actual, err)
			}
		})
	}
}

func TestAutomaticNodeDefaultCannotBypassProjectConstraint(t *testing.T) {
	directory := t.TempDir()
	if err := os.WriteFile(filepath.Join(directory, "package.json"), []byte(`{"engines":{"node":">=24 <25"}}`), 0600); err != nil {
		t.Fatal(err)
	}
	for _, source := range []string{"default", "user"} {
		request := &build.Request{Lang: code.Nodejs, SourceDir: directory, BuildEnvs: map[string]string{
			"CNB_NODE_VERSION": "16.20.2", "BUILD_NODE_VERSION_SOURCE": source},
			CNBVersionPolicy: &build.CNBVersionPolicy{Languages: map[string]build.CNBLanguagePolicy{
				"nodejs": {AllowedVersions: []string{"22.22.0"}, DefaultVersion: "22.22.0"}}}}
		if actual, err := resolveVersionWithInventory(request, versionPolicyRules[code.Nodejs], []code.CNBVersion{{Version: "22.22.0", Default: true}}); err == nil {
			t.Fatalf("%s marker must not turn a project24 requirement into22: %+v", source, actual)
		}
	}
}

func TestAutomaticDefaultUsesAllowedDefaultWithinProjectRange(t *testing.T) {
	directory := t.TempDir()
	if err := os.WriteFile(filepath.Join(directory, "package.json"), []byte(`{"engines":{"node":">=24 <25"}}`), 0600); err != nil {
		t.Fatal(err)
	}
	request := &build.Request{Lang: code.Nodejs, SourceDir: directory, BuildEnvs: map[string]string{"CNB_NODE_VERSION": "0.0.1", "CNB_RUNTIME_VERSION_SOURCE": "default"}, CNBVersionPolicy: &build.CNBVersionPolicy{Languages: map[string]build.CNBLanguagePolicy{"nodejs": {AllowedVersions: []string{"24.13.0"}, DefaultVersion: "24.13.0"}}}}
	actual, err := resolveVersionWithInventory(request, versionPolicyRules[code.Nodejs], []code.CNBVersion{{Version: "24.13.0"}, {Version: "24.23.0"}})
	if err != nil || actual.actual != "24.13.0" || actual.requested != "0.0.1" || !actual.usesDefault {
		t.Fatalf("project range must validate the allowed default, not silently pin the highest: %+v %v", actual, err)
	}
}

func TestChangedProjectCanOnlyReplaceSavedVersionWithCompatibleAllowedDefault(t *testing.T) {
	for _, source := range []string{"default", "user", ""} {
		directory := t.TempDir()
		if err := os.WriteFile(filepath.Join(directory, "package.json"), []byte(`{"engines":{"node":">=24 <25"}}`), 0600); err != nil {
			t.Fatal(err)
		}
		request := &build.Request{Lang: code.Nodejs, SourceDir: directory, BuildEnvs: map[string]string{"CNB_NODE_VERSION": "22.22.0", "CNB_RUNTIME_VERSION_SOURCE": source}, CNBVersionPolicy: &build.CNBVersionPolicy{Languages: map[string]build.CNBLanguagePolicy{"nodejs": {AllowedVersions: []string{"22.22.0", "24.13.0", "24.23.0"}, DefaultVersion: "24.13.0"}}}}
		result, err := resolveVersionWithInventory(request, versionPolicyRules[code.Nodejs], []code.CNBVersion{{Version: "22.22.0"}, {Version: "24.13.0", Default: true}, {Version: "24.23.0"}})
		if err != nil || result.actual != "24.13.0" || !result.usesDefault || result.fallback {
			t.Fatalf("changed project must use the compatible allowed default: %+v %v", result, err)
		}
	}
}

func TestWorkerBuildAcceptsNodeProjectWithLowerBoundEngine(t *testing.T) {
	usePackageWorkspaceTestDB(t)
	for _, spec := range []string{">=18", ">=18.0.0", ">=20"} {
		t.Run(spec, func(t *testing.T) {
			dir := t.TempDir()
			body, _ := json.Marshal(map[string]interface{}{"name": "range-project", "engines": map[string]string{"node": spec}})
			if err := os.WriteFile(filepath.Join(dir, "package.json"), body, 0600); err != nil {
				t.Fatal(err)
			}
			want := constants.DefaultCNBVersion("nodejs")
			observed := false
			ctrl := &mockJobCtrl{execJobFn: func(_ context.Context, pod *corev1.Pod, _ io.Writer, _ *channels.RingChannel) error {
				observed = true
				if pod.Annotations["cnb-bp-node-version"] != want {
					t.Errorf("actual Job lost selected compatible runtime")
				}
				return fmt.Errorf("range fixture stopped at real Job boundary")
			}}
			request := &build.Request{Lang: code.Nodejs, BuildStrategy: "cnb", SourceDir: dir, Arch: "amd64", ServiceID: "range-project", DeployVersion: "test", RbdNamespace: "ns", BuildEnvs: map[string]string{"CNB_NODE_VERSION": want}, Logger: event.NewLogger("range-project", make(chan []byte, 200)), CNBVersionPolicy: &build.CNBVersionPolicy{Languages: map[string]build.CNBLanguagePolicy{"nodejs": {AllowedVersions: []string{want}, DefaultVersion: want}}}}
			_, err := newTestBuilder(ctrl).Build(request)
			if !observed || request.Runtime == "" || request.Runtime != want || err == nil || !strings.Contains(err.Error(), "range fixture stopped") {
				t.Fatalf("compatible lower-bound project rejected: runtime=%q observed=%v error=%v", request.Runtime, observed, err)
			}
		})
	}
}

func TestAutomaticRuntimeHonorsPHPAndPythonProjectConstraints(t *testing.T) {
	for _, tc := range []struct {
		lang                code.Lang
		file, body, current string
		valid               bool
	}{
		{code.PHP, "composer.json", `{"require":{"php":">=8.1 <9"}}`, "8.3", true},
		{code.PHP, "composer.json", `{"require":{"php":"~8.1.0"}}`, "8.3", false},
		{code.Python, ".python-version", "3.13", "3.14", false},
		{code.Python, "pyproject.toml", "[project]\nrequires-python = \">=3.13,<3.15\"\n", "3.14", true},
		{code.Python, "pyproject.toml", "[project]\nrequires-python = \">=3.13,<3.14\"\n", "3.14", false},
		{code.Golang, "go.mod", "module example\ngo 1.25.9\n", "1.25", false},
		{code.Golang, "go.mod", "module example\ngo 1.24.9\n", "1.25", true},
	} {
		t.Run(string(tc.lang)+tc.file+tc.body, func(t *testing.T) {
			dir := t.TempDir()
			if err := os.WriteFile(filepath.Join(dir, tc.file), []byte(tc.body), 0600); err != nil {
				t.Fatal(err)
			}
			rule := versionPolicyRules[tc.lang]
			request := &build.Request{Lang: tc.lang, SourceDir: dir, BuildEnvs: map[string]string{"CNB_RUNTIME_VERSION_SOURCE": "default"}, CNBVersionPolicy: &build.CNBVersionPolicy{Languages: map[string]build.CNBLanguagePolicy{rule.policyKey: {AllowedVersions: []string{tc.current}, DefaultVersion: tc.current}}}}
			actual, err := resolveVersionWithInventory(request, rule, []code.CNBVersion{{Version: tc.current, Default: true}})
			if (err == nil) != tc.valid {
				t.Fatalf("project validation: %+v %v want valid=%v", actual, err, tc.valid)
			}
		})
	}
}

func TestAutomaticNodeDefaultStillRejectsForbiddenOrMissingDefault(t *testing.T) {
	for _, allowed := range [][]string{{}, {"22.22.0"}} {
		request := &build.Request{Lang: code.Nodejs, SourceDir: t.TempDir(), BuildEnvs: map[string]string{
			"CNB_NODE_VERSION": "24.13.0", "BUILD_NODE_VERSION_SOURCE": "default"},
			CNBVersionPolicy: &build.CNBVersionPolicy{Languages: map[string]build.CNBLanguagePolicy{
				"nodejs": {AllowedVersions: allowed, DefaultVersion: "24.23.0"}}}}
		if _, err := resolveVersionWithInventory(request, versionPolicyRules[code.Nodejs], []code.CNBVersion{{Version: "24.13.0"}, {Version: "24.23.0"}}); err == nil {
			t.Fatal("automatic provenance never grants administrator permission")
		}
	}
	request := &build.Request{Lang: code.Nodejs, SourceDir: t.TempDir(), BuildEnvs: map[string]string{
		"CNB_NODE_VERSION": "24.13.0", "BUILD_NODE_VERSION_SOURCE": "user"},
		CNBVersionPolicy: &build.CNBVersionPolicy{Languages: map[string]build.CNBLanguagePolicy{
			"nodejs": {AllowedVersions: []string{"24.23.0"}, DefaultVersion: "24.23.0"}}}}
	if _, err := resolveVersionWithInventory(request, versionPolicyRules[code.Nodejs], []code.CNBVersion{{Version: "24.13.0"}, {Version: "24.23.0"}}); err == nil || !strings.Contains(err.Error(), "not allowed") {
		t.Fatalf("explicit current selection remains forbidden: %v", err)
	}
}

// A legacy release trusts only its compiled default images; an operator override
// of either image leaves the catalog unknown so automatic defaults stay blocked.
func TestLegacyReleaseVerifiesOnlyCompiledDefaultImages(t *testing.T) {
	if constants.CNBReleaseVersion != cnbruntime.LegacyRelease {
		t.Skip("generated release pins images by digest")
	}
	t.Setenv("CNB_BUILDER_IMAGE", "")
	t.Setenv("CNB_RUN_IMAGE", "")
	for key, value := range RuntimeCapabilities().Languages {
		if value.State != "verified" || value.Identity == "" {
			t.Fatalf("legacy %s with compiled defaults must be verified: %+v", key, value)
		}
	}
	for _, env := range []string{"CNB_BUILDER_IMAGE", "CNB_RUN_IMAGE"} {
		t.Run(env, func(t *testing.T) {
			t.Setenv(env, "custom.example/changed:mutable")
			for key, value := range RuntimeCapabilities().Languages {
				if value.State != "unknown" || value.Identity != "" {
					t.Fatalf("legacy %s with %s override must stay unknown: %+v", key, env, value)
				}
			}
		})
	}
}
