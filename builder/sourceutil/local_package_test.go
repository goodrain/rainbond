package sourceutil

import (
	"errors"
	"io"
	"mime/multipart"
	"net/http"
	"os"
	"path/filepath"
	"strings"
	"testing"

	"github.com/goodrain/rainbond/event"
	"github.com/goodrain/rainbond/pkg/component/storage"
)

// capability_id: rainbond.vm-run.local-package-storage-download

type fakeStorage struct {
	downloadCalls int
	downloadFn    func(srcDir, dstDir string) error
}

func (f *fakeStorage) MkdirAll(path string) error { return nil }

func (f *fakeStorage) Unzip(archive, target string, currentDirectory bool) error { return nil }

func (f *fakeStorage) ReadDir(dirName string) ([]string, error) { return nil, nil }

func (f *fakeStorage) ServeFile(w http.ResponseWriter, r *http.Request, filePath string) {}

func (f *fakeStorage) SaveFile(fileName string, reader multipart.File) error { return nil }

func (f *fakeStorage) UploadFileToFile(src string, dst string, logger event.Logger) error { return nil }

func (f *fakeStorage) DownloadDirToDir(srcDir, dstDir string) error {
	f.downloadCalls++
	if f.downloadFn != nil {
		return f.downloadFn(srcDir, dstDir)
	}
	return nil
}

func (f *fakeStorage) DownloadFileToDir(srcFile, dstDir string) error { return nil }

func (f *fakeStorage) ReadFile(filePath string) (storage.ReadCloser, error) {
	return io.NopCloser(strings.NewReader("")), nil
}

func (f *fakeStorage) SaveChunk(sessionID string, chunkIndex int, reader multipart.File) (string, error) {
	return "", nil
}

func (f *fakeStorage) MergeChunks(sessionID string, outputPath string, totalChunks int) error {
	return nil
}

func (f *fakeStorage) ChunkExists(sessionID string, chunkIndex int) bool { return false }

func (f *fakeStorage) CleanupChunks(sessionID string) error { return nil }

func (f *fakeStorage) GetChunkDir(sessionID string) string { return "" }

func TestReadLocalPackageDirFallsBackToStorageDownload(t *testing.T) {
	sourcePath := filepath.Join(t.TempDir(), "vm-image")
	originalPrefixes := localPackageSourcePrefixes
	localPackageSourcePrefixes = []string{filepath.Dir(sourcePath)}
	t.Cleanup(func() {
		localPackageSourcePrefixes = originalPrefixes
	})

	component := storage.New()
	component.StorageCli = &fakeStorage{
		downloadFn: func(srcDir, dstDir string) error {
			if srcDir != sourcePath {
				t.Fatalf("expected srcDir %q, got %q", sourcePath, srcDir)
			}
			if dstDir != sourcePath {
				t.Fatalf("expected dstDir %q, got %q", sourcePath, dstDir)
			}
			if err := os.MkdirAll(dstDir, 0o755); err != nil {
				return err
			}
			return os.WriteFile(filepath.Join(dstDir, "ubuntu.qcow2"), []byte("image"), 0o644)
		},
	}

	fileInfos, err := ReadLocalPackageDir(sourcePath)
	if err != nil {
		t.Fatalf("expected storage fallback to succeed, got error: %v", err)
	}
	if len(fileInfos) != 1 {
		t.Fatalf("expected 1 file after storage fallback, got %d", len(fileInfos))
	}
	if got := fileInfos[0].Name(); got != "ubuntu.qcow2" {
		t.Fatalf("expected ubuntu.qcow2, got %q", got)
	}
}

func TestReadLocalPackageDirUsesExistingDirectoryWithoutStorageDownload(t *testing.T) {
	sourcePath := filepath.Join(t.TempDir(), "vm-image")
	originalPrefixes := localPackageSourcePrefixes
	localPackageSourcePrefixes = []string{filepath.Dir(sourcePath)}
	t.Cleanup(func() {
		localPackageSourcePrefixes = originalPrefixes
	})

	if err := os.MkdirAll(sourcePath, 0o755); err != nil {
		t.Fatalf("create source dir: %v", err)
	}
	if err := os.WriteFile(filepath.Join(sourcePath, "ubuntu.qcow2"), []byte("image"), 0o644); err != nil {
		t.Fatalf("write test image: %v", err)
	}

	fake := &fakeStorage{}
	component := storage.New()
	component.StorageCli = fake

	fileInfos, err := ReadLocalPackageDir(sourcePath)
	if err != nil {
		t.Fatalf("expected existing directory to be readable, got error: %v", err)
	}
	if len(fileInfos) != 1 {
		t.Fatalf("expected 1 file, got %d", len(fileInfos))
	}
	if fake.downloadCalls != 0 {
		t.Fatalf("expected no storage download, got %d calls", fake.downloadCalls)
	}
}

func localPackageStorage(t *testing.T, client storage.InterfaceStorage) {
	t.Helper()
	component := storage.Default()
	if component == nil {
		component = storage.New()
	}
	before := component.StorageCli
	component.StorageCli = client
	t.Cleanup(func() { component.StorageCli = before })
}

// capability_id: rainbond.vm-build.empty-upload-cache-recovery
func TestReadLocalPackageDirRecoversEmptyCacheFromStorage(t *testing.T) {
	cache := t.TempDir()
	original := []byte("authoritative uploaded disk bytes")
	backend := &fakeStorage{downloadFn: func(source, destination string) error {
		if source != cache || destination != cache {
			t.Fatal("download escaped the same uploaded source")
		}
		return os.WriteFile(filepath.Join(destination, "disk.raw"), original, 0600)
	}}
	localPackageStorage(t, backend)
	entries, err := ReadLocalPackageDir(cache)
	if err != nil || len(entries) != 1 || entries[0].Name() != "disk.raw" || backend.downloadCalls != 1 {
		t.Fatalf("empty cache did not recover: entries=%v calls=%d err=%v", entries, backend.downloadCalls, err)
	}
	actual, err := os.ReadFile(filepath.Join(cache, "disk.raw"))
	if err != nil || string(actual) != string(original) {
		t.Fatal("authoritative disk bytes changed")
	}
}

func TestReadLocalPackageDirDownloadFailurePreservesPartialData(t *testing.T) {
	cache := t.TempDir()
	failure := errors.New("storage download failed")
	backend := &fakeStorage{downloadFn: func(_, destination string) error {
		if err := os.WriteFile(filepath.Join(destination, "unknown-partial"), []byte("keep"), 0600); err != nil {
			return err
		}
		return failure
	}}
	localPackageStorage(t, backend)
	entries, err := ReadLocalPackageDir(cache)
	if !errors.Is(err, failure) || len(entries) != 0 || backend.downloadCalls != 1 {
		t.Fatalf("download failure was hidden: %v, entries=%v calls=%d", err, entries, backend.downloadCalls)
	}
	if data, err := os.ReadFile(filepath.Join(cache, "unknown-partial")); err != nil || string(data) != "keep" {
		t.Fatal("failed download data was removed or changed")
	}
}

func TestReadLocalPackageDirDoesNotDownloadOverNonemptyOrUnreadableSource(t *testing.T) {
	for _, kind := range []string{"multiple-files", "directory-entry", "not-a-directory", "invalid-path", "permission-denied"} {
		t.Run(kind, func(t *testing.T) {
			cache := t.TempDir()
			source := cache
			wantError := false
			switch kind {
			case "multiple-files":
				for _, name := range []string{"first.img", "second.img"} {
					if err := os.WriteFile(filepath.Join(cache, name), []byte(name), 0600); err != nil {
						t.Fatal(err)
					}
				}
			case "directory-entry":
				if err := os.Mkdir(filepath.Join(cache, "unknown"), 0700); err != nil {
					t.Fatal(err)
				}
			case "not-a-directory":
				source = filepath.Join(cache, "file")
				if err := os.WriteFile(source, []byte("keep"), 0600); err != nil {
					t.Fatal(err)
				}
				wantError = true
			case "invalid-path":
				source += "\x00invalid"
				wantError = true
			case "permission-denied":
				if os.Geteuid() == 0 {
					t.Skip("root bypasses filesystem permission bits; non-directory and invalid-path error cases still run")
				}
				if err := os.Chmod(cache, 0); err != nil {
					t.Fatal(err)
				}
				t.Cleanup(func() { os.Chmod(cache, 0700) })
				wantError = true
			}
			backend := &fakeStorage{}
			localPackageStorage(t, backend)
			_, err := ReadLocalPackageDir(source)
			if (err != nil) != wantError || backend.downloadCalls != 0 {
				t.Fatalf("nonempty/unreadable source downloaded or masked: calls=%d error=%v", backend.downloadCalls, err)
			}
		})
	}
}

func TestReadLocalPackageDirEmptyAfterDownloadIsNotSuccess(t *testing.T) {
	backend := &fakeStorage{}
	localPackageStorage(t, backend)
	if entries, err := ReadLocalPackageDir(t.TempDir()); err == nil || len(entries) != 0 || backend.downloadCalls != 1 {
		t.Fatalf("empty download claimed success: entries=%v calls=%d error=%v", entries, backend.downloadCalls, err)
	}
}

func TestReadLocalPackageDirEmptyCacheWithoutStorageIsNotSuccess(t *testing.T) {
	localPackageStorage(t, nil)
	if _, err := ReadLocalPackageDir(t.TempDir()); err == nil {
		t.Fatal("empty cache with no authoritative client claimed success")
	}
}
