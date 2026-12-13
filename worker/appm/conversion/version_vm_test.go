package conversion

import (
	"strings"
	"testing"

	"github.com/goodrain/rainbond/worker/appm/volume"
	corev1 "k8s.io/api/core/v1"
	"k8s.io/apimachinery/pkg/api/resource"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/apimachinery/pkg/apis/meta/v1/unstructured"
	kubevirtv1 "kubevirt.io/api/core/v1"
	cdiv1 "kubevirt.io/containerized-data-importer-api/pkg/apis/core/v1beta1"
)

func TestSelectVMProbesReturnsReadinessBeforeLiveness(t *testing.T) {
	readiness, liveness := selectVMProbes(func(mode string) *kubevirtv1.Probe {
		return &kubevirtv1.Probe{
			InitialDelaySeconds: map[string]int32{
				"readiness": 11,
				"liveness":  22,
			}[mode],
		}
	})

	if readiness == nil || readiness.InitialDelaySeconds != 11 {
		t.Fatalf("expected readiness probe to come from readiness mode, got %#v", readiness)
	}
	if liveness == nil || liveness.InitialDelaySeconds != 22 {
		t.Fatalf("expected liveness probe to come from liveness mode, got %#v", liveness)
	}
}

func TestDecodeVMProbeYAMLParsesProbePayload(t *testing.T) {
	probe, err := decodeVMProbeYAML([]byte("initialDelaySeconds: 7\nperiodSeconds: 3\n"))
	if err != nil {
		t.Fatalf("expected no error, got %v", err)
	}
	if probe == nil {
		t.Fatal("expected probe to be decoded")
	}
	if probe.InitialDelaySeconds != 7 || probe.PeriodSeconds != 3 {
		t.Fatalf("unexpected decoded probe: %#v", probe)
	}
}

func TestVMRuntimeAttributeNamesIncludesBootMode(t *testing.T) {
	names := vmRuntimeAttributeNames()
	found := map[string]bool{
		"vm_boot_mode":          false,
		"vm_boot_source_format": false,
	}
	for _, name := range names {
		if _, ok := found[name]; ok {
			found[name] = true
		}
	}
	for name, ok := range found {
		if !ok {
			t.Fatalf("expected %s in runtime attribute names, got %#v", name, names)
		}
	}
}

func TestResolveVMFixedPodIPAnnotationUsesFixedIPAttribute(t *testing.T) {
	annotation, ok := resolveVMFixedPodIPAnnotation(map[string]string{
		"vm_fixed_ip_enabled": "true",
		"vm_fixed_ip":         "10.42.247.130",
	})

	if !ok {
		t.Fatal("expected fixed pod ip annotation to be resolved")
	}
	if annotation != "[\"10.42.247.130\"]" {
		t.Fatalf("unexpected annotation value %q", annotation)
	}
}

func TestResolveVMFixedPodIPAnnotationStripsCIDR(t *testing.T) {
	annotation, ok := resolveVMFixedPodIPAnnotation(map[string]string{
		"vm_fixed_ip_enabled": "true",
		"vm_fixed_ip":         "10.42.247.130/32",
	})

	if !ok {
		t.Fatal("expected fixed pod ip annotation to be resolved")
	}
	if annotation != "[\"10.42.247.130\"]" {
		t.Fatalf("unexpected annotation value %q", annotation)
	}
}

func TestResolveVMFixedPodIPAnnotationRequiresEnabledFlag(t *testing.T) {
	if annotation, ok := resolveVMFixedPodIPAnnotation(map[string]string{
		"vm_fixed_ip": "10.42.247.130",
	}); ok {
		t.Fatalf("did not expect annotation when fixed IP is disabled, got %q", annotation)
	}
}

func TestApplyVMBootModeSetsUEFIFirmware(t *testing.T) {
	domain := &kubevirtv1.DomainSpec{}

	applyVMBootMode(domain, map[string]string{"vm_boot_mode": "uefi"})

	if domain.Firmware == nil || domain.Firmware.Bootloader == nil || domain.Firmware.Bootloader.EFI == nil {
		t.Fatalf("expected EFI firmware to be configured, got %#v", domain.Firmware)
	}
	if domain.Firmware.Bootloader.BIOS != nil {
		t.Fatalf("did not expect BIOS bootloader when boot mode is uefi, got %#v", domain.Firmware.Bootloader)
	}
}

func TestApplyVMBootModeSetsBIOSFirmware(t *testing.T) {
	domain := &kubevirtv1.DomainSpec{}

	applyVMBootMode(domain, map[string]string{"vm_boot_mode": "bios"})

	if domain.Firmware == nil || domain.Firmware.Bootloader == nil || domain.Firmware.Bootloader.BIOS == nil {
		t.Fatalf("expected BIOS firmware to be configured, got %#v", domain.Firmware)
	}
	if domain.Firmware.Bootloader.EFI != nil {
		t.Fatalf("did not expect EFI bootloader when boot mode is bios, got %#v", domain.Firmware.Bootloader)
	}
}

func TestApplyVMBootModeForPathSkipsUnsetModeForISOInstaller(t *testing.T) {
	domain := &kubevirtv1.DomainSpec{}

	applyVMBootModeForPath(domain, map[string]string{}, vmBootPathISOInstaller)

	if domain.Firmware != nil {
		t.Fatalf("did not expect installer path without explicit boot mode to force firmware bootloader, got %#v", domain.Firmware)
	}
}

func TestApplyVMBootModeForPathHonorsExplicitModesForISOInstaller(t *testing.T) {
	uefiDomain := &kubevirtv1.DomainSpec{}
	applyVMBootModeForPath(uefiDomain, map[string]string{"vm_boot_mode": "uefi"}, vmBootPathISOInstaller)
	if uefiDomain.Firmware == nil || uefiDomain.Firmware.Bootloader == nil || uefiDomain.Firmware.Bootloader.EFI == nil {
		t.Fatalf("expected explicit uefi boot mode on iso installer to configure EFI firmware, got %#v", uefiDomain.Firmware)
	}

	biosDomain := &kubevirtv1.DomainSpec{}
	applyVMBootModeForPath(biosDomain, map[string]string{"vm_boot_mode": "bios"}, vmBootPathISOInstaller)
	if biosDomain.Firmware == nil || biosDomain.Firmware.Bootloader == nil || biosDomain.Firmware.Bootloader.BIOS == nil {
		t.Fatalf("expected explicit bios boot mode on iso installer to configure BIOS firmware, got %#v", biosDomain.Firmware)
	}
}

func TestApplyVMBootModeForPathKeepsUEFIForRootDiskPath(t *testing.T) {
	domain := &kubevirtv1.DomainSpec{}

	applyVMBootModeForPath(domain, map[string]string{"vm_boot_mode": "uefi"}, vmBootPathVMImageRootDisk)

	if domain.Firmware == nil || domain.Firmware.Bootloader == nil || domain.Firmware.Bootloader.EFI == nil {
		t.Fatalf("expected root disk path to keep EFI firmware, got %#v", domain.Firmware)
	}
}

func TestVMImageDiskDeviceUsesCDRomForISO(t *testing.T) {
	device := vmImageDiskDevice(map[string]string{"vm_boot_source_format": "iso"})

	if device.CDRom == nil {
		t.Fatalf("expected vmimage to be attached as cdrom, got %#v", device)
	}
	if device.Disk != nil {
		t.Fatalf("did not expect disk target for iso boot media, got %#v", device)
	}
}

func TestVMImageDiskDeviceUsesDiskForQCOW2(t *testing.T) {
	device := vmImageDiskDevice(map[string]string{"vm_boot_source_format": "qcow2"})

	if device.Disk == nil {
		t.Fatalf("expected vmimage to be attached as disk, got %#v", device)
	}
	if device.CDRom != nil {
		t.Fatalf("did not expect cdrom target for qcow2 boot media, got %#v", device)
	}
}

// capability_id: rainbond.vm-runtime.password-hash-bootstrap
func TestVMLoginBootstrapUsesVirtioForRootAndBootstrapDisksOnly(t *testing.T) {
	key := generatedVMTestAuthorizedKey(t)
	hash := generatedVMTestSHA512CryptHash(t)
	tests := []struct {
		name              string
		attrs             map[string]string
		bootPath          vmBootPath
		rootBus           kubevirtv1.DiskBus
		guestSyncDiskType string
		guestSyncDiskBus  kubevirtv1.DiskBus
	}{
		{
			name: "no bootstrap keeps sata disks",
			attrs: map[string]string{
				vmOSNameKey:           "Ubuntu 24.04",
				vmBootSourceFormatKey: "qcow2",
			},
			bootPath:          vmBootPathImportedRootDisk,
			rootBus:           kubevirtv1.DiskBusSATA,
			guestSyncDiskType: vmDiskDeviceCDRom,
			guestSyncDiskBus:  kubevirtv1.DiskBusSATA,
		},
		{
			name: "validated ssh key uses virtio for root and cloud-init only",
			attrs: map[string]string{
				vmOSNameKey:           "Ubuntu 24.04",
				vmBootSourceFormatKey: "qcow2",
				vmSSHUsernameKey:      "ubuntu",
				vmSSHPublicKeyKey:     key,
			},
			bootPath:          vmBootPathImportedRootDisk,
			rootBus:           kubevirtv1.DiskBusVirtio,
			guestSyncDiskType: vmDiskDeviceDisk,
			guestSyncDiskBus:  kubevirtv1.DiskBusVirtio,
		},
		{
			name: "validated password uses virtio for root and cloud-init only",
			attrs: map[string]string{
				vmOSNameKey:            "Ubuntu 24.04",
				vmBootSourceFormatKey:  "qcow2",
				vmSSHUsernameKey:       "ubuntu",
				vmLoginPasswordHashKey: hash,
			},
			bootPath:          vmBootPathImportedRootDisk,
			rootBus:           kubevirtv1.DiskBusVirtio,
			guestSyncDiskType: vmDiskDeviceDisk,
			guestSyncDiskBus:  kubevirtv1.DiskBusVirtio,
		},
		{
			name: "windows without bootstrap keeps sata",
			attrs: map[string]string{
				vmOSNameKey:           "Windows Server 2025",
				vmBootSourceFormatKey: "qcow2",
			},
			bootPath: vmBootPathImportedRootDisk,
			rootBus:  kubevirtv1.DiskBusSATA,
		},
		{
			name: "iso installer leaves root and media sata",
			attrs: map[string]string{
				vmOSNameKey:           "Ubuntu 24.04",
				vmBootSourceFormatKey: "iso",
			},
			bootPath:          vmBootPathISOInstaller,
			rootBus:           kubevirtv1.DiskBusSATA,
			guestSyncDiskType: vmDiskDeviceCDRom,
			guestSyncDiskBus:  kubevirtv1.DiskBusSATA,
		},
	}

	for _, tt := range tests {
		t.Run(tt.name, func(t *testing.T) {
			cfg, err := buildVMRuntimeConfig(tt.attrs, []corev1.EnvVar{{Name: "DEMO_HOST", Value: "demo-service"}}, nil,
				[]volume.VMGuestFile{{VolumeLabel: "RBDTEST", SourceFile: "settings.conf", TargetPath: "/etc/demo/settings.conf"}})
			if err != nil {
				t.Fatal("VM runtime config validation failed")
			}

			disks := []kubevirtv1.Disk{
				{
					Name: "manual247",
					DiskDevice: kubevirtv1.DiskDevice{
						Disk: &kubevirtv1.DiskTarget{Bus: kubevirtv1.DiskBusSATA},
					},
				},
				{
					Name: "manual248",
					DiskDevice: kubevirtv1.DiskDevice{
						Disk: &kubevirtv1.DiskTarget{Bus: kubevirtv1.DiskBusSATA},
					},
				},
				{
					Name: "unrelated-cdrom",
					DiskDevice: kubevirtv1.DiskDevice{
						CDRom: &kubevirtv1.CDRomTarget{Bus: kubevirtv1.DiskBusSATA},
					},
				},
			}
			diskMeta := map[string]volume.VMDiskMeta{
				"disk":   {DiskName: "manual247", DiskKey: "disk", DeviceType: "disk", VolumePath: "/disk"},
				"disk-1": {DiskName: "manual248", DiskKey: "disk-1", DeviceType: "disk", VolumePath: "/disk-1"},
			}

			got := applyVMLoginRootDiskBus(disks, diskMeta, tt.bootPath, cfg.RootDiskBus)
			if got[0].DiskDevice.Disk.Bus != tt.rootBus {
				t.Fatalf("root disk bus = %q, want %q", got[0].DiskDevice.Disk.Bus, tt.rootBus)
			}
			if got[1].DiskDevice.Disk.Bus != kubevirtv1.DiskBusSATA {
				t.Fatalf("data disk bus = %q, want SATA", got[1].DiskDevice.Disk.Bus)
			}
			if got[2].DiskDevice.CDRom.Bus != kubevirtv1.DiskBusSATA {
				t.Fatalf("unrelated CD-ROM bus = %q, want SATA", got[2].DiskDevice.CDRom.Bus)
			}
			var envDisk, guestSyncDisk *kubevirtv1.Disk
			for index := range cfg.Disks {
				switch cfg.Disks[index].Name {
				case "rainbond-env":
					envDisk = &cfg.Disks[index]
				case vmGuestSyncVolume:
					guestSyncDisk = &cfg.Disks[index]
				}
			}
			if envDisk == nil || envDisk.DiskDevice.CDRom == nil || envDisk.DiskDevice.CDRom.Bus != kubevirtv1.DiskBusSATA {
				t.Fatalf("expected rainbond-env to remain SATA CD-ROM, got %#v", envDisk)
			}
			if tt.guestSyncDiskType == "" {
				if guestSyncDisk != nil {
					t.Fatalf("did not expect guest-sync disk for this case, got %#v", guestSyncDisk)
				}
			} else if tt.guestSyncDiskType == vmDiskDeviceDisk {
				if guestSyncDisk == nil || guestSyncDisk.DiskDevice.Disk == nil || guestSyncDisk.DiskDevice.Disk.Bus != tt.guestSyncDiskBus {
					t.Fatalf("expected guest-sync disk bus %q, got %#v", tt.guestSyncDiskBus, guestSyncDisk)
				}
			} else if guestSyncDisk == nil || guestSyncDisk.DiskDevice.CDRom == nil || guestSyncDisk.DiskDevice.CDRom.Bus != tt.guestSyncDiskBus {
				t.Fatalf("expected guest-sync CD-ROM bus %q, got %#v", tt.guestSyncDiskBus, guestSyncDisk)
			}
		})
	}
}

func TestBuildStandardVMCPUUsesHotUpdateFriendlyTopologyForExplicitLinuxGuests(t *testing.T) {
	cpu := buildStandardVMCPU(4000, "Ubuntu 22.04.5 LTS")

	if cpu.Sockets != 4 || cpu.Cores != 1 || cpu.Threads != 1 {
		t.Fatalf("expected sockets=4 cores=1 threads=1, got %#v", cpu)
	}
	if cpu.MaxSockets != 8 {
		t.Fatalf("expected maxSockets=8, got %d", cpu.MaxSockets)
	}
}

func TestBuildStandardVMCPUUsesCoreTopologyByDefault(t *testing.T) {
	cpu := buildStandardVMCPU(4000, "")

	if cpu.Sockets != 1 || cpu.Cores != 4 || cpu.Threads != 1 {
		t.Fatalf("expected sockets=1 cores=4 threads=1 by default, got %#v", cpu)
	}
	if cpu.MaxSockets != 0 {
		t.Fatalf("expected default guest to skip maxSockets hotplug topology, got %d", cpu.MaxSockets)
	}
}

// capability_id: rainbond.worker.appm.vm-memory-hotplug-headroom
func TestBuildStandardVMMemorySetsGuestAndMaxGuest(t *testing.T) {
	memory := buildStandardVMMemory(8192)

	if memory.Guest == nil || memory.Guest.Cmp(resource.MustParse("8192Mi")) != 0 {
		t.Fatalf("expected guest 8Gi, got %#v", memory.Guest)
	}
	if memory.MaxGuest == nil || memory.MaxGuest.Cmp(resource.MustParse("65536Mi")) != 0 {
		t.Fatalf("expected maxGuest 64Gi, got %#v", memory.MaxGuest)
	}
}

// capability_id: rainbond.worker.appm.vm-memory-hotplug-headroom
func TestBuildStandardVMMemoryAlignsGuestMemoryToTwoMi(t *testing.T) {
	memory := buildStandardVMMemory(1025)

	if memory.Guest == nil || memory.Guest.Cmp(resource.MustParse("1026Mi")) != 0 {
		t.Fatalf("expected guest memory to align to 1026Mi, got %#v", memory.Guest)
	}
	if memory.MaxGuest == nil || memory.MaxGuest.Cmp(resource.MustParse("65536Mi")) != 0 {
		t.Fatalf("expected maxGuest memory to use 64Gi floor, got %#v", memory.MaxGuest)
	}
}

// capability_id: rainbond.worker.appm.vm-memory-hotplug-headroom
func TestBuildStandardVMMemoryUsesFourTimesGuestAboveFloor(t *testing.T) {
	memory := buildStandardVMMemory(32768)

	if memory.Guest == nil || memory.Guest.Cmp(resource.MustParse("32768Mi")) != 0 {
		t.Fatalf("expected guest 32Gi, got %#v", memory.Guest)
	}
	if memory.MaxGuest == nil || memory.MaxGuest.Cmp(resource.MustParse("131072Mi")) != 0 {
		t.Fatalf("expected maxGuest 128Gi, got %#v", memory.MaxGuest)
	}
}

// capability_id: rainbond.worker.appm.vm-boot-media-paths
func TestResolveVMBootPathUsesISOInstallerWhenRootDiskIsBlank(t *testing.T) {
	templates := []kubevirtv1.DataVolumeTemplateSpec{
		{
			ObjectMeta: metav1.ObjectMeta{
				Name:        "manual-root",
				Annotations: map[string]string{"volume_name": "disk"},
			},
			Spec: cdiv1.DataVolumeSpec{
				Source: &cdiv1.DataVolumeSource{
					Blank: &cdiv1.DataVolumeBlankImage{},
				},
			},
		},
	}

	if got := resolveVMBootPath(map[string]string{"vm_boot_source_format": "iso"}, templates); got != vmBootPathISOInstaller {
		t.Fatalf("expected iso installer boot path, got %q", got)
	}
}

func TestResolveVMBootPathRequiresImportedRootDiskForQCOW2(t *testing.T) {
	templates := []kubevirtv1.DataVolumeTemplateSpec{
		{
			ObjectMeta: metav1.ObjectMeta{
				Name:        "manual-root",
				Annotations: map[string]string{"volume_name": "disk"},
			},
			Spec: cdiv1.DataVolumeSpec{
				Source: &cdiv1.DataVolumeSource{
					Blank: &cdiv1.DataVolumeBlankImage{},
				},
			},
		},
	}

	if got := resolveVMBootPath(map[string]string{"vm_boot_source_format": "qcow2"}, templates); got != vmBootPathMissingRootImport {
		t.Fatalf("expected qcow2 boot path to require imported root disk, got %q", got)
	}
}

func TestResolveVMBootPathUsesImportedRootDiskWhenDataVolumeAlreadyImported(t *testing.T) {
	templates := []kubevirtv1.DataVolumeTemplateSpec{
		{
			ObjectMeta: metav1.ObjectMeta{
				Name:        "manual-root",
				Annotations: map[string]string{"volume_name": "disk"},
			},
			Spec: cdiv1.DataVolumeSpec{
				Source: &cdiv1.DataVolumeSource{
					HTTP: &cdiv1.DataVolumeSourceHTTP{URL: "https://download/root.qcow2"},
				},
			},
		},
	}

	if got := resolveVMBootPath(map[string]string{"vm_boot_source_format": "qcow2"}, templates); got != vmBootPathImportedRootDisk {
		t.Fatalf("expected imported root-disk boot path, got %q", got)
	}
}

func TestValidateVMBootPathRejectsMissingRootImport(t *testing.T) {
	err := validateVMBootPath(map[string]string{"vm_boot_source_format": "qcow2"}, vmBootPathMissingRootImport)
	if err == nil {
		t.Fatal("expected qcow2 boot path without imported root disk to be rejected")
	}
	if !strings.Contains(err.Error(), "missing imported root data volume") {
		t.Fatalf("expected missing root import error, got %v", err)
	}
}

func TestPrepareVMImageBootVolumesForISOInstallerKeepsBlankRootDiskAndPrependsVMImage(t *testing.T) {
	volumes := []kubevirtv1.Volume{
		{Name: "manual-root", VolumeSource: kubevirtv1.VolumeSource{DataVolume: &kubevirtv1.DataVolumeSource{Name: "manual-root"}}},
	}
	templates := []kubevirtv1.DataVolumeTemplateSpec{
		{
			ObjectMeta: metav1.ObjectMeta{
				Name:        "manual-root",
				Annotations: map[string]string{"volume_name": "disk"},
			},
			Spec: cdiv1.DataVolumeSpec{
				Source: &cdiv1.DataVolumeSource{
					Blank: &cdiv1.DataVolumeBlankImage{},
				},
			},
		},
	}

	preparedVolumes, preparedTemplates, rootBlankName := prepareVMImageBootVolumes(
		vmBootPathISOInstaller,
		"goodrain.me/default:test",
		volumes,
		templates,
	)

	if rootBlankName != "" {
		t.Fatalf("did not expect iso installer path to remove blank root disk, got %q", rootBlankName)
	}
	if len(preparedVolumes) != 2 || preparedVolumes[0].Name != "vmimage" || preparedVolumes[1].Name != "manual-root" {
		t.Fatalf("expected vmimage volume to be prepended without dropping root disk, got %#v", preparedVolumes)
	}
	if preparedVolumes[0].ContainerDisk == nil || preparedVolumes[0].ContainerDisk.Image != "goodrain.me/default:test" {
		t.Fatalf("expected vmimage containerDisk to use runtime image, got %#v", preparedVolumes[0])
	}
	if len(preparedTemplates) != 1 || preparedTemplates[0].Name != "manual-root" {
		t.Fatalf("expected iso installer path to keep blank root datavolume template, got %#v", preparedTemplates)
	}
}

func TestApplyVMBootVolumeLayoutDropsInstallerVolumeWhenDiskLayoutRemovesIt(t *testing.T) {
	volumes := []kubevirtv1.Volume{
		{
			Name: "vmimage",
			VolumeSource: kubevirtv1.VolumeSource{
				ContainerDisk: &kubevirtv1.ContainerDiskSource{
					Image: "goodrain.me/default:test",
				},
			},
		},
		{Name: "manual-root", VolumeSource: kubevirtv1.VolumeSource{DataVolume: &kubevirtv1.DataVolumeSource{Name: "manual-root"}}},
	}

	updated, err := applyVMBootVolumeLayout(map[string]string{
		"vm_disk_layout": `[{"disk_key":"disk","disk_role":"root","source_kind":"volume","order_index":0,"boot":true}]`,
	}, volumes, vmBootPathISOInstaller)
	if err != nil {
		t.Fatalf("expected no error, got %v", err)
	}
	if len(updated) != 1 {
		t.Fatalf("expected installer volume to be removed, got %#v", updated)
	}
	if updated[0].Name != "manual-root" || updated[0].DataVolume == nil {
		t.Fatalf("expected root data volume to remain, got %#v", updated[0])
	}
}

func TestPrepareVMImageBootVolumesForVMImageRootDiskDropsBlankRootDisk(t *testing.T) {
	volumes := []kubevirtv1.Volume{
		{Name: "manual-root", VolumeSource: kubevirtv1.VolumeSource{DataVolume: &kubevirtv1.DataVolumeSource{Name: "manual-root"}}},
		{Name: "data-1", VolumeSource: kubevirtv1.VolumeSource{DataVolume: &kubevirtv1.DataVolumeSource{Name: "data-1"}}},
	}
	templates := []kubevirtv1.DataVolumeTemplateSpec{
		{
			ObjectMeta: metav1.ObjectMeta{
				Name:        "manual-root",
				Annotations: map[string]string{"volume_name": "disk"},
			},
			Spec: cdiv1.DataVolumeSpec{
				Source: &cdiv1.DataVolumeSource{
					Blank: &cdiv1.DataVolumeBlankImage{},
				},
			},
		},
		{
			ObjectMeta: metav1.ObjectMeta{
				Name:        "data-1",
				Annotations: map[string]string{"volume_name": "data-1"},
			},
			Spec: cdiv1.DataVolumeSpec{
				Source: &cdiv1.DataVolumeSource{
					Blank: &cdiv1.DataVolumeBlankImage{},
				},
			},
		},
	}

	preparedVolumes, preparedTemplates, rootBlankName := prepareVMImageBootVolumes(
		vmBootPathVMImageRootDisk,
		"goodrain.me/default:test",
		volumes,
		templates,
	)

	if rootBlankName != "manual-root" {
		t.Fatalf("expected qcow2 path to drop root blank datavolume manual-root, got %q", rootBlankName)
	}
	if len(preparedVolumes) != 2 || preparedVolumes[0].Name != "vmimage" || preparedVolumes[1].Name != "data-1" {
		t.Fatalf("expected qcow2 path to prepend vmimage and drop blank root disk volume, got %#v", preparedVolumes)
	}
	if len(preparedTemplates) != 1 || preparedTemplates[0].Name != "data-1" {
		t.Fatalf("expected qcow2 path to drop blank root datavolume template, got %#v", preparedTemplates)
	}
}

func TestAttachISOInstallerDiskPromotesInstallerAheadOfBlankRootDisk(t *testing.T) {
	rootBoot := uint(1)
	disks := []kubevirtv1.Disk{
		{
			Name:      "manual-root",
			BootOrder: &rootBoot,
			DiskDevice: kubevirtv1.DiskDevice{
				Disk: &kubevirtv1.DiskTarget{Bus: kubevirtv1.DiskBusSATA},
			},
		},
	}

	updated := appendISOInstallerDisk(disks, nil)

	if len(updated) != 2 {
		t.Fatalf("expected installer media and root disk, got %#v", updated)
	}
	if updated[0].Name != "vmimage" || updated[0].DiskDevice.CDRom == nil {
		t.Fatalf("expected vmimage to be prepended as cdrom, got %#v", updated[0])
	}
	if updated[0].BootOrder == nil || *updated[0].BootOrder != 1 {
		t.Fatalf("expected vmimage installer media to take boot order 1, got %#v", updated[0].BootOrder)
	}
	if updated[1].Name != "manual-root" || updated[1].BootOrder == nil || *updated[1].BootOrder != 2 {
		t.Fatalf("expected iso installer path to shift root disk boot order to 2, got %#v", updated[1])
	}
}

func TestAttachVMImageRootDiskUsesRootBootOrderForQCOW2Path(t *testing.T) {
	rootBoot := uint(1)
	disks := []kubevirtv1.Disk{
		{
			Name: "data-1",
			DiskDevice: kubevirtv1.DiskDevice{
				Disk: &kubevirtv1.DiskTarget{Bus: kubevirtv1.DiskBusSATA},
			},
		},
	}

	updated := appendVMImageRootDisk(disks, &rootBoot)

	if len(updated) != 2 {
		t.Fatalf("expected vmimage root disk to be appended, got %#v", updated)
	}
	if updated[1].Name != "vmimage" || updated[1].DiskDevice.Disk == nil {
		t.Fatalf("expected vmimage to be appended as disk, got %#v", updated[1])
	}
	if updated[1].BootOrder == nil || *updated[1].BootOrder != 1 {
		t.Fatalf("expected qcow2 root disk path to use boot order 1, got %#v", updated[1].BootOrder)
	}
	if updated[0].BootOrder != nil {
		t.Fatalf("did not expect qcow2 path to rewrite unrelated data disk boot order, got %#v", updated[0].BootOrder)
	}
}

func TestHasImportedVMRootDataVolumeDetectsHTTPRoot(t *testing.T) {
	templates := []kubevirtv1.DataVolumeTemplateSpec{
		{
			ObjectMeta: metav1.ObjectMeta{
				Name:        "manual-root",
				Annotations: map[string]string{"volume_name": "disk"},
			},
			Spec: cdiv1.DataVolumeSpec{
				Source: &cdiv1.DataVolumeSource{
					HTTP: &cdiv1.DataVolumeSourceHTTP{URL: "https://download/root.qcow2"},
				},
			},
		},
	}

	if !hasImportedVMRootDataVolume(templates) {
		t.Fatalf("expected imported root data volume to be detected")
	}
}

func TestVMRootBlankDataVolumeNameReturnsRootBlankTemplate(t *testing.T) {
	templates := []kubevirtv1.DataVolumeTemplateSpec{
		{
			ObjectMeta: metav1.ObjectMeta{
				Name:        "manual-root",
				Annotations: map[string]string{"volume_name": "disk"},
			},
			Spec: cdiv1.DataVolumeSpec{
				Source: &cdiv1.DataVolumeSource{
					Blank: &cdiv1.DataVolumeBlankImage{},
				},
			},
		},
	}

	if got := vmRootBlankDataVolumeName(templates); got != "manual-root" {
		t.Fatalf("expected blank root template manual-root, got %q", got)
	}
}

func TestFilterReferencedVMDataVolumeTemplatesDropsTemplatesWithoutMatchingVolume(t *testing.T) {
	templates := []kubevirtv1.DataVolumeTemplateSpec{
		{
			ObjectMeta: metav1.ObjectMeta{
				Name:        "manual-root",
				Annotations: map[string]string{"volume_name": "disk"},
			},
			Spec: cdiv1.DataVolumeSpec{
				Source: &cdiv1.DataVolumeSource{
					Blank: &cdiv1.DataVolumeBlankImage{},
				},
			},
		},
		{
			ObjectMeta: metav1.ObjectMeta{
				Name:        "data-1",
				Annotations: map[string]string{"volume_name": "data-1"},
			},
			Spec: cdiv1.DataVolumeSpec{
				Source: &cdiv1.DataVolumeSource{
					Blank: &cdiv1.DataVolumeBlankImage{},
				},
			},
		},
	}
	volumes := []kubevirtv1.Volume{
		{
			Name: "vmimage",
			VolumeSource: kubevirtv1.VolumeSource{
				ContainerDisk: &kubevirtv1.ContainerDiskSource{
					Image: "goodrain.me/default:test",
				},
			},
		},
		{
			Name: "data-1",
			VolumeSource: kubevirtv1.VolumeSource{
				DataVolume: &kubevirtv1.DataVolumeSource{Name: "data-1"},
			},
		},
	}

	filtered := filterReferencedVMDataVolumeTemplates(templates, volumes)

	if len(filtered) != 1 || filtered[0].Name != "data-1" {
		t.Fatalf("expected only referenced data volume template to remain, got %#v", filtered)
	}
}

func TestBuildVMArtifactImportManifestsCreatesServiceAndDeployment(t *testing.T) {
	templates := []kubevirtv1.DataVolumeTemplateSpec{
		{
			ObjectMeta: metav1.ObjectMeta{
				Name: "manual-root",
				Labels: map[string]string{
					"service_id": "svc-vm",
				},
				Annotations: map[string]string{
					"rainbond.com/vm-artifact-image":   "goodrain.me/team/windows-root:v1",
					"rainbond.com/vm-artifact-service": "vm-artifact-manual-root",
				},
			},
		},
	}

	manifests := buildVMArtifactImportManifests("default", templates)

	if len(manifests) != 2 {
		t.Fatalf("expected service and deployment manifests, got %d", len(manifests))
	}
	if manifests[0].GetKind() != "Service" || manifests[0].GetName() != "vm-artifact-manual-root" {
		t.Fatalf("expected artifact service first, got %s/%s", manifests[0].GetKind(), manifests[0].GetName())
	}
	if manifests[0].GetNamespace() != "default" {
		t.Fatalf("expected artifact service namespace default, got %q", manifests[0].GetNamespace())
	}
	if manifests[1].GetKind() != "Deployment" || manifests[1].GetName() != "vm-artifact-manual-root" {
		t.Fatalf("expected artifact deployment second, got %s/%s", manifests[1].GetKind(), manifests[1].GetName())
	}
	containers, found, err := unstructured.NestedSlice(manifests[1].Object, "spec", "template", "spec", "containers")
	if err != nil || !found || len(containers) != 1 {
		t.Fatalf("expected one artifact container, found=%v err=%v containers=%#v", found, err, containers)
	}
	container, ok := containers[0].(map[string]interface{})
	if !ok {
		t.Fatalf("unexpected container payload: %#v", containers[0])
	}
	if container["image"] != "goodrain.me/team/windows-root:v1" {
		t.Fatalf("expected artifact image, got %#v", container["image"])
	}
}
