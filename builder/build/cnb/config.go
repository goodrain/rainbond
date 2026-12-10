package cnb

import (
	"os"
	"path"

	"github.com/goodrain/rainbond/builder"
	"github.com/goodrain/rainbond/builder/parser/code"
	"github.com/goodrain/rainbond/util/cnbruntime"
	"github.com/goodrain/rainbond/util/constants"
	"github.com/sirupsen/logrus"
)

const (
	// DefaultCNBBuilder is the default online CNB builder image
	DefaultCNBBuilder = constants.CNBBuilderImage
	// DefaultCNBRunImage is the default online CNB run image
	DefaultCNBRunImage = constants.CNBRunImage
	// DefaultPHPCNBBuilder aliases the shared Noble builder for PHP CNB builds.
	DefaultPHPCNBBuilder = DefaultCNBBuilder
	// DefaultPHPCNBRunImage aliases the shared Noble run image for PHP CNB builds.
	DefaultPHPCNBRunImage = DefaultCNBRunImage
	// CNBLifecycleCreatorPath is the path to the lifecycle creator binary
	CNBLifecycleCreatorPath = "/lifecycle/creator"

	// Short image names for constructing internal registry references
	cnbBuilderShortName = constants.CNBBuilderImageName
	cnbRunShortName     = constants.CNBRunImageName
	phpBuilderShortName = cnbBuilderShortName
	phpRunShortName     = cnbRunShortName
)

// isOfflineMode checks whether the cluster is in offline/air-gapped mode
// by looking for the same marker file used by getDependencyMirror.
func isOfflineMode() bool {
	_, err := os.Stat(offlineMirrorMarker)
	return err == nil
}

// GetCNBBuilderImage returns the CNB builder image reference.
// Priority: env var > offline (REGISTRYDOMAIN) > default online URL.
func GetCNBBuilderImage() string {
	if v := os.Getenv("CNB_BUILDER_IMAGE"); v != "" {
		return v
	}
	return configuredEnvironmentImage("builder", DefaultCNBBuilder, cnbBuilderShortName)
}

// GetCNBRunImage returns the CNB run image reference.
// Priority: env var > offline (REGISTRYDOMAIN) > default online URL.
func GetCNBRunImage() string {
	if v := os.Getenv("CNB_RUN_IMAGE"); v != "" {
		return v
	}
	return configuredEnvironmentImage("run", DefaultCNBRunImage, cnbRunShortName)
}

// defaultImage is the compiled default image, or its internal registry copy in
// offline mode. Env overrides are applied by the callers.
func defaultImage(online, shortName string) string {
	if isOfflineMode() {
		img := path.Join(builder.REGISTRYDOMAIN, shortName)
		logrus.Infof("Offline mode: using CNB image from internal registry: %s", img)
		return img
	}
	return online
}

// defaultImagesForLanguage returns the compiled defaults the final configuration
// is expected to use when no env override is set.
func defaultImagesForLanguage(lang code.Lang) (string, string) {
	if lang == code.PHP {
		return defaultImage(DefaultPHPCNBBuilder, phpBuilderShortName), defaultImage(DefaultPHPCNBRunImage, phpRunShortName)
	}
	return defaultImage(DefaultCNBBuilder, cnbBuilderShortName), defaultImage(DefaultCNBRunImage, cnbRunShortName)
}

// GetCNBBuilderImageForLanguage uses the shared Noble default, retaining PHP
// image roles from explicitly imported environments.
func GetCNBBuilderImageForLanguage(lang code.Lang) string {
	if lang == code.PHP {
		if v := os.Getenv("CNB_BUILDER_IMAGE"); v != "" {
			return v
		}
		return configuredEnvironmentImage("php_builder", DefaultPHPCNBBuilder, phpBuilderShortName)
	}
	return GetCNBBuilderImage()
}

// GetCNBRunImageForLanguage selects the matching runtime base image.
func GetCNBRunImageForLanguage(lang code.Lang) string {
	if lang == code.PHP {
		if v := os.Getenv("CNB_RUN_IMAGE"); v != "" {
			return v
		}
		return configuredEnvironmentImage("php_run", DefaultPHPCNBRunImage, phpRunShortName)
	}
	return GetCNBRunImage()
}

func configuredEnvironmentImage(role, online, short string) string {
	snapshot, err := cnbruntime.CurrentSnapshot()
	if err != nil {
		return ""
	}
	if snapshot != nil {
		return snapshot.Images[role]
	}
	return defaultImage(online, short)
}
