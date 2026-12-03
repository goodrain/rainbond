package exector

import (
	"bytes"
	"errors"
	"os"
	"path/filepath"
	"strings"
	"testing"

	"github.com/goodrain/rainbond/builder/sourceutil"
	"github.com/goodrain/rainbond/event"
	"github.com/goodrain/rainbond/pkg/component/storage"
)

type vmLocalCacheStorage struct {
	storage.InterfaceStorage
	downloads int
	download  func(string, string) error
}

func (s *vmLocalCacheStorage) DownloadDirToDir(source, destination string) error {
	s.downloads++
	return s.download(source, destination)
}

// capability_id: rainbond.vm-build.empty-upload-cache-recovery
func TestVMLocalPackagePreparationFeedsRecoveredBytesToBuild(t *testing.T) {
	for _, state := range []string{"empty", "missing", "download-failure", "nonempty-multiple-files"} {
		t.Run(state, func(t *testing.T) {
			cache := filepath.Join(t.TempDir(), "upload-cache")
			if state != "missing" {
				if err := os.Mkdir(cache, 0700); err != nil {
					t.Fatal(err)
				}
			}
			original := bytes.Repeat([]byte{0x5a}, 512)
			backendError := errors.New("authoritative download failed")
			backend := &vmLocalCacheStorage{download: func(source, destination string) error {
				if source != cache || destination != cache {
					t.Fatal("upload recovery escaped its source")
				}
				if err := os.MkdirAll(destination, 0700); err != nil {
					return err
				}
				if state == "download-failure" {
					if err := os.WriteFile(filepath.Join(destination, "unknown-partial"), []byte("keep"), 0600); err != nil {
						return err
					}
					return backendError
				}
				return os.WriteFile(filepath.Join(destination, "disk.raw"), original, 0600)
			}}
			if state == "nonempty-multiple-files" {
				for _, name := range []string{"disk.raw", "unexpected-file"} {
					if err := os.WriteFile(filepath.Join(cache, name), []byte("keep"), 0600); err != nil {
						t.Fatal(err)
					}
				}
			}
			component := storage.Default()
			if component == nil {
				component = storage.New()
			}
			prior := component.StorageCli
			component.StorageCli = backend
			t.Cleanup(func() { component.StorageCli = prior })
			bindingReads := 0
			item := &VMBuildItem{Logger: event.NewLogger("local-cache-test", nil), Image: "owned/disk:test", readVMRootImports: func() (string, error) {
				bindingReads++
				return `{}`, nil
			}}
			// Execute the actual preparation -> build stages used by RunVMBuild.
			// The managed /grdata boundary has separate tests; no hook bypasses it.
			err := func() error {
				if _, err := sourceutil.ReadLocalPackageDir(cache); err != nil {
					return err
				}
				return item.vmBuild(cache)
			}()
			switch state {
			case "empty", "missing":
				if backend.downloads != 1 || bindingReads != 1 || err == nil || !strings.Contains(err.Error(), "vm_disk_runtime_binding_invalid") {
					t.Fatalf("recovered source did not reach real build validation: downloads=%d bindingReads=%d err=%v", backend.downloads, bindingReads, err)
				}
				actual, readErr := os.ReadFile(filepath.Join(cache, "disk.raw"))
				if readErr != nil || !bytes.Equal(actual, original) {
					t.Fatal("recovered original bytes changed")
				}
			case "download-failure":
				if !errors.Is(err, backendError) || backend.downloads != 1 || bindingReads != 0 {
					t.Fatalf("failed preparation reached build: %v", err)
				}
				if b, e := os.ReadFile(filepath.Join(cache, "unknown-partial")); e != nil || string(b) != "keep" {
					t.Fatal("unknown partial data was changed")
				}
			case "nonempty-multiple-files":
				if backend.downloads != 0 || bindingReads != 0 || err == nil || !strings.Contains(err.Error(), "file len is not 1") {
					t.Fatalf("nonempty source bypassed existing file-count check: %v", err)
				}
				for _, name := range []string{"disk.raw", "unexpected-file"} {
					if b, e := os.ReadFile(filepath.Join(cache, name)); e != nil || string(b) != "keep" {
						t.Fatal("existing source was overwritten or deleted")
					}
				}
			}
			if _, err := os.Stat(filepath.Join(cache, "Dockerfile")); !os.IsNotExist(err) {
				t.Fatal("test reached publication instead of stopping at validation")
			}
		})
	}
}
