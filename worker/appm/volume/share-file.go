// RAINBOND, Application Management Platform
// Copyright (C) 2014-2017 Goodrain Co., Ltd.

// This program is free software: you can redistribute it and/or modify
// it under the terms of the GNU General Public License as published by
// the Free Software Foundation, either version 3 of the License, or
// (at your option) any later version. For any non-GPL usage of Rainbond,
// one or multiple Commercial Licenses authorized by Goodrain Co., Ltd.
// must be obtained first.

// This program is distributed in the hope that it will be useful,
// but WITHOUT ANY WARRANTY; without even the implied warranty of
// MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE. See the
// GNU General Public License for more details.

// You should have received a copy of the GNU General Public License
// along with this program. If not, see <http://www.gnu.org/licenses/>.

package volume

import (
	"fmt"
	"os"
	"path"
	"strings"

	dbmodel "github.com/goodrain/rainbond/db/model"
	"github.com/goodrain/rainbond/pkg/vmrestore"
	"github.com/sirupsen/logrus"
	corev1 "k8s.io/api/core/v1"
	kubevirtv1 "kubevirt.io/api/core/v1"
)

// ShareFileVolume nfs volume struct
type ShareFileVolume struct {
	Base
}

func (v *ShareFileVolume) vmStorageClassName() string {
	if v.svm == nil {
		return "local-path"
	}
	if v.svm.VolumeType == "" || v.svm.VolumeType == dbmodel.VMVolumeType.String() {
		return "local-path"
	}
	if v.svm.VolumeType == dbmodel.ShareFileVolumeType.String() && v.as.SharedStorageClass != "" {
		return v.as.SharedStorageClass
	}
	return v.svm.VolumeType
}

// CreateVolume share file volume create volume
func (v *ShareFileVolume) CreateVolume(define *Define) error {
	volumeMountName := fmt.Sprintf("manual%d", v.svm.ID)
	volumeMountPath := v.svm.VolumePath
	volumeReadOnly := v.svm.IsReadOnly

	var vm *corev1.VolumeMount
	if v.as.GetStatefulSet() != nil {
		statefulset := v.as.GetStatefulSet()

		labels := v.as.GetCommonLabels(map[string]string{"volume_name": volumeMountName})
		annotations := map[string]string{"volume_name": v.svm.VolumeName}
		claim := newVolumeClaim(volumeMountName, volumeMountPath, v.svm.AccessMode, "local-path", v.svm.VolumeCapacity, labels, annotations)
		vm = &corev1.VolumeMount{
			Name:      volumeMountName,
			MountPath: volumeMountPath,
			ReadOnly:  volumeReadOnly,
		}
		v.as.SetClaim(claim)
		statefulset.Spec.VolumeClaimTemplates = append(statefulset.Spec.VolumeClaimTemplates, *claim)
		vo := corev1.Volume{Name: volumeMountName}
		vo.PersistentVolumeClaim = &corev1.PersistentVolumeClaimVolumeSource{ClaimName: claim.GetName(), ReadOnly: volumeReadOnly}
		define.volumes = append(define.volumes, vo)
		v.generateVolumeSubPath(define, vm)
		define.volumeMounts = append(define.volumeMounts, *vm)
	} else if v.as.GetVirtualMachine() != nil {
		if v.as.VMRuntimeSource != nil {
			if reused, err := v.reuseRuntimeVMVolume(define); reused || err != nil {
				return err
			}
		}
		if v.as.VMStorageView != nil {
			for _, resolved := range v.as.VMStorageView.Volumes {
				if resolved.VolumeID != v.svm.ID || !resolved.Mapped {
					continue
				}
				if !resolved.Attached {
					return nil
				}
				if resolved.ActivePVC == nil || resolved.Provisioning != "bound" {
					return vmrestore.ErrConflict
				}
				define.vmVolume = append(define.vmVolume, kubevirtv1.Volume{Name: resolved.CanonicalName, VolumeSource: kubevirtv1.VolumeSource{PersistentVolumeClaim: &kubevirtv1.PersistentVolumeClaimVolumeSource{PersistentVolumeClaimVolumeSource: corev1.PersistentVolumeClaimVolumeSource{ClaimName: resolved.ActivePVC.Name, ReadOnly: resolved.ReadOnly}}}})
				order := uint(len(define.vmDisk) + 1)
				define.vmDisk = append(define.vmDisk, kubevirtv1.Disk{Name: resolved.CanonicalName, BootOrder: &order, DiskDevice: BuildVMDiskDevice(volumeMountPath)})
				define.SetVMDiskMeta(VMDiskMeta{DiskName: resolved.CanonicalName, DiskKey: resolved.DiskKey, DeviceType: VMVolumeDeviceType(volumeMountPath), SourceKind: "volume", VolumePath: volumeMountPath, VolumeName: resolved.DiskKey})
				return nil
			}
		}
		importConfigs := map[string]vmDiskImportConfig{}
		if v.dbmanager != nil {
			var err error
			importConfigs, err = loadVMDiskImportConfigs(v.as.ServiceID, v.dbmanager)
			if err != nil {
				return err
			}
		}
		labels := v.as.GetCommonLabels(map[string]string{
			"volume_name": volumeMountName,
			"stateless":   "",
		})
		annotations := map[string]string{"volume_name": v.svm.VolumeName}
		storageClassName := v.vmStorageClassName()
		claim := newVolumeClaim(
			volumeMountName,
			path.Join(volumeMountPath, volumeMountName),
			v.svm.AccessMode,
			storageClassName,
			v.svm.VolumeCapacity,
			labels,
			annotations)
		var importConfig *vmDiskImportConfig
		if cfg, ok := importConfigs[v.svm.VolumeName]; ok {
			logrus.Infof(
				"vm import config prepared: service_id=%s service_alias=%s claim=%s volume_name=%s image_url=%s",
				v.as.ServiceID,
				v.as.ServiceAlias,
				claim.Name,
				v.svm.VolumeName,
				cfg.ImageURL,
			)
			importConfig = &cfg
		}
		var err error
		importConfig, err = v.effectiveRootImport(importConfig)
		if err != nil {
			return err
		}
		vo, dvTemplate, manualClaim, err := buildVMVolumeSource(claim, labels, annotations, volumeMountPath, importConfig)
		if err != nil {
			return fmt.Errorf("build VM volume source for volume %q: %w", v.svm.VolumeName, err)
		}
		v.as.SetClaim(claim)
		if dvTemplate != nil {
			define.vmDVTemplate = append(define.vmDVTemplate, *dvTemplate)
		}
		if manualClaim {
			v.as.SetClaimManually(claim)
		}
		deviceType := vmVolumeDeviceType(volumeMountPath)
		dd := BuildVMDiskDevice(volumeMountPath)
		bootOrder := uint(len(define.vmDisk) + 1)
		dk := kubevirtv1.Disk{
			BootOrder:  &bootOrder,
			DiskDevice: dd,
			Name:       volumeMountName,
		}
		define.vmDisk = append(define.vmDisk, dk)
		define.vmVolume = append(define.vmVolume, vo)
		if deviceType == "" {
			deviceType = "disk"
		}
		define.SetVMDiskMeta(VMDiskMeta{
			DiskName:   dk.Name,
			DiskKey:    v.svm.VolumeName,
			DeviceType: deviceType,
			SourceKind: "volume",
			VolumePath: volumeMountPath,
			VolumeName: v.svm.VolumeName,
		})
		logrus.Infof(
			"vm volume appended: service_id=%s service_alias=%s source_volume=%s claim=%s mount_path=%s import=%t manual_claim=%t disk_name=%s boot_order=%d device=disk:%t,lun:%t,cdrom:%t current_vm_disks=%d current_vm_volumes=%d",
			v.as.ServiceID,
			v.as.ServiceAlias,
			v.svm.VolumeName,
			claim.Name,
			volumeMountPath,
			importConfig != nil,
			manualClaim,
			dk.Name,
			bootOrder,
			dk.DiskDevice.Disk != nil,
			dk.DiskDevice.LUN != nil,
			dk.DiskDevice.CDRom != nil,
			len(define.vmDisk),
			len(define.vmVolume),
		)
	} else {
		for _, m := range define.volumeMounts {
			if m.MountPath == volumeMountPath { // TODO move to prepare
				logrus.Warningf("found the same mount path: %s, skip it", volumeMountPath)
				return nil
			}
		}

		labels := v.as.GetCommonLabels(map[string]string{
			"volume_name": volumeMountName,
			"stateless":   "",
		})
		annotations := map[string]string{"volume_name": v.svm.VolumeName}
		claim := newVolumeClaim(volumeMountName, volumeMountPath, v.svm.AccessMode, "local-path", v.svm.VolumeCapacity, labels, annotations)
		vm = &corev1.VolumeMount{
			Name:      volumeMountName,
			MountPath: volumeMountPath,
			ReadOnly:  volumeReadOnly,
		}
		v.as.SetClaim(claim)
		v.as.SetClaimManually(claim)
		vo := corev1.Volume{Name: volumeMountName}
		vo.PersistentVolumeClaim = &corev1.PersistentVolumeClaimVolumeSource{ClaimName: claim.GetName(), ReadOnly: volumeReadOnly}
		define.volumes = append(define.volumes, vo)
		v.generateVolumeSubPath(define, vm)
		define.volumeMounts = append(define.volumeMounts, *vm)
	}

	return nil
}

// CreateDependVolume create depend volume
func (v *ShareFileVolume) CreateDependVolume(define *Define) error {
	volumeMountName := fmt.Sprintf("mnt%d", v.smr.ID)
	volumeMountPath := v.smr.VolumePath
	for _, m := range define.volumeMounts {
		if m.MountPath == volumeMountPath {
			logrus.Warningf("found the same mount path: %s, skip it", volumeMountPath)
			return nil
		}
	}

	vo := corev1.Volume{Name: volumeMountName}
	claimName := fmt.Sprintf("manual%d", v.svm.ID)
	vo.PersistentVolumeClaim = &corev1.PersistentVolumeClaimVolumeSource{ClaimName: claimName, ReadOnly: false}
	define.volumes = append(define.volumes, vo)
	vm := &corev1.VolumeMount{
		Name:      volumeMountName,
		MountPath: volumeMountPath,
		ReadOnly:  false,
	}
	v.generateVolumeSubPath(define, vm)
	define.volumeMounts = append(define.volumeMounts, *vm)
	return nil
}

func (v *ShareFileVolume) generateVolumeSubPath(define *Define, vm *corev1.VolumeMount) *corev1.VolumeMount {
	if os.Getenv("ENABLE_SUBPATH") != "true" {
		return vm
	}
	var existClaimName string
	var needDeleteClaim []corev1.PersistentVolumeClaim
	for _, claim := range v.as.GetClaims() {
		if existClaimName != "" && *claim.Spec.StorageClassName == "local-path" {
			v.as.DeleteClaim(claim)
			if v.as.GetStatefulSet() == nil {
				v.as.DeleteClaimManually(claim)
			}
			needDeleteClaim = append(needDeleteClaim, *claim)
			continue
		}
		if *claim.Spec.StorageClassName == "local-path" {
			existClaimName = claim.GetName()
		}
	}
	if v.as.GetStatefulSet() != nil {
		for _, delClaim := range needDeleteClaim {
			newClaimTmpls := v.deleteClaim(v.as.GetStatefulSet().Spec.VolumeClaimTemplates, delClaim)
			v.as.GetStatefulSet().Spec.VolumeClaimTemplates = newClaimTmpls
			newVolumes := v.deleteVolume(define.volumes, delClaim)
			define.volumes = newVolumes
		}
		vm.Name = existClaimName
		subPathExpr := path.Join(strings.TrimPrefix(v.svm.HostPath, "/grdata/"), "$(POD_NAME)")
		vm.SubPathExpr = subPathExpr
		return vm
	}

	for _, delClaim := range needDeleteClaim {
		newVolumes := v.deleteVolume(define.volumes, delClaim)
		define.volumes = newVolumes
	}
	vm.Name = existClaimName
	vm.SubPath = strings.TrimPrefix(v.svm.HostPath, "/grdata/")
	return vm
}

func (v *ShareFileVolume) deleteClaim(claims []corev1.PersistentVolumeClaim, delClaim corev1.PersistentVolumeClaim) []corev1.PersistentVolumeClaim {
	newClaims := claims
	for i, claim := range claims {
		if claim.GetName() == delClaim.GetName() {
			newClaims = append(newClaims[0:i], newClaims[i+1:]...)
		}
	}
	return newClaims
}

func (v *ShareFileVolume) deleteVolume(claims []corev1.Volume, delClaim corev1.PersistentVolumeClaim) []corev1.Volume {
	newClaims := claims
	for i, claim := range claims {
		if claim.Name == delClaim.GetName() {
			newClaims = append(newClaims[0:i], newClaims[i+1:]...)
		}
	}
	return newClaims
}
