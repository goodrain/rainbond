package sources

import (
	"crypto/sha256"
	"encoding/json"
	"errors"
	"fmt"
	"net/http"
	"net/http/httptest"
	"net/url"
	"reflect"
	"strings"
	"testing"

	"github.com/goodrain/rainbond/event"
	"github.com/opencontainers/go-digest"
	ocispec "github.com/opencontainers/image-spec/specs-go/v1"
)

func drainEventMessages(ch chan []byte) string {
	var b strings.Builder
	for {
		select {
		case msg := <-ch:
			b.Write(msg)
			b.WriteByte('\n')
		default:
			return b.String()
		}
	}
}

func TestEnhanceImagePullErrorClassifiesPlatformMismatchBeforeNotFound(t *testing.T) {
	tests := []struct {
		name   string
		rawErr string
	}{
		{
			name:   "containerd no match for platform in manifest with not found suffix",
			rawErr: "no match for platform in manifest sha256:504518cc: not found",
		},
		{
			name:   "docker no matching manifest for linux amd64",
			rawErr: "no matching manifest for linux/amd64 in the manifest list entries",
		},
		{
			name:   "docker platform mismatch explicit message",
			rawErr: "image with reference m.daocloud.io/docker.io/arm64v8/nginx:alpine was found but does not match the specified platform: wanted linux/amd64, actual: linux/arm64/v8",
		},
	}

	for _, tt := range tests {
		t.Run(tt.name, func(t *testing.T) {
			ch := make(chan []byte, 4)
			logger := event.NewLogger("evt-arch-mismatch", ch)
			enhanced := enhanceImagePullErrorForArch(
				errors.New(tt.rawErr),
				"m.daocloud.io/docker.io/arm64v8/nginx:alpine",
				"amd64",
				logger,
			)

			if !errors.Is(enhanced, ErrImagePlatformMismatch) {
				t.Fatalf("expected ErrImagePlatformMismatch, got %v", enhanced)
			}
			if !IsImagePlatformMismatchError(enhanced) {
				t.Fatalf("expected IsImagePlatformMismatchError(enhanced) = true")
			}
			if !strings.Contains(enhanced.Error(), "镜像架构不匹配（当前构建节点架构为 amd64）") {
				t.Fatalf("expected arch mismatch message, got %q", enhanced.Error())
			}
			if strings.Contains(enhanced.Error(), "镜像不存在") {
				t.Fatalf("must not misclassify platform mismatch as 镜像不存在: %q", enhanced.Error())
			}

			logged := drainEventMessages(ch)
			if !strings.Contains(logged, "镜像架构不匹配（当前构建节点架构为 amd64）") {
				t.Fatalf("expected logger output to contain arch mismatch message, got %q", logged)
			}
			if strings.Contains(logged, "镜像不存在") {
				t.Fatalf("logger output must not say 镜像不存在: %q", logged)
			}
		})
	}
}

func TestEnhanceImagePullErrorKeepsRealNotFoundClassification(t *testing.T) {
	ch := make(chan []byte, 4)
	logger := event.NewLogger("evt-not-found", ch)
	enhanced := enhanceImagePullErrorForArch(
		errors.New("manifest unknown: not found"),
		"m.daocloud.io/docker.io/library/nginx:does-not-exist",
		"amd64",
		logger,
	)

	if IsImagePlatformMismatchError(enhanced) {
		t.Fatalf("real not-found error must not be classified as platform mismatch: %v", enhanced)
	}
	if !strings.Contains(enhanced.Error(), "镜像不存在") {
		t.Fatalf("expected 镜像不存在, got %q", enhanced.Error())
	}
	logged := drainEventMessages(ch)
	if !strings.Contains(logged, "镜像不存在: 请检查镜像名称和标签是否正确") {
		t.Fatalf("expected logger output to contain 镜像不存在, got %q", logged)
	}
}

func TestSelectPlatformManifestFromIndex(t *testing.T) {
	armOnlyIndex := ocispec.Index{
		Manifests: []ocispec.Descriptor{
			{
				MediaType: ocispec.MediaTypeImageManifest,
				Digest:    "sha256:a8fb18930226142341addf4d27fec1a9960d21391d1240e3ece1a2b694624ec8",
				Platform: &ocispec.Platform{
					OS:           "linux",
					Architecture: "arm64",
					Variant:      "v8",
				},
			},
			{
				MediaType: ocispec.MediaTypeImageManifest,
				Digest:    "sha256:6aacfa3c9d374f1aa68d74428886538d887312160ab857906468d2440749e436",
				Platform: &ocispec.Platform{
					OS:           "unknown",
					Architecture: "unknown",
				},
				Annotations: map[string]string{
					"vnd.docker.reference.type": "attestation-manifest",
				},
			},
		},
	}

	imageRef := "m.daocloud.io/docker.io/arm64v8/nginx:alpine"

	// Target amd64 must fail with structured mismatch listing only ["arm64"] (not "unknown").
	desc, err := selectPlatformManifestFromIndex(armOnlyIndex, "amd64", imageRef)
	if desc != nil || err == nil {
		t.Fatalf("expected mismatch error for amd64, got desc=%v err=%v", desc, err)
	}
	var mismatchErr *ImagePlatformMismatchError
	if !errors.As(err, &mismatchErr) {
		t.Fatalf("expected *ImagePlatformMismatchError, got %T: %v", err, err)
	}
	if mismatchErr.TargetArch != "amd64" {
		t.Fatalf("TargetArch = %q, want amd64", mismatchErr.TargetArch)
	}
	if !reflect.DeepEqual(mismatchErr.AvailableArchs, []string{"arm64"}) {
		t.Fatalf("AvailableArchs = %v, want [arm64]", mismatchErr.AvailableArchs)
	}

	// Target arm64 must match the linux/arm64/v8 manifest.
	desc, err = selectPlatformManifestFromIndex(armOnlyIndex, "arm64", imageRef)
	if err != nil || desc == nil {
		t.Fatalf("expected arm64 manifest match, got desc=%v err=%v", desc, err)
	}
	if desc.Digest != armOnlyIndex.Manifests[0].Digest {
		t.Fatalf("selected digest = %s, want %s", desc.Digest, armOnlyIndex.Manifests[0].Digest)
	}

	// Multi-arch index matches both amd64 and arm64.
	multiArchIndex := ocispec.Index{
		Manifests: []ocispec.Descriptor{
			{
				Digest:   "sha256:1111111111111111111111111111111111111111111111111111111111111111",
				Platform: &ocispec.Platform{OS: "linux", Architecture: "amd64"},
			},
			armOnlyIndex.Manifests[0],
		},
	}
	for _, arch := range []string{"amd64", "arm64"} {
		desc, err := selectPlatformManifestFromIndex(multiArchIndex, arch, "m.daocloud.io/docker.io/library/nginx:alpine")
		if err != nil || desc == nil {
			t.Fatalf("expected multi-arch match for %s, got desc=%v err=%v", arch, desc, err)
		}
	}
}

func TestValidateSingleManifestImageArch(t *testing.T) {
	imageRef := "private.example.com/demo/app:arm64"
	armImage := ocispec.Image{Platform: ocispec.Platform{OS: "linux", Architecture: "arm64"}}

	err := validateSingleManifestImageArch(armImage, "amd64", imageRef)
	var mismatchErr *ImagePlatformMismatchError
	if !errors.As(err, &mismatchErr) {
		t.Fatalf("expected *ImagePlatformMismatchError, got %v", err)
	}
	if mismatchErr.TargetArch != "amd64" || !reflect.DeepEqual(mismatchErr.AvailableArchs, []string{"arm64"}) {
		t.Fatalf("unexpected mismatchErr: %+v", mismatchErr)
	}

	if err := validateSingleManifestImageArch(armImage, "arm64", imageRef); err != nil {
		t.Fatalf("expected matching single-arch manifest to succeed, got %v", err)
	}

	unknownImage := ocispec.Image{}
	if err := validateSingleManifestImageArch(unknownImage, "amd64", imageRef); err != nil {
		t.Fatalf("expected missing architecture in config not to fail, got %v", err)
	}
}

func TestGetImageMetadataForArchEndToEndAgainstRegistry(t *testing.T) {
	configObj := ocispec.Image{
		Platform: ocispec.Platform{OS: "linux", Architecture: "arm64", Variant: "v8"},
		Config: ocispec.ImageConfig{
			ExposedPorts: map[string]struct{}{"80/tcp": {}},
			Env:          []string{"NGINX_VERSION=1.31.11"},
		},
	}
	configBytes, err := json.Marshal(configObj)
	if err != nil {
		t.Fatalf("marshal config: %v", err)
	}
	configDigest := digest.Digest(fmt.Sprintf("sha256:%x", sha256.Sum256(configBytes)))

	armManifestObj := ocispec.Manifest{
		MediaType: ocispec.MediaTypeImageManifest,
		Config: ocispec.Descriptor{
			MediaType: ocispec.MediaTypeImageConfig,
			Digest:    configDigest,
			Size:      int64(len(configBytes)),
		},
	}
	armManifestBytes, err := json.Marshal(armManifestObj)
	if err != nil {
		t.Fatalf("marshal arm manifest: %v", err)
	}
	armManifestDigest := digest.Digest(fmt.Sprintf("sha256:%x", sha256.Sum256(armManifestBytes)))

	indexObj := ocispec.Index{
		MediaType: ocispec.MediaTypeImageIndex,
		Manifests: []ocispec.Descriptor{
			{
				MediaType: ocispec.MediaTypeImageManifest,
				Digest:    armManifestDigest,
				Size:      int64(len(armManifestBytes)),
				Platform:  &ocispec.Platform{OS: "linux", Architecture: "arm64", Variant: "v8"},
			},
			{
				MediaType:   ocispec.MediaTypeImageManifest,
				Digest:      "sha256:6aacfa3c9d374f1aa68d74428886538d887312160ab857906468d2440749e436",
				Size:        840,
				Platform:    &ocispec.Platform{OS: "unknown", Architecture: "unknown"},
				Annotations: map[string]string{"vnd.docker.reference.type": "attestation-manifest"},
			},
		},
	}
	indexBytes, err := json.Marshal(indexObj)
	if err != nil {
		t.Fatalf("marshal index: %v", err)
	}
	indexDigest := digest.Digest(fmt.Sprintf("sha256:%x", sha256.Sum256(indexBytes)))

	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		switch r.URL.Path {
		case "/v2/arm64v8/nginx/manifests/alpine", "/v2/arm64v8/nginx/manifests/" + string(indexDigest):
			w.Header().Set("Content-Type", ocispec.MediaTypeImageIndex)
			w.Header().Set("Docker-Content-Digest", string(indexDigest))
			w.Header().Set("Content-Length", fmt.Sprintf("%d", len(indexBytes)))
			if r.Method != http.MethodHead {
				_, _ = w.Write(indexBytes)
			}
		case "/v2/arm64v8/nginx/manifests/" + string(armManifestDigest), "/v2/single/nginx/manifests/alpine", "/v2/single/nginx/manifests/" + string(armManifestDigest):
			w.Header().Set("Content-Type", ocispec.MediaTypeImageManifest)
			w.Header().Set("Docker-Content-Digest", string(armManifestDigest))
			w.Header().Set("Content-Length", fmt.Sprintf("%d", len(armManifestBytes)))
			if r.Method != http.MethodHead {
				_, _ = w.Write(armManifestBytes)
			}
		case "/v2/arm64v8/nginx/blobs/" + string(configDigest), "/v2/single/nginx/blobs/" + string(configDigest):
			w.Header().Set("Content-Type", ocispec.MediaTypeImageConfig)
			w.Header().Set("Docker-Content-Digest", string(configDigest))
			w.Header().Set("Content-Length", fmt.Sprintf("%d", len(configBytes)))
			if r.Method != http.MethodHead {
				_, _ = w.Write(configBytes)
			}
		default:
			http.NotFound(w, r)
		}
	}))
	defer srv.Close()

	u, err := url.Parse(srv.URL)
	if err != nil {
		t.Fatalf("parse server url: %v", err)
	}

	// 1. OCI Index (arm64-only) checked for amd64 -> immediate ImagePlatformMismatchError.
	indexImg := u.Host + "/arm64v8/nginx:alpine"
	_, err = getImageMetadataForArch(indexImg, "", "", "amd64", nil)
	var mismatchErr *ImagePlatformMismatchError
	if !errors.As(err, &mismatchErr) {
		t.Fatalf("expected *ImagePlatformMismatchError for indexImg on amd64, got %v", err)
	}
	if mismatchErr.TargetArch != "amd64" || !reflect.DeepEqual(mismatchErr.AvailableArchs, []string{"arm64"}) {
		t.Fatalf("unexpected mismatchErr: %+v", mismatchErr)
	}

	// 2. OCI Index (arm64-only) checked for arm64 -> succeeds and extracts metadata.
	cfg, err := getImageMetadataForArch(indexImg, "", "", "arm64", nil)
	if err != nil {
		t.Fatalf("expected arm64 metadata check to succeed, got %v", err)
	}
	if _, ok := cfg.ExposedPorts["80/tcp"]; !ok {
		t.Fatalf("expected port 80/tcp in metadata, got %+v", cfg.ExposedPorts)
	}

	// 3. Single-arch manifest (arm64-only) checked for amd64 -> immediate ImagePlatformMismatchError.
	singleImg := u.Host + "/single/nginx:alpine"
	_, err = getImageMetadataForArch(singleImg, "", "", "amd64", nil)
	mismatchErr = nil
	if !errors.As(err, &mismatchErr) {
		t.Fatalf("expected *ImagePlatformMismatchError for singleImg on amd64, got %v", err)
	}
	if mismatchErr.TargetArch != "amd64" || !reflect.DeepEqual(mismatchErr.AvailableArchs, []string{"arm64"}) {
		t.Fatalf("unexpected single manifest mismatchErr: %+v", mismatchErr)
	}
}
