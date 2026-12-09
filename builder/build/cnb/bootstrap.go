package cnb

import (
	"fmt"

	"github.com/goodrain/rainbond/builder/parser/code"
	"github.com/goodrain/rainbond/util"
	"github.com/goodrain/rainbond/util/cnbruntime"
	"github.com/goodrain/rainbond/util/constants"
)

// CaptureBootstrap is returned by the trusted builder endpoint and frozen in
// the internal MQ request before admission, never accepted from a browser.
func CaptureBootstrap() (*cnbruntime.Bootstrap, error) {
	active, err := cnbruntime.CurrentSnapshot()
	if err != nil {
		return nil, err
	}
	if active != nil {
		return nil, nil
	}
	frozen := &cnbruntime.Bootstrap{SchemaVersion: 1, ReleaseVersion: constants.CNBReleaseVersion, ManifestSHA256: constants.CNBReleaseManifestSHA256, LockSHA256: constants.CNBReleaseLockSHA256,
		Catalog: cnbruntime.CompiledCatalog(), ExpectedImages: map[string]cnbruntime.Images{}, ActualImages: map[string]cnbruntime.Images{}, DependencyMirror: getDependencyMirror(), NginxBuildpackVersion: util.GetenvDefault("CNB_NGINX_BUILDPACK_VERSION", constants.CNBNginxBuildpackVersion)}
	for key := range frozen.Catalog {
		lang := code.Nodejs
		if key == "php" {
			lang = code.PHP
		}
		frozen.ExpectedImages[key] = expectedImages(key)
		builderImage, runImage := legacyConfiguredImagesForLanguage(lang)
		frozen.ActualImages[key] = cnbruntime.Images{Builder: builderImage, Run: runImage}
	}
	active, err = cnbruntime.CurrentSnapshot()
	if err != nil {
		return nil, err
	}
	if active != nil {
		return nil, fmt.Errorf("CNB environment changed while capturing bootstrap; reload configuration")
	}
	if err := frozen.Validate(); err != nil {
		return nil, err
	}
	return frozen, nil
}
