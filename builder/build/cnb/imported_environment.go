package cnb

import (
	"os"

	"github.com/goodrain/rainbond/builder/build"
	"github.com/goodrain/rainbond/builder/parser/code"
	"github.com/goodrain/rainbond/util/cnbruntime"
	"github.com/goodrain/rainbond/util/constants"
)

func imagesForRequest(re *build.Request) (string, string) {
	if re.CNBBootstrap != nil {
		key := effectiveVersionPolicyLanguage(re.Lang)
		policy := "nodejs"
		if rule, ok := versionPolicyRules[key]; ok {
			policy = rule.policyKey
		}
		images := re.CNBBootstrap.ActualImages[policy]
		return images.Builder, images.Run
	}
	if re.CNBSnapshot != nil {
		builder, run := "builder", "run"
		if re.Lang == code.PHP {
			builder, run = "php_builder", "php_run"
		}
		return re.CNBSnapshot.Images[builder], re.CNBSnapshot.Images[run]
	}
	if re.CNBLegacySnapshot {
		return legacyConfiguredImagesForLanguage(re.Lang)
	}
	return GetCNBBuilderImageForLanguage(re.Lang), GetCNBRunImageForLanguage(re.Lang)
}

func capabilityForRequest(re *build.Request, key string) cnbruntime.Language {
	if re.CNBBootstrap != nil {
		return re.CNBBootstrap.Capability().Languages[key]
	}
	if re.CNBSnapshot != nil {
		return re.CNBSnapshot.Capability().Languages[key]
	}
	images := expectedImages(key)
	actualBuilder, actualRun := imagesForRequest(re)
	actual := cnbruntime.Images{Builder: actualBuilder, Run: actualRun}
	return cnbruntime.New(constants.CNBReleaseVersion, constants.CNBReleaseManifestSHA256, constants.CNBReleaseLockSHA256, cnbruntime.CompiledCatalog(), map[string]cnbruntime.Images{key: images}, map[string]cnbruntime.Images{key: actual}).Languages[key]
}

func overrideMetadataImages(builderImage, runImage string) (string, string) {
	if value := os.Getenv("CNB_BUILDER_IMAGE"); value != "" {
		builderImage = value
	}
	if value := os.Getenv("CNB_RUN_IMAGE"); value != "" {
		runImage = value
	}
	return builderImage, runImage
}
func legacyConfiguredImagesForLanguage(lang code.Lang) (string, string) {
	builderImage, runImage := defaultImagesForLanguage(lang)
	return overrideMetadataImages(builderImage, runImage)
}
func snapshotConfiguredImages(snapshot *cnbruntime.Snapshot, key string) cnbruntime.Images {
	b, r := "builder", "run"
	if key == "php" {
		b, r = "php_builder", "php_run"
	}
	builderImage, runImage := overrideMetadataImages(snapshot.Images[b], snapshot.Images[r])
	return cnbruntime.Images{Builder: builderImage, Run: runImage}
}
