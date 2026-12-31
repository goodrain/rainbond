package exector

import (
	"errors"
	"fmt"
	"strings"
	"testing"
	"time"

	"github.com/containerd/containerd"
	dockercli "github.com/docker/docker/client"
	"github.com/goodrain/rainbond/builder/sources"
	"github.com/goodrain/rainbond/event"
	ocispec "github.com/opencontainers/image-spec/specs-go/v1"
)

type stubPullErrorImageClient struct {
	pullErr error
}

func (s *stubPullErrorImageClient) GetContainerdClient() *containerd.Client { return nil }
func (s *stubPullErrorImageClient) GetDockerClient() *dockercli.Client      { return nil }
func (s *stubPullErrorImageClient) CheckIfImageExists(string) (string, bool, error) {
	return "", false, nil
}
func (s *stubPullErrorImageClient) ImagePull(string, string, string, event.Logger, int) (*ocispec.ImageConfig, error) {
	return nil, s.pullErr
}
func (s *stubPullErrorImageClient) ImageTag(string, string, event.Logger, int) error     { return nil }
func (s *stubPullErrorImageClient) ImagePush(string, string, string, event.Logger, int) error {
	return nil
}
func (s *stubPullErrorImageClient) ImagesPullAndPush(string, string, string, string, event.Logger) error {
	return nil
}
func (s *stubPullErrorImageClient) ImageRemove(string) error         { return nil }
func (s *stubPullErrorImageClient) ImageSave(string, string) error   { return nil }
func (s *stubPullErrorImageClient) ImageLoad(string, event.Logger) ([]string, error) {
	return nil, nil
}
func (s *stubPullErrorImageClient) TrustedImagePush(string, string, string, event.Logger, int) error {
	return nil
}
func (s *stubPullErrorImageClient) GetImageMetadata(string, string, string, event.Logger) (*ocispec.ImageConfig, error) {
	return nil, nil
}

func TestImageBuildItemRunSetsExplicitArchMismatchFailCause(t *testing.T) {
	ch := make(chan []byte, 4)
	item := &ImageBuildItem{
		Image:       "m.daocloud.io/docker.io/arm64v8/nginx:alpine",
		Logger:      event.NewLogger("evt-img-arch", ch),
		ImageClient: &stubPullErrorImageClient{pullErr: fmt.Errorf("%w: no match for platform in manifest: not found", sources.ErrImagePlatformMismatch)},
	}

	err := item.Run(time.Minute)
	if err == nil {
		t.Fatal("expected ImageBuildItem.Run to fail on arch mismatch")
	}
	if !strings.Contains(item.FailCause, "镜像架构不匹配") {
		t.Fatalf("expected FailCause to clearly state 镜像架构不匹配, got %q", item.FailCause)
	}
	if !strings.Contains(item.FailCause, item.Image) {
		t.Fatalf("expected FailCause to include image name %q, got %q", item.Image, item.FailCause)
	}
}

func TestImageBuildItemRunKeepsGenericPullFailCauseForOtherErrors(t *testing.T) {
	ch := make(chan []byte, 4)
	item := &ImageBuildItem{
		Image:       "m.daocloud.io/docker.io/library/nginx:missing",
		Logger:      event.NewLogger("evt-img-missing", ch),
		ImageClient: &stubPullErrorImageClient{pullErr: errors.New("manifest unknown: not found")},
	}

	err := item.Run(time.Minute)
	if err == nil {
		t.Fatal("expected ImageBuildItem.Run to fail")
	}
	if strings.Contains(item.FailCause, "镜像架构不匹配") {
		t.Fatalf("must not mark non-arch pull error as arch mismatch, got %q", item.FailCause)
	}
	if !strings.Contains(item.FailCause, item.Image) {
		t.Fatalf("expected FailCause to include image name %q, got %q", item.Image, item.FailCause)
	}
}
