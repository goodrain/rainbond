package conversion

import (
	"strings"
	"testing"

	"github.com/goodrain/rainbond/worker/appm/volume"
	kv "kubevirt.io/api/core/v1"
)

// capability_id: rainbond.vm-delivery.boot-hardware
func TestCapturedDiskPreservesBootBusWithoutLoginCredentials(t *testing.T) {
	for _, bus := range []kv.DiskBus{kv.DiskBusVirtio, kv.DiskBusSATA, kv.DiskBusSCSI} {
		t.Run(string(bus), func(t *testing.T) {
			cfg, err := buildVMRuntimeConfig(map[string]string{
				vmOSNameKey: "Ubuntu 24.04", vmBootSourceFormatKey: "raw.gz",
				vmDiskLayoutKey: `[{"disk_key":"disk","disk_role":"root","device_type":"disk","bus":"` + string(bus) + `","captured_system_disk":true}]`,
			}, nil, nil, nil)
			if err != nil {
				t.Fatal(err)
			}
			if cfg.RootDiskBus != bus {
				t.Fatalf("captured boot bus %q became %q after login data was removed", bus, cfg.RootDiskBus)
			}
			original := []kv.Disk{{Name: "root", DiskDevice: kv.DiskDevice{Disk: &kv.DiskTarget{Bus: kv.DiskBusSATA}}}}
			meta := map[string]volume.VMDiskMeta{"disk": {DiskKey: "disk", DiskName: "root", DeviceType: "disk"}}
			result := applyVMLoginRootDiskBus(original, meta, vmBootPathImportedRootDisk, cfg.RootDiskBus)
			if result[0].Disk.Bus != bus {
				t.Fatalf("rendered bus = %q, want captured %q", result[0].Disk.Bus, bus)
			}
			if original[0].Disk.Bus != kv.DiskBusSATA {
				t.Fatal("source disk definition was mutated")
			}
		})
	}
}

// capability_id: rainbond.vm-delivery.boot-hardware
func TestCapturedLinuxDiskGetsNewInstanceBootstrapWithoutLogin(t *testing.T) {
	cfg, err := buildVMRuntimeConfig(map[string]string{
		vmOSNameKey: "Ubuntu 24.04", vmBootSourceFormatKey: "raw.gz",
		vmDiskLayoutKey: `[{"disk_key":"disk","disk_role":"root","device_type":"disk","bus":"virtio","captured_system_disk":true}]`,
	}, nil, nil, nil)
	if err != nil {
		t.Fatal(err)
	}
	if len(cfg.Volumes) != 1 || cfg.Volumes[0].CloudInitNoCloud == nil {
		t.Fatal("captured Linux disk must receive fresh instance metadata to regenerate old MAC matching")
	}
	if cfg.Volumes[0].Name != vmGuestSyncVolume {
		t.Fatal("unexpected bootstrap volume")
	}
	if len(cfg.Disks) != 1 || cfg.Disks[0].Disk == nil || cfg.Disks[0].Disk.Bus != kv.DiskBusVirtio {
		t.Fatal("bootstrap disk must use the imported root disk controller")
	}
	userData := cfg.Volumes[0].CloudInitNoCloud.UserData
	if !strings.HasPrefix(userData, "#cloud-config\n") || strings.Contains(userData, "ssh_authorized_keys") || strings.Contains(userData, "passwd") {
		t.Fatal("clone initialization must not inject login credentials")
	}
	for _, tc := range []struct{ name, os, layout string }{
		{"Windows", "Windows Server 2022", `[{"disk_role":"root","bus":"virtio","captured_system_disk":true}]`},
		{"unknown OS", "", `[{"disk_role":"root","bus":"virtio","captured_system_disk":true}]`},
		{"ordinary Linux image", "Ubuntu 24.04", `[{"disk_role":"root","bus":"virtio"}]`},
		{"data disk", "Ubuntu 24.04", `[{"disk_role":"data","bus":"virtio","captured_system_disk":true}]`},
	} {
		t.Run(tc.name, func(t *testing.T) {
			other, err := buildVMRuntimeConfig(map[string]string{vmOSNameKey: tc.os, vmDiskLayoutKey: tc.layout}, nil, nil, nil)
			if err != nil {
				t.Fatal(err)
			}
			if len(other.Volumes) != 0 {
				t.Fatal("clone initialization escaped the captured Linux root disk scope")
			}
		})
	}
}

// capability_id: rainbond.vm-delivery.boot-hardware
func TestCapturedBootBusRejectsUnknownController(t *testing.T) {
	for _, layout := range []string{
		`[{"disk_key":"disk","disk_role":"root","bus":"unsupported"}]`,
		`[{"disk_key":"disk","disk_role":"root","captured_system_disk":true}]`,
	} {
		_, err := buildVMRuntimeConfig(map[string]string{vmDiskLayoutKey: layout}, nil, nil, nil)
		if err == nil {
			t.Fatal("missing or unknown captured disk bus must not silently fall back to SATA")
		}
	}
}

// capability_id: rainbond.vm-delivery.boot-hardware
func TestCapturedBootMetadataIsScopedAndRejectsAmbiguousRoots(t *testing.T) {
	for _, raw := range []string{
		"[",
		`[{"disk_role":"root","bus":"virtio","captured_system_disk":true},{"disk_role":"root","bus":"sata"}]`,
		`[{"disk_role":"root","device_type":"cdrom","bus":"sata","captured_system_disk":true}]`,
	} {
		if _, err := buildVMRuntimeConfig(map[string]string{vmDiskLayoutKey: raw}, nil, nil, nil); err == nil {
			t.Fatal("invalid or ambiguous captured root metadata must fail")
		}
	}
	for _, tc := range []struct {
		name, os, layout string
		bus              kv.DiskBus
	}{
		{"Windows captured root", "Windows 11", `[{"disk_role":"root","bus":"scsi","captured_system_disk":true}]`, kv.DiskBusSCSI},
		{"ordinary Linux root", "Ubuntu 24.04", `[{"disk_role":"root","bus":"virtio"}]`, kv.DiskBusSATA},
		{"captured Linux data disk", "Ubuntu 24.04", `[{"disk_role":"data","bus":"virtio","captured_system_disk":true}]`, kv.DiskBusSATA},
	} {
		t.Run(tc.name, func(t *testing.T) {
			cfg, err := buildVMRuntimeConfig(map[string]string{vmOSNameKey: tc.os, vmDiskLayoutKey: tc.layout}, nil, nil, nil)
			if err != nil {
				t.Fatal(err)
			}
			if cfg.RootDiskBus != tc.bus {
				t.Fatalf("bus = %q, want %q", cfg.RootDiskBus, tc.bus)
			}
			if len(cfg.Volumes) != 0 {
				t.Fatal("clone initialization escaped the captured Linux root scope")
			}
		})
	}
}
