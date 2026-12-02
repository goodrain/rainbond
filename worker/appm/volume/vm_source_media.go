package volume

import (
	"fmt"

	"github.com/goodrain/rainbond/db/model"
)

// VMSourceMedia validates the successful, own-version media result before it
// changes a VM render. Legacy rows have no result and keep filename routing.
func VMSourceMedia(version *model.VersionInfo, serviceID, deployVersion string) (string, error) {
	if version == nil || version.VMSourceMedia == "" {
		return "", nil
	}
	media := version.VMSourceMedia
	if media != "iso" && media != "disk" || version.ID == 0 || version.ServiceID != serviceID || version.BuildVersion != deployVersion || version.EventID == "" || version.Kind != "build_from_vm" || version.FinalStatus != "success" || version.DeliveredType != "image" {
		return "", fmt.Errorf("%w: unverified VM source media", ErrInvalidVMRegistryImport)
	}
	artifact, err := normalizeVMRegistryImportURL(version.DeliveredPath)
	if err != nil {
		return "", err
	}
	image, err := normalizeVMRegistryImportURL(version.ImageName)
	if err != nil || image != artifact {
		return "", fmt.Errorf("%w: VM source artifact does not match its version", ErrInvalidVMRegistryImport)
	}
	return media, nil
}

func (v *ShareFileVolume) effectiveRootImport(config *vmDiskImportConfig) (*vmDiskImportConfig, error) {
	// Data disks and explicit mapped bindings keep their existing source. This
	// helper is called only after the mapped-binding branch has returned.
	if v.svm.VolumeName != "disk" {
		return config, nil
	}
	media, err := VMSourceMedia(v.version, v.as.ServiceID, v.as.DeployVersion)
	if err != nil || media == "" {
		return config, err
	}
	if v.svm.VolumePath != "/disk" {
		return nil, fmt.Errorf("%w: verified VM root has an incompatible disk path", ErrInvalidVMRegistryImport)
	}
	if config != nil {
		artifact, err := normalizeVMRegistryImportURL(v.version.DeliveredPath)
		source, sourceErr := normalizeVMRegistryImportURL(config.ImageURL)
		if err != nil || sourceErr != nil || config.SourceType != vmDiskImportSourceTypeRegistry || source != artifact {
			return nil, fmt.Errorf("%w: root source conflicts with the verified VM artifact", ErrInvalidVMRegistryImport)
		}
	}
	if media == "iso" {
		return nil, nil
	}
	if config == nil {
		return &vmDiskImportConfig{VolumeName: v.svm.VolumeName, DiskKey: v.svm.VolumeName, ImageURL: v.version.DeliveredPath, SourceType: vmDiskImportSourceTypeRegistry}, nil
	}
	return config, nil
}
