package cnbruntime

import (
	"encoding/json"
	"strings"
	"testing"

	"github.com/goodrain/rainbond/util/constants"
)

func bootstrapFixture() *Bootstrap {
	return &Bootstrap{SchemaVersion: 1, ReleaseVersion: LegacyRelease,
		Catalog:          map[string]Language{"nodejs": {Versions: []constants.CNBVersion{{Version: "22.1.0", Default: true}}, SupportedArchitectures: []string{"amd64"}}},
		ExpectedImages:   map[string]Images{"nodejs": {Builder: "goodrain.me/old-builder:v1", Run: "goodrain.me/old-run:v1"}},
		ActualImages:     map[string]Images{"nodejs": {Builder: "goodrain.me/old-builder:v1", Run: "goodrain.me/old-run:v1"}},
		DependencyMirror: "file://../../../../grdata/cnb", NginxBuildpackVersion: "1.3.8"}
}

// capability_id: rainbond.cnb.frozen-bootstrap-environment
func TestFrozenBootstrapRetainsOriginalCapabilitiesAndRejectsTrustUpgrade(t *testing.T) {
	frozen := bootstrapFixture()
	if err := frozen.Validate(); err != nil {
		t.Fatal(err)
	}
	before := frozen.Capability().Languages["nodejs"]
	if before.State != "verified" {
		t.Fatal("original defaults must retain legacy capability identity")
	}
	data, err := json.Marshal(frozen)
	if err != nil {
		t.Fatal(err)
	}
	var restored Bootstrap
	if err := json.Unmarshal(data, &restored); err != nil {
		t.Fatal(err)
	}
	if got := restored.Capability().Languages["nodejs"]; got.Identity != before.Identity {
		t.Fatal("queue round-trip changed original capability")
	}
	images := restored.ActualImages["nodejs"]
	images.Builder = "goodrain.me/custom-builder:unverified"
	restored.ActualImages["nodejs"] = images
	if got := restored.Capability().Languages["nodejs"]; got.State != "unknown" || got.Identity != "" {
		t.Fatal("custom override acquired verified status when frozen")
	}
}

// capability_id: rainbond.cnb.frozen-bootstrap-environment
func TestFrozenBootstrapRejectsIncompleteOrUnsafeInput(t *testing.T) {
	for _, mutate := range []func(*Bootstrap){
		func(b *Bootstrap) { b.SchemaVersion = 99 },
		func(b *Bootstrap) { b.ExpectedImages = nil },
		func(b *Bootstrap) {
			b.ActualImages["nodejs"] = Images{Builder: "user:password@host/image", Run: "image"}
		},
		func(b *Bootstrap) { b.DependencyMirror = "file://../../../../etc" },
		func(b *Bootstrap) { b.DependencyMirror = "https://user:password@example.com/deps" },
		func(b *Bootstrap) {
			b.Catalog["nodejs"] = Language{Versions: []constants.CNBVersion{{Version: "22.1.0"}}, SupportedArchitectures: []string{"amd64"}}
		},
		func(b *Bootstrap) { b.ManifestSHA256 = strings.Repeat("a", 64) },
	} {
		b := bootstrapFixture()
		mutate(b)
		if err := b.Validate(); err == nil {
			t.Fatalf("invalid bootstrap accepted: %#v", b)
		}
	}
}
