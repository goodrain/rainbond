package offlineupgrade

import (
	"context"
	"crypto/ed25519"
	"crypto/rand"
	"os"
	"path/filepath"
	"strings"
	"testing"
	"time"

	"github.com/goodrain/rainbond/pkg/offlinebundle"
	"github.com/goodrain/rainbond/pkg/offlinepackager"
	v1 "github.com/google/go-containerregistry/pkg/v1"
	"github.com/google/go-containerregistry/pkg/v1/empty"
	"github.com/google/go-containerregistry/pkg/v1/layout"
	"github.com/google/go-containerregistry/pkg/v1/mutate"
	"github.com/google/go-containerregistry/pkg/v1/random"
)

func signedUploadFixture(t *testing.T) ([]byte, *offlinepackager.Result, ed25519.PublicKey) {
	t.Helper()
	public, private, err := ed25519.GenerateKey(rand.Reader)
	if err != nil {
		t.Fatal(err)
	}
	image, err := random.Image(128, 1)
	if err != nil {
		t.Fatal(err)
	}
	config, err := image.ConfigFile()
	if err != nil {
		t.Fatal(err)
	}
	config.Architecture = "amd64"
	config.OS = "linux"
	image, err = mutate.ConfigFile(image, config)
	if err != nil {
		t.Fatal(err)
	}
	digest, err := image.Digest()
	if err != nil {
		t.Fatal(err)
	}
	root := t.TempDir()
	payload := filepath.Join(root, "payload")
	if err := os.Mkdir(payload, 0700); err != nil {
		t.Fatal(err)
	}
	if _, err := layout.Write(filepath.Join(payload, "images"), mutate.AppendManifests(empty.Index, mutate.IndexAddendum{Add: image, Descriptor: v1.Descriptor{Platform: &v1.Platform{OS: "linux", Architecture: "amd64"}}})); err != nil {
		t.Fatal(err)
	}
	manifest := offlinebundle.Manifest{SchemaVersion: 1, Kind: offlinebundle.KindPlatform, Version: "v6.12.0-patch.1", PlatformRange: ">=6.12.0 <6.13.0", Protocol: 1, KeyID: "fixture-publisher", Architectures: []string{"amd64"}, Components: map[string]offlinebundle.Image{"rbd-worker": {Reference: "source.invalid/rbd-worker:patch@" + digest.String(), Architectures: []string{"amd64"}}}}
	archive := filepath.Join(root, "update.tar")
	result, err := offlinepackager.Build(context.Background(), payload, manifest, private, archive)
	if err != nil {
		t.Fatal(err)
	}
	data, err := os.ReadFile(archive)
	if err != nil {
		t.Fatal(err)
	}
	return data, result, public
}

func waitForPackage(t *testing.T, s *Service, id string) *Package {
	t.Helper()
	deadline := time.Now().Add(5 * time.Second)
	for time.Now().Before(deadline) {
		p, err := s.GetPackage(context.Background(), id)
		if err != nil {
			t.Fatal(err)
		}
		if p.Status == "ready" || p.Status == "invalid" {
			return p
		}
		time.Sleep(5 * time.Millisecond)
	}
	t.Fatal("package parser did not reach a terminal observation")
	return nil
}

// capability_id: rainbond.offline.signed-upload-parse
func TestSignedArchiveUploadParseAndPreviewSurviveAPIRecreation(t *testing.T) {
	data, receipt, key := signedUploadFixture(t)
	s := testService(t)
	ctx := context.Background()
	s.Config.TrustedKeys = map[string]ed25519.PublicKey{"fixture-publisher": key}
	p, err := s.CreatePackage(ctx, CreatePackageRequest{Name: "platform-update.tar", Size: int64(len(data)), SHA256: receipt.SHA256})
	if err != nil {
		t.Fatal(err)
	}
	half := len(data) / 2
	if _, err := s.Upload(ctx, p.ID, 0, int64(half), strings.NewReader(string(data[:half]))); err != nil {
		t.Fatal(err)
	}
	restarted := NewService(s.Kube, s.Dynamic, s.Config)
	if _, err := restarted.Upload(ctx, p.ID, int64(half), int64(len(data)-half), strings.NewReader(string(data[half:]))); err != nil {
		t.Fatal(err)
	}
	if _, err := restarted.Complete(ctx, p.ID); err != nil {
		t.Fatal(err)
	}
	ready := waitForPackage(t, restarted, p.ID)
	if ready.Status != "ready" || ready.Kind != offlinebundle.KindPlatform || ready.SHA256 != receipt.SHA256 || ready.ManifestSHA256 == "" || ready.Manifest == nil {
		t.Fatalf("signed upload did not become a verified preview: %#v", ready)
	}
	if len(ready.Manifest.Components) != 1 || ready.Manifest.Components["rbd-worker"].Reference == "" {
		t.Fatal("preview expanded the package component scope")
	}
	rows, err := restarted.ListPackages(ctx)
	if err != nil || len(rows) != 1 || rows[0].ID != p.ID {
		t.Fatalf("upload history was not persisted: %#v %v", rows, err)
	}
	plan, err := restarted.CreatePlan(ctx, p.ID, "platform")
	if err != nil || !plan.CanExecute || len(plan.Changes) != 1 || plan.Changes[0].Component != "rbd-worker" {
		t.Fatalf("verified archive preview could not produce the intended plan: %#v %v", plan, err)
	}
	if _, err := restarted.Complete(ctx, p.ID); err != nil {
		t.Fatal("completed package parsing was not idempotent", err)
	}
}

// capability_id: rainbond.offline.signed-upload-parse
func TestUntrustedSignedArchiveIsPersistentlyRejectedBeforePlanning(t *testing.T) {
	data, receipt, _ := signedUploadFixture(t)
	s := testService(t)
	ctx := context.Background()
	other, _, err := ed25519.GenerateKey(rand.Reader)
	if err != nil {
		t.Fatal(err)
	}
	s.Config.TrustedKeys = map[string]ed25519.PublicKey{"fixture-publisher": other}
	p, err := s.CreatePackage(ctx, CreatePackageRequest{Name: "untrusted.tar", Size: int64(len(data)), SHA256: receipt.SHA256})
	if err != nil {
		t.Fatal(err)
	}
	if _, err := s.Upload(ctx, p.ID, 0, int64(len(data)), strings.NewReader(string(data))); err != nil {
		t.Fatal(err)
	}
	if _, err := s.Complete(ctx, p.ID); err != nil {
		t.Fatal(err)
	}
	rejected := waitForPackage(t, s, p.ID)
	if rejected.Status != "invalid" || !strings.Contains(rejected.Error, "signature") || rejected.Manifest != nil {
		t.Fatalf("invalid publisher was not rejected: %#v", rejected)
	}
	if _, err := s.CreatePlan(ctx, p.ID, "platform"); err == nil {
		t.Fatal("untrusted parsed archive reached an executable plan")
	}
}
