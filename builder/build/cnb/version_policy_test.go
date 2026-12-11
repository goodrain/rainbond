package cnb

import (
	"os"
	"path/filepath"
	"testing"

	"github.com/goodrain/rainbond/builder/build"
	"github.com/goodrain/rainbond/builder/parser/code"
	"github.com/goodrain/rainbond/util/constants"
)

func TestResolveExplicitVersionUsesPolicyAndNormalization(t *testing.T) {
	re := &build.Request{
		Lang:          code.Python,
		BuildStrategy: "cnb",
		BuildEnvs: map[string]string{
			"BUILD_RUNTIMES": "python-3.11.9",
		},
		CNBVersionPolicy: &build.CNBVersionPolicy{
			Version: 1,
			Languages: map[string]build.CNBLanguagePolicy{
				"python": {
					LangKey:         "python",
					AllowedVersions: []string{"3.10", "3.11"},
					DefaultVersion:  "3.10",
				},
			},
		},
	}

	if err := applyVersionPolicy(re); err != nil {
		t.Fatalf("applyVersionPolicy returned error: %v", err)
	}
	if got := re.BuildEnvs["BP_CPYTHON_VERSION"]; got != "3.11" {
		t.Fatalf("expected BP_CPYTHON_VERSION=3.11, got %q", got)
	}
	if got := re.BuildEnvs["BUILD_RUNTIMES"]; got != "3.11" {
		t.Fatalf("expected BUILD_RUNTIMES=3.11, got %q", got)
	}
}

func TestResolveExplicitVersionRejectsDisallowedVersion(t *testing.T) {
	re := &build.Request{
		Lang:          code.Nodejs,
		BuildStrategy: "cnb",
		BuildEnvs: map[string]string{
			"CNB_NODE_VERSION": "20",
		},
		CNBVersionPolicy: &build.CNBVersionPolicy{
			Version: 1,
			Languages: map[string]build.CNBLanguagePolicy{
				"nodejs": {
					LangKey:         "node",
					AllowedVersions: []string{"24.13.0"},
					DefaultVersion:  "24.13.0",
				},
			},
		},
	}

	err := applyVersionPolicy(re)
	if err == nil {
		t.Fatal("expected disallowed explicit version to fail")
	}
}

func TestResolvePythonIgnoresRuntimeTxtAndUsesPolicyDefault(t *testing.T) {
	dir := t.TempDir()
	if err := os.WriteFile(filepath.Join(dir, "runtime.txt"), []byte("python-3.11.9"), 0644); err != nil {
		t.Fatalf("write runtime.txt: %v", err)
	}

	re := &build.Request{
		Lang:          code.Python,
		BuildStrategy: "cnb",
		SourceDir:     dir,
		BuildEnvs:     map[string]string{},
		CNBVersionPolicy: &build.CNBVersionPolicy{
			Version: 1,
			Languages: map[string]build.CNBLanguagePolicy{
				"python": {
					LangKey:         "python",
					AllowedVersions: []string{"3.10"},
					DefaultVersion:  "3.10",
				},
			},
		},
	}

	err := applyVersionPolicy(re)
	if assertUnknownDefaultRejected(t, re, err) {
		return
	}
	if err != nil {
		t.Fatalf("applyVersionPolicy returned error: %v", err)
	}
	if got := re.BuildEnvs["BP_CPYTHON_VERSION"]; got != "3.10" {
		t.Fatalf("expected python cnb to ignore runtime.txt and use policy default 3.10, got %q", got)
	}
}

func TestResolveDefaultVersionWhenNoExplicitOrSourceVersion(t *testing.T) {
	re := &build.Request{
		Lang:          code.JavaMaven,
		BuildStrategy: "cnb",
		SourceDir:     t.TempDir(),
		BuildEnvs:     map[string]string{},
		CNBVersionPolicy: &build.CNBVersionPolicy{
			Version: 1,
			Languages: map[string]build.CNBLanguagePolicy{
				"java": {
					LangKey:         "openJDK",
					AllowedVersions: []string{"11", "17"},
					DefaultVersion:  "17",
				},
			},
		},
	}

	err := applyVersionPolicy(re)
	if assertUnknownDefaultRejected(t, re, err) {
		return
	}
	if err != nil {
		t.Fatalf("applyVersionPolicy returned error: %v", err)
	}
	if got := re.BuildEnvs["BP_JVM_VERSION"]; got != "17" {
		t.Fatalf("expected BP_JVM_VERSION=17, got %q", got)
	}
}

func TestResolveOSSFallbackVersionWithoutPolicy(t *testing.T) {
	want := constants.DefaultCNBVersion("golang")
	if want == "" {
		t.Fatal("missing generated default for golang")
	}
	re := &build.Request{
		Lang:          code.Golang,
		BuildStrategy: "cnb",
		SourceDir:     t.TempDir(),
		BuildEnvs:     map[string]string{},
	}

	err := applyVersionPolicy(re)
	if assertUnknownDefaultRejected(t, re, err) {
		return
	}
	if err != nil {
		t.Fatalf("applyVersionPolicy returned error: %v", err)
	}
	if got := re.BuildEnvs["BP_GO_VERSION"]; got != want {
		t.Fatalf("expected BP_GO_VERSION=%q, got %q", want, got)
	}
}

func TestResolvePythonOSSFallbackVersionWithoutPolicy(t *testing.T) {
	want := constants.DefaultCNBVersion("python")
	if want == "" {
		t.Fatal("missing generated default for python")
	}
	re := &build.Request{
		Lang:          code.Python,
		BuildStrategy: "cnb",
		SourceDir:     t.TempDir(),
		BuildEnvs:     map[string]string{},
	}

	err := applyVersionPolicy(re)
	if assertUnknownDefaultRejected(t, re, err) {
		return
	}
	if err != nil {
		t.Fatalf("applyVersionPolicy returned error: %v", err)
	}
	if got := re.BuildEnvs["BP_CPYTHON_VERSION"]; got != want {
		t.Fatalf("expected BP_CPYTHON_VERSION=%q, got %q", want, got)
	}
	if got := re.BuildEnvs["BUILD_RUNTIMES"]; got != want {
		t.Fatalf("expected BUILD_RUNTIMES=%q, got %q", want, got)
	}
}

func TestResolveDotnetVersionFromSourceAndNormalization(t *testing.T) {
	versions := constants.CNBVersions("dotnet")
	if len(versions) == 0 {
		t.Fatal("missing generated versions for dotnet")
	}
	defaultVer := constants.DefaultCNBVersion("dotnet")
	targetVer := defaultVer
	allowed := make([]string, 0, len(versions))
	for _, v := range versions {
		allowed = append(allowed, v.Version)
		if !v.Default {
			targetVer = v.Version
		}
	}

	dir := t.TempDir()
	project := `<Project Sdk="Microsoft.NET.Sdk.Web">
  <PropertyGroup>
    <TargetFramework>net` + targetVer + `</TargetFramework>
  </PropertyGroup>
</Project>`
	if err := os.WriteFile(filepath.Join(dir, "demo.csproj"), []byte(project), 0644); err != nil {
		t.Fatalf("write csproj: %v", err)
	}

	re := &build.Request{
		Lang:          code.NetCore,
		BuildStrategy: "cnb",
		SourceDir:     dir,
		BuildEnvs:     map[string]string{},
		CNBVersionPolicy: &build.CNBVersionPolicy{
			Version: 1,
			Languages: map[string]build.CNBLanguagePolicy{
				"dotnet": {
					LangKey:         "dotnet",
					AllowedVersions: allowed,
					DefaultVersion:  defaultVer,
				},
			},
		},
	}

	if err := applyVersionPolicy(re); err != nil {
		t.Fatalf("applyVersionPolicy returned error: %v", err)
	}
	if got := re.BuildEnvs["BP_DOTNET_FRAMEWORK_VERSION"]; got != targetVer {
		t.Fatalf("expected BP_DOTNET_FRAMEWORK_VERSION=%s, got %q", targetVer, got)
	}
}

func TestResolveDotnetOSSFallbackVersionWithoutPolicy(t *testing.T) {
	want := constants.DefaultCNBVersion("dotnet")
	if want == "" {
		t.Fatal("missing generated default for dotnet")
	}
	re := &build.Request{
		Lang:          code.NetCore,
		BuildStrategy: "cnb",
		SourceDir:     t.TempDir(),
		BuildEnvs:     map[string]string{},
	}

	err := applyVersionPolicy(re)
	if assertUnknownDefaultRejected(t, re, err) {
		return
	}
	if err != nil {
		t.Fatalf("applyVersionPolicy returned error: %v", err)
	}
	if got := re.BuildEnvs["BP_DOTNET_FRAMEWORK_VERSION"]; got != want {
		t.Fatalf("expected BP_DOTNET_FRAMEWORK_VERSION=%q, got %q", want, got)
	}
}

func TestResolvePHPOssFallbackVersionWithoutPolicy(t *testing.T) {
	want := constants.DefaultCNBVersion("php")
	if want == "" {
		t.Fatal("missing generated default for php")
	}
	re := &build.Request{
		Lang:          code.PHP,
		BuildStrategy: "cnb",
		SourceDir:     t.TempDir(),
		BuildEnvs:     map[string]string{},
	}

	err := applyVersionPolicy(re)
	if assertUnknownDefaultRejected(t, re, err) {
		return
	}
	if err != nil {
		t.Fatalf("applyVersionPolicy returned error: %v", err)
	}
	if got := re.BuildEnvs["BP_PHP_VERSION"]; got != want {
		t.Fatalf("expected BP_PHP_VERSION=%q, got %q", want, got)
	}
}
