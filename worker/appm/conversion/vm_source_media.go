package conversion

import (
	"encoding/json"
	"fmt"

	"github.com/goodrain/rainbond/builder"

	"github.com/goodrain/rainbond/db/model"
	"github.com/goodrain/rainbond/pkg/vmrestore"
	v1 "github.com/goodrain/rainbond/worker/appm/types/v1"
	"github.com/goodrain/rainbond/worker/appm/volume"
)

// applyEffectiveVMSourceMedia runs before volume construction, so automatic
// deployment consumes the builder result without waiting for Console polling.
// It projects an in-memory view; declarations and existing disk bindings remain
// unchanged. Ordinary power operations keep the native VM, including ejection.
func applyEffectiveVMSourceMedia(as *v1.AppService, version *model.VersionInfo) error {
	if as.GetVirtualMachine() == nil {
		return nil
	}
	media, err := volume.VMSourceMedia(version, as.ServiceID, as.DeployVersion)
	if err != nil || media == "" {
		return err
	}
	if as.RestoreRender || as.VMRestoredRuntime != nil {
		return nil
	}
	bound := false
	rootSeen := false
	if media == "iso" && as.VMStorageView == nil {
		return vmrestore.ErrConflict
	}
	if as.VMStorageView != nil {
		for _, disk := range as.VMStorageView.Volumes {
			if disk.Role != "root" && disk.DiskKey != vmDiskRootKey {
				continue
			}
			if rootSeen {
				return vmrestore.ErrConflict
			}
			rootSeen = true
			if !disk.Mapped {
				if media == "iso" && (disk.ActivePVC != nil || disk.ActiveDV != nil || disk.Provisioning != "not_provisioned") {
					return vmrestore.ErrConflict
				}
				continue
			}
			if !disk.Attached || disk.ActivePVC == nil || disk.Provisioning != "bound" {
				return vmrestore.ErrConflict
			}
			bound = true
		}
	}
	if media == "iso" && !rootSeen {
		return vmrestore.ErrConflict
	}
	extensions := make(map[string]string, len(as.ExtensionSet))
	for key, value := range as.ExtensionSet {
		extensions[key] = value
	}
	if media == "iso" {
		extensions[vmBootSourceFormatKey] = "iso"
		layout, err := buildVMDiskLayout(extensions)
		if err != nil {
			return err
		}
		// Only correct the initial disk declaration. A bound root or a deliberate
		// ISO layout without installation media must never have media reinserted.
		if !bound && vmBootSourceFormat(as.ExtensionSet) != "iso" && len(layout) > 0 && !shouldIncludeInstallerDisk(layout, vmBootPathISOInstaller) {
			if len(layout) != 1 || layout[0].DiskRole != vmDiskRoleRoot || layout[0].SourceKind != "volume" || layout[0].DeviceType != vmDiskDeviceDisk {
				return fmt.Errorf("verified ISO conflicts with the initial root disk layout")
			}
			layout[0].OrderIndex = 1
			layout = append([]vmDiskLayoutItem{{DiskKey: vmDiskInstallerKey, DiskRole: vmDiskRoleInstaller, SourceKind: vmDiskSourceInstaller, DeviceType: vmDiskDeviceCDRom, OrderIndex: 0, Boot: true}}, layout...)
			raw, err := json.Marshal(layout)
			if err != nil {
				return err
			}
			extensions[vmDiskLayoutKey] = string(raw)
		}
	} else if vmBootSourceUsesCDRom(extensions) {
		// "disk" is a media class, not a claim about the container disk format.
		extensions[vmBootSourceFormatKey] = "disk"
	}
	as.ExtensionSet = extensions
	return nil
}

// The trusted media result and delivered path were checked before volumes were
// created. In particular, an existing ISO may belong to an external registry.
func vmVersionImage(version *model.VersionInfo) string {
	if version.VMSourceMedia != "" {
		return version.DeliveredPath
	}
	return fmt.Sprintf("%v/%v", builder.REGISTRYDOMAIN, version.ImageName)
}
