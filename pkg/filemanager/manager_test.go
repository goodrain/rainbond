package filemanager

import (
	"archive/tar"
	"archive/zip"
	"bytes"
	"context"
	"io"
	"os"
	"os/exec"
	"path/filepath"
	"runtime"
	"strings"
	"sync"
	"testing"
	"time"
)

func localManager(t *testing.T) Manager {
	t.Helper()
	root := t.TempDir()
	root, _ = filepath.EvalSymlinks(root)
	return Manager{Scope: Scope{Root: root}, Run: func(ctx context.Context, command []string, stdin io.Reader, stdout, stderr io.Writer) error {
		cmd := exec.CommandContext(ctx, command[0], command[1:]...)
		cmd.Env = append(os.Environ(), "COPYFILE_DISABLE=1")
		cmd.Stdin, cmd.Stdout, cmd.Stderr = stdin, stdout, stderr
		return cmd.Run()
	}}
}

// capability_id: rainbond.file-manager.scoped-operations
func TestScopedOperations(t *testing.T) {
	m := localManager(t)
	ctx := context.Background()
	if err := m.Mkdir(ctx, "中文 folder"); err != nil {
		t.Fatal(err)
	}
	if err := m.Mkdir(ctx, "中文 folder"); err == nil {
		t.Fatal("existing directory must not report creation")
	}
	for _, name := range []string{"", ".", "..", "../outside", "/root", "a/b", "bad\x00name"} {
		if _, err := m.Delete(ctx, []string{name}); err == nil {
			t.Fatalf("accepted %q", name)
		}
	}
	outside := t.TempDir()
	if err := os.WriteFile(filepath.Join(outside, "keep"), []byte("safe"), 0600); err != nil {
		t.Fatal(err)
	}
	if err := os.Symlink(outside, filepath.Join(m.Scope.Root, "escape")); err != nil {
		t.Fatal(err)
	}
	m.Scope.Directory = "escape"
	if err := m.Mkdir(ctx, "bad"); err == nil {
		t.Fatal("followed directory link outside root")
	}
	if _, err := os.Stat(filepath.Join(outside, "bad")); !os.IsNotExist(err) {
		t.Fatal("wrote outside root")
	}
	m.Scope.Directory = ""
	results, err := m.Delete(ctx, []string{"escape", "missing", "中文 folder"})
	if err != nil || len(results) != 3 || !results[0].Success || results[1].Success || !results[2].Success {
		t.Fatalf("partial results: %+v, %v", results, err)
	}
	if _, err := os.Stat(filepath.Join(outside, "keep")); err != nil {
		t.Fatal("deleted linked target")
	}
	m.Scope.ReadOnly = true
	if _, err := m.Delete(ctx, []string{"keep"}); err == nil {
		t.Fatal("deleted on read-only volume")
	}
	if err := m.Mkdir(ctx, "bad"); err == nil {
		t.Fatal("created on read-only volume")
	}
}

// capability_id: rainbond.file-manager.archive-isolation
func TestArchiveAndDownload(t *testing.T) {
	m := localManager(t)
	ctx := context.Background()
	for name, content := range map[string]string{"a.txt": "a", "中文 space.txt": "unicode", "-option": "dash"} {
		if err := os.WriteFile(filepath.Join(m.Scope.Root, name), []byte(content), 0600); err != nil {
			t.Fatal(err)
		}
	}
	if err := os.Mkdir(filepath.Join(m.Scope.Root, "empty"), 0700); err != nil {
		t.Fatal(err)
	}
	var out bytes.Buffer
	if err := m.Archive(ctx, []string{"a.txt", "中文 space.txt", "-option", "empty"}, &out); err != nil {
		t.Fatal(err)
	}
	zr, err := zip.NewReader(bytes.NewReader(out.Bytes()), int64(out.Len()))
	if err != nil || len(zr.File) != 4 {
		t.Fatalf("invalid archive: %v %+v", err, zr)
	}
	for _, file := range zr.File {
		if strings.HasPrefix(file.Name, "/") || strings.Contains(file.Name, "..") {
			t.Fatal(file.Name)
		}
	}
	out.Reset()
	if err := m.Download(ctx, "a.txt", &out); err != nil || out.String() != "a" {
		t.Fatalf("download: %q %v", out.String(), err)
	}
	if err := os.Symlink("a.txt", filepath.Join(m.Scope.Root, "link")); err != nil {
		t.Fatal(err)
	}
	out.Reset()
	if err := m.Archive(ctx, []string{"link"}, &out); err == nil {
		t.Fatal("archived symbolic link")
	}
	if err := m.Download(ctx, "link", &out); err == nil {
		t.Fatal("downloaded symbolic link")
	}
}

func TestLimitsAndNestedMounts(t *testing.T) {
	m := localManager(t)
	m.Scope.NestedMounts = []string{"nested/mount"}
	for _, name := range []string{"nested", "nested/mount"} {
		m.Scope.Directory = name
		if err := m.Mkdir(context.Background(), "x"); err == nil {
			t.Fatalf("entered nested mount %q", name)
		}
	}
	m.Scope.Directory = ""
	if _, err := m.Delete(context.Background(), []string{"nested"}); err == nil {
		t.Fatal("deleted parent of nested mount")
	}
	if err := m.Archive(context.Background(), []string{"nested"}, io.Discard); err == nil {
		t.Fatal("archived nested mount")
	}
	m.Scope.NestedMounts = nil
	if err := os.WriteFile(filepath.Join(m.Scope.Root, "big"), []byte("12345"), 0600); err != nil {
		t.Fatal(err)
	}
	m.MaxBytes = 4
	if err := m.Archive(context.Background(), []string{"big"}, io.Discard); err == nil {
		t.Fatal("ignored archive limit")
	}
	if err := m.Download(context.Background(), "big", io.Discard); err == nil {
		t.Fatal("ignored download limit")
	}
	m.Scope.Directory = "../outside"
	if _, err := m.List(context.Background()); err == nil {
		t.Fatal("accepted traversal directory")
	}
}

func TestListPreservesNamesAndRejectsIncompleteOutput(t *testing.T) {
	m := Manager{Scope: Scope{Root: "/data"}, Run: func(_ context.Context, _ []string, _ io.Reader, stdout, _ io.Writer) error {
		_, err := io.WriteString(stdout, "中文 space\x00file\x005\x001700000000\x00.hidden\x00directory\x000\x000\x00")
		return err
	}}
	entries, err := m.List(context.Background())
	if err != nil || len(entries) != 2 || entries[0].Name != "中文 space" || entries[0].Size != 5 {
		t.Fatalf("entries=%+v err=%v", entries, err)
	}
	m.Run = func(_ context.Context, _ []string, _ io.Reader, stdout, _ io.Writer) error {
		_, err := io.WriteString(stdout, "partial")
		return err
	}
	if _, err := m.List(context.Background()); err == nil {
		t.Fatal("accepted truncated directory listing")
	}
}

// capability_id: rainbond.file-manager.atomic-upload
func TestAtomicUpload(t *testing.T) {
	if runtime.GOOS != "linux" {
		t.Skip("Linux container utilities are exercised by the isolated container test")
	}
	m := localManager(t)
	ctx := context.Background()
	if err := m.Put(ctx, "folder/中文 name.txt", strings.NewReader("original"), 8); err != nil {
		t.Fatal(err)
	}
	if err := os.Chmod(filepath.Join(m.Scope.Root, "folder/中文 name.txt"), 0640); err != nil {
		t.Fatal(err)
	}
	if err := m.Put(ctx, "folder/中文 name.txt", strings.NewReader("short"), 10); err == nil {
		t.Fatal("accepted incomplete upload")
	}
	content, err := os.ReadFile(filepath.Join(m.Scope.Root, "folder/中文 name.txt"))
	if err != nil || string(content) != "original" {
		t.Fatalf("incomplete upload replaced existing file: %q %v", content, err)
	}
	if err := m.Put(ctx, "folder/中文 name.txt", strings.NewReader("new"), 3); err != nil {
		t.Fatal(err)
	}
	content, _ = os.ReadFile(filepath.Join(m.Scope.Root, "folder/中文 name.txt"))
	if string(content) != "new" {
		t.Fatal("replacement failed")
	}
	info, _ := os.Stat(filepath.Join(m.Scope.Root, "folder/中文 name.txt"))
	if info.Mode().Perm() != 0640 {
		t.Fatal("replacement changed file permissions")
	}
	if err := os.Symlink(t.TempDir(), filepath.Join(m.Scope.Root, "link")); err != nil {
		t.Fatal(err)
	}
	if err := m.Put(ctx, "link/escape", strings.NewReader("bad"), 3); err == nil {
		t.Fatal("followed upload directory link")
	}
	files, _ := filepath.Glob(filepath.Join(m.Scope.Root, "folder/.rainbond-upload.*"))
	if len(files) != 0 {
		t.Fatal("upload temporary files were not cleaned up")
	}
}

func TestUntrustedArchiveAndCancellation(t *testing.T) {
	for _, scenario := range []string{"traversal", "absolute", "unselected", "hardlink", "too large", "entry limit"} {
		t.Run(scenario, func(t *testing.T) {
			m := Manager{Scope: Scope{Root: "/data"}, MaxBytes: 4, Run: func(_ context.Context, _ []string, _ io.Reader, out, _ io.Writer) error {
				writer := tar.NewWriter(out)
				header := &tar.Header{Name: "selected", Mode: 0600, Typeflag: tar.TypeReg}
				switch scenario {
				case "traversal":
					header.Name = "../outside"
				case "absolute":
					header.Name = "/outside"
				case "unselected":
					header.Name = "other"
				case "hardlink":
					header.Typeflag, header.Linkname = tar.TypeLink, "outside"
				case "too large":
					header.Size = 5
				}
				count := 1
				if scenario == "entry limit" {
					count = MaxEntries + 1
				}
				for i := 0; i < count; i++ {
					if err := writer.WriteHeader(header); err != nil {
						return err
					}
				}
				return writer.Close()
			}}
			if err := m.Archive(context.Background(), []string{"selected"}, io.Discard); err == nil {
				t.Fatal("accepted invalid archive")
			}
		})
	}
	finished := make(chan struct{})
	m := Manager{Scope: Scope{Root: "/data"}, Run: func(ctx context.Context, _ []string, _ io.Reader, _, _ io.Writer) error {
		defer close(finished)
		<-ctx.Done()
		return ctx.Err()
	}}
	ctx, cancel := context.WithTimeout(context.Background(), 20*time.Millisecond)
	defer cancel()
	if err := m.Archive(ctx, []string{"selected"}, io.Discard); err == nil {
		t.Fatal("ignored cancellation")
	}
	select {
	case <-finished:
	case <-time.After(time.Second):
		t.Fatal("archive executor did not stop")
	}
}

func TestConcurrentSameNameDownloads(t *testing.T) {
	first, second := localManager(t), localManager(t)
	for i, manager := range []Manager{first, second} {
		if err := os.WriteFile(filepath.Join(manager.Scope.Root, "same.txt"), []byte(strings.Repeat("x", i+1)), 0600); err != nil {
			t.Fatal(err)
		}
	}
	var group sync.WaitGroup
	for i := 0; i < 12; i++ {
		group.Add(1)
		go func(i int) {
			defer group.Done()
			manager, want := first, "x"
			if i%2 != 0 {
				manager, want = second, "xx"
			}
			var out bytes.Buffer
			if err := manager.Download(context.Background(), "same.txt", &out); err != nil || out.String() != want {
				t.Errorf("download returned %q, expected %q: %v", out.String(), want, err)
			}
		}(i)
	}
	group.Wait()
}

func TestDeleteValidatesWholeSelectionBeforeMutation(t *testing.T) {
	m := localManager(t)
	if err := os.WriteFile(filepath.Join(m.Scope.Root, "keep"), []byte("keep"), 0600); err != nil {
		t.Fatal(err)
	}
	for _, names := range [][]string{{"keep", "../outside"}, {"keep", "keep"}, {}, make([]string, MaxSelection+1)} {
		if _, err := m.Delete(context.Background(), names); err == nil {
			t.Fatal("accepted invalid selection")
		}
		if _, err := os.Stat(filepath.Join(m.Scope.Root, "keep")); err != nil {
			t.Fatal("deleted before validating selection")
		}
	}
}

func TestTransferRejectsIgnoredStreamWriteFailures(t *testing.T) {
	m := Manager{Scope: Scope{Root: "/data"}, MaxBytes: 4, Run: func(_ context.Context, _ []string, _ io.Reader, out, _ io.Writer) error {
		_, _ = io.WriteString(out, "12345")
		return nil // Kubernetes stream implementations can hide a copy error.
	}}
	if err := m.Download(context.Background(), "file", io.Discard); err == nil {
		t.Fatal("reported a truncated download as successful")
	}
	m.Run = func(_ context.Context, _ []string, _ io.Reader, out, _ io.Writer) error {
		_, _ = io.WriteString(out, strings.Repeat("x", (4<<20)+1))
		return nil
	}
	if _, err := m.List(context.Background()); err == nil {
		t.Fatal("reported a truncated listing as successful")
	}
}
