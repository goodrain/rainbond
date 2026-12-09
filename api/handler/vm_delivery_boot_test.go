package handler

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"testing"

	corev1 "k8s.io/api/core/v1"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/apimachinery/pkg/apis/meta/v1/unstructured"
	"k8s.io/apimachinery/pkg/runtime"
	kv "kubevirt.io/api/core/v1"
)

// capability_id: rainbond.vm-delivery.boot-hardware
func TestVMDeliveryFreezesSourceDiskBusWithArtifact(t *testing.T) {
	c, f, name := deliveryCaptureFixture(t)
	ctx := context.Background()
	vm, err := f.dynamic.Resource(deliveryVMGVR).Namespace(f.scope.Namespace).Get(ctx, "source", metav1.GetOptions{})
	if err != nil {
		t.Fatal(err)
	}
	disks, _, err := unstructured.NestedSlice(vm.Object, "spec", "template", "spec", "domain", "devices", "disks")
	if err != nil {
		t.Fatal(err)
	}
	disks[0].(map[string]interface{})["disk"].(map[string]interface{})["bus"] = "virtio"
	if err = unstructured.SetNestedSlice(vm.Object, disks, "spec", "template", "spec", "domain", "devices", "disks"); err != nil {
		t.Fatal(err)
	}
	if _, err = f.dynamic.Resource(deliveryVMGVR).Namespace(f.scope.Namespace).Update(ctx, vm, metav1.UpdateOptions{}); err != nil {
		t.Fatal(err)
	}
	if _, err = c.prepare(ctx, name); err != nil {
		t.Fatal(err)
	}
	// Source configuration may later change; the captured artifact must retain its own bus.
	disks[0].(map[string]interface{})["disk"].(map[string]interface{})["bus"] = "sata"
	if err = unstructured.SetNestedSlice(vm.Object, disks, "spec", "template", "spec", "domain", "devices", "disks"); err != nil {
		t.Fatal(err)
	}
	if _, err = f.dynamic.Resource(deliveryVMGVR).Namespace(f.scope.Namespace).Update(ctx, vm, metav1.UpdateOptions{}); err != nil {
		t.Fatal(err)
	}
	status, err := c.status(ctx, name)
	if err != nil {
		t.Fatal(err)
	}
	raw, err := json.Marshal(status)
	if err != nil {
		t.Fatal(err)
	}
	var fields map[string]interface{}
	if err = json.Unmarshal(raw, &fields); err != nil {
		t.Fatal(err)
	}
	if fields["disk_bus"] != "virtio" {
		t.Fatalf("captured disk bus missing or taken from changed VM: %s", raw)
	}
}

// capability_id: rainbond.vm-delivery.boot-hardware
func TestVMDeliveryCapturePreservesSupportedControllersAndRejectsUnknownHardware(t *testing.T) {
	for _, dataVolume := range []bool{false, true} {
		for _, bus := range []string{"virtio", "sata", "scsi", "", "unsupported"} {
			t.Run(bus+fmt.Sprint(dataVolume), func(t *testing.T) {
				c, f, name := deliveryCaptureFixture(t)
				ctx := context.Background()
				object, err := f.dynamic.Resource(deliveryVMGVR).Namespace(f.scope.Namespace).Get(ctx, "source", metav1.GetOptions{})
				if err != nil {
					t.Fatal(err)
				}
				var vm kv.VirtualMachine
				if err := runtime.DefaultUnstructuredConverter.FromUnstructured(object.Object, &vm); err != nil {
					t.Fatal(err)
				}
				vm.Spec.Template.Spec.Domain.Devices.Disks[0].Disk.Bus = kv.DiskBus(bus)
				if dataVolume {
					vm.Spec.Template.Spec.Volumes[0].PersistentVolumeClaim = nil
					vm.Spec.Template.Spec.Volumes[0].DataVolume = &kv.DataVolumeSource{Name: "active-a"}
				}
				vm.Spec.Template.Spec.Volumes = append([]kv.Volume{
					{Name: "seed", VolumeSource: kv.VolumeSource{ConfigMap: &kv.ConfigMapVolumeSource{LocalObjectReference: corev1.LocalObjectReference{Name: "seed"}}}},
					{Name: "readonly", VolumeSource: kv.VolumeSource{PersistentVolumeClaim: &kv.PersistentVolumeClaimVolumeSource{PersistentVolumeClaimVolumeSource: corev1.PersistentVolumeClaimVolumeSource{ClaimName: "active-a", ReadOnly: true}}}},
				}, vm.Spec.Template.Spec.Volumes...)
				vm.Spec.Template.Spec.Domain.Devices.Disks = append([]kv.Disk{
					{Name: "seed", DiskDevice: kv.DiskDevice{CDRom: &kv.CDRomTarget{Bus: kv.DiskBusSATA}}},
					{Name: "readonly", DiskDevice: kv.DiskDevice{Disk: &kv.DiskTarget{Bus: kv.DiskBusSCSI}}},
				}, vm.Spec.Template.Spec.Domain.Devices.Disks...)
				object.Object, err = runtime.DefaultUnstructuredConverter.ToUnstructured(&vm)
				if err != nil {
					t.Fatal(err)
				}
				if _, err = f.dynamic.Resource(deliveryVMGVR).Namespace(f.scope.Namespace).Update(ctx, object, metav1.UpdateOptions{}); err != nil {
					t.Fatal(err)
				}
				status, err := c.prepare(ctx, name)
				if bus == "" || bus == "unsupported" {
					if !errors.Is(err, ErrVMDeliveryDiskBus) {
						t.Fatalf("unsupported controller must block capture: %v", err)
					}
					if _, err := c.release(ctx, name); err != nil {
						t.Fatal("failed capture could not release admission", err)
					}
					return
				}
				if err != nil {
					t.Fatal(err)
				}
				if status.DiskBus != bus {
					t.Fatalf("controller = %q, want %q", status.DiskBus, bus)
				}
			})
		}
	}
}
