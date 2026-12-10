package offlineupgrade

import (
	"bytes"
	"context"
	"os"
	"path/filepath"
	"testing"

	"github.com/google/go-containerregistry/pkg/name"
	"github.com/google/go-containerregistry/pkg/v1/random"
	"github.com/google/go-containerregistry/pkg/v1/tarball"
)

// capability_id: rainbond.offline.unverified-package-admission
func TestBareImageArchiveCanPreviewButCannotCreateUpgradePlan(t *testing.T) {
	image, err := random.Image(128, 1)
	if err != nil {
		t.Fatal(err)
	}
	file := filepath.Join(t.TempDir(), "images.tar")
	tag, err := name.NewTag("registry.invalid/rbd-worker:patch")
	if err != nil {
		t.Fatal(err)
	}
	if err = tarball.WriteToFile(file, tag, image); err != nil {
		t.Fatal(err)
	}
	data, err := os.ReadFile(file)
	if err != nil {
		t.Fatal(err)
	}
	s := testService(t)
	ctx := context.Background()
	p, err := s.CreatePackage(ctx, CreatePackageRequest{Name: "images.TAR", Size: int64(len(data))})
	if err != nil {
		t.Fatal(err)
	}
	if _, err = s.Upload(ctx, p.ID, 0, int64(len(data)), bytes.NewReader(data)); err != nil {
		t.Fatal(err)
	}
	if _, err = s.Complete(ctx, p.ID); err != nil {
		t.Fatal(err)
	}
	got := waitForPackage(t, s, p.ID)
	if got.Status != "invalid" || got.Manifest != nil || got.Preview == nil || !got.Preview.Unverified {
		t.Fatalf("bare image acquired upgrade authority: %#v", got)
	}
	if len(got.Preview.Candidates) != 1 || got.Preview.Candidates[0].Component != "rbd-worker" {
		t.Fatalf("image inventory missing: %#v", got.Preview)
	}
	if _, err = s.CreatePlan(ctx, p.ID, "platform"); err == nil {
		t.Fatal("unsigned image preview was allowed to create an executable plan")
	}
}
