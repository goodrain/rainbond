package conversion

import (
	"testing"

	corev1 "k8s.io/api/core/v1"
	"k8s.io/apimachinery/pkg/api/resource"
	kubevirtv1 "kubevirt.io/api/core/v1"
)

func TestResolveVMTargetArch(t *testing.T) {
	armAffinity := &corev1.Affinity{
		NodeAffinity: &corev1.NodeAffinity{
			RequiredDuringSchedulingIgnoredDuringExecution: &corev1.NodeSelector{
				NodeSelectorTerms: []corev1.NodeSelectorTerm{
					{
						MatchExpressions: []corev1.NodeSelectorRequirement{
							{
								Key:      "kubernetes.io/arch",
								Operator: corev1.NodeSelectorOpIn,
								Values:   []string{"arm64"},
							},
						},
					},
				},
			},
		},
	}

	if got := resolveVMTargetArch(nil, nil, armAffinity); got != "arm64" {
		t.Fatalf("expected arm64 from nodeAffinity, got %q", got)
	}
	if got := resolveVMTargetArch(nil, map[string]string{"kubernetes.io/arch": "aarch64"}, nil); got != "arm64" {
		t.Fatalf("expected arm64 from nodeSelector, got %q", got)
	}
	if got := resolveVMTargetArch(map[string]string{"vm_arch": "arm64"}, nil, nil); got != "arm64" {
		t.Fatalf("expected arm64 from extensionSet, got %q", got)
	}
	if got := resolveVMTargetArch(nil, nil, nil); got != "" {
		t.Fatalf("expected empty arch when unset, got %q", got)
	}
}

func TestApplyARM64VMDomainDefaults(t *testing.T) {
	guestMem := resource.MustParse("2Gi")
	maxGuestMem := resource.MustParse("64Gi")
	vmiSpec := kubevirtv1.VirtualMachineInstanceSpec{
		Domain: kubevirtv1.DomainSpec{
			CPU: &kubevirtv1.CPU{
				Sockets:    2,
				Cores:      1,
				Threads:    1,
				MaxSockets: 4,
			},
			Memory: &kubevirtv1.Memory{
				Guest:    &guestMem,
				MaxGuest: &maxGuestMem,
			},
			Machine: &kubevirtv1.Machine{Type: "q35"},
			Firmware: &kubevirtv1.Firmware{
				Bootloader: &kubevirtv1.Bootloader{
					BIOS: &kubevirtv1.BIOS{},
				},
			},
			Devices: kubevirtv1.Devices{
				Disks: []kubevirtv1.Disk{
					{
						Name: "disk",
						DiskDevice: kubevirtv1.DiskDevice{
							Disk: &kubevirtv1.DiskTarget{Bus: kubevirtv1.DiskBusSATA},
						},
					},
					{
						Name: "data-scsi",
						DiskDevice: kubevirtv1.DiskDevice{
							Disk: &kubevirtv1.DiskTarget{Bus: kubevirtv1.DiskBusSCSI},
						},
					},
					{
						Name: "vmimage",
						DiskDevice: kubevirtv1.DiskDevice{
							CDRom: &kubevirtv1.CDRomTarget{Bus: kubevirtv1.DiskBusSATA},
						},
					},
					{
						Name: "rainbond-env",
						DiskDevice: kubevirtv1.DiskDevice{
							CDRom: &kubevirtv1.CDRomTarget{Bus: kubevirtv1.DiskBusSATA},
						},
					},
				},
			},
		},
	}

	applyARM64VMDomainDefaults(&vmiSpec.Domain, &vmiSpec, "arm64")

	if vmiSpec.Architecture != "arm64" {
		t.Fatalf("expected Architecture=arm64, got %q", vmiSpec.Architecture)
	}
	if vmiSpec.Domain.CPU == nil || vmiSpec.Domain.CPU.MaxSockets != 0 || vmiSpec.Domain.CPU.Sockets != 2 {
		t.Fatalf("expected CPU.MaxSockets cleared while keeping Sockets=2, got %#v", vmiSpec.Domain.CPU)
	}
	if vmiSpec.Domain.Memory == nil || vmiSpec.Domain.Memory.MaxGuest != nil || vmiSpec.Domain.Memory.Guest == nil {
		t.Fatalf("expected Memory.MaxGuest cleared while keeping Guest, got %#v", vmiSpec.Domain.Memory)
	}
	if vmiSpec.Domain.Machine == nil || vmiSpec.Domain.Machine.Type != "virt" {
		t.Fatalf("expected Machine.Type=virt, got %#v", vmiSpec.Domain.Machine)
	}
	if vmiSpec.Domain.Firmware == nil || vmiSpec.Domain.Firmware.Bootloader == nil ||
		vmiSpec.Domain.Firmware.Bootloader.BIOS != nil || vmiSpec.Domain.Firmware.Bootloader.EFI == nil {
		t.Fatalf("expected EFI bootloader with BIOS=nil, got %#v", vmiSpec.Domain.Firmware)
	}
	if vmiSpec.Domain.Devices.Disks[0].DiskDevice.Disk.Bus != kubevirtv1.DiskBusVirtio {
		t.Fatalf("expected SATA disk rewritten to virtio, got %q", vmiSpec.Domain.Devices.Disks[0].DiskDevice.Disk.Bus)
	}
	if vmiSpec.Domain.Devices.Disks[1].DiskDevice.Disk.Bus != kubevirtv1.DiskBusSCSI {
		t.Fatalf("expected explicit SCSI disk preserved, got %q", vmiSpec.Domain.Devices.Disks[1].DiskDevice.Disk.Bus)
	}
	if vmiSpec.Domain.Devices.Disks[2].DiskDevice.CDRom.Bus != kubevirtv1.DiskBusSCSI {
		t.Fatalf("expected SATA cdrom rewritten to scsi, got %q", vmiSpec.Domain.Devices.Disks[2].DiskDevice.CDRom.Bus)
	}
	if vmiSpec.Domain.Devices.Disks[3].DiskDevice.CDRom.Bus != kubevirtv1.DiskBusSCSI {
		t.Fatalf("expected env cdrom rewritten to scsi, got %q", vmiSpec.Domain.Devices.Disks[3].DiskDevice.CDRom.Bus)
	}
}

func TestApplyARM64VMDomainDefaultsLeavesAMD64Unchanged(t *testing.T) {
	guestMem := resource.MustParse("2Gi")
	maxGuestMem := resource.MustParse("64Gi")
	vmiSpec := kubevirtv1.VirtualMachineInstanceSpec{
		Domain: kubevirtv1.DomainSpec{
			CPU: &kubevirtv1.CPU{
				Sockets:    2,
				Cores:      1,
				Threads:    1,
				MaxSockets: 4,
			},
			Memory: &kubevirtv1.Memory{
				Guest:    &guestMem,
				MaxGuest: &maxGuestMem,
			},
			Machine: &kubevirtv1.Machine{Type: "q35"},
			Devices: kubevirtv1.Devices{
				Disks: []kubevirtv1.Disk{
					{
						Name: "disk",
						DiskDevice: kubevirtv1.DiskDevice{
							Disk: &kubevirtv1.DiskTarget{Bus: kubevirtv1.DiskBusSATA},
						},
					},
				},
			},
		},
	}

	applyARM64VMDomainDefaults(&vmiSpec.Domain, &vmiSpec, "amd64")

	if vmiSpec.Architecture != "" {
		t.Fatalf("expected empty Architecture on amd64, got %q", vmiSpec.Architecture)
	}
	if vmiSpec.Domain.Machine.Type != "q35" {
		t.Fatalf("expected q35 preserved on amd64, got %q", vmiSpec.Domain.Machine.Type)
	}
	if vmiSpec.Domain.CPU == nil || vmiSpec.Domain.CPU.MaxSockets != 4 {
		t.Fatalf("expected CPU.MaxSockets preserved on amd64, got %#v", vmiSpec.Domain.CPU)
	}
	if vmiSpec.Domain.Memory == nil || vmiSpec.Domain.Memory.MaxGuest == nil {
		t.Fatalf("expected Memory.MaxGuest preserved on amd64, got %#v", vmiSpec.Domain.Memory)
	}
	if vmiSpec.Domain.Devices.Disks[0].DiskDevice.Disk.Bus != kubevirtv1.DiskBusSATA {
		t.Fatalf("expected SATA preserved on amd64, got %q", vmiSpec.Domain.Devices.Disks[0].DiskDevice.Disk.Bus)
	}
}
