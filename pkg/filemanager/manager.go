// Package filemanager implements bounded operations inside an authorized volume.
// Commands receive paths as arguments, never as interpolated shell source.
package filemanager

import (
	"archive/tar"
	"archive/zip"
	"bytes"
	"context"
	"errors"
	"fmt"
	"io"
	"path"
	"strconv"
	"strings"
)

// Operation limits bound selection size, archive entries, and transferred content.
const (
	MaxSelection           = 100
	MaxEntries             = 10000
	MaxTransferBytes int64 = 256 << 20
)

// Errors identify invalid scope, read-only volumes, and resource limits.
var (
	ErrForbidden = errors.New("path is outside the writable volume or crosses a nested mount")
	ErrReadOnly  = errors.New("volume is read-only")
	ErrLimit     = errors.New("file operation exceeds the configured selection, entry or transfer size limit")
)

// Scope is resolved from component records and the selected pod's actual mounts.
type Scope struct {
	Root         string   `json:"root"`
	Directory    string   `json:"directory"`
	ReadOnly     bool     `json:"read_only"`
	NestedMounts []string `json:"-"`
}

// Runner executes a command in the authorized container using the supplied context.
type Runner func(context.Context, []string, io.Reader, io.Writer, io.Writer) error

// Manager performs bounded file operations within a resolved volume scope.
type Manager struct {
	Scope    Scope
	Run      Runner
	MaxBytes int64 // Zero uses the legacy limit; transfer controllers set a configured quota.
}

// Entry describes a file, directory, link, or special filesystem entry.
type Entry struct {
	Name     string `json:"name"`
	Type     string `json:"type"`
	Size     int64  `json:"size"`
	Modified int64  `json:"modified"`
}

// Result records the outcome of one item in a batch operation.
type Result struct {
	Name    string `json:"name"`
	Success bool   `json:"success"`
	Error   string `json:"error,omitempty"`
}

// Pin the working directory before operating on a single basename. Reject any
// symlink in the directory path instead of trusting a lexical prefix check.
const enterDirectory = `set -eu
export LC_ALL=C
root=$1
directory=$2
shift 2
cd -P "$root"
[ "$(pwd -P)" = "$root" ] || { echo 'symbolic-link volume root is not supported' >&2; exit 1; }
cd -P "./$directory"
expected=$root
[ -z "$directory" ] || expected=$root/$directory
[ "$(pwd -P)" = "$expected" ] || { echo 'symbolic-link directories are not supported' >&2; exit 1; }
`

func validRelative(value string, empty bool) bool {
	if value == "" {
		return empty
	}
	if path.IsAbs(value) || strings.ContainsRune(value, 0) || len(value) > 4096 {
		return false
	}
	for _, part := range strings.Split(value, "/") {
		if part == "" || part == "." || part == ".." {
			return false
		}
	}
	return true
}

func validName(name string) bool {
	return validRelative(name, false) && !strings.Contains(name, "/") && len(name) <= 255
}

func within(parent, child string) bool {
	return parent == child || strings.HasPrefix(child, parent+"/")
}

func (m Manager) validate(write bool, names []string) error {
	if m.Run == nil || !path.IsAbs(m.Scope.Root) || m.Scope.Root == "/" || path.Clean(m.Scope.Root) != m.Scope.Root || strings.ContainsRune(m.Scope.Root, 0) || !validRelative(m.Scope.Directory, true) {
		return ErrForbidden
	}
	if write && m.Scope.ReadOnly {
		return ErrReadOnly
	}
	if len(names) > MaxSelection {
		return ErrLimit
	}
	seen := map[string]bool{}
	for _, name := range names {
		if !validName(name) || seen[name] {
			return fmt.Errorf("invalid or duplicate filename")
		}
		seen[name] = true
	}
	for _, mount := range m.Scope.NestedMounts {
		if m.Scope.Directory != "" && within(mount, m.Scope.Directory) {
			return ErrForbidden
		}
		for _, name := range names {
			target := path.Join(m.Scope.Directory, name)
			if within(target, mount) || within(mount, target) {
				return ErrForbidden
			}
		}
	}
	return nil
}

func (m Manager) execute(ctx context.Context, script string, args []string, stdin io.Reader, stdout io.Writer) error {
	command := append([]string{"sh", "-c", enterDirectory + script, "rainbond-file-manager", m.Scope.Root, m.Scope.Directory}, args...)
	stderr := &limitedBuffer{limit: 8192}
	if err := m.Run(ctx, command, stdin, stdout, stderr); err != nil {
		if ctx.Err() != nil {
			return ctx.Err()
		}
		return fmt.Errorf("file operation failed (container requires sh and standard file utilities): %s: %w", strings.TrimSpace(stderr.String()), err)
	}
	return nil
}

type limitedBuffer struct {
	bytes.Buffer
	limit int
	err   error
}

func (b *limitedBuffer) Write(p []byte) (int, error) {
	if b.Len()+len(p) > b.limit {
		b.err = ErrLimit
		return 0, ErrLimit
	}
	return b.Buffer.Write(p)
}

func (m Manager) limit() int64 {
	if m.MaxBytes > 0 {
		return m.MaxBytes
	}
	return MaxTransferBytes
}

// List uses NUL-delimited fields so whitespace and newlines in names survive.
func (m Manager) List(ctx context.Context) ([]Entry, error) {
	if err := m.validate(false, nil); err != nil {
		return nil, err
	}
	output := &limitedBuffer{limit: 4 << 20}
	err := m.execute(ctx, `for entry in ./* ./.[!.]* ./..?*; do
 [ -e "$entry" ] || [ -L "$entry" ] || continue
 kind=other
 if [ -L "$entry" ]; then kind=symlink; elif [ -d "$entry" ]; then kind=directory; elif [ -f "$entry" ]; then kind=file; fi
 metadata=$(stat -c '%s %Y' "$entry" 2>/dev/null) || metadata='0 0'
 printf '%s\000%s\000%s\000%s\000' "${entry#./}" "$kind" "${metadata%% *}" "${metadata#* }"
done`, nil, nil, output)
	if err != nil {
		return nil, err
	}
	if output.err != nil {
		return nil, output.err
	}
	fields := strings.Split(output.String(), "\x00")
	if len(fields)%4 != 1 || fields[len(fields)-1] != "" {
		return nil, errors.New("incomplete directory listing")
	}
	if len(fields)/4 > MaxEntries {
		return nil, ErrLimit
	}
	entries := make([]Entry, 0, len(fields)/4)
	for i := 0; i+3 < len(fields); i += 4 {
		size, _ := strconv.ParseInt(fields[i+2], 10, 64)
		modified, _ := strconv.ParseInt(fields[i+3], 10, 64)
		entries = append(entries, Entry{Name: fields[i], Type: fields[i+1], Size: size, Modified: modified})
	}
	return entries, nil
}

// Mkdir creates a single directory without replacing an existing entry.
func (m Manager) Mkdir(ctx context.Context, name string) error {
	if err := m.validate(true, []string{name}); err != nil {
		return err
	}
	return m.execute(ctx, `mkdir -- "./$1"`, []string{name}, nil, io.Discard)
}

// Delete validates the entire selection before deleting entries sequentially.
func (m Manager) Delete(ctx context.Context, names []string) ([]Result, error) {
	if len(names) == 0 {
		return nil, errors.New("select at least one item")
	}
	if err := m.validate(true, names); err != nil {
		return nil, err
	}
	results := make([]Result, 0, len(names))
	for _, name := range names {
		if ctx.Err() != nil {
			return results, ctx.Err()
		}
		// rm does not traverse symlinks inside a selected directory. A leading
		// './' and '--' prevent filenames from becoming command options.
		err := m.execute(ctx, `rm -r -- "./$1"`, []string{name}, nil, io.Discard)
		result := Result{Name: name, Success: err == nil}
		if err != nil {
			result.Error = err.Error()
		}
		results = append(results, result)
	}
	return results, nil
}

// ValidateUpload checks a relative upload destination without modifying it.
func (m Manager) ValidateUpload(relative string, size int64) error {
	if !validRelative(relative, false) {
		return ErrForbidden
	}
	if size < 0 || size > m.limit() {
		return ErrLimit
	}
	return m.validate(true, []string{strings.Split(relative, "/")[0]})
}

// Put writes each file through a temporary sibling and replaces the destination
// only after the input is complete. mv -T refuses a destination directory.
func (m Manager) Put(ctx context.Context, relative string, input io.Reader, size int64) error {
	if err := m.ValidateUpload(relative, size); err != nil {
		return err
	}

	return m.execute(ctx, `remaining=$1
expectedSize=$2
while [ "${remaining#*/}" != "$remaining" ]; do
 part=${remaining%%/*}
 remaining=${remaining#*/}
 [ ! -L "./$part" ] || { echo 'symbolic-link upload path' >&2; exit 1; }
 [ -d "./$part" ] || mkdir -- "./$part"
 cd -P "./$part"
 expected=$expected/$part
 [ "$(pwd -P)" = "$expected" ] || { echo 'symbolic-link upload directory' >&2; exit 1; }
done
[ ! -L "./$remaining" ] && [ ! -d "./$remaining" ] || { echo 'upload destination is a link or directory' >&2; exit 1; }
mode=644
owner=''
if [ -e "./$remaining" ]; then
 [ -w "./$remaining" ] || { echo 'upload destination is not writable' >&2; exit 1; }
 mode=$(stat -c '%a' "./$remaining")
 mode=$(printf '%03o' "$((0$mode & 0777))")
 owner=$(stat -c '%u:%g' "./$remaining")
fi
temp=$(mktemp ./.rainbond-upload.XXXXXX)
trap 'rm -f -- "$temp"' EXIT HUP INT TERM
cat > "$temp"
[ "$(wc -c < "$temp" | tr -d ' ')" = "$expectedSize" ] || { echo 'incomplete upload' >&2; exit 1; }
[ -z "$owner" ] || chown "$owner" "$temp"
chmod "$mode" "$temp"
mv -fT -- "$temp" "./$remaining"
trap - EXIT HUP INT TERM`, []string{relative, strconv.FormatInt(size, 10)}, input, io.Discard)
}

// ValidateDownload checks a selection before creating a transfer task.
func (m Manager) ValidateDownload(names []string) error {
	if len(names) == 0 {
		return errors.New("select at least one item")
	}
	return m.validate(false, names)
}

// Download pins an open regular file and checks its resolved /proc descriptor
// before reading, so a renamed symlink cannot redirect a concurrent download.
func (m Manager) Download(ctx context.Context, name string, output io.Writer) error {
	if err := m.validate(false, []string{name}); err != nil {
		return err
	}
	bounded := &boundedWriter{writer: output, remaining: m.limit()}
	err := m.execute(ctx, `[ ! -L "./$1" ] && [ -f "./$1" ] || { echo 'select a regular file' >&2; exit 1; }
exec 3< "./$1"
if [ -d /proc/self/fd ]; then
 resolved=$(readlink -f /proc/self/fd/3)
 case "$resolved" in "$root"/*) ;; *) echo 'file escaped volume' >&2; exit 1;; esac
 [ -f /proc/self/fd/3 ] || exit 1
fi
cat <&3`, []string{name}, nil, bounded)
	if bounded.err != nil {
		return bounded.err
	}
	return err
}

type boundedWriter struct {
	writer    io.Writer
	remaining int64
	err       error
}

func (w *boundedWriter) Write(p []byte) (int, error) {
	if int64(len(p)) > w.remaining {
		w.err = ErrLimit
		return 0, ErrLimit
	}
	n, err := w.writer.Write(p)
	if err != nil {
		w.err = err
	}
	w.remaining -= int64(n)
	return n, err
}

// Archive converts a container tar stream into a ZIP without extracting it.
// The caller buffers the bounded ZIP in a private temporary directory, allowing
// errors to be reported before committing the HTTP download response.
func (m Manager) Archive(ctx context.Context, names []string, output io.Writer) error {
	if len(names) == 0 {
		return errors.New("select at least one item")
	}
	if err := m.validate(false, names); err != nil {
		return err
	}
	ctx, cancel := context.WithCancel(ctx)
	defer cancel()
	reader, writer := io.Pipe()
	finished := make(chan error, 1)
	go func() {
		err := m.execute(ctx, `tar -cf - -- "$@"`, names, nil, writer)
		writer.CloseWithError(err)
		finished <- err
	}()
	defer func() { cancel(); reader.Close() }()
	archive := zip.NewWriter(&boundedWriter{writer: output, remaining: m.limit() + (16 << 20)})
	input := tar.NewReader(reader)
	var total int64
	count := 0
	for {
		header, err := input.Next()
		if err == io.EOF {
			break
		}
		if err != nil {
			return err
		}
		name := strings.TrimSuffix(strings.TrimPrefix(header.Name, "./"), "/")
		if !validRelative(name, false) {
			return fmt.Errorf("%w: invalid archive entry %q", ErrForbidden, name)
		}
		selected := false
		for _, wanted := range names {
			if within(wanted, name) {
				selected = true
				break
			}
		}
		if !selected {
			return fmt.Errorf("%w: unselected archive entry %q", ErrForbidden, name)
		}
		if header.Typeflag != tar.TypeReg && header.Typeflag != tar.TypeDir {
			return errors.New("archives containing links or special files are not supported")
		}
		count++
		if header.Size < 0 || count > MaxEntries || header.Size > m.limit()-total {
			return ErrLimit
		}
		total += header.Size
		zheader, err := zip.FileInfoHeader(header.FileInfo())
		if err != nil {
			return err
		}
		zheader.Name = name
		if header.Typeflag == tar.TypeDir {
			zheader.Name += "/"
		} else {
			zheader.Method = zip.Deflate
		}
		entry, err := archive.CreateHeader(zheader)
		if err != nil {
			return err
		}
		if _, err := io.Copy(entry, input); err != nil {
			return err
		}
	}
	// tar.Reader stops at the end marker; drain any record padding so the
	// producing exec cannot remain blocked in the pipe.
	if _, err := io.Copy(io.Discard, reader); err != nil {
		return err
	}
	if err := <-finished; err != nil {
		return err
	}
	return archive.Close()
}
