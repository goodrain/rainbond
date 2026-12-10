// Package cnbprepare prepares the API-selected CNB images and reads their
// capabilities from image configuration, without running an image.
package cnbprepare

import (
	"context"
	"crypto/sha256"
	"crypto/x509"
	"encoding/hex"
	"errors"
	"fmt"
	"net"
	"net/http"
	"sort"
	"strings"
	"time"

	"github.com/google/go-containerregistry/pkg/authn"
	"github.com/google/go-containerregistry/pkg/name"
	v1 "github.com/google/go-containerregistry/pkg/v1"
	"github.com/google/go-containerregistry/pkg/v1/remote"
	registrytransport "github.com/google/go-containerregistry/pkg/v1/remote/transport"
)

// Config uses the platform's existing registry configuration. An explicit source
// is always resolved at startup, even if a target tag already exists.
type Config struct {
	BuilderSource   string
	RunSource       string
	ExplicitBuilder bool
	ExplicitRun     bool
	RegistryPrefix  string
	Keychain        authn.Keychain
	Transport       http.RoundTripper
	// Insecure permits HTTP for the target registry only. Source references keep
	// their normal HTTPS behavior (with go-containerregistry's localhost handling).
	Insecure      bool
	Architectures []string
}

// Environment is returned only after both target images and all capabilities
// are ready. The caller publishes this value atomically to API consumers.
type Environment struct {
	BuilderImage  string
	RunImage      string
	BuilderSource string
	RunSource     string
	Snapshot      string
	Architectures map[string]map[string][]Version
}

// DestinationTag maps one source to a dedicated CNB repository under the full
// configured registry prefix. Digest-only sources get their complete digest as
// a deterministic tag. Custom latest tags are namespaced by source identity.
func DestinationTag(source, prefix, role string, insecure bool) (name.Tag, error) {
	if role != "ubuntu-noble-builder" && role != "ubuntu-noble-run" {
		return name.Tag{}, errors.New("invalid CNB target image role")
	}
	if !validReferenceText(source) || !validReferenceText(prefix) || strings.ContainsAny(prefix, "@") || strings.HasSuffix(prefix, "/") {
		return name.Tag{}, errors.New("invalid CNB image source or registry prefix")
	}
	ref, err := name.ParseReference(source, name.StrictValidation)
	if err != nil {
		return name.Tag{}, errors.New("invalid CNB source image reference")
	}
	base := strings.Split(source, "@")[0]
	component := base[strings.LastIndex(base, "/")+1:]
	tag := ""
	if pos := strings.LastIndex(component, ":"); pos >= 0 {
		tag = component[pos+1:]
	}
	if tag == "" {
		digest, ok := ref.(name.Digest)
		if !ok {
			return name.Tag{}, errors.New("CNB source must explicitly specify a tag or digest")
		}
		tag = "sha256-" + strings.TrimPrefix(digest.DigestStr(), "sha256:")
	}
	if tag == "latest" {
		sum := sha256.Sum256([]byte(ref.Context().Name()))
		tag = "source-latest-" + hex.EncodeToString(sum[:8])
	}
	opts := []name.Option{name.StrictValidation}
	if insecure {
		opts = append(opts, name.Insecure)
	}
	target, err := name.NewTag(prefix+"/"+role+":"+tag, opts...)
	if err != nil {
		return name.Tag{}, errors.New("invalid CNB target registry prefix")
	}
	return target, nil
}

func validReferenceText(value string) bool {
	return value != "" && len(value) <= 1024 && !strings.Contains(value, "://") && !strings.ContainsAny(value, " \t\r\n\x00?#\\")
}

// Prepare synchronizes complete indexes, never an API-host-specific child. A
// ten-minute ceiling bounds startup preparation even if the caller has no
// deadline. Page requests only read the result; they never call Prepare.
func Prepare(ctx context.Context, cfg Config) (*Environment, error) {
	ctx, cancel := context.WithTimeout(ctx, 10*time.Minute)
	defer cancel()
	builderTag, err := DestinationTag(cfg.BuilderSource, cfg.RegistryPrefix, "ubuntu-noble-builder", cfg.Insecure)
	if err != nil {
		return nil, err
	}
	runTag, err := DestinationTag(cfg.RunSource, cfg.RegistryPrefix, "ubuntu-noble-run", cfg.Insecure)
	if err != nil {
		return nil, err
	}
	for _, arch := range cfg.Architectures {
		if arch != "amd64" && arch != "arm64" {
			return nil, errors.New("unsupported CNB target architecture")
		}
	}
	opts := []remote.Option{remote.WithContext(ctx), remote.WithNondistributable}
	keys := cfg.Keychain
	if keys == nil {
		keys = authn.DefaultKeychain
	}
	opts = append(opts, remote.WithAuthFromKeychain(keys))
	if cfg.Transport != nil {
		opts = append(opts, remote.WithTransport(cfg.Transport))
	}
	builder, bsrc, err := prepareImage(cfg.BuilderSource, builderTag, cfg.ExplicitBuilder, opts)
	if err != nil {
		return nil, fmt.Errorf("prepare CNB Builder: %w", err)
	}
	run, rsrc, err := prepareImage(cfg.RunSource, runTag, cfg.ExplicitRun, opts)
	if err != nil {
		return nil, fmt.Errorf("prepare CNB Run: %w", err)
	}
	// Inspect the actual target references only after both images are prepared.
	builderDesc, err := remote.Get(builder, opts...)
	if err != nil {
		return nil, registryFailure("read prepared CNB Builder", err)
	}
	builderImages, err := configurations(builderDesc)
	if err != nil {
		return nil, fmt.Errorf("inspect prepared CNB Builder: %w", err)
	}
	runDesc, err := remote.Get(run, opts...)
	if err != nil {
		return nil, registryFailure("read prepared CNB Run", err)
	}
	runImages, err := configurations(runDesc)
	if err != nil {
		return nil, fmt.Errorf("inspect prepared CNB Run: %w", err)
	}
	required := cfg.Architectures
	if len(required) == 0 {
		for arch := range builderImages {
			required = append(required, arch)
		}
		sort.Strings(required)
	}
	if len(required) == 0 {
		return nil, errors.New("CNB Builder has no supported Linux architectures")
	}
	result := &Environment{BuilderImage: builder.String(), RunImage: run.String(), BuilderSource: bsrc, RunSource: rsrc, Architectures: map[string]map[string][]Version{}}
	var (
		hasSchema3      bool
		hasLegacySchema bool
		schema3Snapshot string
	)
	for _, arch := range required {
		image, ok := builderImages[arch]
		if !ok {
			return nil, fmt.Errorf("CNB Builder lacks required %s architecture", arch)
		}
		if _, ok := runImages[arch]; !ok {
			return nil, fmt.Errorf("CNB Run lacks required %s architecture", arch)
		}
		doc, err := readCapabilities(image.Config.Labels[CapabilityLabel], arch)
		if err != nil {
			return nil, fmt.Errorf("unsupported CNB Builder for %s: %w", arch, err)
		}
		if doc.SchemaVersion == 3 {
			if hasLegacySchema {
				return nil, errors.New("CNB Builder has inconsistent capability schema across architectures")
			}
			if hasSchema3 && doc.Snapshot != schema3Snapshot {
				return nil, errors.New("CNB Builder has mismatched capability snapshot across architectures")
			}
			hasSchema3 = true
			schema3Snapshot = doc.Snapshot
		} else {
			if hasSchema3 {
				return nil, errors.New("CNB Builder has inconsistent capability schema across architectures")
			}
			hasLegacySchema = true
		}
		result.Architectures[arch] = doc.Languages
	}
	result.Snapshot = schema3Snapshot
	return result, nil
}

func prepareImage(source string, target name.Tag, explicit bool, opts []remote.Option) (name.Digest, string, error) {
	src, err := name.ParseReference(source, name.StrictValidation)
	if err != nil {
		return name.Digest{}, "", errors.New("invalid CNB source image reference")
	}
	pinned, hasPin := src.(name.Digest)
	if !explicit && !hasPin {
		return name.Digest{}, "", errors.New("compiled CNB default image must be pinned by digest")
	}
	var sourceDesc *remote.Descriptor
	if !explicit {
		fixed := target.Context().Digest(pinned.DigestStr())
		if desc, e := remote.Get(fixed, opts...); e == nil && desc.Digest.String() == pinned.DigestStr() {
			return targetDigest(target, pinned.DigestStr()), source, nil
		}
	}
	sourceDesc, err = remote.Get(src, opts...)
	if err != nil {
		return name.Digest{}, "", registryFailure("selected source is unavailable", err)
	}
	digest := sourceDesc.Digest.String()
	if hasPin && digest != pinned.DigestStr() {
		return name.Digest{}, "", errors.New("selected source digest differs from configured pin")
	}
	resolved := source
	if !hasPin {
		resolved += "@" + digest
	}
	destination := targetDigest(target, digest)
	if desc, e := remote.Get(destination, opts...); e == nil && desc.Digest.String() == digest {
		return destination, resolved, nil
	}
	switch {
	case sourceDesc.MediaType.IsIndex():
		index, e := sourceDesc.ImageIndex()
		if e != nil {
			return name.Digest{}, "", registryFailure("read selected source metadata", e)
		}
		err = remote.WriteIndex(target, index, opts...)
	case sourceDesc.MediaType.IsImage():
		image, e := sourceDesc.Image()
		if e != nil {
			return name.Digest{}, "", registryFailure("read selected source metadata", e)
		}
		err = remote.Write(target, image, opts...)
	default:
		return name.Digest{}, "", errors.New("selected CNB source is not an OCI image or image index")
	}
	if err != nil {
		return name.Digest{}, "", registryFailure("synchronize selected source into platform registry", err)
	}
	check, err := remote.Get(destination, opts...)
	if err != nil {
		return name.Digest{}, "", registryFailure("verify prepared target image", err)
	}
	if check.Digest.String() != digest {
		return name.Digest{}, "", errors.New("prepared target image digest differs from selected source")
	}
	return destination, resolved, nil
}

func targetDigest(tag name.Tag, digest string) name.Digest {
	// NewDigest preserves the selected tag in String while Context correctly
	// identifies the repository for registry requests.
	opts := []name.Option{name.StrictValidation}
	if tag.Registry.Scheme() == "http" {
		opts = append(opts, name.Insecure)
	}
	ref, _ := name.NewDigest(tag.Name()+"@"+digest, opts...)
	return ref
}

func configurations(desc *remote.Descriptor) (map[string]*v1.ConfigFile, error) {
	result := map[string]*v1.ConfigFile{}
	var add func(v1.Image, *v1.Platform) error
	add = func(image v1.Image, platform *v1.Platform) error {
		cfg, err := image.ConfigFile()
		if err != nil {
			return registryFailure("read image configuration", err)
		}
		if cfg.OS != "linux" || (cfg.Architecture != "amd64" && cfg.Architecture != "arm64") {
			return nil
		}
		if platform != nil && (platform.OS != cfg.OS || platform.Architecture != cfg.Architecture) {
			return errors.New("image config architecture differs from index descriptor")
		}
		if _, ok := result[cfg.Architecture]; ok {
			return errors.New("ambiguous duplicate image architecture")
		}
		result[cfg.Architecture] = cfg
		return nil
	}
	var visit func(v1.ImageIndex, int) error
	visit = func(index v1.ImageIndex, depth int) error {
		if depth > 4 {
			return errors.New("CNB index nesting exceeds supported bound")
		}
		manifest, err := index.IndexManifest()
		if err != nil {
			return registryFailure("read image index metadata", err)
		}
		if len(manifest.Manifests) > 64 {
			return errors.New("CNB index contains too many manifests")
		}
		for _, child := range manifest.Manifests {
			if child.MediaType.IsIndex() {
				nested, e := index.ImageIndex(child.Digest)
				if e != nil {
					return registryFailure("read nested image index", e)
				}
				if e = visit(nested, depth+1); e != nil {
					return e
				}
				continue
			}
			if !child.MediaType.IsImage() {
				continue
			}
			if child.Platform != nil && (child.Platform.OS != "linux" || (child.Platform.Architecture != "amd64" && child.Platform.Architecture != "arm64")) {
				continue
			}
			image, e := index.Image(child.Digest)
			if e != nil {
				return registryFailure("read child image manifest", e)
			}
			if e = add(image, child.Platform); e != nil {
				return e
			}
		}
		return nil
	}
	if desc.MediaType.IsIndex() {
		index, err := desc.ImageIndex()
		if err != nil {
			return nil, registryFailure("read image index", err)
		}
		if err = visit(index, 0); err != nil {
			return nil, err
		}
	} else if desc.MediaType.IsImage() {
		image, err := desc.Image()
		if err != nil {
			return nil, registryFailure("read image manifest", err)
		}
		if err = add(image, nil); err != nil {
			return nil, err
		}
	} else {
		return nil, errors.New("unsupported CNB image manifest")
	}
	return result, nil
}

// registryFailure exposes only stable diagnostic categories. Registry response
// bodies, redirects and authentication endpoints can echo sensitive data.
func registryFailure(stage string, err error) error {
	if errors.Is(err, context.DeadlineExceeded) {
		return fmt.Errorf("%s: %w", stage, context.DeadlineExceeded)
	}
	if errors.Is(err, context.Canceled) {
		return fmt.Errorf("%s: %w", stage, context.Canceled)
	}
	var response *registrytransport.Error
	if errors.As(err, &response) {
		switch response.StatusCode {
		case http.StatusUnauthorized, http.StatusForbidden:
			return fmt.Errorf("%s: registry authentication denied (HTTP %d)", stage, response.StatusCode)
		case http.StatusNotFound:
			return fmt.Errorf("%s: selected image metadata not found (HTTP 404)", stage)
		case http.StatusRequestTimeout, http.StatusGatewayTimeout:
			return fmt.Errorf("%s: registry request timed out", stage)
		case http.StatusTooManyRequests:
			return fmt.Errorf("%s: registry request rate limited", stage)
		default:
			return fmt.Errorf("%s: registry request failed (HTTP %d)", stage, response.StatusCode)
		}
	}
	var network net.Error
	if errors.As(err, &network) && network.Timeout() {
		return fmt.Errorf("%s: registry request timed out", stage)
	}
	var certificate x509.UnknownAuthorityError
	if errors.As(err, &certificate) {
		return fmt.Errorf("%s: registry TLS certificate is not trusted", stage)
	}
	return fmt.Errorf("%s: registry request or metadata validation failed", stage)
}
