package cnb

import (
	"github.com/goodrain/rainbond/builder/parser/code"
	"github.com/goodrain/rainbond/util/cnbruntime"
	"github.com/goodrain/rainbond/util/constants"
)

// RuntimeCapabilities reads the same final configuration used by runCNBBuildJob.
func RuntimeCapabilities() cnbruntime.Capabilities {
	expected, actual := map[string]cnbruntime.Images{}, map[string]cnbruntime.Images{}
	for key := range cnbruntime.CompiledCatalog() {
		lang := code.Nodejs
		if key == "php" {
			lang = code.PHP
		}
		expected[key] = expectedImages(key)
		actual[key] = cnbruntime.Images{Builder: GetCNBBuilderImageForLanguage(lang), Run: GetCNBRunImageForLanguage(lang)}
	}
	return cnbruntime.New(constants.CNBReleaseVersion, constants.CNBReleaseManifestSHA256, constants.CNBReleaseLockSHA256, cnbruntime.CompiledCatalog(), expected, actual)
}

// expectedImages is what a release binds its catalog to: generated digest pins
// for a real release, or the compiled defaults (offline copies included) for a
// legacy release.
func expectedImages(key string) cnbruntime.Images {
	lang := code.Nodejs
	images := cnbruntime.Images{Builder: constants.CNBBuilderImage, Run: constants.CNBRunImage}
	if key == "php" {
		lang = code.PHP
		images = cnbruntime.Images{Builder: constants.PHPCNBBuilderImage, Run: constants.PHPCNBRunImage}
	}
	if constants.CNBReleaseVersion == cnbruntime.LegacyRelease {
		images.Builder, images.Run = defaultImagesForLanguage(lang)
	}
	return images
}

func runtimeCapabilityForImages(key, builderImage, runImage string) cnbruntime.Language {
	images := expectedImages(key)
	return cnbruntime.New(constants.CNBReleaseVersion, constants.CNBReleaseManifestSHA256, constants.CNBReleaseLockSHA256,
		map[string]cnbruntime.Language{key: cnbruntime.CompiledCatalog()[key]}, map[string]cnbruntime.Images{key: images},
		map[string]cnbruntime.Images{key: {Builder: builderImage, Run: runImage}}).Languages[key]
}
