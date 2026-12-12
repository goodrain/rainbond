// Package cnbprepare prepares the API-selected CNB images and reads their
// capabilities from image configuration, without running an image.
package cnbprepare

import (
	"context"
	"crypto/sha256"
	"crypto/tls"
	"crypto/x509"
	"encoding/hex"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net"
	"net/http"
	"sort"
	"strconv"
	"strings"
	"syscall"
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
	// SyncJobs bounds concurrent blob uploads during registry synchronization.
	// Defaults to 1 (sequential streaming sync) to protect disk I/O and memory
	// on small and medium single-node clusters.
	SyncJobs int
}

// Environment is returned only after both target images and all capabilities
// are ready. The caller publishes this value atomically to API consumers.
type Environment struct {
	BuilderImage          string
	RunImage              string
	BuilderSource         string
	RunSource             string
	Snapshot              string
	NginxBuildpackVersion string
	Architectures         map[string]map[string][]Version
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

const defaultPrepareTimeout = 30 * time.Minute

func effectiveSyncJobs(jobs int) int {
	if jobs <= 0 {
		return 1
	}
	return jobs
}

// Prepare synchronizes complete indexes, never an API-host-specific child. When
// the caller does not provide a deadline, a default ceiling bounds preparation;
// caller-supplied deadlines are preserved without clamping. Page requests only
// read the result; they never call Prepare.
func Prepare(ctx context.Context, cfg Config) (*Environment, error) {
	if _, hasDeadline := ctx.Deadline(); !hasDeadline {
		var cancel context.CancelFunc
		ctx, cancel = context.WithTimeout(ctx, defaultPrepareTimeout)
		defer cancel()
	}
	insecure := cfg.Insecure
	builderTag, err := DestinationTag(cfg.BuilderSource, cfg.RegistryPrefix, "ubuntu-noble-builder", insecure)
	if err != nil {
		return nil, err
	}
	runTag, err := DestinationTag(cfg.RunSource, cfg.RegistryPrefix, "ubuntu-noble-run", insecure)
	if err != nil {
		return nil, err
	}
	if !insecure && builderTag.Registry.Scheme() == "https" && probePlainHTTPRegistry(ctx, builderTag.RegistryStr(), cfg.Transport) {
		insecure = true
		if builderTag, err = DestinationTag(cfg.BuilderSource, cfg.RegistryPrefix, "ubuntu-noble-builder", true); err != nil {
			return nil, err
		}
		if runTag, err = DestinationTag(cfg.RunSource, cfg.RegistryPrefix, "ubuntu-noble-run", true); err != nil {
			return nil, err
		}
	}
	for _, arch := range cfg.Architectures {
		if arch != "amd64" && arch != "arm64" {
			return nil, errors.New("unsupported CNB target architecture")
		}
	}
	opts := []remote.Option{
		remote.WithContext(ctx),
		remote.WithNondistributable,
		remote.WithJobs(effectiveSyncJobs(cfg.SyncJobs)),
	}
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
	if len(builderImages) == 0 {
		return nil, errors.New("CNB Builder has no supported Linux architectures")
	}
	if len(runImages) == 0 {
		return nil, errors.New("CNB Run has no supported Linux architectures")
	}
	required := cfg.Architectures
	if len(required) == 0 {
		for arch := range builderImages {
			if _, ok := runImages[arch]; ok {
				required = append(required, arch)
			}
		}
		sort.Strings(required)
		if len(required) == 0 {
			return nil, fmt.Errorf("CNB Builder (%s) and Run (%s) share no compatible Linux architecture",
				strings.Join(sortedArchKeys(builderImages), ","),
				strings.Join(sortedArchKeys(runImages), ","))
		}
	}
	result := &Environment{BuilderImage: builder.String(), RunImage: run.String(), BuilderSource: bsrc, RunSource: rsrc, Architectures: map[string]map[string][]Version{}}
	var (
		hasSchema3            bool
		hasLegacySchema       bool
		schema3Snapshot       string
		nginxBuildpackVersion string
	)
	for _, arch := range required {
		image, ok := builderImages[arch]
		if !ok {
			return nil, fmt.Errorf("CNB Builder lacks required %s architecture", arch)
		}
		runImage, ok := runImages[arch]
		if !ok {
			return nil, fmt.Errorf("CNB Run lacks required %s architecture", arch)
		}
		if err := validateBuilderRunCompatibility(arch, image, runImage, runDesc.Digest.String(), cfg.ExplicitBuilder, cfg.ExplicitRun); err != nil {
			return nil, err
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
		if v := readBuilderNginxBuildpackVersion(image.Config.Labels); v != "" {
			if nginxBuildpackVersion == "" {
				nginxBuildpackVersion = v
			} else if nginxBuildpackVersion != v {
				return nil, fmt.Errorf("CNB Builder has mismatched paketo-buildpacks/nginx version across architectures (%s vs %s)", nginxBuildpackVersion, v)
			}
		}
		result.Architectures[arch] = doc.Languages
	}
	result.Snapshot = schema3Snapshot
	result.NginxBuildpackVersion = nginxBuildpackVersion
	return result, nil
}

func sortedArchKeys(images map[string]*v1.ConfigFile) []string {
	keys := make([]string, 0, len(images))
	for arch := range images {
		keys = append(keys, arch)
	}
	sort.Strings(keys)
	return keys
}

func readBuilderNginxBuildpackVersion(labels map[string]string) string {
	rawMeta := strings.TrimSpace(labels["io.buildpacks.builder.metadata"])
	if rawMeta == "" {
		return ""
	}
	var meta struct {
		Buildpacks []struct {
			ID      string `json:"id"`
			Version string `json:"version"`
		} `json:"buildpacks"`
	}
	if err := json.Unmarshal([]byte(rawMeta), &meta); err != nil {
		return ""
	}
	best := ""
	for _, bp := range meta.Buildpacks {
		if strings.TrimSpace(bp.ID) != "paketo-buildpacks/nginx" {
			continue
		}
		version := strings.TrimSpace(bp.Version)
		if version == "" || !numericVersion.MatchString(version) {
			continue
		}
		if best == "" || compareDotVersion(version, best) > 0 {
			best = version
		}
	}
	return best
}

func compareDotVersion(a, b string) int {
	aParts := strings.Split(numericPrefix.FindString(a), ".")
	bParts := strings.Split(numericPrefix.FindString(b), ".")
	maxLen := len(aParts)
	if len(bParts) > maxLen {
		maxLen = len(bParts)
	}
	for i := 0; i < maxLen; i++ {
		ai, bi := 0, 0
		if i < len(aParts) {
			ai, _ = strconv.Atoi(aParts[i])
		}
		if i < len(bParts) {
			bi, _ = strconv.Atoi(bParts[i])
		}
		if ai != bi {
			if ai > bi {
				return 1
			}
			return -1
		}
	}
	if a > b {
		return 1
	}
	if a < b {
		return -1
	}
	return 0
}

func validateBuilderRunCompatibility(arch string, builderCfg, runCfg *v1.ConfigFile, runDigest string, explicitBuilder, explicitRun bool) error {
	if builderCfg.OS != runCfg.OS || builderCfg.Architecture != runCfg.Architecture {
		return fmt.Errorf("CNB Builder (%s/%s) is incompatible with Run (%s/%s)", builderCfg.OS, builderCfg.Architecture, runCfg.OS, runCfg.Architecture)
	}
	builderLabels := builderCfg.Config.Labels
	runLabels := runCfg.Config.Labels
	for _, pair := range []struct {
		key  string
		desc string
	}{
		{"io.buildpacks.stack.id", "stack"},
		{"io.buildpacks.base.distro.name", "base distro"},
		{"io.buildpacks.base.distro.version", "base distro version"},
		{"io.buildpacks.stack.distro.name", "stack distro"},
		{"io.buildpacks.stack.distro.version", "stack distro version"},
	} {
		bVal := strings.TrimSpace(builderLabels[pair.key])
		rVal := strings.TrimSpace(runLabels[pair.key])
		if bVal != "" && rVal != "" && !strings.EqualFold(bVal, rVal) {
			return fmt.Errorf("CNB Builder %s %q is incompatible with Run %s %q for %s", pair.desc, bVal, pair.desc, rVal, arch)
		}
	}
	rawMeta := strings.TrimSpace(builderLabels["io.buildpacks.builder.metadata"])
	if rawMeta == "" {
		return nil
	}
	var meta struct {
		Images []struct {
			Image   string   `json:"image"`
			Mirrors []string `json:"mirrors"`
		} `json:"images"`
		Stack struct {
			RunImage struct {
				Image   string   `json:"image"`
				Mirrors []string `json:"mirrors"`
			} `json:"runImage"`
		} `json:"stack"`
	}
	if err := json.Unmarshal([]byte(rawMeta), &meta); err != nil {
		return fmt.Errorf("CNB Builder has invalid io.buildpacks.builder.metadata for %s", arch)
	}
	if explicitBuilder && !explicitRun && runDigest != "" {
		var pinnedDigests []string
		collectDigest := func(ref string) {
			ref = strings.TrimSpace(ref)
			if pos := strings.LastIndex(ref, "@sha256:"); pos >= 0 {
				pinnedDigests = append(pinnedDigests, ref[pos+1:])
			}
		}
		for _, img := range meta.Images {
			collectDigest(img.Image)
			for _, m := range img.Mirrors {
				collectDigest(m)
			}
		}
		collectDigest(meta.Stack.RunImage.Image)
		for _, m := range meta.Stack.RunImage.Mirrors {
			collectDigest(m)
		}
		if len(pinnedDigests) > 0 {
			matched := false
			for _, d := range pinnedDigests {
				if d == runDigest {
					matched = true
					break
				}
			}
			if !matched {
				return fmt.Errorf("overridden CNB Builder expects a different Run image digest (%s) than configured Run (%s); override CNB_RUN_IMAGE with a compatible Run image", pinnedDigests[0], runDigest)
			}
		}
	}
	return nil
}

func probePlainHTTPRegistry(ctx context.Context, registry string, rt http.RoundTripper) bool {
	if rt == nil {
		rt = http.DefaultTransport
	}
	probeCtx, cancel := context.WithTimeout(ctx, 10*time.Second)
	defer cancel()
	req, err := http.NewRequestWithContext(probeCtx, http.MethodGet, "https://"+registry+"/v2/", nil)
	if err != nil {
		return false
	}
	resp, err := rt.RoundTrip(req)
	if err == nil {
		if resp != nil && resp.Body != nil {
			_, _ = io.Copy(io.Discard, io.LimitReader(resp.Body, 4096))
			resp.Body.Close()
		}
		return false
	}
	if isPlainHTTPResponseToHTTPS(err) {
		return true
	}
	if !hasExplicitPort(registry) && errors.Is(err, syscall.ECONNREFUSED) {
		httpReq, reqErr := http.NewRequestWithContext(probeCtx, http.MethodGet, "http://"+registry+"/v2/", nil)
		if reqErr != nil {
			return false
		}
		httpResp, httpErr := rt.RoundTrip(httpReq)
		if httpErr != nil {
			return false
		}
		if httpResp != nil && httpResp.Body != nil {
			_, _ = io.Copy(io.Discard, io.LimitReader(httpResp.Body, 4096))
			httpResp.Body.Close()
		}
		if httpResp != nil && (httpResp.StatusCode == http.StatusOK || httpResp.StatusCode == http.StatusUnauthorized || httpResp.Header.Get("Docker-Distribution-Api-Version") != "") {
			return true
		}
	}
	return false
}

func isPlainHTTPResponseToHTTPS(err error) bool {
	if err == nil {
		return false
	}
	var recordErr tls.RecordHeaderError
	if errors.As(err, &recordErr) {
		return true
	}
	return strings.Contains(err.Error(), "http: server gave HTTP response to HTTPS client")
}

func hasExplicitPort(host string) bool {
	_, _, err := net.SplitHostPort(host)
	return err == nil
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
			if err := ensureLocalTagAligned(target, desc, pinned.DigestStr(), opts); err != nil {
				return name.Digest{}, "", err
			}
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
		if err := ensureLocalTagAligned(target, desc, digest, opts); err != nil {
			return name.Digest{}, "", err
		}
		return destination, resolved, nil
	}
	if err := writeDescriptor(target, sourceDesc, opts); err != nil {
		return name.Digest{}, "", err
	}
	tagCheck, err := remote.Get(target, opts...)
	if err != nil {
		return name.Digest{}, "", registryFailure("verify prepared target tag", err)
	}
	if tagCheck.Digest.String() != digest {
		return name.Digest{}, "", errors.New("prepared target tag digest differs from selected source")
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

func ensureLocalTagAligned(target name.Tag, desc *remote.Descriptor, expectedDigest string, opts []remote.Option) error {
	if tagDesc, err := remote.Get(target, opts...); err == nil && tagDesc.Digest.String() == expectedDigest {
		return nil
	}
	if err := writeDescriptor(target, desc, opts); err != nil {
		return err
	}
	tagCheck, err := remote.Get(target, opts...)
	if err != nil {
		return registryFailure("verify aligned target tag", err)
	}
	if tagCheck.Digest.String() != expectedDigest {
		return errors.New("aligned target tag digest differs from expected digest")
	}
	return nil
}

func writeDescriptor(target name.Tag, desc *remote.Descriptor, opts []remote.Option) error {
	var err error
	switch {
	case desc.MediaType.IsIndex():
		index, e := desc.ImageIndex()
		if e != nil {
			return registryFailure("read selected source metadata", e)
		}
		err = remote.WriteIndex(target, index, opts...)
	case desc.MediaType.IsImage():
		image, e := desc.Image()
		if e != nil {
			return registryFailure("read selected source metadata", e)
		}
		err = remote.Write(target, image, opts...)
	default:
		return errors.New("selected CNB source is not an OCI image or image index")
	}
	if err != nil {
		return registryFailure("synchronize selected source into platform registry", err)
	}
	return nil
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
	var dnsErr *net.DNSError
	if errors.As(err, &dnsErr) {
		return fmt.Errorf("%s: registry DNS lookup failed", stage)
	}
	if errors.Is(err, syscall.ECONNREFUSED) {
		return fmt.Errorf("%s: registry connection refused", stage)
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
