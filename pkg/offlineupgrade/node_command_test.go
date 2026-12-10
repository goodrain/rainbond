package offlineupgrade

import (
	"archive/tar"
	"bytes"
	"compress/gzip"
	"context"
	"crypto/sha256"
	"encoding/hex"
	"errors"
	"io"
	"os"
	"path/filepath"
	"strings"
	"testing"
	"time"
)

func dependencyArchive(t *testing.T, name string, kind byte, body []byte) []byte {
	t.Helper()
	var out bytes.Buffer
	gz := gzip.NewWriter(&out)
	tw := tar.NewWriter(gz)
	hdr := &tar.Header{Name: name, Mode: 0600, Size: int64(len(body)), Typeflag: kind}
	if kind != tar.TypeReg {
		hdr.Size = 0
		hdr.Linkname = "/outside"
	}
	if err := tw.WriteHeader(hdr); err != nil {
		t.Fatal(err)
	}
	if hdr.Size > 0 {
		if _, err := tw.Write(body); err != nil {
			t.Fatal(err)
		}
	}
	if err := tw.Close(); err != nil {
		t.Fatal(err)
	}
	if err := gz.Close(); err != nil {
		t.Fatal(err)
	}
	return out.Bytes()
}
func dependencyDigest(data []byte) string {
	sum := sha256.Sum256(data)
	return hex.EncodeToString(sum[:])
}
func extractionArguments(id string, data []byte) []string {
	return []string{"--extract", id, "--arch", "amd64", "--sha256", dependencyDigest(data)}
}

type rejectDependencyRead struct{ read bool }

func (r *rejectDependencyRead) Read([]byte) (int, error) {
	r.read = true
	return 0, errors.New("unexpected re-read")
}

// capability_id: rainbond.offline.node-command-filesystem
func TestNodeCommandStagesVerifiedReadableDependenciesAndRetainsImmutableVersion(t *testing.T) {
	root := t.TempDir()
	id := strings.Repeat("a", 64)
	data := dependencyArchive(t, "runtime/node.tgz", tar.TypeReg, []byte("verified-runtime-distribution"))
	if err := runNodeCommandWithIO(context.Background(), root, bytes.NewReader(data), extractionArguments(id, data)); err != nil {
		t.Fatal(err)
	}
	target := filepath.Join(root, "releases", id, "amd64")
	marker := filepath.Join(root, ".ready-"+id+"-amd64")
	for name, mode := range map[string]os.FileMode{target: 0755, filepath.Join(target, "runtime"): 0755, filepath.Join(target, "runtime/node.tgz"): 0644, filepath.Join(target, ".offline-sha256"): 0644, marker: 0600} {
		info, err := os.Stat(name)
		if err != nil || info.Mode().Perm() != mode {
			t.Fatalf("dependency path mode %s = %v %v", name, info, err)
		}
	}
	for _, name := range []string{filepath.Join(target, ".offline-sha256"), marker} {
		got, err := os.ReadFile(name)
		if err != nil || string(got) != dependencyDigest(data) {
			t.Fatalf("verified digest not committed: %q %v", got, err)
		}
	}
	input := &rejectDependencyRead{}
	if err := runNodeCommandWithIO(context.Background(), root, input, extractionArguments(id, data)); err != nil || input.read {
		t.Fatalf("same verified environment was re-extracted: %v read=%v", err, input.read)
	}
	different := dependencyArchive(t, "runtime/node.tgz", tar.TypeReg, []byte("replacement-must-not-overwrite"))
	if err := runNodeCommandWithIO(context.Background(), root, bytes.NewReader(different), extractionArguments(id, different)); err == nil {
		t.Fatal("same environment id replaced immutable dependencies")
	}
	got, err := os.ReadFile(filepath.Join(target, "runtime/node.tgz"))
	if err != nil || string(got) != "verified-runtime-distribution" {
		t.Fatal("immutable original dependency content changed")
	}
}

// capability_id: rainbond.offline.node-command-filesystem
func TestNodeCommandDoesNotActivateCorruptTruncatedOrEscapingArchives(t *testing.T) {
	valid := dependencyArchive(t, "runtime/node.tgz", tar.TypeReg, []byte("runtime"))
	truncated := valid[:len(valid)/2]
	for _, test := range []struct {
		name string
		data []byte
		sum  string
	}{
		{"wrong stream digest", valid, strings.Repeat("b", 64)},
		{"truncated compressed archive", truncated, dependencyDigest(truncated)},
		{"escaping dependency path", dependencyArchive(t, "../outside", tar.TypeReg, []byte("escape")), ""},
		{"dependency link", dependencyArchive(t, "runtime/link", tar.TypeSymlink, nil), ""},
	} {
		t.Run(test.name, func(t *testing.T) {
			root := t.TempDir()
			id := strings.Repeat("a", 64)
			sum := test.sum
			if sum == "" {
				sum = dependencyDigest(test.data)
			}
			args := []string{"--extract", id, "--arch", "amd64", "--sha256", sum}
			if err := runNodeCommandWithIO(context.Background(), root, bytes.NewReader(test.data), args); err == nil {
				t.Fatal("unverified dependency archive activated")
			}
			if _, err := os.Stat(filepath.Join(root, ".ready-"+id+"-amd64")); !os.IsNotExist(err) {
				t.Fatal("failed staging created a ready marker")
			}
			if _, err := os.Stat(filepath.Join(root, "releases", id, "amd64")); !os.IsNotExist(err) {
				t.Fatal("failed staging committed a dependency directory")
			}
			matches, _ := filepath.Glob(filepath.Join(root, "releases", id, ".amd64-*"))
			if len(matches) > 0 {
				t.Fatal("failed staging leaked its temporary extraction tree")
			}
		})
	}
}

// capability_id: rainbond.offline.node-command-filesystem
func TestNodeCommandWaitRequiresMatchingDigestAndHonorsCancellation(t *testing.T) {
	root := t.TempDir()
	id := strings.Repeat("a", 64)
	sum := strings.Repeat("b", 64)
	marker := filepath.Join(root, ".ready-"+id+"-amd64")
	if err := os.WriteFile(marker, []byte(sum), 0600); err != nil {
		t.Fatal(err)
	}
	if err := runNodeCommandWithIO(context.Background(), root, strings.NewReader(""), []string{"--wait", id, "--arch", "amd64", "--sha256", sum}); err != nil {
		t.Fatal(err)
	}
	ctx, cancel := context.WithTimeout(context.Background(), 25*time.Millisecond)
	defer cancel()
	if err := runNodeCommandWithIO(ctx, root, strings.NewReader(""), []string{"--wait", id, "--arch", "amd64", "--sha256", strings.Repeat("c", 64)}); !errors.Is(err, context.DeadlineExceeded) {
		t.Fatalf("mismatching ready digest was accepted or cancellation ignored: %v", err)
	}
	for _, args := range [][]string{{"--extract", "bad-id", "--arch", "amd64", "--sha256", sum}, {"--extract", id, "--arch", "mips", "--sha256", sum}, {"--wait", id, "--arch", "amd64", "--sha256", "bad-digest"}, {"--unknown"}} {
		if err := runNodeCommandWithIO(context.Background(), root, strings.NewReader(""), args); err == nil {
			t.Fatal("invalid node command accepted")
		}
	}
}

type heldDependencyInput struct {
	data   []byte
	seen   chan struct{}
	resume chan struct{}
	first  bool
}

func (r *heldDependencyInput) Read(p []byte) (int, error) {
	if !r.first {
		r.first = true
		close(r.seen)
		<-r.resume
	}
	if len(r.data) == 0 {
		return 0, io.EOF
	}
	n := copy(p, r.data)
	r.data = r.data[n:]
	return n, nil
}

// capability_id: rainbond.offline.node-command-filesystem
func TestNodeCommandPublishesTargetOnlyAfterCompleteVerifiedStream(t *testing.T) {
	root := t.TempDir()
	id := strings.Repeat("a", 64)
	data := dependencyArchive(t, "runtime/node.tgz", tar.TypeReg, []byte("distribution"))
	input := &heldDependencyInput{data: data, seen: make(chan struct{}), resume: make(chan struct{})}
	finished := make(chan error, 1)
	go func() {
		finished <- runNodeCommandWithIO(context.Background(), root, input, extractionArguments(id, data))
	}()
	<-input.seen
	if _, err := os.Stat(filepath.Join(root, "releases", id, "amd64")); !os.IsNotExist(err) {
		t.Fatal("partially received stream exposed its final dependency path")
	}
	if _, err := os.Stat(filepath.Join(root, ".ready-"+id+"-amd64")); !os.IsNotExist(err) {
		t.Fatal("partially received stream exposed a ready marker")
	}
	close(input.resume)
	if err := <-finished; err != nil {
		t.Fatal(err)
	}
}

// capability_id: rainbond.offline.resource-preflight
func TestNodeCommandVerificationIsReadOnlyAndRejectsDamagedResources(t *testing.T) {
	root := t.TempDir()
	id := strings.Repeat("a", 64)
	data := dependencyArchive(t, "runtime/node.tgz", tar.TypeReg, []byte("verified-runtime"))
	if err := runNodeCommandWithIO(context.Background(), root, bytes.NewReader(data), extractionArguments(id, data)); err != nil {
		t.Fatal(err)
	}
	args := []string{"--verify", id, "--arch", "amd64", "--sha256", dependencyDigest(data)}
	noInput := &rejectDependencyRead{}
	if err := runNodeCommandWithIO(context.Background(), root, noInput, args); err != nil {
		t.Fatal(err)
	}
	if noInput.read {
		t.Fatal("preflight consumed package input")
	}
	runtime := filepath.Join(root, "releases", id, "amd64", "runtime", "node.tgz")
	if err := os.WriteFile(runtime, []byte("corrupt"), 0644); err != nil {
		t.Fatal(err)
	}
	if err := runNodeCommandWithIO(context.Background(), root, noInput, args); err == nil {
		t.Fatal("damaged SDK passed preflight")
	}
	got, err := os.ReadFile(runtime)
	if err != nil || string(got) != "corrupt" {
		t.Fatal("preflight mutated damaged resources")
	}
	if err := runNodeCommandWithIO(context.Background(), root, noInput, append(args, "--wait", id)); err == nil {
		t.Fatal("ambiguous command accepted")
	}
}
