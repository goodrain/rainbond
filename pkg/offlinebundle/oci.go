package offlinebundle

import (
	"errors"
	"fmt"
	"path"
	"sort"
	"strings"
)

type ociPlatform struct {
	OS           string `json:"os"`
	Architecture string `json:"architecture"`
}

type ociDescriptor struct {
	MediaType   string            `json:"mediaType"`
	Digest      string            `json:"digest"`
	Size        int64             `json:"size"`
	Platform    ociPlatform       `json:"platform,omitempty"`
	Annotations map[string]string `json:"annotations,omitempty"`
}

type ociDocument struct {
	SchemaVersion int             `json:"schemaVersion"`
	Manifests     []ociDescriptor `json:"manifests"`
	Config        ociDescriptor   `json:"config"`
	Layers        []ociDescriptor `json:"layers"`
	ArtifactType  string          `json:"artifactType,omitempty"`
	Subject       *ociDescriptor  `json:"subject,omitempty"`
}

func verifyOCI(bundle *Bundle, limits Limits) error {
	root := bundle.Manifest.ImagesPath
	layout, err := readSmall(bundle.Directory, path.Join(root, "oci-layout"), 1024)
	if err != nil {
		return err
	}
	var version struct {
		Version string `json:"imageLayoutVersion"`
	}
	if err := decodeJSON(layout, &version, false); err != nil || version.Version != "1.0.0" {
		return errors.New("invalid OCI image layout version")
	}
	indexBytes, err := readSmall(bundle.Directory, path.Join(root, "index.json"), limits.MaxMetadataBytes)
	if err != nil {
		return err
	}
	var index ociDocument
	if err := decodeJSON(indexBytes, &index, false); err != nil || index.SchemaVersion != 2 || len(index.Manifests) == 0 {
		return errors.New("invalid or empty OCI image index")
	}
	for filename, file := range bundle.Manifest.Files {
		if strings.HasPrefix(filename, root+"/blobs/") {
			prefix := root + "/blobs/sha256/"
			if !strings.HasPrefix(filename, prefix) || !digestPattern.MatchString(strings.TrimPrefix(filename, prefix)) || file.SHA256 != strings.TrimPrefix(filename, prefix) {
				return errors.New("OCI blob name does not match its verified SHA256 content")
			}
		}
	}
	resolved := map[string][]string{}
	visiting := map[string]bool{}
	verifyFile := func(descriptor ociDescriptor) (string, error) {
		if !strings.HasPrefix(descriptor.Digest, "sha256:") || !digestPattern.MatchString(strings.TrimPrefix(descriptor.Digest, "sha256:")) || descriptor.Size < 0 {
			return "", errors.New("invalid OCI descriptor")
		}
		filename := path.Join(root, "blobs/sha256", strings.TrimPrefix(descriptor.Digest, "sha256:"))
		file, ok := bundle.Manifest.Files[filename]
		if !ok || file.SHA256 != strings.TrimPrefix(descriptor.Digest, "sha256:") || file.Size != descriptor.Size {
			return "", fmt.Errorf("OCI descriptor content is missing or mismatched: %s", descriptor.Digest)
		}
		return filename, nil
	}
	var walk func(ociDescriptor, int) ([]string, error)
	walk = func(descriptor ociDescriptor, depth int) ([]string, error) {
		if depth > 16 {
			return nil, errors.New("OCI index nesting exceeds limit")
		}
		filename, err := verifyFile(descriptor)
		if err != nil {
			return nil, err
		}
		if arches, ok := resolved[descriptor.Digest]; ok {
			return arches, nil
		}
		if visiting[descriptor.Digest] {
			return nil, errors.New("OCI graph contains a cycle")
		}
		visiting[descriptor.Digest] = true
		defer delete(visiting, descriptor.Digest)
		data, err := readSmall(bundle.Directory, filename, limits.MaxMetadataBytes)
		if err != nil {
			return nil, err
		}
		var document ociDocument
		if err := decodeJSON(data, &document, false); err != nil || document.SchemaVersion != 2 {
			return nil, errors.New("invalid OCI manifest document")
		}
		var arches []string
		switch descriptor.MediaType {
		case "application/vnd.oci.image.index.v1+json", "application/vnd.docker.distribution.manifest.list.v2+json":
			if len(document.Manifests) == 0 {
				return nil, errors.New("empty OCI child index")
			}
			for _, child := range document.Manifests {
				actual, err := walk(child, depth+1)
				if err != nil {
					return nil, err
				}
				if child.Platform.Architecture != "" && child.Platform.Architecture != "unknown" && (!contains(actual, child.Platform.Architecture) || child.Platform.OS != "linux") {
					return nil, errors.New("OCI descriptor platform differs from native config")
				}
				for _, arch := range actual {
					if !contains(arches, arch) {
						arches = append(arches, arch)
					}
				}
			}
		case "application/vnd.oci.image.manifest.v1+json", "application/vnd.docker.distribution.manifest.v2+json":
			configName, err := verifyFile(document.Config)
			if err != nil {
				return nil, err
			}
			configBytes, err := readSmall(bundle.Directory, configName, limits.MaxMetadataBytes)
			if err != nil {
				return nil, err
			}
			var platform ociPlatform
			if err := decodeJSON(configBytes, &platform, false); err != nil {
				return nil, errors.New("invalid OCI image config")
			}
			attestation := descriptor.Annotations["vnd.docker.reference.type"] == "attestation-manifest"
			if platform.OS == "linux" && (platform.Architecture == "amd64" || platform.Architecture == "arm64") {
				arches = []string{platform.Architecture}
			} else if !attestation && document.ArtifactType == "" {
				return nil, errors.New("OCI image has unsupported native platform")
			}
			for _, layer := range document.Layers {
				if _, err := verifyFile(layer); err != nil {
					return nil, err
				}
			}
		default:
			return nil, fmt.Errorf("unsupported OCI manifest media type %q", descriptor.MediaType)
		}
		if document.Subject != nil {
			if _, err := walk(*document.Subject, depth+1); err != nil {
				return nil, err
			}
		}
		sort.Strings(arches)
		resolved[descriptor.Digest] = arches
		return arches, nil
	}
	for _, descriptor := range index.Manifests {
		actual, err := walk(descriptor, 0)
		if err != nil {
			return err
		}
		if descriptor.Platform.Architecture != "" && descriptor.Platform.Architecture != "unknown" && (!contains(actual, descriptor.Platform.Architecture) || descriptor.Platform.OS != "linux") {
			return errors.New("OCI root platform differs from native config")
		}
	}
	checkImage := func(reference string, expected []string) error {
		digest := strings.Split(reference, "@")[1]
		actual, ok := resolved[digest]
		if !ok || len(actual) == 0 {
			return errors.New("signed image digest is not reachable in the OCI layout")
		}
		for _, arch := range expected {
			if !contains(actual, arch) {
				return fmt.Errorf("image does not actually support declared architecture %s", arch)
			}
		}
		return nil
	}
	for _, image := range bundle.Manifest.Components {
		if err := checkImage(image.Reference, image.Architectures); err != nil {
			return err
		}
	}
	if bundle.CNB != nil {
		for role, reference := range bundle.CNB.Images {
			if err := checkImage(reference, bundle.CNB.ImageArchitectures[role]); err != nil {
				return fmt.Errorf("CNB %s: %w", role, err)
			}
		}
	}
	return nil
}
