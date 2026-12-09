package rbdcomponent

import (
	"strings"
	"testing"

	"github.com/goodrain/rainbond/util/constants"
	"github.com/spf13/pflag"
)

func TestBuildKitDefaultUsesReleaseCatalogAndPreservesExplicitOverride(t *testing.T) {
	var config ChaosConfig
	flags := pflag.NewFlagSet("buildkit-default", pflag.ContinueOnError)
	AddChaosFlags(flags, &config)
	if config.BuildKitImage != constants.CNBBuildKitImage {
		t.Fatalf("BuildKit default is not the release constant: %q", config.BuildKitImage)
	}
	// Offline packages and goodrain.me retagging look the image up by its Aliyun name.
	if !strings.HasPrefix(config.BuildKitImage, "registry.cn-hangzhou.aliyuncs.com/goodrain/buildkit:") {
		t.Fatalf("BuildKit default is not published under goodrain on Aliyun: %q", config.BuildKitImage)
	}
	// v0.12.0 carries the runc and BuildKit escapes (CVE-2024-21626, CVE-2024-23651..23653),
	// and stock v0.35.1 buildkitd still links moby/go-archive v0.2.0 (GO-2026-6253).
	for _, vulnerable := range []string{"buildkit:v0.12.0", "buildkit:v0.35.1", "@sha256:baf6138eb8c37644800c7c913fba051e840ebb9ba13eaf92d92ef9a1712d0b4c"} {
		if strings.HasSuffix(config.BuildKitImage, vulnerable) {
			t.Fatalf("BuildKit default uses a vulnerable image: %q", config.BuildKitImage)
		}
	}
	if err := flags.Parse([]string{"--buildkit-image=registry.example.invalid/custom/buildkit:approved"}); err != nil {
		t.Fatal(err)
	}
	if config.BuildKitImage != "registry.example.invalid/custom/buildkit:approved" {
		t.Fatalf("explicit BuildKit image override was lost: %q", config.BuildKitImage)
	}
}
