package volume

import (
	"fmt"

	"github.com/goodrain/rainbond/pkg/vmrestore"
)

func (v *ShareFileVolume) reuseRuntimeVMVolume(define *Define) (bool, error) {
	current := v.as.VMRuntimeSource
	name := fmt.Sprintf("manual%d", v.svm.ID)
	for _, source := range current.Spec.Template.Spec.Volumes {
		if source.Name != name {
			continue
		}
		if source.DataVolume == nil && source.PersistentVolumeClaim == nil {
			return true, vmrestore.ErrConflict
		}
		for _, disk := range current.Spec.Template.Spec.Domain.Devices.Disks {
			if disk.Name != name {
				continue
			}
			define.vmVolume = append(define.vmVolume, *source.DeepCopy())
			define.vmDisk = append(define.vmDisk, *disk.DeepCopy())
			define.SetVMDiskMeta(VMDiskMeta{DiskName: name, DiskKey: v.svm.VolumeName, DeviceType: VMVolumeDeviceType(v.svm.VolumePath), SourceKind: "volume", VolumePath: v.svm.VolumePath, VolumeName: v.svm.VolumeName})
			return true, nil
		}
		return true, vmrestore.ErrConflict
	}
	if v.svm.VolumeName != "disk" {
		return false, nil
	}
	return true, vmrestore.ErrConflict
}
