package offlinebundle

import (
	"bytes"
	"context"
	"crypto/ed25519"
	"crypto/sha256"
	"encoding/base64"
	"encoding/hex"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"os"
	"path"
	"path/filepath"
	"regexp"
	"sort"
	"strings"
	"unicode/utf16"

	"github.com/Masterminds/semver/v3"
	"github.com/google/go-containerregistry/pkg/name"
)

var digestPattern = regexp.MustCompile(`^[a-f0-9]{64}$`)
var keyPattern = regexp.MustCompile(`^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$`)
var allowedComponents = map[string]bool{"rbd-api": true, "rbd-chaos": true, "rbd-worker": true, "rbd-mq": true, "rbd-app-ui": true}
var allowedLanguages = []string{"java", "nodejs", "python", "golang", "dotnet", "php"}

// Inspect authenticates and checks an entire archive before exposing its private
// extracted directory. A failed inspection never leaves a consumable directory.
func Inspect(ctx context.Context, archivePath, destination string, supplied Options) (result *Bundle, err error) {
	limits, err := normalizeLimits(supplied.Limits)
	if err != nil {
		return nil, err
	}
	members, err := extractTar(ctx, archivePath, destination, limits)
	if err != nil {
		return nil, err
	}
	defer func() {
		if err != nil {
			_ = os.RemoveAll(destination)
		}
	}()
	manifestBytes, err := readSmall(destination, "bundle.json", limits.MaxMetadataBytes)
	if err != nil {
		return nil, err
	}
	var manifest Manifest
	if err = decodeJSON(manifestBytes, &manifest, true); err != nil {
		return nil, fmt.Errorf("bundle manifest: %w", err)
	}
	if err = validateManifest(manifest, supplied); err != nil {
		return nil, err
	}
	canonical, err := CanonicalManifest(manifest)
	if err != nil {
		return nil, err
	}
	key, ok := supplied.TrustedKeys[manifest.KeyID]
	if !ok || len(key) != ed25519.PublicKeySize {
		return nil, errors.New("bundle publisher is not trusted")
	}
	signatureBytes, err := readSmall(destination, "bundle.sig", 1024)
	if err != nil {
		return nil, err
	}
	signature, err := base64.StdEncoding.Strict().DecodeString(strings.TrimSpace(string(signatureBytes)))
	if err != nil || len(signature) != ed25519.SignatureSize || !ed25519.Verify(key, canonical, signature) {
		return nil, errors.New("bundle signature verification failed")
	}
	if len(members) != len(manifest.Files)+2 {
		return nil, errors.New("archive payload differs from signed file inventory")
	}
	for member, expected := range manifest.Files {
		actual, ok := members[member]
		if !ok || actual != expected {
			return nil, fmt.Errorf("signed file verification failed for %q", member)
		}
	}
	archiveHash, err := hashFile(ctx, archivePath)
	if err != nil {
		return nil, err
	}
	if manifest.ImagesPath == "" {
		manifest.ImagesPath = "images"
	}
	if manifest.DependenciesPath == "" {
		manifest.DependenciesPath = "packages"
	}
	result = &Bundle{Manifest: manifest, Directory: destination, ArchiveSHA256: archiveHash, ManifestSHA256: shaString(canonical)}
	if manifest.Kind == KindBuildEnvironment {
		if result.Manifest.CNBManifest == "" {
			result.Manifest.CNBManifest = "cnb-release.json"
		}
		result.CNB, err = loadCNB(result, limits)
		if err != nil {
			return nil, err
		}
	}
	if err = verifyOCI(result, limits); err != nil {
		return nil, err
	}
	return result, nil
}

func validateManifest(m Manifest, options Options) error {
	if m.SchemaVersion != 1 || m.Protocol != 1 {
		return errors.New("unsupported offline bundle schema or protocol")
	}
	if m.Kind != KindPlatform && m.Kind != KindBuildEnvironment {
		return errors.New("unsupported offline bundle kind")
	}
	if strings.TrimSpace(m.Version) == "" || len(m.Version) > 128 || strings.ContainsAny(m.Version, "\x00\r\n") || !keyPattern.MatchString(m.KeyID) {
		return errors.New("invalid bundle version or publisher key id")
	}
	constraint, err := semver.NewConstraint(m.PlatformRange)
	if err != nil || strings.TrimSpace(m.PlatformRange) == "" {
		return errors.New("bundle requires a valid platform compatibility range")
	}
	if options.PlatformVersion != "" {
		version, err := semver.NewVersion(strings.TrimSuffix(options.PlatformVersion, "-release"))
		if err != nil || !constraint.Check(version) {
			return errors.New("bundle is incompatible with the target platform version")
		}
	}
	if err := validArchitectures(m.Architectures); err != nil {
		return err
	}
	for _, arch := range options.Architectures {
		if !contains(m.Architectures, arch) {
			return fmt.Errorf("bundle does not cover target architecture %q", arch)
		}
	}
	for _, name := range []string{m.ImagesPath, m.DependenciesPath, m.CNBManifest} {
		if name != "" {
			if _, err := safeName(name, false); err != nil {
				return err
			}
		}
	}
	if len(m.Files) == 0 {
		return errors.New("bundle has no signed payload files")
	}
	for name, file := range m.Files {
		if _, err := safeName(name, false); err != nil {
			return err
		}
		if name == "bundle.json" || name == "bundle.sig" || !digestPattern.MatchString(file.SHA256) || file.Size < 0 {
			return errors.New("invalid signed file inventory")
		}
	}
	if m.Kind == KindPlatform {
		if len(m.Components) == 0 {
			return errors.New("platform bundle has no component images")
		}
		for component, image := range m.Components {
			if !allowedComponents[component] {
				return fmt.Errorf("unsupported platform component %q", component)
			}
			if err := validImage(image.Reference); err != nil {
				return err
			}
			if err := validArchitectures(image.Architectures); err != nil {
				return err
			}
			for _, arch := range m.Architectures {
				if !contains(image.Architectures, arch) {
					return fmt.Errorf("component %s does not cover architecture %s", component, arch)
				}
			}
		}
		seen := map[string]bool{}
		for _, component := range m.RequiredComponents {
			if !allowedComponents[component] || seen[component] {
				return errors.New("invalid required component list")
			}
			seen[component] = true
			if _, ok := m.Components[component]; !ok {
				return fmt.Errorf("required component %s is missing", component)
			}
		}
	} else if len(m.Components) > 0 || len(m.RequiredComponents) > 0 {
		return errors.New("build environment bundle cannot update platform components")
	}
	return nil
}

func validArchitectures(architectures []string) error {
	if len(architectures) == 0 || len(architectures) > 2 {
		return errors.New("supported architecture list is required")
	}
	seen := map[string]bool{}
	for _, arch := range architectures {
		if (arch != "amd64" && arch != "arm64") || seen[arch] {
			return errors.New("unsupported or duplicate architecture")
		}
		seen[arch] = true
	}
	return nil
}

func validImage(reference string) error {
	if len(reference) > 1024 || strings.Count(reference, "@sha256:") != 1 {
		return errors.New("image must use an immutable SHA256 reference")
	}
	parts := strings.Split(reference, "@sha256:")
	if !digestPattern.MatchString(parts[1]) {
		return errors.New("invalid image digest")
	}
	if _, err := name.NewDigest(reference, name.StrictValidation); err != nil {
		return fmt.Errorf("invalid image reference: %w", err)
	}
	return nil
}

func readSmall(root, name string, limit int64) ([]byte, error) {
	info, err := os.Lstat(filepath.Join(root, filepath.FromSlash(name)))
	if err != nil {
		return nil, fmt.Errorf("required file %s: %w", name, err)
	}
	if !info.Mode().IsRegular() || info.Size() > limit {
		return nil, fmt.Errorf("invalid or oversized metadata %s", name)
	}
	return os.ReadFile(filepath.Join(root, filepath.FromSlash(name)))
}

func hashFile(ctx context.Context, path string) (string, error) {
	file, err := os.Open(path)
	if err != nil {
		return "", err
	}
	defer file.Close()
	h := sha256.New()
	if _, err := io.Copy(h, contextReader{ctx: ctx, reader: file}); err != nil {
		return "", err
	}
	return hex.EncodeToString(h.Sum(nil)), nil
}

func shaString(data []byte) string { sum := sha256.Sum256(data); return hex.EncodeToString(sum[:]) }
func contains(values []string, value string) bool {
	for _, candidate := range values {
		if candidate == value {
			return true
		}
	}
	return false
}

func decodeJSON(data []byte, target interface{}, strict bool) error {
	// A signed document with duplicate keys has different meanings for different
	// parsers. Reject duplicates before decoding into either typed or generic data.
	decoder := json.NewDecoder(bytes.NewReader(data))
	decoder.UseNumber()
	if err := uniqueJSON(decoder, 0); err != nil {
		return err
	}
	if _, err := decoder.Token(); err != io.EOF {
		return errors.New("trailing JSON data")
	}
	decoder = json.NewDecoder(bytes.NewReader(data))
	decoder.UseNumber()
	if strict {
		decoder.DisallowUnknownFields()
	}
	return decoder.Decode(target)
}

func uniqueJSON(decoder *json.Decoder, depth int) error {
	if depth > 64 {
		return errors.New("JSON nesting exceeds limit")
	}
	token, err := decoder.Token()
	if err != nil {
		return err
	}
	delimiter, ok := token.(json.Delim)
	if !ok {
		return nil
	}
	switch delimiter {
	case '{':
		seen := map[string]bool{}
		for decoder.More() {
			key, err := decoder.Token()
			if err != nil {
				return err
			}
			name, ok := key.(string)
			if !ok || seen[name] {
				return errors.New("duplicate or invalid JSON key")
			}
			seen[name] = true
			if err := uniqueJSON(decoder, depth+1); err != nil {
				return err
			}
		}
	case '[':
		for decoder.More() {
			if err := uniqueJSON(decoder, depth+1); err != nil {
				return err
			}
		}
	default:
		return errors.New("invalid JSON delimiter")
	}
	_, err = decoder.Token()
	return err
}

func loadCNB(bundle *Bundle, limits Limits) (*CNBRelease, error) {
	filename := bundle.Manifest.CNBManifest
	data, err := readSmall(bundle.Directory, filename, limits.MaxMetadataBytes)
	if err != nil {
		return nil, err
	}
	if _, ok := bundle.Manifest.Files[filename]; !ok {
		return nil, errors.New("CNB inventory is not signed")
	}
	checksum, err := readSmall(bundle.Directory, filename+".sha256", 1024)
	if err != nil {
		return nil, err
	}
	parts := strings.Fields(string(checksum))
	rawHash := shaString(data)
	if len(parts) < 1 || len(parts) > 2 || parts[0] != rawHash || (len(parts) == 2 && strings.TrimPrefix(parts[1], "*") != path.Base(filename)) {
		return nil, errors.New("CNB inventory checksum mismatch")
	}
	var cnb CNBRelease
	if err := decodeJSON(data, &cnb, false); err != nil {
		return nil, fmt.Errorf("CNB inventory: %w", err)
	}
	if cnb.SchemaVersion != 1 || cnb.Release == "" || !digestPattern.MatchString(cnb.LockSHA256) {
		return nil, errors.New("invalid CNB inventory schema or lock identity")
	}
	if len(cnb.Languages) != len(allowedLanguages) || len(cnb.LanguageArchitectures) != len(allowedLanguages) {
		return nil, errors.New("CNB inventory must describe all supported language families")
	}
	for _, language := range allowedLanguages {
		versions := cnb.Languages[language]
		if len(versions) == 0 || len(versions) > 1000 {
			return nil, fmt.Errorf("invalid CNB versions for %s", language)
		}
		if err := validArchitectures(cnb.LanguageArchitectures[language]); err != nil {
			return nil, err
		}
		seen := map[string]bool{}
		defaults := 0
		for _, version := range versions {
			if !validLanguageVersion(language, version.Version) || seen[version.Version] {
				return nil, fmt.Errorf("invalid or repeated CNB %s version", language)
			}
			seen[version.Version] = true
			if version.Default {
				defaults++
			}
		}
		if defaults != 1 {
			return nil, fmt.Errorf("CNB %s requires exactly one default", language)
		}
	}
	for _, role := range []string{"builder", "run", "php_builder", "php_run", "buildkit"} {
		if cnb.Images[role] == "" {
			return nil, fmt.Errorf("CNB image role %s is missing", role)
		}
	}
	for role, reference := range cnb.Images {
		if role != "builder" && role != "run" && role != "php_builder" && role != "php_run" && role != "buildkit" {
			return nil, fmt.Errorf("unsupported CNB image role %q", role)
		}
		if err := validImage(reference); err != nil {
			return nil, err
		}
		if err := validArchitectures(cnb.ImageArchitectures[role]); err != nil {
			return nil, err
		}
	}
	if len(cnb.ImageArchitectures) != len(cnb.Images) {
		return nil, errors.New("CNB image architecture inventory differs")
	}
	for _, arch := range bundle.Manifest.Architectures {
		if !contains(cnb.ImageArchitectures["buildkit"], arch) {
			return nil, fmt.Errorf("CNB BuildKit does not cover target architecture %s", arch)
		}
	}
	for _, language := range allowedLanguages {
		roles := []string{"builder", "run"}
		if language == "php" {
			roles = []string{"php_builder", "php_run"}
		}
		for _, arch := range cnb.LanguageArchitectures[language] {
			for _, role := range roles {
				if !contains(cnb.ImageArchitectures[role], arch) {
					return nil, errors.New("language support exceeds actual image architecture support")
				}
			}
		}
	}
	if !validLanguageVersion("nodejs", cnb.NginxBuildpackVersion) {
		return nil, errors.New("CNB Nginx buildpack version is invalid")
	}
	selectors := map[string]bool{}
	names := map[string]bool{}
	for _, pkg := range cnb.Packages {
		if pkg.Name == "" || path.Base(pkg.Name) != pkg.Name || strings.Contains(pkg.Name, "..") || (!strings.HasSuffix(pkg.Name, ".tar.gz") && !strings.HasSuffix(pkg.Name, ".tar.zst")) || names[pkg.Name] || !digestPattern.MatchString(pkg.SHA256) || (pkg.Kind != "dependencies" && pkg.Kind != "images") || (pkg.Architecture != "amd64" && pkg.Architecture != "arm64" && pkg.Architecture != "all") {
			return nil, errors.New("invalid CNB offline package record")
		}
		names[pkg.Name] = true
		selector := pkg.Kind + "/" + pkg.Architecture
		if selectors[selector] {
			return nil, errors.New("duplicate CNB package selector")
		}
		selectors[selector] = true
		file, ok := bundle.Manifest.Files[path.Join(bundle.Manifest.DependenciesPath, pkg.Name)]
		if pkg.Kind == "dependencies" && contains(bundle.Manifest.Architectures, pkg.Architecture) {
			if !ok || file.SHA256 != pkg.SHA256 || (pkg.Size != 0 && file.Size != pkg.Size) {
				return nil, fmt.Errorf("CNB dependency package %s is missing or mismatched", pkg.Name)
			}
		} else if ok && (file.SHA256 != pkg.SHA256 || (pkg.Size != 0 && file.Size != pkg.Size)) {
			return nil, errors.New("CNB package content does not match inventory")
		}
	}
	for _, arch := range bundle.Manifest.Architectures {
		if !selectors["dependencies/"+arch] {
			return nil, fmt.Errorf("CNB dependencies for %s are absent", arch)
		}
	}
	var raw map[string]interface{}
	if err := decodeJSON(data, &raw, false); err != nil {
		return nil, err
	}
	delete(raw, "generated_files")
	canonical, err := pythonCanonicalJSON(raw)
	if err != nil {
		return nil, err
	}
	cnb.RawManifest = append([]byte{}, data...)
	cnb.RawManifestSHA256 = rawHash
	cnb.SemanticSHA256 = shaString(canonical)
	return &cnb, nil
}

func validLanguageVersion(language, version string) bool {
	parts := strings.Split(version, ".")
	required := 2
	if language == "java" {
		required = 1
	}
	if language == "nodejs" {
		required = 3
	}
	if len(parts) != required {
		return false
	}
	for _, part := range parts {
		if len(part) == 0 || len(part) > 4 || (len(part) > 1 && part[0] == '0') {
			return false
		}
		for _, r := range part {
			if r < '0' || r > '9' {
				return false
			}
		}
	}
	return parts[0] != "0"
}

// pythonCanonicalJSON matches the release generator's sort_keys/ensure_ascii
// encoding for its parsed JSON inventory, including original numeric tokens.
func pythonCanonicalJSON(value interface{}) ([]byte, error) {
	var out bytes.Buffer
	var write func(interface{}) error
	writeString := func(s string) {
		var b bytes.Buffer
		e := json.NewEncoder(&b)
		e.SetEscapeHTML(false)
		_ = e.Encode(s)
		encoded := strings.TrimSuffix(b.String(), "\n")
		for _, r := range encoded {
			if r < 127 {
				out.WriteRune(r)
			} else if r <= 0xffff {
				fmt.Fprintf(&out, "\\u%04x", r)
			} else {
				a, b := utf16.EncodeRune(r)
				fmt.Fprintf(&out, "\\u%04x\\u%04x", a, b)
			}
		}
	}
	write = func(v interface{}) error {
		switch v := v.(type) {
		case nil:
			out.WriteString("null")
		case bool:
			if v {
				out.WriteString("true")
			} else {
				out.WriteString("false")
			}
		case string:
			writeString(v)
		case json.Number:
			out.WriteString(v.String())
		case []interface{}:
			out.WriteByte('[')
			for i, item := range v {
				if i > 0 {
					out.WriteByte(',')
				}
				if err := write(item); err != nil {
					return err
				}
			}
			out.WriteByte(']')
		case map[string]interface{}:
			out.WriteByte('{')
			keys := make([]string, 0, len(v))
			for key := range v {
				keys = append(keys, key)
			}
			sort.Strings(keys)
			for i, key := range keys {
				if i > 0 {
					out.WriteByte(',')
				}
				writeString(key)
				out.WriteByte(':')
				if err := write(v[key]); err != nil {
					return err
				}
			}
			out.WriteByte('}')
		default:
			return errors.New("unsupported canonical JSON value")
		}
		return nil
	}
	if err := write(value); err != nil {
		return nil, err
	}
	return out.Bytes(), nil
}
