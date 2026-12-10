package offlineupgrade

import (
	"context"
	"crypto/tls"
	"crypto/x509"
	"encoding/base64"
	"encoding/json"
	"fmt"
	"io"
	"net/http"
	"os"
	"path/filepath"
	"strings"

	"github.com/goodrain/rainbond/pkg/offlinebundle"
	"github.com/google/go-containerregistry/pkg/authn"
	"github.com/google/go-containerregistry/pkg/name"
	v1 "github.com/google/go-containerregistry/pkg/v1"
	"github.com/google/go-containerregistry/pkg/v1/layout"
	"github.com/google/go-containerregistry/pkg/v1/partial"
	"github.com/google/go-containerregistry/pkg/v1/remote"
	"github.com/google/go-containerregistry/pkg/v1/types"
	corev1 "k8s.io/api/core/v1"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
)

var platformComponents = map[string]bool{"rbd-api": true, "rbd-worker": true, "rbd-chaos": true, "rbd-mq": true, "rbd-app-ui": true}

type registryKeys map[string]authn.AuthConfig

func (k registryKeys) Resolve(r authn.Resource) (authn.Authenticator, error) {
	for domain, cfg := range k {
		plain := strings.TrimSuffix(strings.TrimPrefix(strings.TrimPrefix(domain, "https://"), "http://"), "/")
		if plain == r.RegistryStr() {
			return authn.FromConfig(cfg), nil
		}
	}
	return authn.Anonymous, nil
}
func (s *Service) registryOptions(ctx context.Context) ([]remote.Option, error) {
	keys := registryKeys{}
	pod, err := s.sourcePod(ctx)
	if err != nil {
		return nil, err
	}
	refs, err := s.registryPullSecrets(ctx, pod)
	if err != nil {
		return nil, err
	}
	for _, ref := range refs {
		secret, err := s.Kube.CoreV1().Secrets(s.Config.Namespace).Get(ctx, ref.Name, metav1.GetOptions{})
		if err != nil {
			return nil, fmt.Errorf("registry credential secret unavailable")
		}
		var value struct {
			Auths map[string]authn.AuthConfig `json:"auths"`
		}
		if len(secret.Data[corev1.DockerConfigJsonKey]) == 0 {
			continue
		}
		if err = json.Unmarshal(secret.Data[corev1.DockerConfigJsonKey], &value); err != nil {
			return nil, fmt.Errorf("registry credential format invalid")
		}
		for domain, cfg := range value.Auths {
			if cfg.Username == "" && cfg.Auth != "" {
				decoded, e := base64.StdEncoding.DecodeString(cfg.Auth)
				if e != nil {
					return nil, fmt.Errorf("registry credential format invalid")
				}
				parts := strings.SplitN(string(decoded), ":", 2)
				if len(parts) == 2 {
					cfg.Username, cfg.Password = parts[0], parts[1]
				}
			}
			keys[domain] = cfg
		}
	}
	transport := http.DefaultTransport.(*http.Transport).Clone()
	raw, e := s.registryCertificates(ctx)
	if e != nil {
		return nil, e
	}
	if len(raw) > 0 {
		pool, e := x509.SystemCertPool()
		if e != nil {
			pool = x509.NewCertPool()
		}
		if !pool.AppendCertsFromPEM(raw) {
			return nil, fmt.Errorf("registry CA certificate invalid")
		}
		transport.TLSClientConfig = &tls.Config{RootCAs: pool, MinVersion: tls.VersionTLS12}
	}
	return []remote.Option{remote.WithContext(ctx), remote.WithAuthFromKeychain(keys), remote.WithTransport(transport)}, nil
}
func (s *Service) runnerImage(ctx context.Context, pod *corev1.Pod) (string, error) {
	if fixed := os.Getenv("OFFLINE_UPGRADE_RUNNER_IMAGE"); fixed != "" {
		ref, err := name.ParseReference(fixed)
		if err != nil || !strings.Contains(fixed, "@sha256:") {
			return "", fmt.Errorf("configured upgrade runner must be pinned by digest")
		}
		return ref.String(), nil
	}
	if len(pod.Spec.Containers) == 0 {
		return "", ErrUnavailable
	}
	image := pod.Spec.Containers[0].Image
	if strings.Contains(image, "@sha256:") {
		return image, nil
	}
	for _, status := range pod.Status.ContainerStatuses {
		if status.Name != pod.Spec.Containers[0].Name {
			continue
		}
		id := strings.TrimPrefix(strings.TrimPrefix(status.ImageID, "docker-pullable://"), "containerd://")
		if strings.Contains(id, "@sha256:") {
			return id, nil
		}
	}
	// Resolving a mutable external tag during an offline update is forbidden.
	if !strings.HasPrefix(image, strings.TrimSuffix(s.Config.Registry, "/")+"/") {
		return "", fmt.Errorf("current API image must be pinned by digest or mirrored in the configured internal registry")
	}
	ref, e := name.ParseReference(image)
	if e != nil {
		return "", e
	}
	options, e := s.registryOptions(ctx)
	if e != nil {
		return "", e
	}
	desc, e := remote.Get(ref, options...)
	if e != nil {
		return "", fmt.Errorf("resolve internal runner image: %w", e)
	}
	for _, status := range pod.Status.ContainerStatuses {
		observed := strings.TrimPrefix(strings.TrimPrefix(status.ImageID, "containerd://"), "docker://")
		if status.Name == pod.Spec.Containers[0].Name && observed == desc.Digest.String() {
			return ref.Context().Digest(desc.Digest.String()).String(), nil
		}
	}
	return "", fmt.Errorf("current runner image identity cannot be matched to immutable registry content")
}

// importImages keeps the original OCI index bytes and checks what the registry accepted.
func (s *Service) importImages(ctx context.Context, b *offlinebundle.Bundle) error {
	path, err := layout.FromPath(filepath.Join(b.Directory, b.Manifest.ImagesPath))
	if err != nil {
		return err
	}
	index, err := path.ImageIndex()
	if err != nil {
		return err
	}
	refs := map[string]string{}
	if b.CNB != nil {
		for role, ref := range b.CNB.Images {
			refs[role] = ref
		}
	} else {
		for component, image := range b.Manifest.Components {
			refs[component] = image.Reference
		}
	}
	options, err := s.registryOptions(ctx)
	if err != nil {
		return err
	}
	for role, source := range refs {
		target := s.internalReference(source)
		ref, err := name.ParseReference(target)
		if err != nil {
			return err
		}
		hash, err := v1.NewHash(ref.Identifier())
		if err != nil {
			return err
		}
		// The registry library writes index children but does not follow OCI
		// subject links. Preserve that closure before publishing the original
		// root digest; never rebuild or strip its descriptors.
		if err = importArtifactSubjects(filepath.Join(b.Directory, b.Manifest.ImagesPath), hash, ref.Context(), options); err != nil {
			return fmt.Errorf("import %s artifact subjects: %w", role, err)
		}
		if child, e := index.ImageIndex(hash); e == nil {
			if err = remote.WriteIndex(ref, child, options...); err != nil {
				return fmt.Errorf("import %s index: %w", role, err)
			}
		} else {
			image, e := index.Image(hash)
			if e != nil {
				return fmt.Errorf("%s image digest absent from package", role)
			}
			if err = remote.Write(ref, image, options...); err != nil {
				return fmt.Errorf("import %s image: %w", role, err)
			}
		}
		actual, err := remote.Head(ref, options...)
		if err != nil || actual.Digest != hash {
			return fmt.Errorf("imported %s image digest mismatch", role)
		}
	}
	return nil
}

// importedManifest retains exact signed metadata bytes while remote.Put publishes
// a subject manifest after its referenced content has been uploaded.
type importedManifest struct {
	raw   []byte
	media types.MediaType
}

func (m importedManifest) RawManifest() ([]byte, error)        { return m.raw, nil }
func (m importedManifest) MediaType() (types.MediaType, error) { return m.media, nil }

type importedBlob struct {
	root       string
	descriptor v1.Descriptor
}

func (b importedBlob) Digest() (v1.Hash, error)            { return b.descriptor.Digest, nil }
func (b importedBlob) Size() (int64, error)                { return b.descriptor.Size, nil }
func (b importedBlob) MediaType() (types.MediaType, error) { return b.descriptor.MediaType, nil }
func (b importedBlob) Compressed() (io.ReadCloser, error) {
	return os.Open(filepath.Join(b.root, "blobs", "sha256", b.descriptor.Digest.Hex))
}

func importArtifactSubjects(root string, digest v1.Hash, repository name.Repository, options []remote.Option) error {
	visited := map[string]bool{}
	var visit func(v1.Descriptor, bool, int) error
	visit = func(descriptor v1.Descriptor, publish bool, depth int) error {
		if depth > 16 || descriptor.Digest.Algorithm != "sha256" || !shaPattern.MatchString(descriptor.Digest.Hex) {
			return fmt.Errorf("invalid artifact subject graph")
		}
		key := descriptor.Digest.String()
		if publish {
			key += "/published"
		}
		if visited[key] {
			return nil
		}
		visited[key] = true
		raw, err := os.ReadFile(filepath.Join(root, "blobs", "sha256", descriptor.Digest.Hex))
		if err != nil {
			return err
		}
		var doc struct {
			MediaType types.MediaType `json:"mediaType"`
			Manifests []v1.Descriptor `json:"manifests"`
			Config    v1.Descriptor   `json:"config"`
			Layers    []v1.Descriptor `json:"layers"`
			Subject   *v1.Descriptor  `json:"subject"`
		}
		if err := json.Unmarshal(raw, &doc); err != nil {
			return err
		}
		if doc.Subject != nil {
			if err := visit(*doc.Subject, true, depth+1); err != nil {
				return err
			}
		}
		for _, child := range doc.Manifests {
			if err := visit(child, publish, depth+1); err != nil {
				return err
			}
		}
		if !publish {
			return nil
		}
		media := descriptor.MediaType
		if media == "" {
			media = doc.MediaType
		}
		switch media {
		case types.OCIManifestSchema1, types.DockerManifestSchema2:
			for _, blob := range append([]v1.Descriptor{doc.Config}, doc.Layers...) {
				if blob.Digest.Algorithm != "sha256" || !shaPattern.MatchString(blob.Digest.Hex) {
					return fmt.Errorf("invalid artifact subject content")
				}
				layer, err := partial.CompressedToLayer(importedBlob{root: root, descriptor: blob})
				if err != nil {
					return err
				}
				if err := remote.WriteLayer(repository, layer, options...); err != nil {
					return err
				}
			}
		case types.OCIImageIndex, types.DockerManifestList:
		default:
			return fmt.Errorf("unsupported artifact subject media type")
		}
		return remote.Put(repository.Digest(descriptor.Digest.String()), importedManifest{raw: raw, media: media}, options...)
	}
	return visit(v1.Descriptor{Digest: digest}, false, 0)
}
