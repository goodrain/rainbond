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
	if config.BuildKitImage != constants.CNBBuildKitImage || !strings.Contains(config.BuildKitImage, "@sha256:") {
		t.Fatalf("BuildKit default is not the fixed release catalog image: %q", config.BuildKitImage)
	}
	if strings.HasSuffix(config.BuildKitImage, "@sha256:baf6138eb8c37644800c7c913fba051e840ebb9ba13eaf92d92ef9a1712d0b4c") {
		t.Fatal("BuildKit default still uses the audited vulnerable upstream image")
	}
	if err := flags.Parse([]string{"--buildkit-image=registry.example.invalid/custom/buildkit:approved"}); err != nil {
		t.Fatal(err)
	}
	if config.BuildKitImage != "registry.example.invalid/custom/buildkit:approved" {
		t.Fatalf("explicit BuildKit image override was lost: %q", config.BuildKitImage)
	}
}
