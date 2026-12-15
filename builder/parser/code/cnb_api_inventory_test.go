package code

import (
	"os"
	"path/filepath"
	"testing"

	"github.com/goodrain/rainbond/util/constants"
)

// capability_id: rainbond.cnb.api-detection-inventory
func TestCNBDetectionUsesSuppliedInventory(t *testing.T) {
	dir := t.TempDir()
	if err := os.WriteFile(filepath.Join(dir, "package.json"), []byte(`{"engines":{"node":">=40 <41"}}`), 0600); err != nil {
		t.Fatal(err)
	}
	inventory := map[string][]constants.CNBVersion{"nodejs": {{Version: "40.2.3", Default: true}}}
	got, err := CheckRuntimeByInventory(dir, Nodejs, "cnb", inventory)
	if err != nil || got["RUNTIMES"] != "40.2.3" {
		t.Fatal(got, err)
	}
	if _, err := CheckRuntimeByInventory(dir, Nodejs, "cnb", nil); err == nil {
		t.Fatal("missing API inventory accepted")
	}
}

// capability_id: rainbond.cnb.api-detection-inventory
func TestCNBDetectionRejectsProjectVersionsMissingFromLabels(t *testing.T) {
	for _, tc := range []struct {
		lang                     Lang
		key, file, body, version string
	}{{JavaMaven, "java", "system.properties", "java.runtime.version=99", "17"}, {Golang, "golang", "go.mod", "module test\ngo 1.99\n", "1.26"}, {NetCore, "dotnet", "test.csproj", "<Project><TargetFramework>net99.0</TargetFramework></Project>", "10.0"}} {
		t.Run(tc.key, func(t *testing.T) {
			dir := t.TempDir()
			if err := os.WriteFile(filepath.Join(dir, tc.file), []byte(tc.body), 0600); err != nil {
				t.Fatal(err)
			}
			catalog := map[string][]constants.CNBVersion{tc.key: {{Version: tc.version, Default: true}}}
			if got, err := CheckRuntimeByInventory(dir, tc.lang, "cnb", catalog); err == nil {
				t.Fatal("unsupported project accepted", got)
			}
		})
	}
	if _, err := CheckRuntimeByInventory(t.TempDir(), PHP, "cnb", map[string][]constants.CNBVersion{"nodejs": {{Version: "24.1.0", Default: true}}}); err == nil {
		t.Fatal("language absent from Labels accepted")
	}
}

// capability_id: rainbond.cnb.api-detection-inventory
func TestRuntimeLanguageKey_CompositeLanguages(t *testing.T) {
	tests := []struct {
		lang Lang
		want string
	}{
		{Lang("dockerfile,Python"), "python"},
		{Lang("Python,dockerfile"), "python"},
		{Lang("dockerfile, Python"), "python"},
		{Lang("dockerfile,Go"), "golang"},
		{Lang("dockerfile,PHP"), "php"},
		{Lang("dockerfile,.NetCore"), "dotnet"},
		{Lang("dockerfile,Gradle"), "java"},
		{Lang("dockerfile,Java-maven"), "java"},
		{Lang("dockerfile,Node.js"), "nodejs"},
		{Lang("Node.js,static"), "nodejs"},
		{Lang("dockerfile,static"), "nodejs"},
		{Dockerfile, "dockerfile"},
		{Static, "nodejs"},
	}
	for _, tc := range tests {
		if got := RuntimeLanguageKey(tc.lang); got != tc.want {
			t.Errorf("RuntimeLanguageKey(%q) = %q, want %q", tc.lang, got, tc.want)
		}
	}
}

// capability_id: rainbond.cnb.api-detection-inventory
func TestCheckRuntimeByInventory_CompositeLanguagesWithDockerfile(t *testing.T) {
	catalog := map[string][]constants.CNBVersion{
		"python": {{Version: "3.11", Default: true}, {Version: "3.12"}},
		"golang": {{Version: "1.24", Default: true}},
		"php":    {{Version: "8.3", Default: true}},
		"dotnet": {{Version: "8.0", Default: true}},
		"java":   {{Version: "17", Default: true}},
		"nodejs": {{Version: "22.14.0", Default: true}},
	}

	t.Run("dockerfile,Python", func(t *testing.T) {
		dir := t.TempDir()
		if err := os.WriteFile(filepath.Join(dir, "Dockerfile"), []byte("FROM python:3.11\n"), 0600); err != nil {
			t.Fatal(err)
		}
		if err := os.WriteFile(filepath.Join(dir, "requirements.txt"), []byte("flask==3.0.0\n"), 0600); err != nil {
			t.Fatal(err)
		}
		got, err := CheckRuntimeByInventory(dir, Lang("dockerfile,Python"), "cnb", catalog)
		if err != nil {
			t.Fatalf("CheckRuntimeByInventory(dockerfile,Python) error = %v", err)
		}
		if got["RUNTIMES"] != "3.11" {
			t.Fatalf("RUNTIMES = %q, want 3.11", got["RUNTIMES"])
		}
		if got["PACKAGE_TOOL"] != "pip" {
			t.Fatalf("PACKAGE_TOOL = %q, want pip", got["PACKAGE_TOOL"])
		}
	})

	t.Run("dockerfile,Go", func(t *testing.T) {
		dir := t.TempDir()
		if err := os.WriteFile(filepath.Join(dir, "go.mod"), []byte("module demo\ngo 1.24.2\n"), 0600); err != nil {
			t.Fatal(err)
		}
		got, err := CheckRuntimeByInventory(dir, Lang("dockerfile,Go"), "cnb", catalog)
		if err != nil {
			t.Fatalf("CheckRuntimeByInventory(dockerfile,Go) error = %v", err)
		}
		if got["GOVERSION"] != "1.24" || got["RUNTIMES_SOURCE"] != "project" {
			t.Fatalf("unexpected Go runtime info: %+v", got)
		}
	})

	t.Run("dockerfile,PHP", func(t *testing.T) {
		dir := t.TempDir()
		if err := os.WriteFile(filepath.Join(dir, "composer.json"), []byte(`{"require":{"php":"^8.3"}}`), 0600); err != nil {
			t.Fatal(err)
		}
		got, err := CheckRuntimeByInventory(dir, Lang("dockerfile,PHP"), "cnb", catalog)
		if err != nil {
			t.Fatalf("CheckRuntimeByInventory(dockerfile,PHP) error = %v", err)
		}
		if got["RUNTIMES"] != "8.3" {
			t.Fatalf("RUNTIMES = %q, want 8.3", got["RUNTIMES"])
		}
	})

	t.Run("dockerfile,.NetCore", func(t *testing.T) {
		dir := t.TempDir()
		if err := os.WriteFile(filepath.Join(dir, "app.csproj"), []byte("<Project><TargetFramework>net8.0</TargetFramework></Project>"), 0600); err != nil {
			t.Fatal(err)
		}
		got, err := CheckRuntimeByInventory(dir, Lang("dockerfile,.NetCore"), "cnb", catalog)
		if err != nil {
			t.Fatalf("CheckRuntimeByInventory(dockerfile,.NetCore) error = %v", err)
		}
		if got["RUNTIMES"] != "8.0" {
			t.Fatalf("RUNTIMES = %q, want 8.0", got["RUNTIMES"])
		}
	})

	t.Run("dockerfile,Gradle", func(t *testing.T) {
		dir := t.TempDir()
		if err := os.WriteFile(filepath.Join(dir, "system.properties"), []byte("java.runtime.version=17\n"), 0600); err != nil {
			t.Fatal(err)
		}
		got, err := CheckRuntimeByInventory(dir, Lang("dockerfile,Gradle"), "cnb", catalog)
		if err != nil {
			t.Fatalf("CheckRuntimeByInventory(dockerfile,Gradle) error = %v", err)
		}
		if got["RUNTIMES"] != "17" {
			t.Fatalf("RUNTIMES = %q, want 17", got["RUNTIMES"])
		}
	})

	t.Run("dockerfile,static", func(t *testing.T) {
		got, err := CheckRuntimeByInventory(t.TempDir(), Lang("dockerfile,static"), "cnb", catalog)
		if err != nil {
			t.Fatalf("CheckRuntimeByInventory(dockerfile,static) error = %v", err)
		}
		if len(got) != 0 {
			t.Fatalf("expected empty runtime info for dockerfile,static, got %+v", got)
		}
	})

	t.Run("dockerfile with non-CNB language falls back cleanly", func(t *testing.T) {
		got, err := CheckRuntimeByInventory(t.TempDir(), Lang("dockerfile,Ruby"), "cnb", catalog)
		if err != nil {
			t.Fatalf("CheckRuntimeByInventory(dockerfile,Ruby) error = %v", err)
		}
		if got != nil {
			t.Fatalf("expected nil runtime info fallback, got %+v", got)
		}
	})

	t.Run("dockerfile with unsupported CNB project constraint falls back cleanly", func(t *testing.T) {
		dir := t.TempDir()
		if err := os.WriteFile(filepath.Join(dir, "package.json"), []byte(`{"engines":{"node":"14.0.0"}}`), 0600); err != nil {
			t.Fatal(err)
		}
		got, err := CheckRuntimeByInventory(dir, Lang("dockerfile,Node.js"), "cnb", catalog)
		if err != nil {
			t.Fatalf("CheckRuntimeByInventory(dockerfile,Node.js) error = %v", err)
		}
		if got != nil {
			t.Fatalf("expected nil runtime info fallback, got %+v", got)
		}
	})

	t.Run("pure dockerfile without catalog succeeds", func(t *testing.T) {
		got, err := CheckRuntimeByInventory(t.TempDir(), Dockerfile, "cnb", nil)
		if err != nil {
			t.Fatalf("CheckRuntimeByInventory(dockerfile) error = %v", err)
		}
		if got != nil {
			t.Fatalf("expected nil runtime info for dockerfile, got %+v", got)
		}
	})

	t.Run("MatchCNBVersionFromInventory normalizes composite language specs", func(t *testing.T) {
		if got := MatchCNBVersionFromInventory("dockerfile,Python", "3.11.5", catalog["python"]); got != "3.11" {
			t.Fatalf("MatchCNBVersionFromInventory(dockerfile,Python, 3.11.5) = %q, want 3.11", got)
		}
		if got := MatchCNBVersionFromInventory("dockerfile,Go", "1.24.2", catalog["golang"]); got != "1.24" {
			t.Fatalf("MatchCNBVersionFromInventory(dockerfile,Go, 1.24.2) = %q, want 1.24", got)
		}
	})
}
