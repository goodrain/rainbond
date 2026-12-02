package handler

import (
	"context"
	"encoding/json"
	"errors"
	"testing"

	apimodel "github.com/goodrain/rainbond/api/model"
	"github.com/goodrain/rainbond/api/util/bcode"
	dbmodel "github.com/goodrain/rainbond/db/model"
	"github.com/goodrain/rainbond/pkg/vmrestore"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/apimachinery/pkg/apis/meta/v1/unstructured"
	"k8s.io/apimachinery/pkg/runtime"
	"k8s.io/apimachinery/pkg/runtime/schema"
	kv "kubevirt.io/api/core/v1"
)

// capability_id: rainbond.vm-runtime.trusted-source-media
func TestOrdinaryPowerPreservesDetectedISOAndManualInstallerRemoval(t *testing.T) {
	for _, attached := range []bool{true, false} {
		t.Run(map[bool]string{true: "installer attached", false: "installer removed"}[attached], func(t *testing.T) {
			a, store, resolver, scope, dyn := restoredPowerFixture(t)
			ctx := context.Background()
			vmGVR := schema.GroupVersionResource{Group: "kubevirt.io", Version: "v1", Resource: "virtualmachines"}
			vmiGVR := schema.GroupVersionResource{Group: "kubevirt.io", Version: "v1", Resource: "virtualmachineinstances"}
			database := a.getDBManager().DB()
			if err := database.AutoMigrate(&dbmodel.VersionInfo{}).Error; err != nil {
				t.Fatal(err)
			}
			if err := database.Create(&dbmodel.VersionInfo{ServiceID: scope.ServiceID, BuildVersion: "detected-iso", EventID: "build-iso", Kind: "build_from_vm", VMSourceMedia: "iso", FinalStatus: "success", DeliveredType: "image", DeliveredPath: "registry.invalid/installer:v1", ImageName: "registry.invalid/installer:v1"}).Error; err != nil {
				t.Fatal(err)
			}
			object, err := dyn.Resource(vmGVR).Namespace(scope.Namespace).Get(ctx, "vm", metav1.GetOptions{})
			if err != nil {
				t.Fatal(err)
			}
			var vm kv.VirtualMachine
			if err := runtime.DefaultUnstructuredConverter.FromUnstructured(object.Object, &vm); err != nil {
				t.Fatal(err)
			}
			if attached {
				readOnly := true
				vm.Spec.Template.Spec.Volumes = append(vm.Spec.Template.Spec.Volumes, kv.Volume{Name: "vmimage", VolumeSource: kv.VolumeSource{ContainerDisk: &kv.ContainerDiskSource{Image: "registry.invalid/installer:v1"}}})
				vm.Spec.Template.Spec.Domain.Devices.Disks = append(vm.Spec.Template.Spec.Domain.Devices.Disks, kv.Disk{Name: "vmimage", DiskDevice: kv.DiskDevice{CDRom: &kv.CDRomTarget{Bus: kv.DiskBusSATA, ReadOnly: &readOnly}}})
			}
			object, err = vmrestore.EncodeRuntimeVM(&vm)
			if err != nil {
				t.Fatal(err)
			}
			if _, err := dyn.Resource(vmGVR).Namespace(scope.Namespace).Update(ctx, object, metav1.UpdateOptions{}); err != nil {
				t.Fatal(err)
			}
			before := protectedInstallerAndRoot(vm)
			vmUID := vm.UID
			for index, action := range []string{"start", "stop", "start"} {
				eventID := []string{"media-start-1", "media-stop", "media-start-2"}[index]
				if err := database.Create(&dbmodel.ServiceEvent{EventID: eventID, TenantID: scope.TenantID, ServiceID: scope.ServiceID, Status: "checking", FinalStatus: "running"}).Error; err != nil {
					t.Fatal(err)
				}
				operationCtx := newVMOperationEventContext(eventID)
				if action == "start" {
					err = a.StartOrCreateVM(operationCtx, &apimodel.StartStopStruct{TenantID: scope.TenantID, ServiceID: scope.ServiceID, EventID: eventID, TaskType: "start"}, "")
				} else {
					err = a.StopVM(operationCtx, scope.ServiceID)
				}
				var pending *bcode.Code
				if !errors.As(err, &pending) || pending.Status != 202 {
					t.Fatalf("power %s: %v", action, err)
				}
				object, err = dyn.Resource(vmGVR).Namespace(scope.Namespace).Get(ctx, "vm", metav1.GetOptions{})
				if err != nil {
					t.Fatal(err)
				}
				if err := runtime.DefaultUnstructuredConverter.FromUnstructured(object.Object, &vm); err != nil {
					t.Fatal(err)
				}
				after := protectedInstallerAndRoot(vm)
				if vm.UID != vmUID || before != after {
					t.Fatal("power operation regenerated root or installation media")
				}
				if action == "start" {
					instance := &kv.VirtualMachineInstance{TypeMeta: metav1.TypeMeta{Kind: "VirtualMachineInstance", APIVersion: "kubevirt.io/v1"}, ObjectMeta: metav1.ObjectMeta{Name: vm.Name, Namespace: scope.Namespace, UID: "running-media-instance", OwnerReferences: []metav1.OwnerReference{{Kind: "VirtualMachine", Name: vm.Name, UID: vm.UID}}}, Spec: *vm.Spec.Template.Spec.DeepCopy(), Status: kv.VirtualMachineInstanceStatus{Phase: kv.Running}}
					raw, _ := json.Marshal(instance)
					unstructuredInstance := &unstructured.Unstructured{}
					if err := unstructuredInstance.UnmarshalJSON(raw); err != nil {
						t.Fatal(err)
					}
					if _, err := dyn.Resource(vmiGVR).Namespace(scope.Namespace).Create(ctx, unstructuredInstance, metav1.CreateOptions{}); err != nil {
						t.Fatal(err)
					}
				} else if err := dyn.Resource(vmiGVR).Namespace(scope.Namespace).Delete(ctx, "vm", metav1.DeleteOptions{}); err != nil {
					t.Fatal(err)
				}
				if err := store.ObserveOrdinaryVMCompletion(ctx, resolver, dyn, scope); err != nil {
					t.Fatal(err)
				}
			}
		})
	}
}

// The restore fixture legitimately projects CPU/cloud-init on first start.
// Compare the protected existing PVC and selected installer, not those fields.
func protectedInstallerAndRoot(vm kv.VirtualMachine) string {
	type source struct {
		Root      *kv.PersistentVolumeClaimVolumeSource
		Installer *kv.ContainerDiskSource
		Disk      *kv.Disk
		Templates []kv.DataVolumeTemplateSpec
	}
	selected := source{Templates: vm.Spec.DataVolumeTemplates}
	for _, volume := range vm.Spec.Template.Spec.Volumes {
		if volume.Name == "manual7" {
			selected.Root = volume.PersistentVolumeClaim
		}
		if volume.Name == "vmimage" {
			selected.Installer = volume.ContainerDisk
		}
	}
	for i := range vm.Spec.Template.Spec.Domain.Devices.Disks {
		if vm.Spec.Template.Spec.Domain.Devices.Disks[i].Name == "vmimage" {
			selected.Disk = &vm.Spec.Template.Spec.Domain.Devices.Disks[i]
		}
	}
	raw, _ := json.Marshal(selected)
	return string(raw)
}
