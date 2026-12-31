package parser

import (
	"errors"
	"strings"
	"testing"

	"github.com/containerd/containerd"
	dockercli "github.com/docker/docker/client"
	"github.com/goodrain/rainbond/builder/sources"
	"github.com/goodrain/rainbond/event"
	ocispec "github.com/opencontainers/image-spec/specs-go/v1"
)

type stubArchMetadataImageClient struct {
	gotTargetArch string
	cfg           *ocispec.ImageConfig
	err           error
}

func (s *stubArchMetadataImageClient) GetContainerdClient() *containerd.Client { return nil }
func (s *stubArchMetadataImageClient) GetDockerClient() *dockercli.Client      { return nil }
func (s *stubArchMetadataImageClient) CheckIfImageExists(string) (string, bool, error) {
	return "", false, nil
}
func (s *stubArchMetadataImageClient) ImagePull(string, string, string, event.Logger, int) (*ocispec.ImageConfig, error) {
	return nil, nil
}
func (s *stubArchMetadataImageClient) ImageTag(string, string, event.Logger, int) error { return nil }
func (s *stubArchMetadataImageClient) ImagePush(string, string, string, event.Logger, int) error {
	return nil
}
func (s *stubArchMetadataImageClient) ImagesPullAndPush(string, string, string, string, event.Logger) error {
	return nil
}
func (s *stubArchMetadataImageClient) ImageRemove(string) error       { return nil }
func (s *stubArchMetadataImageClient) ImageSave(string, string) error { return nil }
func (s *stubArchMetadataImageClient) ImageLoad(string, event.Logger) ([]string, error) {
	return nil, nil
}
func (s *stubArchMetadataImageClient) TrustedImagePush(string, string, string, event.Logger, int) error {
	return nil
}
func (s *stubArchMetadataImageClient) GetImageMetadata(image, user, pass string, logger event.Logger) (*ocispec.ImageConfig, error) {
	return s.GetImageMetadataForArch(image, user, pass, "", logger)
}
func (s *stubArchMetadataImageClient) GetImageMetadataForArch(_, _, _, targetArch string, _ event.Logger) (*ocispec.ImageConfig, error) {
	s.gotTargetArch = targetArch
	return s.cfg, s.err
}

func TestDockerRunParseFailsImmediatelyOnArchMismatch(t *testing.T) {
	imageRef := "m.daocloud.io/docker.io/arm64v8/nginx:alpine"
	client := &stubArchMetadataImageClient{
		err: &sources.ImagePlatformMismatchError{
			Image:          imageRef,
			TargetArch:     "amd64",
			AvailableArchs: []string{"arm64"},
		},
	}
	ch := make(chan []byte, 4)
	logger := event.NewLogger("evt-check-arch", ch)

	p := CreateDockerRunOrImageParse("", "", imageRef, client, logger, "team")
	p.SetTargetArch("amd64")

	errs := p.Parse()
	if client.gotTargetArch != "amd64" {
		t.Fatalf("expected targetArch amd64, got %q", client.gotTargetArch)
	}
	if !errs.IsFatalError() {
		t.Fatalf("expected FatalError on image arch mismatch, got %+v", errs)
	}
	if len(errs) != 1 {
		t.Fatalf("expected 1 error, got %d: %+v", len(errs), errs)
	}
	wantErr := "镜像架构不匹配：当前目标架构为 amd64，但镜像(m.daocloud.io/docker.io/arm64v8/nginx:alpine)仅支持 arm64"
	if errs[0].ErrorInfo != wantErr {
		t.Fatalf("ErrorInfo = %q, want %q", errs[0].ErrorInfo, wantErr)
	}
	if !strings.Contains(errs[0].SolveAdvice, `action_type="modify_image"`) {
		t.Fatalf("expected modify_image solve advice, got %q", errs[0].SolveAdvice)
	}
}

func TestDockerRunParseSucceedsWhenTargetArchMatchesImage(t *testing.T) {
	imageRef := "m.daocloud.io/docker.io/arm64v8/nginx:alpine"
	client := &stubArchMetadataImageClient{
		cfg: &ocispec.ImageConfig{
			ExposedPorts: map[string]struct{}{"80/tcp": {}},
			Env:          []string{"NGINX_VERSION=1.27"},
		},
	}
	ch := make(chan []byte, 4)
	logger := event.NewLogger("evt-check-arm64", ch)

	p := CreateDockerRunOrImageParse("", "", imageRef, client, logger, "team")
	p.SetTargetArch("arm64")

	errs := p.Parse()
	if client.gotTargetArch != "arm64" {
		t.Fatalf("expected targetArch arm64, got %q", client.gotTargetArch)
	}
	if len(errs) != 0 {
		t.Fatalf("expected no errors when targetArch matches image, got %+v", errs)
	}
	if len(p.GetPorts()) != 1 || p.GetPorts()[0].ContainerPort != 80 {
		t.Fatalf("expected port 80 extracted from metadata, got %+v", p.GetPorts())
	}
}

func TestDockerRunParseStillDegradesOnNonArchMetadataError(t *testing.T) {
	imageRef := "m.daocloud.io/docker.io/library/nginx:alpine"
	client := &stubArchMetadataImageClient{
		err: errors.New("resolve image: context deadline exceeded"),
	}
	ch := make(chan []byte, 4)
	logger := event.NewLogger("evt-check-timeout", ch)

	p := CreateDockerRunOrImageParse("", "", imageRef, client, logger, "team")
	p.SetTargetArch("amd64")

	errs := p.Parse()
	if len(errs) != 0 {
		t.Fatalf("non-arch metadata error should still degrade gracefully, got %+v", errs)
	}
}
