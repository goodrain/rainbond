package offlineupgrade

import (
	"os"
	"path/filepath"
	"testing"
)

// capability_id: rainbond.offline.node-dependency-staging
func TestVerifiedDependenciesBecomeReadableWithoutRelaxingOtherFiles(t *testing.T) {
	root := t.TempDir()
	public := filepath.Join(root, "dependencies")
	private := filepath.Join(root, "untouched")
	if err := os.Mkdir(public, 0700); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(public, "runtime.tar.gz"), []byte("verified-runtime"), 0600); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(private, []byte("separate-upload"), 0600); err != nil {
		t.Fatal(err)
	}
	if err := makeDependenciesReadable(public); err != nil {
		t.Fatal(err)
	}
	for file, mode := range map[string]os.FileMode{public: 0755, filepath.Join(public, "runtime.tar.gz"): 0644, private: 0600} {
		info, err := os.Stat(file)
		if err != nil || info.Mode().Perm() != mode {
			t.Fatalf("mode for %s: %v, %v", file, info, err)
		}
	}
}

// capability_id: rainbond.offline.node-dependency-staging
func TestDependencyVisibilityRejectsSymbolicLink(t *testing.T) {
	root := t.TempDir()
	if err := os.Symlink(t.TempDir(), filepath.Join(root, "escape")); err != nil {
		t.Fatal(err)
	}
	if err := makeDependenciesReadable(root); err == nil {
		t.Fatal("dependency visibility followed a link")
	}
}
