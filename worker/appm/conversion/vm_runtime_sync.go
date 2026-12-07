package conversion

import (
	"reflect"

	configs "github.com/goodrain/rainbond/config/configs"
	"github.com/goodrain/rainbond/db"
	"github.com/goodrain/rainbond/pkg/vmrestore"
	v1 "github.com/goodrain/rainbond/worker/appm/types/v1"
	kv "kubevirt.io/api/core/v1"
)

// RenderVMForRuntimeSync renders configuration for one already observed VM.
// It reuses observed storage; normal new data disks use existing provisioning.
// Initial, upgrade and restore renderers do not enter this path.
func RenderVMForRuntimeSync(manager db.Manager, serviceID string, current *kv.VirtualMachine) (*v1.AppService, error) {
	as, err := InitCacheAppService(manager, serviceID, "")
	if err != nil {
		return nil, err
	}
	vm := as.GetVirtualMachine()
	if current == nil || current.Spec.Template == nil || current.UID == "" || vm == nil || current.Namespace != as.GetNamespace() || current.Name != vm.Name || current.Labels["service_id"] != serviceID {
		return nil, vmrestore.ErrConflict
	}
	as.RestoreRender = true
	as.VMRuntimeSource = current.DeepCopy()
	as.SharedStorageClass = configs.Default().WorkerConfig.SharedStorageClass
	if err := TenantServiceConfigGroup(as, manager); err != nil {
		return nil, err
	}
	if err := tenantServiceVersion(as, manager, false); err != nil {
		return nil, err
	}
	desired := as.GetVirtualMachine()
	generatedTemplates := desired.Spec.DataVolumeTemplates
	desired.Spec.DataVolumeTemplates = current.DeepCopy().Spec.DataVolumeTemplates
	existingTemplates := map[string]bool{}
	for _, template := range desired.Spec.DataVolumeTemplates {
		existingTemplates[template.Name] = true
	}
	for _, template := range generatedTemplates {
		if !existingTemplates[template.Name] {
			desired.Spec.DataVolumeTemplates = append(desired.Spec.DataVolumeTemplates, template)
		}
	}
	// Keep all pre-existing sources except the managed installer, whose presence
	// is controlled by the explicit disk layout. Preserve other startup CDs too.
	for _, old := range current.Spec.Template.Spec.Volumes {
		managed := old.Name == "vmimage"
		persistent := old.DataVolume != nil || old.PersistentVolumeClaim != nil
		startup := old.Name == vmEnvVolumeName || old.CloudInitNoCloud != nil || old.CloudInitConfigDrive != nil || old.Sysprep != nil
		preserve := persistent || startup || old.ContainerDisk != nil
		found := false
		for i := range desired.Spec.Template.Spec.Volumes {
			if desired.Spec.Template.Spec.Volumes[i].Name == old.Name {
				if preserve {
					desired.Spec.Template.Spec.Volumes[i] = *old.DeepCopy()
				}
				found = true
				break
			}
		}
		if !found && persistent {
			return nil, vmrestore.ErrConflict
		}
		if !found && startup {
			desired.Spec.Template.Spec.Volumes = append(desired.Spec.Template.Spec.Volumes, *old.DeepCopy())
		}
		if preserve && (found || startup) {
			for _, disk := range current.Spec.Template.Spec.Domain.Devices.Disks {
				if disk.Name != old.Name {
					continue
				}
				present := false
				for i := range desired.Spec.Template.Spec.Domain.Devices.Disks {
					if desired.Spec.Template.Spec.Domain.Devices.Disks[i].Name == disk.Name {
						order := desired.Spec.Template.Spec.Domain.Devices.Disks[i].BootOrder
						desired.Spec.Template.Spec.Domain.Devices.Disks[i] = *disk.DeepCopy()
						if managed || old.DataVolume != nil || old.PersistentVolumeClaim != nil {
							desired.Spec.Template.Spec.Domain.Devices.Disks[i].BootOrder = order
						}
						present = true
						break
					}
				}
				if !present && startup {
					desired.Spec.Template.Spec.Domain.Devices.Disks = append(desired.Spec.Template.Spec.Domain.Devices.Disks, *disk.DeepCopy())
				}
			}
		}
	}
	// Runtime configuration must not change existing persistent volume identities.
	for _, old := range current.Spec.Template.Spec.Volumes {
		if old.DataVolume == nil && old.PersistentVolumeClaim == nil {
			continue
		}
		matched := false
		for _, next := range desired.Spec.Template.Spec.Volumes {
			if old.Name == next.Name {
				matched = reflect.DeepEqual(old, next)
			}
		}
		if !matched {
			return nil, vmrestore.ErrConflict
		}
	}
	return as, nil
}

func runtimeSyncBootPath(as *v1.AppService) vmBootPath {
	if vmBootSourceUsesCDRom(as.ExtensionSet) {
		return vmBootPathISOInstaller
	}
	for _, disk := range as.VMRuntimeSource.Spec.Template.Spec.Domain.Devices.Disks {
		if isVMInstallerDisk(disk) {
			return vmBootPathISOInstaller
		}
	}
	return vmBootPathImportedRootDisk
}
