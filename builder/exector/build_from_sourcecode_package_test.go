package exector

import (
	"io/ioutil"
	"os"
	"path/filepath"
	"testing"
	"time"
)

func TestSelectSourcePackageFileSupportsCompoundArchivesAndLatestUpload(t *testing.T) {
	t.Run("selects tar.gz over extracted index.html", func(t *testing.T) {
		dir := t.TempDir()
		if err := os.WriteFile(filepath.Join(dir, "index.html"), []byte("<h1>hello</h1>"), 0644); err != nil {
			t.Fatal(err)
		}
		if err := os.WriteFile(filepath.Join(dir, "qa-site.tar.gz"), []byte("archive"), 0644); err != nil {
			t.Fatal(err)
		}
		entries, err := ioutil.ReadDir(dir)
		if err != nil {
			t.Fatal(err)
		}
		if got := selectSourcePackageFile(entries); got != "qa-site.tar.gz" {
			t.Fatalf("selectSourcePackageFile() = %q, want %q", got, "qa-site.tar.gz")
		}
	})

	t.Run("selects uppercase TGZ over extracted assets", func(t *testing.T) {
		dir := t.TempDir()
		if err := os.WriteFile(filepath.Join(dir, "app.html"), []byte("<h1>hello</h1>"), 0644); err != nil {
			t.Fatal(err)
		}
		if err := os.WriteFile(filepath.Join(dir, "release.TGZ"), []byte("archive"), 0644); err != nil {
			t.Fatal(err)
		}
		entries, err := ioutil.ReadDir(dir)
		if err != nil {
			t.Fatal(err)
		}
		if got := selectSourcePackageFile(entries); got != "release.TGZ" {
			t.Fatalf("selectSourcePackageFile() = %q, want %q", got, "release.TGZ")
		}
	})

	t.Run("selects newest archive when re-uploaded", func(t *testing.T) {
		dir := t.TempDir()
		older := filepath.Join(dir, "z-old.zip")
		newer := filepath.Join(dir, "a-new.tar.gz")
		if err := os.WriteFile(older, []byte("old"), 0644); err != nil {
			t.Fatal(err)
		}
		if err := os.WriteFile(newer, []byte("new"), 0644); err != nil {
			t.Fatal(err)
		}
		now := time.Now()
		if err := os.Chtimes(older, now.Add(-time.Minute), now.Add(-time.Minute)); err != nil {
			t.Fatal(err)
		}
		if err := os.Chtimes(newer, now, now); err != nil {
			t.Fatal(err)
		}
		entries, err := ioutil.ReadDir(dir)
		if err != nil {
			t.Fatal(err)
		}
		if got := selectSourcePackageFile(entries); got != "a-new.tar.gz" {
			t.Fatalf("selectSourcePackageFile() = %q, want %q", got, "a-new.tar.gz")
		}
	})

	t.Run("keeps jar and war support", func(t *testing.T) {
		dir := t.TempDir()
		if err := os.WriteFile(filepath.Join(dir, "README.txt"), []byte("doc"), 0644); err != nil {
			t.Fatal(err)
		}
		if err := os.WriteFile(filepath.Join(dir, "demo.war"), []byte("war"), 0644); err != nil {
			t.Fatal(err)
		}
		entries, err := ioutil.ReadDir(dir)
		if err != nil {
			t.Fatal(err)
		}
		if got := selectSourcePackageFile(entries); got != "demo.war" {
			t.Fatalf("selectSourcePackageFile() = %q, want %q", got, "demo.war")
		}
	})
}
