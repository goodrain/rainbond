// Package filetransfer stores bounded, resumable component transfers on the
// Region's shared filesystem. Files and metadata never enter a process cache.
package filetransfer

import (
	"context"
	"crypto/md5" // Chunk corruption detection, not authentication.
	"crypto/rand"
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"mime"
	"net/http"
	"os"
	"path/filepath"
	"regexp"
	"strings"
	"time"

	"github.com/gofrs/flock"
)

// Default limits apply to the new transfer API; legacy APIs retain their limits.
const (
	DefaultMaxFileBytes  int64 = 10 << 30
	DefaultMaxTotalBytes int64 = 50 << 30
	DefaultChunkBytes    int64 = 8 << 20
	MaxSessions                = 64
)

// Public errors intentionally contain no filesystem paths or credentials.
var (
	ErrNotFound = errors.New("transfer not found or expired")
	ErrLimit    = errors.New("file transfer quota or size limit exceeded")
	ErrConflict = errors.New("transfer busy or offset/state mismatch; refresh its status")
	ErrChecksum = errors.New("chunk size or checksum mismatch")
)

var validID = regexp.MustCompile(`^[a-f0-9]{32}$`)
var validChecksum = regexp.MustCompile(`^[a-f0-9]{32}$`)

// Session is the durable acknowledgement for a transfer. Owner and Target are
// internal authorization bindings, removed by Public before serialization.
type Session struct {
	ID          string    `json:"id"`
	Kind        string    `json:"kind"`
	Name        string    `json:"name"`
	Size        int64     `json:"size"`
	Offset      int64     `json:"offset"`
	ChunkSize   int64     `json:"chunk_size"`
	Status      string    `json:"status"`
	ETag        string    `json:"etag,omitempty"`
	Error       string    `json:"error,omitempty"`
	ExpiresAt   time.Time `json:"expires_at"`
	CreatedAt   time.Time `json:"created_at"`
	Owner       string    `json:"owner,omitempty"`
	Target      string    `json:"target,omitempty"`
	Fingerprint string    `json:"fingerprint,omitempty"`
	Reserved    int64     `json:"reserved,omitempty"`
}

// Public returns a copy without server-only ownership, scope or quota data.
func (s Session) Public() Session { s.Owner = ""; s.Target = ""; s.Reserved = 0; return s }

// Store uses atomic metadata replacement and cross-process file locks. All API
// replicas must mount Dir on the same shared filesystem to resume across replicas.
type Store struct {
	Dir           string
	MaxFileBytes  int64
	MaxTotalBytes int64
	ChunkBytes    int64
	TTL           time.Duration
	now           func() time.Time
}

func (s *Store) clock() time.Time {
	if s.now != nil {
		return s.now()
	}
	return time.Now()
}
func (s *Store) maxFile() int64 {
	if s.MaxFileBytes > 0 {
		return s.MaxFileBytes
	}
	return DefaultMaxFileBytes
}
func (s *Store) maxTotal() int64 {
	if s.MaxTotalBytes > 0 {
		return s.MaxTotalBytes
	}
	return DefaultMaxTotalBytes
}
func (s *Store) chunkSize() int64 {
	if s.ChunkBytes > 0 {
		return s.ChunkBytes
	}
	return DefaultChunkBytes
}
func (s *Store) expiry() time.Duration {
	if s.TTL > 0 {
		return s.TTL
	}
	return 24 * time.Hour
}

// Completed acknowledgements live outside the active-task directory. A folder
// with thousands of completed files must not make every new admission scan all
// earlier metadata over shared storage.
func (s *Store) path(id string, names ...string) string {
	dir := filepath.Join(s.Dir, id)
	if _, err := os.Stat(dir); os.IsNotExist(err) {
		dir = filepath.Join(s.Dir, "completed", id)
	}
	return filepath.Join(append([]string{dir}, names...)...)
}

func (s *Store) load(id string) (*Session, error) {
	if !validID.MatchString(id) {
		return nil, ErrNotFound
	}
	data, err := os.ReadFile(filepath.Join(s.Dir, id, "session.json"))
	if os.IsNotExist(err) {
		data, err = os.ReadFile(filepath.Join(s.Dir, "completed", id, "session.json"))
	}
	if err != nil {
		return nil, ErrNotFound
	}
	var session Session
	if json.Unmarshal(data, &session) != nil || session.ID != id {
		return nil, ErrNotFound
	}
	return &session, nil
}
func (s *Store) save(session *Session) error {
	data, err := json.Marshal(session)
	if err != nil {
		return err
	}
	dir := s.path(session.ID)
	f, err := os.CreateTemp(dir, ".meta-*")
	if err != nil {
		return err
	}
	defer os.Remove(f.Name())
	if _, err = f.Write(data); err == nil {
		err = f.Sync()
	}
	closeErr := f.Close()
	if err != nil {
		return err
	}
	if closeErr != nil {
		return closeErr
	}
	if err = os.Rename(f.Name(), filepath.Join(dir, "session.json")); err != nil {
		return err
	}
	return syncDirectory(dir)
}
func syncDirectory(dir string) error {
	directory, err := os.Open(dir)
	if err != nil {
		return err
	}
	defer directory.Close()
	return directory.Sync()
}

// Get does not wait for preparation or a slow container write. Atomic metadata
// updates make polling safe while those operations hold the session lock.
func (s *Store) Get(id, owner, target string) (*Session, error) {
	session, err := s.load(id)
	if err != nil || session.Owner != owner || session.Target != target || !session.ExpiresAt.After(s.clock()) {
		return nil, ErrNotFound
	}
	return session, nil
}
func lock(ctx context.Context, name string) (func(), error) {
	l := flock.New(name)
	lockCtx, cancel := context.WithTimeout(ctx, 10*time.Second)
	defer cancel()
	ok, err := l.TryLockContext(lockCtx, 25*time.Millisecond)
	if err != nil {
		return nil, err
	}
	if !ok {
		return nil, ErrConflict
	}
	return func() { _ = l.Unlock() }, nil
}
func (s *Store) sessionLock(ctx context.Context, id, owner, target string) (*Session, func(), error) {
	if _, err := s.Get(id, owner, target); err != nil {
		return nil, nil, err
	}
	unlock, err := lock(ctx, s.path(id, ".lock"))
	if os.IsNotExist(err) {
		return nil, nil, ErrConflict
	}
	if err != nil {
		return nil, nil, err
	}
	session, err := s.Get(id, owner, target)
	if err != nil {
		unlock()
		return nil, nil, err
	}
	return session, unlock, nil
}
func (s *Store) rootLock(ctx context.Context) (func(), error) {
	if s.Dir == "" {
		return nil, errors.New("file transfer storage is not configured")
	}
	if err := os.MkdirAll(s.Dir, 0700); err != nil {
		return nil, err
	}
	return lock(ctx, filepath.Join(s.Dir, ".quota.lock"))
}

// Create reserves capacity before accepting data. Download reservations use the
// maximum output size and shrink to the actual size when preparation finishes.
func (s *Store) Create(ctx context.Context, owner, target, kind, name string, size int64, fingerprint string) (*Session, error) {
	if (kind != "upload" && kind != "download") || owner == "" || target == "" || name == "" || strings.ContainsRune(name, 0) || len(name) > 4096 || len(fingerprint) > 256 {
		return nil, errors.New("invalid transfer request")
	}
	if size < 0 || size > s.maxFile() {
		return nil, ErrLimit
	}
	unlock, err := s.rootLock(ctx)
	if err != nil {
		return nil, err
	}
	defer unlock()
	if err = s.cleanup(); err != nil {
		return nil, err
	}
	entries, err := os.ReadDir(s.Dir)
	if err != nil {
		return nil, err
	}
	reserved := size
	if kind == "download" {
		reserved = s.maxFile()
	}
	var sessions []*Session
	for _, entry := range entries {
		if !validID.MatchString(entry.Name()) {
			continue
		}
		existing, e := s.load(entry.Name())
		if e != nil {
			return nil, errors.New("transfer metadata unavailable")
		}
		// A lost initialization response must not reserve another full file.
		if kind == "upload" && validChecksum.MatchString(fingerprint) && existing.Kind == kind &&
			existing.Owner == owner && existing.Target == target && existing.Name == name &&
			existing.Size == size && existing.Fingerprint == fingerprint && existing.Status == "uploading" && existing.ExpiresAt.After(s.clock()) {
			return existing, nil
		}
		sessions = append(sessions, existing)
	}
	total := reserved
	count := 0
	for _, existing := range sessions {
		if existing.Status == "uploading" || existing.Status == "preparing" || existing.Status == "ready" {
			count++
		}
		if existing.Reserved > s.maxTotal()-total {
			return nil, ErrLimit
		}
		total += existing.Reserved
	}
	if count >= MaxSessions || total > s.maxTotal() {
		return nil, ErrLimit
	}
	random := make([]byte, 16)
	if _, err = rand.Read(random); err != nil {
		return nil, err
	}
	now := s.clock()
	session := &Session{ID: hex.EncodeToString(random), Owner: owner, Target: target, Kind: kind, Name: name, Size: size, ChunkSize: s.chunkSize(), Status: "uploading", Fingerprint: fingerprint, Reserved: reserved, CreatedAt: now, ExpiresAt: now.Add(s.expiry())}
	if kind == "download" {
		session.Status = "preparing"
	}
	dir := filepath.Join(s.Dir, session.ID)
	if err = os.Mkdir(dir, 0700); err != nil {
		return nil, err
	}
	if err = s.save(session); err != nil {
		os.RemoveAll(dir)
		return nil, err
	}
	return session, nil
}

// Cleanup never removes a session with an active writer or HTTP reader. The
// same quota lock is used for admission, reservation changes and reclamation.
func (s *Store) Cleanup(ctx context.Context) error {
	unlock, err := s.rootLock(ctx)
	if err != nil {
		return err
	}
	defer unlock()
	if err = s.cleanup(); err != nil {
		return err
	}
	return s.cleanupDirectory(filepath.Join(s.Dir, "completed"))
}
func (s *Store) cleanup() error { return s.cleanupDirectory(s.Dir) }
func (s *Store) cleanupDirectory(dir string) error {
	entries, err := os.ReadDir(dir)
	if os.IsNotExist(err) {
		return nil
	}
	if err != nil {
		return err
	}
	for _, entry := range entries {
		if !validID.MatchString(entry.Name()) {
			continue
		}
		session, err := s.load(entry.Name())
		if err != nil {
			// A creator can die after mkdir but before publishing its first metadata.
			// Admission holds the root lock, so no live creator can still be here.
			if _, statErr := os.Stat(filepath.Join(dir, entry.Name(), "session.json")); os.IsNotExist(statErr) {
				if removeErr := os.RemoveAll(filepath.Join(dir, entry.Name())); removeErr != nil {
					return removeErr
				}
				continue
			}
			return errors.New("transfer metadata unavailable")
		}
		stale := session.Status == "preparing" && session.CreatedAt.Add(time.Hour).Before(s.clock())
		archive := dir == s.Dir && session.Status == "completed"
		if session.ExpiresAt.After(s.clock()) && !stale && !archive {
			continue
		}
		l := flock.New(s.path(session.ID, ".lock"))
		ok, err := l.TryLock()
		if err != nil {
			return err
		}
		if !ok {
			continue
		}
		if archive && session.ExpiresAt.After(s.clock()) {
			err = s.archiveCompleted(session)
		} else {
			err = os.RemoveAll(filepath.Join(dir, session.ID))
		}
		_ = l.Unlock()
		if err != nil {
			return err
		}
	}
	return nil
}

// Cancel retains a small tombstone until expiry so cancelled requests cannot
// accidentally recreate a transfer or repeat a completed write.
func (s *Store) Cancel(ctx context.Context, id, owner, target string) error {
	session, unlock, err := s.sessionLock(ctx, id, owner, target)
	if err != nil {
		return err
	}
	defer unlock()
	if session.Status == "completed" {
		return ErrConflict
	}
	for _, name := range []string{"data", "partial"} {
		if err = os.Remove(s.path(id, name)); err != nil && !os.IsNotExist(err) {
			return err
		}
	}
	session.Status = "cancelled"
	return s.release(ctx, session, 0)
}
func (s *Store) archiveCompleted(session *Session) error {
	destination := filepath.Join(s.Dir, "completed")
	if err := os.MkdirAll(destination, 0700); err != nil {
		return err
	}
	if err := os.Remove(s.path(session.ID, "data")); err != nil && !os.IsNotExist(err) {
		return err
	}
	session.Reserved = 0
	if err := s.save(session); err != nil {
		return err
	}
	if err := os.Rename(filepath.Join(s.Dir, session.ID), filepath.Join(destination, session.ID)); err != nil {
		return err
	}
	if err := syncDirectory(destination); err != nil {
		return err
	}
	return syncDirectory(s.Dir)
}

func (s *Store) release(ctx context.Context, session *Session, reserved int64) error {
	unlock, err := s.rootLock(ctx)
	if err != nil {
		return err
	}
	defer unlock()
	session.Reserved = reserved
	return s.save(session)
}

// Chunk accepts only the next fixed-size chunk, or an identical acknowledged
// retry. A failed or unacknowledged chunk can never change the durable offset.
func (s *Store) Chunk(ctx context.Context, id, owner, target string, offset int64, checksum string, input io.Reader) (*Session, error) {
	if !validChecksum.MatchString(checksum) {
		return nil, ErrChecksum
	}
	session, unlock, err := s.sessionLock(ctx, id, owner, target)
	if err != nil {
		return nil, err
	}
	defer unlock()
	if session.Kind != "upload" || session.Status != "uploading" || offset < 0 || offset > session.Offset || offset%session.ChunkSize != 0 || offset >= session.Size {
		return nil, ErrConflict
	}
	length := session.ChunkSize
	if session.Size-offset < length {
		length = session.Size - offset
	}
	// Buffer only one bounded chunk. Validate it before touching durable bytes.
	payload, err := io.ReadAll(io.LimitReader(input, length+1))
	if err != nil {
		return nil, err
	}
	if int64(len(payload)) != length || fmt.Sprintf("%x", md5.Sum(payload)) != checksum {
		return nil, ErrChecksum
	}
	f, err := os.OpenFile(s.path(id, "data"), os.O_CREATE|os.O_RDWR, 0600)
	if err != nil {
		return nil, err
	}
	defer f.Close()
	if offset < session.Offset {
		if offset+length > session.Offset {
			return nil, ErrConflict
		}
		hash := md5.New()
		if _, err = io.Copy(hash, io.NewSectionReader(f, offset, length)); err != nil {
			return nil, err
		}
		if hex.EncodeToString(hash.Sum(nil)) != checksum {
			return nil, ErrChecksum
		}
		return session, nil
	}
	if err = f.Truncate(offset); err != nil {
		return nil, err
	}
	n, err := f.WriteAt(payload, offset)
	if err != nil {
		return nil, err
	}
	if int64(n) != length {
		return nil, io.ErrShortWrite
	}
	if err = f.Sync(); err != nil {
		return nil, err
	}
	session.Offset += length
	if err = s.save(session); err != nil {
		return nil, err
	}
	return session, nil
}

// Complete streams the acknowledged payload into an atomic destination writer.
// Failed container operations leave all acknowledged chunks available for retry.
func (s *Store) Complete(ctx context.Context, id, owner, target string, publish func(io.Reader, int64) error) (*Session, error) {
	session, unlock, err := s.sessionLock(ctx, id, owner, target)
	if err != nil {
		return nil, err
	}
	defer unlock()
	if session.Kind != "upload" {
		return nil, ErrConflict
	}
	if session.Status == "completed" {
		return session, nil
	}
	if session.Status != "uploading" || session.Offset != session.Size {
		return nil, ErrConflict
	}
	f, err := os.OpenFile(s.path(id, "data"), os.O_CREATE|os.O_RDONLY, 0600)
	if err != nil {
		return nil, err
	}
	defer f.Close()
	if validChecksum.MatchString(session.Fingerprint) {
		hash := md5.New()
		if _, err = io.Copy(hash, io.NewSectionReader(f, 0, session.Size)); err != nil {
			return nil, err
		}
		if hex.EncodeToString(hash.Sum(nil)) != session.Fingerprint {
			return nil, ErrChecksum
		}
	}
	if err = publish(io.NewSectionReader(f, 0, session.Size), session.Size); err != nil {
		return nil, err
	}
	session.Status = "completed"
	// Publish durable completion before removing the only retry source.
	if err = s.save(session); err != nil {
		return nil, err
	}
	quotaUnlock, err := s.rootLock(ctx)
	if err != nil {
		return nil, err
	}
	defer quotaUnlock()
	if err = s.archiveCompleted(session); err != nil {
		return nil, err
	}
	return session, nil
}

type limitWriter struct {
	writer    io.Writer
	remaining int64
}

func (w *limitWriter) Write(p []byte) (int, error) {
	if int64(len(p)) > w.remaining {
		return 0, ErrLimit
	}
	n, err := w.writer.Write(p)
	w.remaining -= int64(n)
	return n, err
}

// Prepare creates one immutable snapshot. Subsequent Range requests never
// re-read a changing container file or regenerate an archive.
func (s *Store) Prepare(ctx context.Context, id, owner, target string, produce func(io.Writer) error) error {
	session, unlock, err := s.sessionLock(ctx, id, owner, target)
	if err != nil {
		return err
	}
	defer unlock()
	if session.Kind != "download" || session.Status != "preparing" {
		return ErrConflict
	}
	f, err := os.OpenFile(s.path(id, "partial"), os.O_CREATE|os.O_EXCL|os.O_WRONLY, 0600)
	if err == nil {
		hash := sha256.New()
		output := &limitWriter{writer: io.MultiWriter(f, hash), remaining: session.Reserved}
		err = produce(output)
		if err == nil {
			err = f.Sync()
		}
		closeErr := f.Close()
		if err == nil {
			err = closeErr
		}
		if err == nil {
			err = ctx.Err()
		}
		if err == nil {
			err = os.Rename(f.Name(), s.path(id, "data"))
		}
		if err == nil {
			session.Size = session.Reserved - output.remaining
			session.ETag = `"` + hex.EncodeToString(hash.Sum(nil)) + `"`
			session.Status = "ready"
			return s.release(ctx, session, session.Size)
		}
	}
	_ = os.Remove(s.path(id, "partial"))
	_ = os.Remove(s.path(id, "data"))
	session.Status = "failed"
	session.Error = "Unable to prepare download; retry or check the component and transfer limits"
	// The operation's context may have expired; use a short independent write to
	// record failure and release its disk reservation.
	failureCtx, cancel := context.WithTimeout(context.Background(), 10*time.Second)
	defer cancel()
	if saveErr := s.release(failureCtx, session, 0); saveErr != nil {
		return saveErr
	}
	return err
}

// Serve keeps the snapshot locked until HTTP streaming finishes. ServeContent
// implements HEAD, Range/206/416 and If-Range with a stable strong ETag.
func (s *Store) Serve(ctx context.Context, id, owner, target string, w http.ResponseWriter, r *http.Request) error {
	initial, err := s.Get(id, owner, target)
	if err != nil {
		return err
	}
	if initial.Kind != "download" || initial.Status != "ready" {
		return ErrConflict
	}
	l := flock.New(s.path(id, ".lock"))
	ok, err := l.TryRLockContext(ctx, 25*time.Millisecond)
	if err != nil {
		return err
	}
	if !ok {
		return ErrConflict
	}
	defer l.Unlock()
	session, err := s.Get(id, owner, target)
	if err != nil {
		return err
	}
	if session.Kind != "download" || session.Status != "ready" {
		return ErrConflict
	}
	f, err := os.Open(s.path(id, "data"))
	if err != nil {
		return ErrNotFound
	}
	defer f.Close()
	w.Header().Set("Content-Type", "application/octet-stream")
	w.Header().Set("Content-Disposition", mime.FormatMediaType("attachment", map[string]string{"filename": session.Name}))
	w.Header().Set("Cache-Control", "private, no-store")
	w.Header().Set("X-Content-Type-Options", "nosniff")
	w.Header().Set("X-Accel-Buffering", "no")
	w.Header().Set("ETag", session.ETag)
	http.ServeContent(w, r, session.Name, session.CreatedAt, f)
	return nil
}
