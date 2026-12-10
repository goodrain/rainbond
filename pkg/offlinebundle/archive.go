package offlinebundle

import (
	"archive/tar"
	"bufio"
	"bytes"
	"compress/gzip"
	"context"
	"crypto/sha256"
	"encoding/hex"
	"errors"
	"fmt"
	"io"
	"os"
	"path"
	"path/filepath"
	"strings"

	"github.com/klauspost/compress/zstd"
)

func normalizeLimits(l Limits) (Limits, error) {
	if l.MaxArchiveBytes < 0 || l.MaxExpandedBytes < 0 || l.MaxFileBytes < 0 || l.MaxMetadataBytes < 0 || l.MaxFiles < 0 {
		return l, errors.New("archive limits cannot be negative")
	}
	if l.MaxArchiveBytes == 0 {
		l.MaxArchiveBytes = 80 << 30
	}
	if l.MaxExpandedBytes == 0 {
		l.MaxExpandedBytes = 160 << 30
	}
	if l.MaxFileBytes == 0 {
		l.MaxFileBytes = 80 << 30
	}
	if l.MaxMetadataBytes == 0 {
		l.MaxMetadataBytes = 16 << 20
	}
	if l.MaxFiles == 0 {
		l.MaxFiles = 200000
	}
	return l, nil
}

func safeName(name string, directory bool) (string, error) {
	if directory {
		name = strings.TrimSuffix(name, "/")
	}
	if name == "" || len(name) > 4096 || strings.ContainsAny(name, "\\\x00\r\n") || strings.HasPrefix(name, "/") || strings.Contains(name, ":") || path.Clean(name) != name || name == "." || name == ".." || strings.HasPrefix(name, "../") {
		return "", fmt.Errorf("unsafe archive path %q", name)
	}
	return name, nil
}

type contextReader struct {
	ctx    context.Context
	reader io.Reader
}

func (r contextReader) Read(p []byte) (int, error) {
	if err := r.ctx.Err(); err != nil {
		return 0, err
	}
	return r.reader.Read(p)
}

func ensureDirectoryParents(destination string) error {
	// The caller owns this parent directory. Resolve system aliases such as
	// macOS /var -> /private/var before rejecting unexpected directory types.
	parent, err := filepath.EvalSymlinks(filepath.Dir(destination))
	if err != nil {
		return fmt.Errorf("archive destination parent: %w", err)
	}
	for current := parent; ; current = filepath.Dir(current) {
		info, err := os.Lstat(current)
		if err != nil {
			return fmt.Errorf("archive destination parent: %w", err)
		}
		if !info.IsDir() || info.Mode()&os.ModeSymlink != 0 {
			return errors.New("archive destination has a non-directory or symlink parent")
		}
		if current == filepath.Dir(current) {
			return nil
		}
	}
}

func openArchive(ctx context.Context, archivePath string, limits Limits) (io.Reader, func(), error) {
	info, err := os.Lstat(archivePath)
	if err != nil {
		return nil, nil, err
	}
	if !info.Mode().IsRegular() || info.Size() > limits.MaxArchiveBytes {
		return nil, nil, errors.New("archive is not a regular file or exceeds compressed size limit")
	}
	file, err := os.Open(archivePath)
	if err != nil {
		return nil, nil, err
	}
	closeFile := func() { _ = file.Close() }
	buffer := bufio.NewReader(contextReader{ctx: ctx, reader: file})
	header, err := buffer.Peek(4)
	if err != nil && err != io.EOF {
		closeFile()
		return nil, nil, err
	}
	var reader io.Reader = buffer
	closeAll := closeFile
	if len(header) >= 2 && bytes.Equal(header[:2], []byte{0x1f, 0x8b}) {
		decoder, err := gzip.NewReader(buffer)
		if err != nil {
			closeFile()
			return nil, nil, err
		}
		reader = decoder
		closeAll = func() { _ = decoder.Close(); closeFile() }
	} else if len(header) == 4 && bytes.Equal(header, []byte{0x28, 0xb5, 0x2f, 0xfd}) {
		decoder, err := zstd.NewReader(buffer, zstd.WithDecoderConcurrency(1), zstd.WithDecoderMaxMemory(64<<20), zstd.WithDecoderMaxWindow(64<<20))
		if err != nil {
			closeFile()
			return nil, nil, err
		}
		reader = decoder
		closeAll = func() { decoder.Close(); closeFile() }
	}
	return contextReader{ctx: ctx, reader: reader}, closeAll, nil
}

// ExtractTar safely unpacks a tar, gzip or zstd archive into a new private
// directory. It rejects links and special files, and removes its own directory
// on error. Callers must verify an enclosing signed package before activation.
func ExtractTar(ctx context.Context, archivePath, destination string, supplied Limits) (err error) {
	_, err = extractTar(ctx, archivePath, destination, supplied)
	return err
}

func extractTar(ctx context.Context, archivePath, destination string, supplied Limits) (members map[string]File, err error) {
	if err = ctx.Err(); err != nil {
		return nil, err
	}
	limits, err := normalizeLimits(supplied)
	if err != nil {
		return nil, err
	}
	destination, err = filepath.Abs(destination)
	if err != nil {
		return nil, err
	}
	if err = ensureDirectoryParents(destination); err != nil {
		return nil, err
	}
	if err = os.Mkdir(destination, 0700); err != nil {
		return nil, fmt.Errorf("create new archive destination: %w", err)
	}
	defer func() {
		if err != nil {
			_ = os.RemoveAll(destination)
		}
	}()
	reader, closeReader, err := openArchive(ctx, archivePath, limits)
	if err != nil {
		return nil, err
	}
	defer closeReader()
	// Bound all decompressed bytes as well as regular file payloads. This covers
	// padding, extended headers and data following an archive's end marker.
	totalLimit := limits.MaxExpandedBytes + int64(limits.MaxFiles)*1024 + 2*limits.MaxMetadataBytes + 1<<20
	if totalLimit < limits.MaxExpandedBytes {
		return nil, errors.New("archive limit overflow")
	}
	limited := &io.LimitedReader{R: reader, N: totalLimit + 1}
	tr := tar.NewReader(limited)
	members = map[string]File{}
	seen := map[string]bool{}
	var expanded int64
	var count int
	for {
		hdr, readErr := tr.Next()
		if readErr == io.EOF {
			break
		}
		if readErr != nil {
			return nil, fmt.Errorf("read tar: %w", readErr)
		}
		if err = ctx.Err(); err != nil {
			return nil, err
		}
		count++
		if count > limits.MaxFiles {
			return nil, errors.New("archive has too many entries")
		}
		directory := hdr.Typeflag == tar.TypeDir
		name, nameErr := safeName(hdr.Name, directory)
		if nameErr != nil {
			return nil, nameErr
		}
		if seen[name] {
			return nil, fmt.Errorf("duplicate archive entry %q", name)
		}
		seen[name] = true
		target := filepath.Join(destination, filepath.FromSlash(name))
		if directory {
			if hdr.Size != 0 {
				return nil, errors.New("directory contains payload")
			}
			if err = os.MkdirAll(target, 0700); err != nil {
				return nil, err
			}
			continue
		}
		if hdr.Typeflag != tar.TypeReg && hdr.Typeflag != tar.TypeRegA {
			return nil, fmt.Errorf("unsupported archive entry type for %q", name)
		}
		if hdr.Size < 0 || hdr.Size > limits.MaxFileBytes || hdr.Size > limits.MaxExpandedBytes-expanded {
			return nil, errors.New("archive exceeds expanded file size limits")
		}
		if (name == "bundle.json" || name == "bundle.sig" || strings.HasSuffix(name, ".json") || strings.HasSuffix(name, ".sha256")) && hdr.Size > limits.MaxMetadataBytes {
			return nil, errors.New("archive metadata is too large")
		}
		expanded += hdr.Size
		if err = os.MkdirAll(filepath.Dir(target), 0700); err != nil {
			return nil, err
		}
		output, openErr := os.OpenFile(target, os.O_WRONLY|os.O_CREATE|os.O_EXCL, 0600)
		if openErr != nil {
			return nil, openErr
		}
		h := sha256.New()
		written, copyErr := io.CopyN(io.MultiWriter(output, h), contextReader{ctx: ctx, reader: tr}, hdr.Size)
		closeErr := output.Close()
		if copyErr != nil || written != hdr.Size {
			return nil, fmt.Errorf("truncated archive member %q: %w", name, copyErr)
		}
		if closeErr != nil {
			return nil, closeErr
		}
		members[name] = File{SHA256: hex.EncodeToString(h.Sum(nil)), Size: written}
	}
	// tar stops at zero blocks; force decompressor checksum validation and reject
	// a second archive or hidden data after them. Standard zero padding is fine.
	buffer := make([]byte, 32<<10)
	for {
		n, readErr := limited.Read(buffer)
		for _, value := range buffer[:n] {
			if value != 0 {
				return nil, errors.New("archive contains trailing non-zero data")
			}
		}
		if readErr == io.EOF {
			break
		}
		if readErr != nil {
			return nil, fmt.Errorf("archive trailer: %w", readErr)
		}
	}
	if limited.N <= 0 {
		return nil, errors.New("archive exceeds decompressed stream limit")
	}
	return members, nil
}
