// Package offlinepackager creates content-bound offline update archives for
// publishing pipelines. Private signing material is never included in a bundle.
package offlinepackager

import (
	"archive/tar"
	"bytes"
	"context"
	"crypto/ed25519"
	"crypto/sha256"
	"crypto/subtle"
	"crypto/x509"
	"encoding/base64"
	"encoding/hex"
	"encoding/pem"
	"fmt"
	"io"
	"os"
	"path/filepath"
	"sort"
	"strings"

	"github.com/goodrain/rainbond/pkg/offlinebundle"
)

const maxPayloadFiles = 100000
const maxPayloadBytes int64 = 64 << 30

// Result identifies the exact completed archive without exposing its signing key.
type Result struct {
	SHA256 string `json:"sha256"`
	Size   int64  `json:"size"`
	Files  int    `json:"files"`
}

// LoadPrivateKey accepts an owner-only Ed25519 seed, full key, or PKCS8 PEM.
func LoadPrivateKey(name string) (ed25519.PrivateKey, error) {
	info, err := os.Lstat(name)
	if err != nil || !info.Mode().IsRegular() || info.Size() > 8192 || info.Mode().Perm()&0077 != 0 {
		return nil, fmt.Errorf("publisher key must be an owner-only regular file")
	}
	data, err := os.ReadFile(name)
	if err != nil {
		return nil, fmt.Errorf("cannot read publisher key")
	}
	defer clear(data)
	if block, rest := pem.Decode(data); block != nil {
		if block.Type != "PRIVATE KEY" || len(bytes.TrimSpace(rest)) != 0 {
			return nil, fmt.Errorf("publisher key must contain one PKCS8 private key")
		}
		parsed, err := x509.ParsePKCS8PrivateKey(block.Bytes)
		clear(block.Bytes)
		if err != nil {
			return nil, fmt.Errorf("invalid publisher private key")
		}
		key, ok := parsed.(ed25519.PrivateKey)
		if !ok {
			return nil, fmt.Errorf("publisher key must use Ed25519")
		}
		return checkedKey(key)
	}
	if len(data) == ed25519.SeedSize {
		return ed25519.NewKeyFromSeed(data), nil
	}
	return checkedKey(ed25519.PrivateKey(data))
}

func checkedKey(key ed25519.PrivateKey) (ed25519.PrivateKey, error) {
	if len(key) != ed25519.PrivateKeySize {
		return nil, fmt.Errorf("invalid Ed25519 publisher key length")
	}
	derived := ed25519.NewKeyFromSeed(key[:ed25519.SeedSize])
	if subtle.ConstantTimeCompare(derived, key) != 1 {
		clear(derived)
		return nil, fmt.Errorf("invalid Ed25519 publisher key")
	}
	return derived, nil
}

// OutsideSource verifies that a sensitive input or output is outside payloadDir.
func OutsideSource(payloadDir, name string) bool {
	root, err := filepath.Abs(payloadDir)
	if err != nil {
		return false
	}
	file, err := filepath.Abs(name)
	if err != nil {
		return false
	}
	root, err = filepath.EvalSymlinks(root)
	if err != nil {
		return false
	}
	// The output may not exist yet, but its parent directory must already exist.
	parent, err := filepath.EvalSymlinks(filepath.Dir(file))
	if err != nil {
		return false
	}
	file = filepath.Join(parent, filepath.Base(file))
	relative, err := filepath.Rel(root, file)
	return err == nil && (relative == ".." || strings.HasPrefix(relative, ".."+string(filepath.Separator)))
}

// Build creates a deterministic tar and publishes it atomically without replacing
// an existing file. Every payload is hashed again while writing to detect changes.
func Build(ctx context.Context, source string, manifest offlinebundle.Manifest, private ed25519.PrivateKey, output string) (*Result, error) {
	key, err := checkedKey(private)
	if err != nil {
		return nil, err
	}
	defer clear(key)
	if manifest.KeyID == "" {
		return nil, fmt.Errorf("publisher key_id is required")
	}
	root, err := filepath.Abs(source)
	if err != nil {
		return nil, err
	}
	info, err := os.Lstat(root)
	if err != nil || !info.IsDir() || info.Mode()&os.ModeSymlink != 0 {
		return nil, fmt.Errorf("payload source must be a regular directory")
	}
	if !OutsideSource(root, output) {
		return nil, fmt.Errorf("output archive must be outside the payload source")
	}
	if _, err := os.Lstat(output); !os.IsNotExist(err) {
		return nil, fmt.Errorf("output archive already exists or is unavailable")
	}
	manifest.Files = make(map[string]offlinebundle.File)
	var total int64
	err = filepath.WalkDir(root, func(name string, entry os.DirEntry, walkErr error) error {
		if walkErr != nil {
			return walkErr
		}
		if err := ctx.Err(); err != nil {
			return err
		}
		if entry.Type()&os.ModeSymlink != 0 {
			return fmt.Errorf("payload links are not allowed")
		}
		if entry.IsDir() {
			return nil
		}
		stat, err := entry.Info()
		if err != nil || !stat.Mode().IsRegular() {
			return fmt.Errorf("payload must contain only regular files")
		}
		rel, err := filepath.Rel(root, name)
		if err != nil {
			return err
		}
		rel = filepath.ToSlash(rel)
		if rel == "bundle.json" || rel == "bundle.sig" || strings.ContainsAny(rel, "\\\x00\r\n") {
			return fmt.Errorf("payload contains a reserved or invalid path")
		}
		if stat.Size() > maxPayloadBytes-total || len(manifest.Files) >= maxPayloadFiles {
			return fmt.Errorf("payload exceeds archive limits")
		}
		digest, size, err := hashFile(ctx, name, io.Discard)
		if err != nil {
			return err
		}
		if size != stat.Size() {
			return fmt.Errorf("payload changed while hashing")
		}
		manifest.Files[rel] = offlinebundle.File{SHA256: digest, Size: size}
		total += size
		return nil
	})
	if err != nil {
		return nil, err
	}
	if len(manifest.Files) == 0 {
		return nil, fmt.Errorf("payload directory is empty")
	}
	metadata, err := offlinebundle.CanonicalManifest(manifest)
	if err != nil {
		return nil, err
	}
	signature := []byte(base64.StdEncoding.EncodeToString(ed25519.Sign(key, metadata)))
	staged, err := os.CreateTemp(filepath.Dir(output), ".offline-package-*")
	if err != nil {
		return nil, err
	}
	defer os.Remove(staged.Name())
	defer staged.Close()
	archiveHash := sha256.New()
	writer := tar.NewWriter(io.MultiWriter(staged, archiveHash))
	for _, item := range []struct {
		name string
		body []byte
	}{{"bundle.json", metadata}, {"bundle.sig", signature}} {
		if err := writer.WriteHeader(&tar.Header{Name: item.name, Mode: 0600, Size: int64(len(item.body)), Typeflag: tar.TypeReg}); err != nil {
			return nil, err
		}
		if _, err := writer.Write(item.body); err != nil {
			return nil, err
		}
	}
	names := make([]string, 0, len(manifest.Files))
	for name := range manifest.Files {
		names = append(names, name)
	}
	sort.Strings(names)
	for _, name := range names {
		record := manifest.Files[name]
		if err := ctx.Err(); err != nil {
			return nil, err
		}
		if err := writer.WriteHeader(&tar.Header{Name: name, Mode: 0644, Size: record.Size, Typeflag: tar.TypeReg}); err != nil {
			return nil, err
		}
		digest, size, err := hashFile(ctx, filepath.Join(root, filepath.FromSlash(name)), writer)
		if err != nil {
			return nil, err
		}
		if digest != record.SHA256 || size != record.Size {
			return nil, fmt.Errorf("payload changed while packaging")
		}
	}
	if err := writer.Close(); err != nil {
		return nil, err
	}
	if err := staged.Sync(); err != nil {
		return nil, err
	}
	stat, err := staged.Stat()
	if err != nil {
		return nil, err
	}
	if err := staged.Close(); err != nil {
		return nil, err
	}
	verification, err := os.MkdirTemp(filepath.Dir(output), ".offline-verify-*")
	if err != nil {
		return nil, err
	}
	defer os.RemoveAll(verification)
	if _, err := offlinebundle.Inspect(ctx, staged.Name(), filepath.Join(verification, "contents"), offlinebundle.Options{TrustedKeys: map[string]ed25519.PublicKey{manifest.KeyID: key.Public().(ed25519.PublicKey)}}); err != nil {
		return nil, fmt.Errorf("generated bundle did not pass validation: %w", err)
	}
	if err := os.Link(staged.Name(), output); err != nil {
		return nil, fmt.Errorf("cannot publish output archive: %w", err)
	}
	return &Result{SHA256: hex.EncodeToString(archiveHash.Sum(nil)), Size: stat.Size(), Files: len(names)}, nil
}

func hashFile(ctx context.Context, name string, destination io.Writer) (string, int64, error) {
	before, err := os.Lstat(name)
	if err != nil || !before.Mode().IsRegular() {
		return "", 0, fmt.Errorf("payload is not a regular file")
	}
	file, err := os.Open(name)
	if err != nil {
		return "", 0, err
	}
	defer file.Close()
	opened, err := file.Stat()
	if err != nil || !os.SameFile(before, opened) {
		return "", 0, fmt.Errorf("payload changed while opening")
	}
	hash := sha256.New()
	buffer := make([]byte, 1<<20)
	var size int64
	for {
		if err := ctx.Err(); err != nil {
			return "", size, err
		}
		n, err := file.Read(buffer)
		if n > 0 {
			written, writeErr := io.MultiWriter(destination, hash).Write(buffer[:n])
			size += int64(written)
			if writeErr != nil {
				return "", size, writeErr
			}
		}
		if err == io.EOF {
			break
		}
		if err != nil {
			return "", size, err
		}
		if size > maxPayloadBytes {
			return "", size, fmt.Errorf("payload exceeds file limit")
		}
	}
	return hex.EncodeToString(hash.Sum(nil)), size, nil
}
