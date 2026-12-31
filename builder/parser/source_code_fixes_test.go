package parser

import (
	"os"
	"path/filepath"
	"strings"
	"testing"

	"github.com/goodrain/rainbond/builder/parser/code"
	"github.com/goodrain/rainbond/builder/parser/types"
	"github.com/goodrain/rainbond/builder/sources"
	"github.com/goodrain/rainbond/util/constants"
)

func TestSourceCodeParseCompositeDockerfileExposesDockerfilePortsSeparately(t *testing.T) {
	dir := t.TempDir()
	if err := os.WriteFile(filepath.Join(dir, "index.html"), []byte("<h1>hello</h1>"), 0644); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(dir, "Dockerfile"), []byte("FROM nginx:alpine\nEXPOSE 80/tcp 53/udp\n"), 0644); err != nil {
		t.Fatal(err)
	}

	p := CreateSourceCodeParse("", nil).(*SourceCodeParse)
	errs := p.parseSourceDir(dir, sources.CodeSourceInfo{BuildStrategy: "cnb"})
	if errs.IsFatalError() {
		t.Fatalf("unexpected fatal parse errors: %v", errs)
	}
	infos := p.GetServiceInfo()
	if len(infos) != 1 {
		t.Fatalf("expected 1 service info, got %d", len(infos))
	}
	info := infos[0]
	if !strings.Contains(string(info.Lang), string(code.Dockerfile)) || !strings.Contains(string(info.Lang), string(code.Static)) {
		t.Fatalf("expected composite dockerfile+static lang, got %q", info.Lang)
	}
	if len(info.Ports) != 1 || info.Ports[0].ContainerPort != 8080 {
		t.Fatalf("static default port should stay 8080 without mixing Dockerfile ports, got %+v", info.Ports)
	}
	dfPorts, ok := info.DockerfilePorts["Dockerfile"]
	if !ok {
		t.Fatalf("expected DockerfilePorts['Dockerfile'], got %+v", info.DockerfilePorts)
	}
	if len(dfPorts) != 2 || dfPorts[0].ContainerPort != 80 || dfPorts[0].Protocol != "http" || dfPorts[1].ContainerPort != 53 || dfPorts[1].Protocol != "udp" {
		t.Fatalf("unexpected DockerfilePorts['Dockerfile']: %+v", dfPorts)
	}
}

func TestSourceCodeParseRuntimeNotSupportIncludesLanguageDeclaredAndSupportedVersions(t *testing.T) {
	dir := t.TempDir()
	csproj := `<Project Sdk="Microsoft.NET.Sdk.Web"><PropertyGroup><TargetFramework>net8.0</TargetFramework></PropertyGroup></Project>`
	if err := os.WriteFile(filepath.Join(dir, "Demo.csproj"), []byte(csproj), 0644); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(dir, "Program.cs"), []byte("Console.WriteLine(\"hi\");"), 0644); err != nil {
		t.Fatal(err)
	}

	p := CreateSourceCodeParse("", nil).(*SourceCodeParse)
	errs := p.parseSourceDir(dir, sources.CodeSourceInfo{
		BuildStrategy: "cnb",
		CNBInventory: map[string][]constants.CNBVersion{
			"dotnet": {
				{Version: "10.0", Default: true},
				{Version: "11.0"},
			},
		},
	})
	if !errs.IsFatalError() || len(errs) == 0 {
		t.Fatalf("expected fatal runtime unsupported error, got %+v", errs)
	}
	got := errs[0]
	for _, want := range []string{"代码选择的运行时版本不支持", ".NET", "8.0", "10.0", "11.0"} {
		if !strings.Contains(got.ErrorInfo, want) {
			t.Errorf("ErrorInfo %q missing %q", got.ErrorInfo, want)
		}
	}
	for _, want := range []string{"10.0", "11.0", "Dockerfile"} {
		if !strings.Contains(got.SolveAdvice, want) {
			t.Errorf("SolveAdvice %q missing %q", got.SolveAdvice, want)
		}
	}
}

func TestApplyRuntimeBuildEnvsKeepsNodeStartScriptOutOfAutoProcfile(t *testing.T) {
	envs := map[string]*types.Env{}
	applyRuntimeBuildEnvs(envs, map[string]string{
		"FRAMEWORK":  "nextjs",
		"BUILD_CMD":  "build",
		"START_CMD":  "start",
		"OUTPUT_DIR": ".next",
	}, "cnb")

	if _, bad := envs["BUILD_AUTO_PROCFILE"]; bad {
		t.Fatalf("Node.js script name must not populate BUILD_AUTO_PROCFILE: %+v", envs["BUILD_AUTO_PROCFILE"])
	}
	if got := envs["BUILD_START_CMD"]; got == nil || got.Value != "start" {
		t.Fatalf("expected BUILD_START_CMD=start, got %#v", got)
	}

	// Script name with colon (e.g. start:prod) must also remain BUILD_START_CMD.
	envs2 := map[string]*types.Env{}
	applyRuntimeBuildEnvs(envs2, map[string]string{"START_CMD": "start:prod"}, "cnb")
	if _, bad := envs2["BUILD_AUTO_PROCFILE"]; bad {
		t.Fatalf("npm script with colon must not populate BUILD_AUTO_PROCFILE: %+v", envs2["BUILD_AUTO_PROCFILE"])
	}
	if got := envs2["BUILD_START_CMD"]; got == nil || got.Value != "start:prod" {
		t.Fatalf("expected BUILD_START_CMD=start:prod, got %#v", got)
	}
}

func TestMultiStageDockerfileUsesOnlyFinalRuntimeStageAndAncestors(t *testing.T) {
	t.Run("independent final stage drops builder stage EXPOSE", func(t *testing.T) {
		dir := t.TempDir()
		df := strings.Join([]string{
			"FROM node:20 AS builder",
			"WORKDIR /app",
			"EXPOSE 3000",
			"FROM nginx:alpine",
			"COPY --from=builder /app/dist /usr/share/nginx/html",
			"EXPOSE 80",
		}, "\n") + "\n"
		if err := os.WriteFile(filepath.Join(dir, "Dockerfile"), []byte(df), 0644); err != nil {
			t.Fatal(err)
		}

		p := CreateSourceCodeParse("", nil).(*SourceCodeParse)
		errs := p.parseSourceDir(dir, sources.CodeSourceInfo{BuildStrategy: "cnb"})
		if errs.IsFatalError() {
			t.Fatalf("unexpected parse error: %v", errs)
		}
		info := p.GetServiceInfo()[0]
		if len(info.Ports) != 1 || info.Ports[0].ContainerPort != 80 {
			t.Fatalf("expected only final stage port 80 in Ports, got %+v", info.Ports)
		}
		dfPorts := info.DockerfilePorts["Dockerfile"]
		if len(dfPorts) != 1 || dfPorts[0].ContainerPort != 80 {
			t.Fatalf("expected only final stage port 80 in DockerfilePorts, got %+v", dfPorts)
		}
	})

	t.Run("inherited base stage keeps ancestor EXPOSE and skips sibling stages", func(t *testing.T) {
		dir := t.TempDir()
		df := strings.Join([]string{
			"FROM node:20 AS base",
			"EXPOSE 3000",
			"FROM base AS dev",
			"EXPOSE 9229",
			"FROM base AS prod",
			"EXPOSE 8080",
		}, "\n") + "\n"
		if err := os.WriteFile(filepath.Join(dir, "Dockerfile"), []byte(df), 0644); err != nil {
			t.Fatal(err)
		}

		ports, ok := extractDockerfilePorts(dir, "Dockerfile")
		if !ok {
			t.Fatal("extractDockerfilePorts failed")
		}
		if len(ports) != 2 || ports[0].ContainerPort != 3000 || ports[1].ContainerPort != 8080 {
			t.Fatalf("expected inherited [3000, 8080] without dev 9229, got %+v", ports)
		}
	})

	t.Run("rainbondfile explicit port is preserved in DockerfilePorts when Dockerfile has no EXPOSE", func(t *testing.T) {
		dir := t.TempDir()
		if err := os.WriteFile(filepath.Join(dir, "Dockerfile"), []byte("FROM alpine:3.20\nCMD [\"sleep\", \"infinity\"]\n"), 0644); err != nil {
			t.Fatal(err)
		}
		rbdfile := "language: dockerfile\nports:\n  - port: 8080\n    protocol: http\n"
		if err := os.WriteFile(filepath.Join(dir, "rainbondfile"), []byte(rbdfile), 0644); err != nil {
			t.Fatal(err)
		}

		p := CreateSourceCodeParse("", nil).(*SourceCodeParse)
		errs := p.parseSourceDir(dir, sources.CodeSourceInfo{BuildStrategy: "cnb"})
		if errs.IsFatalError() {
			t.Fatalf("unexpected parse error: %v", errs)
		}
		info := p.GetServiceInfo()[0]
		if len(info.Ports) != 1 || info.Ports[0].ContainerPort != 8080 {
			t.Fatalf("expected rainbondfile port 8080 in Ports, got %+v", info.Ports)
		}
		dfPorts := info.DockerfilePorts["Dockerfile"]
		if len(dfPorts) != 1 || dfPorts[0].ContainerPort != 8080 {
			t.Fatalf("expected rainbondfile port 8080 preserved in DockerfilePorts, got %+v", dfPorts)
		}
	})
}
