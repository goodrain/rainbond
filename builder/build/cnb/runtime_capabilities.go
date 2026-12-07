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
		images := cnbruntime.Images{Builder: constants.CNBBuilderImage, Run: constants.CNBRunImage}
		if key == "php" {
			lang = code.PHP
			images = cnbruntime.Images{Builder: constants.PHPCNBBuilderImage, Run: constants.PHPCNBRunImage}
		}
		expected[key] = images
		actual[key] = cnbruntime.Images{Builder: GetCNBBuilderImageForLanguage(lang), Run: GetCNBRunImageForLanguage(lang)}
	}
	return cnbruntime.New(constants.CNBReleaseVersion, constants.CNBReleaseManifestSHA256, constants.CNBReleaseLockSHA256, cnbruntime.CompiledCatalog(), expected, actual)
}

func runtimeCapabilityForImages(key, builderImage, runImage string) cnbruntime.Language {
	images := cnbruntime.Images{Builder: constants.CNBBuilderImage, Run: constants.CNBRunImage}
	if key == "php" {
		images = cnbruntime.Images{Builder: constants.PHPCNBBuilderImage, Run: constants.PHPCNBRunImage}
	}
	return cnbruntime.New(constants.CNBReleaseVersion, constants.CNBReleaseManifestSHA256, constants.CNBReleaseLockSHA256,
		map[string]cnbruntime.Language{key: cnbruntime.CompiledCatalog()[key]}, map[string]cnbruntime.Images{key: images},
		map[string]cnbruntime.Images{key: {Builder: builderImage, Run: runImage}}).Languages[key]
}
