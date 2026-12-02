package handler

import (
	"strings"

	kv "kubevirt.io/api/core/v1"
)

// resolveVMInstallerMediaSelected observes the native template's next-start
// selection only. It does not claim a running guest or mounted installation
// media, and a missing/failed VM read cannot become a known false value.
func resolveVMInstallerMediaSelected(vm *kv.VirtualMachine, readFailed bool) *bool {
	if readFailed || vm == nil || vm.Spec.Template == nil {
		return nil
	}
	selected := false
	for _, disk := range vm.Spec.Template.Spec.Domain.Devices.Disks {
		if disk.Name != "vmimage" || disk.CDRom == nil {
			continue
		}
		for _, volume := range vm.Spec.Template.Spec.Volumes {
			if volume.Name == disk.Name && volume.ContainerDisk != nil && strings.TrimSpace(volume.ContainerDisk.Image) != "" {
				selected = true
			}
		}
	}
	return &selected
}
