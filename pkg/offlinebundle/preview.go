package offlinebundle

import (
	"archive/tar"
	"context"
	"errors"
	"io"
	"path"
	"strings"
	"unicode"

	"github.com/google/go-containerregistry/pkg/name"
)

const maxPreviewMetadataBytes int64 = 1 << 20
const maxPreviewCandidates = 256

// PreviewImage is an unverified archive label. Digest is populated only from an
// OCI descriptor, never from a Docker image configuration ID.
type PreviewImage struct {
	Component string `json:"component,omitempty"`
	Reference string `json:"reference"`
	Digest    string `json:"digest,omitempty"`
}

// Preview describes read-only image candidates. It intentionally has no trusted
// Manifest, compatibility claim or executable plan.
type Preview struct {
	Format     string         `json:"format"`
	Kind       string         `json:"kind"`
	Unverified bool           `json:"unverified"`
	Candidates []PreviewImage `json:"candidates"`
}

// PreviewArchive streams tar/gzip/zstd metadata without extracting any files.
// Every result remains Unverified, including a fallback from failed signature
// verification; consumers must never use it to construct an execution manifest.
func PreviewArchive(ctx context.Context, archivePath string, supplied Limits) (*Preview, error) {
	limits, err := normalizeLimits(supplied)
	if err != nil {
		return nil, err
	}
	if limits.MaxMetadataBytes > maxPreviewMetadataBytes {
		limits.MaxMetadataBytes = maxPreviewMetadataBytes
	}
	reader, closeReader, err := openArchive(ctx, archivePath, limits)
	if err != nil {
		return nil, err
	}
	defer closeReader()
	totalLimit := limits.MaxExpandedBytes + int64(limits.MaxFiles)*1024 + 2*limits.MaxMetadataBytes + 1<<20
	if totalLimit < limits.MaxExpandedBytes {
		return nil, errors.New("preview archive size limit overflow")
	}
	limited := &io.LimitedReader{R: reader, N: totalLimit + 1}
	tr := tar.NewReader(limited)
	metadata := map[string][]byte{}
	seen := map[string]bool{}
	var expanded, metadataBytes int64
	count := 0
	for {
		header, err := tr.Next()
		if err == io.EOF {
			break
		}
		if err != nil {
			return nil, errors.New("invalid image archive")
		}
		if err := ctx.Err(); err != nil {
			return nil, err
		}
		count++
		if count > limits.MaxFiles {
			return nil, errors.New("preview archive entry limit exceeded")
		}
		member := header.Name
		for strings.HasPrefix(member, "./") {
			member = strings.TrimPrefix(member, "./")
		}
		directory := header.Typeflag == tar.TypeDir
		if directory && (member == "" || member == ".") {
			continue
		}
		// Docker's archive writer may name its root configuration member
		// "sha256:<hex>". It is opaque read-only content here, not a path to
		// extract. Keep every other colon-bearing path (including drives) invalid.
		if !directory && strings.HasPrefix(member, "sha256:") && digestPattern.MatchString(strings.TrimPrefix(member, "sha256:")) {
			err = nil
		} else {
			member, err = safeName(member, directory)
		}
		if err != nil {
			return nil, errors.New("unsafe image archive path")
		}
		if seen[member] {
			return nil, errors.New("duplicate image archive path")
		}
		seen[member] = true
		if directory {
			if header.Size != 0 {
				return nil, errors.New("invalid image archive directory")
			}
			continue
		}
		if header.Typeflag != tar.TypeReg && header.Typeflag != tar.TypeRegA {
			return nil, errors.New("image preview refuses links and special files")
		}
		if header.Size < 0 || header.Size > limits.MaxFileBytes || header.Size > limits.MaxExpandedBytes-expanded {
			return nil, errors.New("preview archive expanded size limit exceeded")
		}
		expanded += header.Size
		selected := member == "manifest.json" || member == "index.json" || member == "oci-layout" || member == "images/index.json" || member == "images/oci-layout"
		if selected {
			if header.Size > limits.MaxMetadataBytes-metadataBytes {
				return nil, errors.New("image preview metadata exceeds limit")
			}
			metadataBytes += header.Size
			data, err := io.ReadAll(io.LimitReader(contextReader{ctx: ctx, reader: tr}, header.Size+1))
			if err != nil || int64(len(data)) != header.Size {
				return nil, errors.New("truncated image archive metadata")
			}
			metadata[member] = data
		} else if _, err := io.CopyN(io.Discard, contextReader{ctx: ctx, reader: tr}, header.Size); err != nil {
			return nil, errors.New("truncated image archive")
		}
	}
	// Validate compressed stream trailers and reject hidden concatenated content.
	buffer := make([]byte, 32<<10)
	for {
		n, err := limited.Read(buffer)
		for _, b := range buffer[:n] {
			if b != 0 {
				return nil, errors.New("image archive contains trailing data")
			}
		}
		if err == io.EOF {
			break
		}
		if err != nil {
			return nil, errors.New("invalid image archive trailer")
		}
	}
	if limited.N <= 0 {
		return nil, errors.New("image preview stream exceeds limit")
	}
	preview := &Preview{Unverified: true, Kind: "images", Candidates: []PreviewImage{}}
	add := func(reference, digest string) error {
		component := ""
		if reference != "" {
			if len(reference) > 1024 || strings.Contains(reference, "://") {
				return errors.New("invalid image reference in preview metadata")
			}
			for _, r := range reference {
				if unicode.IsControl(r) {
					return errors.New("invalid image reference in preview metadata")
				}
			}
			parsed, err := name.ParseReference(reference, name.WeakValidation)
			if err != nil {
				return errors.New("invalid image reference in preview metadata")
			}
			if strings.Contains(reference, "@") {
				parts := strings.Split(reference, "@")
				if len(parts) != 2 || !strings.HasPrefix(parts[1], "sha256:") || !digestPattern.MatchString(strings.TrimPrefix(parts[1], "sha256:")) || (digest != "" && parts[1] != digest) {
					return errors.New("invalid image digest in preview metadata")
				}
			}
			repository := path.Base(parsed.Context().RepositoryStr())
			if repository == "rainbond" {
				component = "rbd-app-ui"
			} else if allowedComponents[repository] {
				component = repository
			}
		}
		candidate := PreviewImage{Component: component, Reference: reference, Digest: digest}
		for _, existing := range preview.Candidates {
			if existing == candidate {
				return nil
			}
		}
		if len(preview.Candidates) >= maxPreviewCandidates {
			return errors.New("too many image preview candidates")
		}
		preview.Candidates = append(preview.Candidates, candidate)
		if component != "" {
			preview.Kind = "platform-images"
		}
		return nil
	}
	if data, ok := metadata["manifest.json"]; ok {
		var images []struct {
			RepoTags []string `json:"RepoTags"`
		}
		if err := decodeJSON(data, &images, false); err != nil {
			return nil, errors.New("invalid Docker image metadata")
		}
		for _, image := range images {
			for _, reference := range image.RepoTags {
				if err := add(reference, ""); err != nil {
					return nil, err
				}
			}
		}
		preview.Format = "docker"
	}
	for _, prefix := range []string{"", "images/"} {
		data, ok := metadata[prefix+"index.json"]
		if !ok {
			continue
		}
		var layout struct {
			Version string `json:"imageLayoutVersion"`
		}
		if err := decodeJSON(metadata[prefix+"oci-layout"], &layout, false); err != nil || layout.Version != "1.0.0" {
			return nil, errors.New("invalid OCI image layout metadata")
		}
		var index struct {
			SchemaVersion int             `json:"schemaVersion"`
			Manifests     []ociDescriptor `json:"manifests"`
		}
		if err := decodeJSON(data, &index, false); err != nil || index.SchemaVersion != 2 {
			return nil, errors.New("invalid OCI index metadata")
		}
		for _, descriptor := range index.Manifests {
			if descriptor.Size < 0 || !strings.HasPrefix(descriptor.Digest, "sha256:") || !digestPattern.MatchString(strings.TrimPrefix(descriptor.Digest, "sha256:")) {
				return nil, errors.New("invalid OCI descriptor in preview metadata")
			}
			reference := descriptor.Annotations["org.opencontainers.image.ref.name"]
			if full := descriptor.Annotations["io.containerd.image.name"]; full != "" {
				reference = full
			}
			if err := add(reference, descriptor.Digest); err != nil {
				return nil, err
			}
		}
		preview.Format = "oci"
	}
	if preview.Format == "" || len(preview.Candidates) == 0 {
		return nil, errors.New("archive contains no identifiable image metadata")
	}
	return preview, nil
}
