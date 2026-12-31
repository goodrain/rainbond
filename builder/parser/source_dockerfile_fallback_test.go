package parser

import (
	"os"
	"path/filepath"
	"strings"
	"testing"

	"github.com/goodrain/rainbond/builder/parser/code"
	"github.com/goodrain/rainbond/builder/sources"
	"github.com/goodrain/rainbond/event"
)

// capability_id: rainbond.source-detect.dockerfile-runtime-fallback
func TestSourceRuntimeDockerfileFallback(t *testing.T) {
	catalog := map[string][]code.CNBVersion{"nodejs": {{Version: "22.14.0", Default: true}}}
	for _, tc := range []struct {
		name, dockerfile, node  string
		explicitNode, noCatalog bool
		wantLang                code.Lang
		wantError               bool
	}{
		{name: "unsupported version", dockerfile: "Dockerfile", node: "14.x", wantLang: code.Dockerfile},
		{name: "missing inventory", dockerfile: "Dockerfile", node: "22.x", noCatalog: true, wantLang: code.Dockerfile},
		{name: "nested Dockerfile", dockerfile: "services/api/Dockerfile", node: "14.x", wantLang: code.Dockerfile},
		{name: "Dockerfile outside shallow language scan", dockerfile: "deploy/containers/api/Dockerfile", node: "14.x", wantLang: code.Dockerfile},
		{name: "supported version keeps both options", dockerfile: "Dockerfile", node: "22.x", wantLang: "dockerfile,Node.js"},
		{name: "no Dockerfile", node: "14.x", wantError: true},
		{name: "explicit language", dockerfile: "Dockerfile", node: "14.x", explicitNode: true, wantError: true},
	} {
		t.Run(tc.name, func(t *testing.T) {
			dir := t.TempDir()
			write := func(name, body string) {
				t.Helper()
				file := filepath.Join(dir, name)
				if err := os.MkdirAll(filepath.Dir(file), 0755); err != nil {
					t.Fatal(err)
				}
				if err := os.WriteFile(file, []byte(body), 0600); err != nil {
					t.Fatal(err)
				}
			}
			write("package.json", `{"name":"demo","engines":{"node":"`+tc.node+`"}}`)
			if tc.dockerfile != "" {
				write(tc.dockerfile, "FROM scratch\nEXPOSE 9090\n")
			}
			if tc.explicitNode {
				write("rainbondfile", "language: Node.js\n")
			}
			csi := sources.CodeSourceInfo{ServerType: "git", BuildStrategy: "cnb", CNBInventory: catalog}
			if tc.noCatalog {
				csi.CNBInventory = nil
			}
			d := CreateSourceCodeParse("", event.GetTestLogger()).(*SourceCodeParse)
			errs := d.parseSourceDir(dir, csi)
			if tc.wantError {
				if !errs.IsFatalError() || !strings.HasPrefix(errs[0].ErrorInfo, "代码选择的运行时版本不支持") ||
					!strings.Contains(errs[0].ErrorInfo, tc.node) || !strings.Contains(errs[0].ErrorInfo, "22.14.0") {
					t.Fatalf("expected unsupported runtime error with declared/supported versions, got %v", errs)
				}
				return
			}
			if len(errs) != 0 {
				t.Fatal(errs)
			}
			info := d.GetServiceInfo()[0]
			if info.Lang != tc.wantLang || len(info.Dockerfiles) != 1 || info.Dockerfiles[0] != tc.dockerfile {
				t.Fatalf("got language %q, files %v; want %q with %q", info.Lang, info.Dockerfiles, tc.wantLang, tc.dockerfile)
			}
			if tc.wantLang == code.Dockerfile {
				if info.RuntimeInfo != nil || len(info.Ports) != 1 || info.Ports[0].ContainerPort != 9090 {
					t.Fatalf("expected Dockerfile port only, got ports %v, runtime %v", info.Ports, info.RuntimeInfo)
				}
			} else if info.RuntimeInfo == nil || info.RuntimeInfo.LanguageVersion != "22.14.0" {
				t.Fatalf("supported runtime lost: %+v", info.RuntimeInfo)
			}
		})
	}
}
