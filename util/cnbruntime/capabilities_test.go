package cnbruntime

import (
	"strings"
	"testing"

	"github.com/goodrain/rainbond/util/constants"
)

// capability_id: rainbond.cnb-runtime.default-consistency
func TestCapabilitiesBindActualImageDigestsAndSemanticReleaseIdentity(t *testing.T) {
	pin := "@sha256:" + strings.Repeat("a", 64)
	run := "@sha256:" + strings.Repeat("b", 64)
	catalog := map[string]Language{"nodejs": {Versions: []constants.CNBVersion{{Version: "24.23.0", Default: true}}, SupportedArchitectures: []string{"amd64", "arm64"}}}
	current := New("release", strings.Repeat("c", 64), strings.Repeat("d", 64), catalog,
		map[string]Images{"nodejs": {Builder: "docker.io/rainbond/builder" + pin, Run: "docker.io/rainbond/run" + run}},
		map[string]Images{"nodejs": {Builder: "local.example/goodrain/builder" + pin, Run: "local.example/goodrain/run" + run}})
	if current.Languages["nodejs"].State != "verified" || current.Languages["nodejs"].Identity == "" {
		t.Fatalf("same digest mirror aliases must verify: %+v", current)
	}
	old := current.Languages["nodejs"].Identity
	changed := catalog["nodejs"]
	changed.Versions[0].Version = "24.13.0"
	catalog["nodejs"] = changed
	newer := New("release", strings.Repeat("c", 64), strings.Repeat("d", 64), catalog,
		map[string]Images{"nodejs": {Builder: "x" + pin, Run: "y" + run}}, map[string]Images{"nodejs": {Builder: "z" + pin, Run: "q" + run}})
	if newer.Languages["nodejs"].Identity == old {
		t.Fatal("catalog changes must change identity")
	}
	for _, tc := range []struct{ manifest, lock, actual string }{
		{"", "", "custom:latest"}, {strings.Repeat("c", 64), strings.Repeat("d", 64), "custom:latest"},
		{strings.Repeat("c", 64), strings.Repeat("d", 64), "custom@sha256:" + strings.Repeat("e", 64)},
	} {
		result := New("release", tc.manifest, tc.lock, catalog,
			map[string]Images{"nodejs": {Builder: "x" + pin, Run: "y" + run}}, map[string]Images{"nodejs": {Builder: tc.actual, Run: "z" + run}})
		lang := result.Languages["nodejs"]
		if lang.State == "verified" || lang.Identity != "" {
			t.Fatalf("unproven or mismatched configuration must remain unknown: %+v", lang)
		}
	}
}

func TestLegacyReleaseVerifiesCompiledDefaultImagesOnly(t *testing.T) {
	catalog := map[string]Language{"nodejs": {Versions: []constants.CNBVersion{{Version: "24.13.0", Default: true}}}}
	defaults := map[string]Images{"nodejs": {Builder: "registry.example/goodrain/builder:1", Run: "registry.example/goodrain/run:1"}}
	verified := New(LegacyRelease, "", "", catalog, defaults, defaults).Languages["nodejs"]
	if verified.State != "verified" || len(verified.Identity) != 64 {
		t.Fatalf("legacy defaults must be verified: %+v", verified)
	}
	moved := New(LegacyRelease, "", "", catalog, defaults, map[string]Images{"nodejs": {Builder: "registry.example/goodrain/builder:2", Run: defaults["nodejs"].Run}}).Languages["nodejs"]
	if moved.State != "unknown" || moved.Identity != "" {
		t.Fatalf("legacy override must stay unknown: %+v", moved)
	}
	if other := New("v6.13.0", "", "", catalog, defaults, defaults).Languages["nodejs"]; other.State != "unknown" {
		t.Fatalf("a non-legacy release without hashes must stay unknown: %+v", other)
	}
	changed := New(LegacyRelease, "", "", catalog, defaults, map[string]Images{"nodejs": {Builder: "registry.example/goodrain/builder:1", Run: "registry.example/goodrain/run:1"}}).Languages["nodejs"]
	if changed.Identity != verified.Identity {
		t.Fatal("legacy identity must be deterministic")
	}
}
