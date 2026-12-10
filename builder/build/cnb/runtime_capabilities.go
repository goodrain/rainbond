package cnb

import (
	"github.com/goodrain/rainbond/builder/parser/code"
	"github.com/goodrain/rainbond/util/cnbruntime"
	"github.com/goodrain/rainbond/util/constants"
)

// RuntimeCapabilities describes legacy release evidence for offline tooling.
// API-selected source builds consume only the image/version fields in their request.
func RuntimeCapabilities() cnbruntime.Capabilities {
	snapshot, err := cnbruntime.CurrentSnapshot()
	if err != nil {
		return cnbruntime.Capabilities{Version: 1, Languages: map[string]cnbruntime.Language{}}
	}
	if snapshot != nil {
		if snapshot.Bootstrap != nil {
			actual := map[string]cnbruntime.Images{}
			for key := range snapshot.Bootstrap.Catalog {
				actual[key] = snapshotConfiguredImages(snapshot, key)
			}
			frozen := snapshot.Bootstrap
			return cnbruntime.New(frozen.ReleaseVersion, frozen.ManifestSHA256, frozen.LockSHA256, frozen.Catalog, frozen.ExpectedImages, actual)
		}
		expected, actual := map[string]cnbruntime.Images{}, map[string]cnbruntime.Images{}
		for key := range snapshot.Languages {
			b, r := "builder", "run"
			if key == "php" {
				b, r = "php_builder", "php_run"
			}
			expected[key] = cnbruntime.Images{Builder: snapshot.Images[b], Run: snapshot.Images[r]}
			actual[key] = snapshotConfiguredImages(snapshot, key)
		}
		return cnbruntime.New(snapshot.Version, snapshot.ManifestSHA256, snapshot.LockSHA256, snapshot.Catalog(), expected, actual)
	}
	expected, actual := map[string]cnbruntime.Images{}, map[string]cnbruntime.Images{}
	for key := range cnbruntime.CompiledCatalog() {
		lang := code.Nodejs
		if key == "php" {
			lang = code.PHP
		}
		expected[key] = expectedImages(key)
		builderImage, runImage := legacyConfiguredImagesForLanguage(lang)
		actual[key] = cnbruntime.Images{Builder: builderImage, Run: runImage}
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
