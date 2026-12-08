package filetransfer

import (
	"bytes"
	"context"
	"crypto/md5"
	"fmt"
	"io"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"strings"
	"testing"
	"time"
)

func testStore(t *testing.T) *Store {
	t.Helper()
	return &Store{Dir: t.TempDir(), MaxFileBytes: 32, MaxTotalBytes: 128, ChunkBytes: 4, TTL: time.Hour}
}
func checksum(value string) string { return fmt.Sprintf("%x", md5.Sum([]byte(value))) }

// capability_id: rainbond.file-transfer.resumable-upload
func TestResumableUpload(t *testing.T) {
	s := testStore(t)
	ctx := context.Background()
	session, err := s.Create(ctx, "owner", "target", "upload", "a.txt", 7, "file-v1")
	if err != nil {
		t.Fatal(err)
	}
	if _, err = s.Chunk(ctx, session.ID, "other", "target", 0, checksum("abcd"), strings.NewReader("abcd")); err == nil {
		t.Fatal("foreign owner accepted")
	}
	if _, err = s.Chunk(ctx, session.ID, "owner", "other", 0, checksum("abcd"), strings.NewReader("abcd")); err == nil {
		t.Fatal("foreign target accepted")
	}
	if _, err = s.Chunk(ctx, session.ID, "owner", "target", 4, checksum("efg"), strings.NewReader("efg")); err == nil {
		t.Fatal("gap accepted")
	}
	if _, err = s.Chunk(ctx, session.ID, "owner", "target", 0, checksum("bad!"), strings.NewReader("abcd")); err == nil {
		t.Fatal("corruption accepted")
	}
	if _, err = s.Chunk(ctx, session.ID, "owner", "target", 0, checksum("abcd"), strings.NewReader("abcde")); err == nil {
		t.Fatal("oversized chunk accepted")
	}
	first, err := s.Chunk(ctx, session.ID, "owner", "target", 0, checksum("abcd"), strings.NewReader("abcd"))
	if err != nil || first.Offset != 4 {
		t.Fatalf("%+v %v", first, err)
	}
	// A fresh store instance shares durable offsets, including idempotent retries.
	restarted := *s
	if _, err = restarted.Chunk(ctx, session.ID, "owner", "target", 0, checksum("abcd"), strings.NewReader("abcd")); err != nil {
		t.Fatal(err)
	}
	if _, err = restarted.Chunk(ctx, session.ID, "owner", "target", 0, checksum("xxxx"), strings.NewReader("xxxx")); err == nil {
		t.Fatal("changed retry accepted")
	}
	if _, err = s.Complete(ctx, session.ID, "owner", "target", func(io.Reader, int64) error { return nil }); err == nil {
		t.Fatal("incomplete upload published")
	}
	if _, err = s.Chunk(ctx, session.ID, "owner", "target", 4, checksum("efg"), strings.NewReader("efg")); err != nil {
		t.Fatal(err)
	}
	called := 0
	complete := func(r io.Reader, size int64) error {
		called++
		b, _ := io.ReadAll(r)
		if string(b) != "abcdefg" || size != 7 {
			t.Fatalf("%q %d", b, size)
		}
		return nil
	}
	if _, err = s.Complete(ctx, session.ID, "owner", "target", func(io.Reader, int64) error { return fmt.Errorf("container unavailable") }); err == nil {
		t.Fatal("failure hidden")
	}
	if _, err = s.Complete(ctx, session.ID, "owner", "target", complete); err != nil {
		t.Fatal(err)
	}
	if _, err = s.Complete(ctx, session.ID, "owner", "target", complete); err != nil || called != 1 {
		t.Fatalf("completion not idempotent: %v %d", err, called)
	}
	if _, err = s.Chunk(ctx, session.ID, "owner", "target", 0, checksum("abcd"), strings.NewReader("abcd")); err == nil {
		t.Fatal("completed session mutated")
	}
}

// capability_id: rainbond.file-transfer.immutable-download
func TestImmutableDownloadRanges(t *testing.T) {
	s := testStore(t)
	ctx := context.Background()
	job, err := s.Create(ctx, "owner", "target", "download", "中文.zip", 0, "")
	if err != nil {
		t.Fatal(err)
	}
	if err = s.Prepare(ctx, job.ID, "owner", "target", func(w io.Writer) error { _, err := io.WriteString(w, "abcdefgh"); return err }); err != nil {
		t.Fatal(err)
	}
	job, err = s.Get(job.ID, "owner", "target")
	if err != nil || job.Status != "ready" || job.Size != 8 || job.ETag == "" {
		t.Fatalf("%+v %v", job, err)
	}
	for _, tc := range []struct {
		method, rangeValue, ifRange string
		status                      int
		body                        string
	}{
		{"GET", "bytes=4-", job.ETag, 206, "efgh"}, {"HEAD", "", "", 200, ""}, {"GET", "bytes=90-", "", 416, ""}, {"GET", "bytes=4-", `"changed"`, 200, "abcdefgh"},
	} {
		req := httptest.NewRequest(tc.method, "/content", nil)
		req.Header.Set("Range", tc.rangeValue)
		req.Header.Set("If-Range", tc.ifRange)
		rec := httptest.NewRecorder()
		err = s.Serve(ctx, job.ID, "owner", "target", rec, req)
		if err != nil || rec.Code != tc.status {
			t.Fatalf("%+v status=%d err=%v", tc, rec.Code, err)
		}
		if tc.status != 416 && rec.Body.String() != tc.body {
			t.Fatalf("unexpected bytes %q", rec.Body.String())
		}
		if tc.status == 206 && rec.Header().Get("Content-Range") != "bytes 4-7/8" {
			t.Fatal(rec.Header())
		}
	}
	if err = s.Serve(ctx, job.ID, "other", "target", httptest.NewRecorder(), httptest.NewRequest("GET", "/", nil)); err == nil {
		t.Fatal("foreign download accepted")
	}
	// Serving does not consume the artifact: another Range uses the same ETag.
	again, _ := s.Get(job.ID, "owner", "target")
	if again.ETag != job.ETag {
		t.Fatal("snapshot changed")
	}
}

// capability_id: rainbond.file-transfer.resource-limits
func TestLimitsCleanupAndCancellation(t *testing.T) {
	s := testStore(t)
	ctx := context.Background()
	for _, size := range []int64{-1, 33} {
		if _, err := s.Create(ctx, "o", "t", "upload", "a", size, ""); err == nil {
			t.Fatal("size accepted", size)
		}
	}
	if _, err := s.Get("../../outside", "o", "t"); err == nil {
		t.Fatal("traversal accepted")
	}
	s.MaxTotalBytes = 32
	a, _ := s.Create(ctx, "o", "t", "upload", "a", 32, "")
	if _, err := s.Create(ctx, "o", "t", "upload", "b", 1, ""); err == nil {
		t.Fatal("quota ignored")
	}
	if err := s.Cancel(ctx, a.ID, "other", "t"); err == nil {
		t.Fatal("foreign cancellation")
	}
	if err := s.Cancel(ctx, a.ID, "o", "t"); err != nil {
		t.Fatal(err)
	}
	b, err := s.Create(ctx, "o", "t", "download", "b", 0, "")
	if err != nil {
		t.Fatal(err)
	}
	if err = s.Prepare(ctx, b.ID, "o", "t", func(w io.Writer) error { _, err := io.Copy(w, bytes.NewReader(make([]byte, 33))); return err }); err == nil {
		t.Fatal("download size unbounded")
	}
	got, _ := s.Get(b.ID, "o", "t")
	if got.Status != "failed" {
		t.Fatal(got)
	}
	c, err := s.Create(ctx, "o", "t", "upload", "c", 1, "")
	if err != nil {
		t.Fatal(err)
	}
	s.now = func() time.Time { return time.Now().Add(2 * time.Hour) }
	if _, err = s.Get(c.ID, "o", "t"); err == nil {
		t.Fatal("expired session usable")
	}
	if err = s.Cleanup(ctx); err != nil {
		t.Fatal(err)
	}
	if _, err = os.Stat(filepath.Join(s.Dir, c.ID)); !os.IsNotExist(err) {
		t.Fatal("expired data retained", err)
	}
}

func TestChunkCrashRecoveryAndEmptyUpload(t *testing.T) {
	s := testStore(t)
	ctx := context.Background()
	a, _ := s.Create(ctx, "o", "t", "upload", "a", 4, "")
	// Unacknowledged bytes after a crash must never advance the durable offset.
	if err := os.WriteFile(filepath.Join(s.Dir, a.ID, "data"), []byte("garbage"), 0600); err != nil {
		t.Fatal(err)
	}
	if _, err := s.Chunk(ctx, a.ID, "o", "t", 0, checksum("good"), strings.NewReader("good")); err != nil {
		t.Fatal(err)
	}
	empty, _ := s.Create(ctx, "o", "t", "upload", "empty", 0, "")
	if _, err := s.Complete(ctx, empty.ID, "o", "t", func(r io.Reader, n int64) error {
		b, _ := io.ReadAll(r)
		if n != 0 || len(b) != 0 {
			t.Fatal("nonempty")
		}
		return nil
	}); err != nil {
		t.Fatal(err)
	}
}

func TestUploadFingerprintAndReleasedSlots(t *testing.T) {
	s := testStore(t)
	ctx := context.Background()
	job, _ := s.Create(ctx, "o", "t", "upload", "a", 4, checksum("good"))
	s.Chunk(ctx, job.ID, "o", "t", 0, checksum("evil"), strings.NewReader("evil"))
	if _, err := s.Complete(ctx, job.ID, "o", "t", func(io.Reader, int64) error { t.Fatal("corruption published"); return nil }); err != ErrChecksum {
		t.Fatal(err)
	}
	s.Cancel(ctx, job.ID, "o", "t")
	for i := 0; i < MaxSessions+1; i++ {
		empty, err := s.Create(ctx, "o", "t", "upload", "empty", 0, checksum(""))
		if err != nil {
			t.Fatal("completed tasks block new uploads", err)
		}
		if _, err = s.Complete(ctx, empty.ID, "o", "t", func(io.Reader, int64) error { return nil }); err != nil {
			t.Fatal(err)
		}
	}
}

type discardResponse struct {
	header http.Header
	status int
	bytes  int64
}

func (w *discardResponse) Header() http.Header         { return w.header }
func (w *discardResponse) WriteHeader(status int)      { w.status = status }
func (w *discardResponse) Write(p []byte) (int, error) { w.bytes += int64(len(p)); return len(p), nil }

func TestLargeDownloadStreamsBeyondLegacyLimit(t *testing.T) {
	if testing.Short() {
		t.Skip("large streaming regression")
	}
	s := testStore(t)
	s.MaxFileBytes = 300 << 20
	s.MaxTotalBytes = 400 << 20
	ctx := context.Background()
	job, err := s.Create(ctx, "o", "t", "download", "large.bin", 0, "")
	if err != nil {
		t.Fatal(err)
	}
	block := make([]byte, 1<<20)
	if err = s.Prepare(ctx, job.ID, "o", "t", func(w io.Writer) error {
		for i := 0; i < 300; i++ {
			if _, err := w.Write(block); err != nil {
				return err
			}
		}
		return nil
	}); err != nil {
		t.Fatal(err)
	}
	w := &discardResponse{header: make(http.Header)}
	if err = s.Serve(ctx, job.ID, "o", "t", w, httptest.NewRequest("GET", "/", nil)); err != nil {
		t.Fatal(err)
	}
	if w.bytes != 300<<20 {
		t.Fatal(w.bytes)
	}
}

func TestDefaultsPublicStateAndInvalidTransitions(t *testing.T) {
	ctx := context.Background()
	s := &Store{Dir: t.TempDir()}
	a, err := s.Create(ctx, "owner", "target", "upload", "zero", 0, checksum(""))
	if err != nil {
		t.Fatal(err)
	}
	if a.ChunkSize != DefaultChunkBytes || a.ExpiresAt.Sub(a.CreatedAt) != 24*time.Hour {
		t.Fatal(a)
	}
	public := a.Public()
	if public.Owner != "" || public.Target != "" || public.Reserved != 0 || a.Owner != "owner" {
		t.Fatal("binding leaked or mutated")
	}
	for _, request := range []struct{ kind, name, owner, target string }{{"bad", "a", "o", "t"}, {"upload", "", "o", "t"}, {"upload", "a", "", "t"}, {"upload", "a", "o", ""}} {
		if _, err = s.Create(ctx, request.owner, request.target, request.kind, request.name, 0, ""); err == nil {
			t.Fatal("invalid request accepted")
		}
	}
	if _, err = s.Chunk(ctx, a.ID, "owner", "target", 0, "bad", strings.NewReader("")); err != ErrChecksum {
		t.Fatal(err)
	}
	if err = s.Prepare(ctx, a.ID, "owner", "target", func(io.Writer) error { return nil }); err != ErrConflict {
		t.Fatal(err)
	}
	if err = s.Serve(ctx, a.ID, "owner", "target", httptest.NewRecorder(), httptest.NewRequest("GET", "/", nil)); err != ErrConflict {
		t.Fatal(err)
	}
	d, _ := s.Create(ctx, "owner", "target", "download", "a", 0, "")
	if _, err = s.Complete(ctx, d.ID, "owner", "target", func(io.Reader, int64) error { return nil }); err != ErrConflict {
		t.Fatal(err)
	}
	if _, err = s.Complete(ctx, a.ID, "owner", "target", func(io.Reader, int64) error { return nil }); err != nil {
		t.Fatal(err)
	}
	if err = s.Cancel(ctx, a.ID, "owner", "target"); err != ErrConflict {
		t.Fatal(err)
	}
	if _, err = s.Get(strings.Repeat("a", 32), "o", "t"); err != ErrNotFound {
		t.Fatal(err)
	}
	bad := &Store{}
	if _, err = bad.Create(ctx, "o", "t", "upload", "a", 1, ""); err == nil {
		t.Fatal("missing storage accepted")
	}
}

func TestActiveReaderSurvivesCleanupAndCompetingCancel(t *testing.T) {
	s := testStore(t)
	ctx := context.Background()
	job, _ := s.Create(ctx, "o", "t", "download", "a", 0, "")
	if err := s.Prepare(ctx, job.ID, "o", "t", func(w io.Writer) error { _, err := io.WriteString(w, "content"); return err }); err != nil {
		t.Fatal(err)
	}
	started := make(chan struct{})
	release := make(chan struct{})
	done := make(chan error, 1)
	writer := &blockingResponse{discardResponse: discardResponse{header: make(http.Header)}, started: started, release: release}
	go func() { done <- s.Serve(ctx, job.ID, "o", "t", writer, httptest.NewRequest("GET", "/", nil)) }()
	<-started
	short, cancel := context.WithTimeout(ctx, 30*time.Millisecond)
	defer cancel()
	if err := s.Cancel(short, job.ID, "o", "t"); err == nil {
		t.Fatal("active reader was deleted")
	}
	if err := s.Cleanup(ctx); err != nil {
		t.Fatal(err)
	}
	close(release)
	if err := <-done; err != nil {
		t.Fatal(err)
	}
	if err := s.Cancel(ctx, job.ID, "o", "t"); err != nil {
		t.Fatal(err)
	}
	if err := s.Serve(ctx, job.ID, "o", "t", httptest.NewRecorder(), httptest.NewRequest("GET", "/", nil)); err != ErrConflict {
		t.Fatal(err)
	}
}

type blockingResponse struct {
	discardResponse
	started, release chan struct{}
}

func (w *blockingResponse) Write(p []byte) (int, error) {
	close(w.started)
	<-w.release
	return w.discardResponse.Write(p)
}

func TestStalePreparationAndActiveSessionLimit(t *testing.T) {
	s := testStore(t)
	s.MaxTotalBytes = 10000
	ctx := context.Background()
	job, _ := s.Create(ctx, "o", "t", "download", "a", 0, "")
	s.now = func() time.Time { return time.Now().Add(2 * time.Hour) }
	if err := s.Cleanup(ctx); err != nil {
		t.Fatal(err)
	}
	if _, err := s.Get(job.ID, "o", "t"); err != ErrNotFound {
		t.Fatal("orphaned preparation retained")
	}
	for i := 0; i < MaxSessions; i++ {
		if _, err := s.Create(ctx, "o", "t", "upload", "empty", 0, ""); err != nil {
			t.Fatal(err)
		}
	}
	if _, err := s.Create(ctx, "o", "t", "upload", "extra", 0, ""); err != ErrLimit {
		t.Fatal("session limit ignored", err)
	}
}

func TestLostInitializationResponseAndOrphanCleanup(t *testing.T) {
	s := testStore(t)
	s.MaxTotalBytes = 4
	ctx := context.Background()
	orphan := filepath.Join(s.Dir, strings.Repeat("f", 32))
	if err := os.Mkdir(orphan, 0700); err != nil {
		t.Fatal(err)
	}
	original, err := s.Create(ctx, "o", "t", "upload", "a", 4, checksum("good"))
	if err != nil {
		t.Fatal(err)
	}
	if _, err = os.Stat(orphan); !os.IsNotExist(err) {
		t.Fatal("orphan blocks future transfers")
	}
	same, err := s.Create(ctx, "o", "t", "upload", "a", 4, checksum("good"))
	if err != nil || same.ID != original.ID {
		t.Fatal("initialization retry consumes quota", err)
	}
	if _, err = s.Create(ctx, "other", "t", "upload", "a", 4, checksum("good")); err != ErrLimit {
		t.Fatal("foreign initialization reused session", err)
	}
}

func TestCompletedUploadsDoNotAccumulateInAdmissionDirectory(t *testing.T) {
	s := testStore(t)
	ctx := context.Background()
	var last string
	for i := 0; i < 100; i++ {
		job, err := s.Create(ctx, "o", "t", "upload", fmt.Sprintf("file-%d", i), 0, checksum(""))
		if err != nil {
			t.Fatal(err)
		}
		if _, err = s.Complete(ctx, job.ID, "o", "t", func(io.Reader, int64) error { return nil }); err != nil {
			t.Fatal(err)
		}
		last = job.ID
	}
	entries, err := os.ReadDir(s.Dir)
	if err != nil {
		t.Fatal(err)
	}
	if len(entries) != 2 {
		t.Fatal("completed metadata slows admission", len(entries))
	}
	job, err := s.Get(last, "o", "t")
	if err != nil || job.Status != "completed" {
		t.Fatal(job, err)
	}
	if _, err = s.Complete(ctx, last, "o", "t", func(io.Reader, int64) error { t.Fatal("repeated completed publication"); return nil }); err != nil {
		t.Fatal(err)
	}
	s.now = func() time.Time { return time.Now().Add(2 * time.Hour) }
	if err = s.Cleanup(ctx); err != nil {
		t.Fatal(err)
	}
	if _, err = s.Get(last, "o", "t"); err != ErrNotFound {
		t.Fatal("completed metadata did not expire", err)
	}
}
