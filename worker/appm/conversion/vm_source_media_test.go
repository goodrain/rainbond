package conversion

import (
	"encoding/json"
	"errors"
	"reflect"
	"strings"
	"testing"

	"github.com/goodrain/rainbond/db/model"
	"github.com/goodrain/rainbond/pkg/vmrestore"
	typesv1 "github.com/goodrain/rainbond/worker/appm/types/v1"
	"github.com/goodrain/rainbond/worker/appm/volume"
)

func sourceMediaVersion(as *typesv1.AppService) *model.VersionInfo {
	as.DeployVersion = "v1"
	as.VMStorageView = &vmrestore.BindingView{Volumes: []vmrestore.ResolvedVolume{{VolumeID: 11, DiskKey: "disk", Role: "root", Attached: true, Provisioning: "not_provisioned", CanonicalName: "manual11"}}}
	return &model.VersionInfo{Model: model.Model{ID: 1}, ServiceID: as.ServiceID, BuildVersion: "v1", EventID: "build-event", Kind: "build_from_vm", FinalStatus: "success", DeliveredType: "image", DeliveredPath: "goodrain.me/team:vm", ImageName: "team:vm", VMSourceMedia: "iso"}
}

// capability_id: rainbond.vm-runtime.trusted-source-media
func TestDetectedISOUnderIMGCreatesInstallerAndIndependentBlankRoot(t *testing.T) {
	as := newVMAppServiceForImportValidationTest()
	version := sourceMediaVersion(as)
	as.ExtensionSet = map[string]string{"vm_boot_source_format": "img", "vm_disk_layout": `[{"disk_key":"disk","disk_role":"root","device_type":"disk","source_kind":"volume","order_index":0,"boot":true}]`}
	before := as.ExtensionSet
	if err := applyEffectiveVMSourceMedia(as, version); err != nil {
		t.Fatal(err)
	}
	if before["vm_boot_source_format"] != "img" || as.ExtensionSet["vm_boot_source_format"] != "iso" {
		t.Fatal("declared provenance was mutated or effective media missing")
	}
	manager := vmImportConversionManager{
		volumeDao: vmImportVolumeDao{volumes: []*model.TenantServiceVolume{{Model: model.Model{ID: 11}, ServiceID: as.ServiceID, VolumeName: "disk", VolumePath: "/disk", VolumeType: "nfs-storage", AccessMode: "RWX", VolumeCapacity: 1}}},
		mountDao:  vmImportMountDao{}, attributeDao: vmImportAttributeDao{attribute: &model.ComponentK8sAttributes{AttributeValue: `{"disk":{"image_url":"docker://goodrain.me/team:vm","source_type":"registry","format":"img"}}`}},
	}
	define, err := createVolumes(as, version, nil, nil, manager)
	if err != nil {
		t.Fatal(err)
	}
	templates := define.GetVMDataVolumeTemplates()
	if len(templates) != 1 || templates[0].Spec.Source.Blank == nil || templates[0].Spec.Source.Registry != nil {
		t.Fatal("ISO was scheduled as a CDI root import")
	}
	boot := resolveVMBootPath(as.ExtensionSet, templates)
	vols, templates, _ := prepareVMImageBootVolumes(boot, version.DeliveredPath, define.GetVMVolume(), templates)
	disks := appendISOInstallerDisk(define.GetVMDisk(), nil)
	disks, err = applyVMDiskLayout(as.ExtensionSet, disks, define.GetVMDiskMeta(), boot)
	if err != nil {
		t.Fatal(err)
	}
	vols, err = applyVMBootVolumeLayout(as.ExtensionSet, vols, boot)
	if err != nil {
		t.Fatal(err)
	}
	if boot != vmBootPathISOInstaller || len(disks) != 2 || len(vols) != 2 || len(templates) != 1 || disks[0].CDRom == nil || disks[0].CDRom.ReadOnly == nil || !*disks[0].CDRom.ReadOnly || disks[0].BootOrder == nil || *disks[0].BootOrder != 1 {
		t.Fatalf("bad ISO/blank-root render: boot=%s disks=%#v vols=%#v", boot, disks, vols)
	}
}

// capability_id: rainbond.vm-runtime.trusted-source-media
func TestDetectedMediaDoesNotReinsertEjectedInstallerOrReplaceMappedDisks(t *testing.T) {
	for _, restored := range []bool{false, true} {
		as := newVMAppServiceForImportValidationTest()
		version := sourceMediaVersion(as)
		as.ExtensionSet = map[string]string{"vm_boot_source_format": "img", "vm_disk_layout": `[{"disk_key":"disk","disk_role":"root","device_type":"disk","source_kind":"volume"}]`}
		as.VMStorageView = &vmrestore.BindingView{Volumes: []vmrestore.ResolvedVolume{{VolumeID: 11, DiskKey: "disk", Role: "root", Mapped: true, Attached: true, Provisioning: "bound", CanonicalName: "manual11", ActivePVC: &vmrestore.ObjectRef{Kind: "PersistentVolumeClaim", Name: "installed-root", UID: "same-pvc"}}}}
		if restored {
			as.VMRestoredRuntime = &vmrestore.RuntimeSelection{}
		}
		layout := as.ExtensionSet["vm_disk_layout"]
		if err := applyEffectiveVMSourceMedia(as, version); err != nil {
			t.Fatal(err)
		}
		if as.ExtensionSet["vm_disk_layout"] != layout {
			t.Fatal("ejected installer was reinserted")
		}
		row := &model.TenantServiceVolume{Model: model.Model{ID: 11}, ServiceID: as.ServiceID, VolumeName: "disk", VolumePath: "/disk", VolumeType: "nfs-storage"}
		define := &volume.Define{}
		if err := volume.NewVolumeManager(as, row, nil, version, nil, nil, nil, false).CreateVolume(define); err != nil {
			t.Fatal(err)
		}
		if len(define.GetVMDataVolumeTemplates()) != 0 || len(define.GetVMVolume()) != 1 || define.GetVMVolume()[0].PersistentVolumeClaim == nil || define.GetVMVolume()[0].PersistentVolumeClaim.ClaimName != "installed-root" {
			t.Fatal("existing bound root was recreated")
		}
	}
}

// capability_id: rainbond.vm-runtime.trusted-source-media
func TestTrustedMediaRejectsWrongVersionAndConflictingInitialLayout(t *testing.T) {
	for _, condition := range []string{"foreign", "failed", "artifact", "conflicting layout", "pending binding"} {
		t.Run(condition, func(t *testing.T) {
			as := newVMAppServiceForImportValidationTest()
			version := sourceMediaVersion(as)
			as.ExtensionSet = map[string]string{"vm_boot_source_format": "img", "vm_disk_layout": `[{"disk_key":"disk","disk_role":"root","source_kind":"volume","device_type":"disk"}]`}
			switch condition {
			case "foreign":
				version.ServiceID = "foreign"
			case "failed":
				version.FinalStatus = "failure"
			case "artifact":
				version.ImageName = "other:vm"
			case "conflicting layout":
				as.ExtensionSet["vm_disk_layout"] = `[{"disk_key":"disk","disk_role":"root","source_kind":"container_disk","device_type":"disk"}]`
			case "pending binding":
				as.VMStorageView = &vmrestore.BindingView{Volumes: []vmrestore.ResolvedVolume{{DiskKey: "disk", Role: "root", Mapped: true, Provisioning: "pending"}}}
			}
			before, _ := json.Marshal(as.ExtensionSet)
			err := applyEffectiveVMSourceMedia(as, version)
			after, _ := json.Marshal(as.ExtensionSet)
			if err == nil || !reflect.DeepEqual(before, after) {
				t.Fatalf("err=%v mutated=%v", err, string(after))
			}
		})
	}
	// Legacy media leaves declaration untouched.
	as := newVMAppServiceForImportValidationTest()
	version := sourceMediaVersion(as)
	version.VMSourceMedia = ""
	as.ExtensionSet = map[string]string{"vm_boot_source_format": "img"}
	if err := applyEffectiveVMSourceMedia(as, version); err != nil || !strings.Contains(as.ExtensionSet["vm_boot_source_format"], "img") {
		t.Fatal(err)
	}
}

// capability_id: rainbond.vm-runtime.trusted-source-media
func TestDetectedISOPreservesDataImportsAndRejectsAnotherRootArtifact(t *testing.T) {
	for _, condition := range []string{"data unchanged", "different artifact", "wrong root path"} {
		conflict := condition != "data unchanged"
		as := newVMAppServiceForImportValidationTest()
		version := sourceMediaVersion(as)
		as.ExtensionSet = map[string]string{"vm_boot_source_format": "iso"}
		root := "docker://goodrain.me/team:vm"
		if condition == "different artifact" {
			root = "docker://goodrain.me/another:root"
		}
		rootPath := "/disk"
		if condition == "wrong root path" {
			rootPath = "/disk-other"
		}
		manager := vmImportConversionManager{
			volumeDao: vmImportVolumeDao{volumes: []*model.TenantServiceVolume{
				{Model: model.Model{ID: 11}, ServiceID: as.ServiceID, VolumeName: "disk", VolumePath: rootPath, VolumeType: "nfs-storage", AccessMode: "RWX", VolumeCapacity: 1},
				{Model: model.Model{ID: 12}, ServiceID: as.ServiceID, VolumeName: "data", VolumePath: "/disk-data", VolumeType: "nfs-storage", AccessMode: "RWX", VolumeCapacity: 1},
			}},
			mountDao: vmImportMountDao{}, attributeDao: vmImportAttributeDao{attribute: &model.ComponentK8sAttributes{AttributeValue: `{"disk":{"image_url":"` + root + `","source_type":"registry","format":"img"},"data":{"image_url":"docker://registry.invalid/data:v1","source_type":"registry","format":"qcow2"}}`}},
		}
		define, err := createVolumes(as, version, nil, nil, manager)
		if conflict {
			if err == nil || !errors.Is(err, volume.ErrInvalidVMRegistryImport) || len(as.GetClaims()) != 0 {
				t.Fatal("conflicting root artifact was changed instead of rejected")
			}
			continue
		}
		if err != nil {
			t.Fatal(err)
		}
		templates := define.GetVMDataVolumeTemplates()
		if len(templates) != 2 || templates[0].Spec.Source.Blank == nil || templates[1].Spec.Source.Registry == nil || *templates[1].Spec.Source.Registry.URL != "docker://registry.invalid/data:v1" {
			t.Fatal("data import was replaced")
		}
	}
}

// capability_id: rainbond.vm-runtime.trusted-source-media
func TestVerifiedISOContainerDiskKeepsExactArtifactRegistry(t *testing.T) {
	for _, image := range []string{"goodrain.me/team:vm", "registry.invalid/another/installer:v1", "registry.invalid/another/installer@sha256:" + strings.Repeat("a", 64)} {
		as := newVMAppServiceForImportValidationTest()
		version := sourceMediaVersion(as)
		version.ImageName = image
		version.DeliveredPath = image
		if err := applyEffectiveVMSourceMedia(as, version); err != nil {
			t.Fatal(err)
		}
		volumes, _, _ := prepareVMImageBootVolumes(vmBootPathISOInstaller, vmVersionImage(version), nil, nil)
		if len(volumes) != 1 || volumes[0].ContainerDisk == nil || volumes[0].ContainerDisk.Image != image {
			t.Fatal("ISO artifact registry was rewritten")
		}
	}
}

// capability_id: rainbond.vm-runtime.trusted-source-media
func TestVerifiedISOCannotReclassifyUnmappedExistingRoot(t *testing.T) {
	for _, condition := range []string{"existing pvc", "existing dv", "missing view"} {
		t.Run(condition, func(t *testing.T) {
			as := newVMAppServiceForImportValidationTest()
			version := sourceMediaVersion(as)
			as.ExtensionSet = map[string]string{"vm_boot_source_format": "img"}
			root := vmrestore.ResolvedVolume{DiskKey: "disk", Role: "root", Attached: true, Provisioning: "not_provisioned"}
			if condition == "existing pvc" {
				root.ActivePVC = &vmrestore.ObjectRef{Name: "manual11", UID: "existing-root"}
				root.Provisioning = "bound"
			}
			if condition == "existing dv" {
				root.ActiveDV = &vmrestore.ObjectRef{Name: "manual11", UID: "existing-import"}
				root.Provisioning = "pending"
			}
			as.VMStorageView = &vmrestore.BindingView{Volumes: []vmrestore.ResolvedVolume{root}}
			if condition == "missing view" {
				as.VMStorageView = nil
			}
			if err := applyEffectiveVMSourceMedia(as, version); !errors.Is(err, vmrestore.ErrConflict) {
				t.Fatalf("unproven empty root accepted: %v", err)
			}
			if as.ExtensionSet["vm_boot_source_format"] != "img" {
				t.Fatal("conflict changed runtime declaration")
			}
		})
	}
}
