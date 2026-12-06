package code

import (
	"os"
	"path/filepath"
	"testing"
)

// capability_id: rainbond.cnb-version.runtime-constraints
func TestMatchCNBVersionRuntimeConstraints(t *testing.T) {
	python := []CNBVersion{{Version: "3.11"}, {Version: "3.12"}, {Version: "3.13"}, {Version: "3.14", Default: true}}
	php := []CNBVersion{{Version: "8.1"}, {Version: "8.2"}, {Version: "8.3", Default: true}, {Version: "8.4"}}
	golang := []CNBVersion{{Version: "1.24"}, {Version: "1.25", Default: true}, {Version: "1.26"}}
	node := []CNBVersion{{Version: "22.23.5"}, {Version: "24.23.0", Default: true}, {Version: "26.14.0"}}
	tests := []struct {
		language string
		spec     string
		versions []CNBVersion
		want     string
	}{
		{"nodejs", ">=18", node, "26.14.0"},
		{"nodejs", ">=18.0.0", node, "26.14.0"},
		{"nodejs", ">=20", node, "26.14.0"},
		{"nodejs", ">24.0.0", node, "26.14.0"},
		{"nodejs", "<25", node, "24.23.0"},
		{"nodejs", "<=24", node, "24.23.0"},
		{"nodejs", ">=18 <25", node, "24.23.0"},
		{"nodejs", "18", node, ""},
		{"nodejs", "18.x", node, ""},
		{"nodejs", "24", node, "24.23.0"},
		{"nodejs", "^24", node, "24.23.0"},
		{"nodejs", "~24.0.0", node, ""},
		{"python", "<3.14", python, "3.13"},
		{"python", "<3.14.5", python, "3.13"},
		{"python", "~3.12.5", python, ""},
		{"python", "<=3.12", python, "3.12"},
		{"python", ">3.12", python, "3.14"},
		{"python", "^3.12.0", python, "3.14"},
		{"python", "~3.12.0", python, "3.12"},
		{"python", ">=3.12 <3.14", python, "3.13"},
		{"python", "<3.11", python, ""},
		{"python", "python-3.12.9", python, "3.12"},
		{"python", "3.12.x", python, "3.12"},
		{"go", "<1.25", golang, "1.24"},
		{"go", "<=1.25.0", golang, "1.24"},
		{"go", "<=1.25", golang, "1.25"},
		{"go", ">1.24", golang, "1.26"},
		{"go", "^1.24.0", golang, "1.26"},
		{"go", "~1.24.0", golang, "1.24"},
		{"go", ">=1.24 <1.26", golang, "1.25"},
		{"go", "<1.24", golang, ""},
		{"go", "go1.25.9", golang, "1.25"},
		{"go", "go1.99.9", golang, ""},
		{"php", "<8.3", php, "8.2"},
		{"php", "<8.3.5", php, "8.2"},
		{"php", "~8.3.11", php, ""},
		{"php", "<=8.2", php, "8.2"},
		{"php", ">8.2", php, "8.4"},
		{"php", "^8.2.0", php, "8.4"},
		{"php", "~8.2.0", php, "8.2"},
		{"php", ">=8.1 <8.3", php, "8.2"},
		{"php", "<8.1", php, ""},
	}
	for _, test := range tests {
		t.Run(test.language+"/"+test.spec, func(t *testing.T) {
			if got := matchCNBVersions(test.language, test.spec, test.versions); got != test.want {
				t.Errorf("constraint %q selected %q; want %q", test.spec, got, test.want)
			}
		})
	}
}

// capability_id: rainbond.cnb-version.runtime-constraints
func TestCNBNodeRuntimeRejectsExplicitUnsupportedEngine(t *testing.T) {
	for _, declaration := range []string{`"99999"`, `"99999.x"`, `"invalid"`, `16`, `null`} {
		t.Run(declaration, func(t *testing.T) {
			dir := t.TempDir()
			contents := `{"name":"explicit-runtime","engines":{"node":` + declaration + `}}`
			if err := os.WriteFile(filepath.Join(dir, "package.json"), []byte(contents), 0644); err != nil {
				t.Fatal(err)
			}
			info, err := CheckRuntimeByStrategy(dir, Nodejs, "cnb")
			if err != ErrRuntimeNotSupport {
				t.Fatalf("explicit engine %s got info=%v, err=%v; want unsupported runtime", declaration, info, err)
			}
		})
	}
}

// capability_id: rainbond.cnb-version.runtime-constraints
func TestCNBPHPRuntimeRejectsUnsatisfiedComposerConstraint(t *testing.T) {
	versions := GetCNBVersions("php")
	if len(versions) == 0 {
		t.Fatal("missing PHP release capabilities")
	}
	dir := t.TempDir()
	contents := `{"name":"rainbond/constraint-test","require":{"php":"<` + versions[0].Version + `"}}`
	if err := os.WriteFile(filepath.Join(dir, "composer.json"), []byte(contents), 0644); err != nil {
		t.Fatal(err)
	}
	info, err := CheckRuntimeByStrategy(dir, PHP, "cnb")
	if err != ErrRuntimeNotSupport {
		t.Fatalf("unsatisfied composer constraint selected info=%v, err=%v; want unsupported runtime", info, err)
	}
}
