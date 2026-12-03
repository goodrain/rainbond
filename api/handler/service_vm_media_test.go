package handler

import (
	"context"
	"encoding/json"
	"errors"
	"strings"
	"testing"

	"github.com/goodrain/rainbond/db"
	dbdao "github.com/goodrain/rainbond/db/dao"
	dbmodel "github.com/goodrain/rainbond/db/model"
	workerclient "github.com/goodrain/rainbond/worker/client"
	"github.com/goodrain/rainbond/worker/server/pb"
	"google.golang.org/grpc"

	apimodel "github.com/goodrain/rainbond/api/model"
	kv "kubevirt.io/api/core/v1"
)

func installerTemplate() *kv.VirtualMachine {
	return &kv.VirtualMachine{Spec: kv.VirtualMachineSpec{Template: &kv.VirtualMachineInstanceTemplateSpec{Spec: kv.VirtualMachineInstanceSpec{
		Domain:  kv.DomainSpec{Devices: kv.Devices{Disks: []kv.Disk{{Name: "vmimage", DiskDevice: kv.DiskDevice{CDRom: &kv.CDRomTarget{Bus: kv.DiskBusSATA}}}}}},
		Volumes: []kv.Volume{{Name: "vmimage", VolumeSource: kv.VolumeSource{ContainerDisk: &kv.ContainerDiskSource{Image: "registry.invalid/installer:v1"}}}},
	}}}}
}

// capability_id: rainbond.vm-runtime.installer-media-selection
func TestVMInstallerMediaSelectionIsNullableNativeTemplateObservation(t *testing.T) {
	for _, tc := range []struct {
		name       string
		vm         *kv.VirtualMachine
		readFailed bool
		want       *bool
	}{
		{"selected without running guest", installerTemplate(), false, guestBool(true)},
		{"ejected", &kv.VirtualMachine{Spec: kv.VirtualMachineSpec{Template: &kv.VirtualMachineInstanceTemplateSpec{}}}, false, guestBool(false)},
		{"no VM", nil, false, nil}, {"missing template", &kv.VirtualMachine{}, false, nil}, {"read failed", installerTemplate(), true, nil},
	} {
		t.Run(tc.name, func(t *testing.T) {
			got := resolveVMInstallerMediaSelected(tc.vm, tc.readFailed)
			if (got == nil) != (tc.want == nil) || got != nil && *got != *tc.want {
				t.Fatalf("selected=%v want=%v", got, tc.want)
			}
		})
	}
	for _, invalid := range []string{"unrelated disk", "not cdrom", "unrelated volume", "not container disk", "empty artifact"} {
		t.Run(invalid, func(t *testing.T) {
			vm := installerTemplate()
			switch invalid {
			case "unrelated disk":
				vm.Spec.Template.Spec.Domain.Devices.Disks[0].Name = "virtio"
			case "not cdrom":
				vm.Spec.Template.Spec.Domain.Devices.Disks[0].CDRom = nil
			case "unrelated volume":
				vm.Spec.Template.Spec.Volumes[0].Name = "virtio"
			case "not container disk":
				vm.Spec.Template.Spec.Volumes[0].ContainerDisk = nil
			case "empty artifact":
				vm.Spec.Template.Spec.Volumes[0].ContainerDisk.Image = ""
			}
			got := resolveVMInstallerMediaSelected(vm, false)
			if got == nil || *got {
				t.Fatal("unmatched installer was selected")
			}
		})
	}
}

// capability_id: rainbond.vm-runtime.installer-media-selection
func TestVMStatusIncludesMediaFromTheAlreadyReadNativeVM(t *testing.T) {
	for _, nativeReadFailed := range []bool{false, true} {
		reads := 0
		action := &ServiceAction{
			getVirtualMachineByServiceIDHook: func(string) (*kv.VirtualMachine, error) {
				reads++
				if nativeReadFailed {
					return installerTemplate(), errors.New("read unavailable")
				}
				return installerTemplate(), nil
			},
			// A failed VMI read makes guest state unknown, but the successfully read
			// VM template still defines the next-start device selection.
			getVirtualMachineInstanceByServiceIDHook: func(string) (*kv.VirtualMachineInstance, error) { return nil, errors.New("instance unavailable") },
		}
		_, _, guest, selected := action.resolveVMServiceRuntimeStatusWithMedia("component")
		if reads != 1 || guest.Status != "unavailable" || (selected == nil) != nativeReadFailed || selected != nil && !*selected {
			t.Fatal("native read was repeated or unknown became false")
		}
	}
}

// capability_id: rainbond.vm-runtime.installer-media-selection
func TestInstallerStatusJSONPreservesFalseAndOmitsUnknownOrNonVM(t *testing.T) {
	for _, selected := range []*bool{nil, guestBool(false), guestBool(true)} {
		raw, err := json.Marshal(&apimodel.StatusList{ServiceID: "component", CurStatus: "closed", VMInstallerMediaSelected: selected})
		if err != nil {
			t.Fatal(err)
		}
		var response map[string]interface{}
		if err := json.Unmarshal(raw, &response); err != nil {
			t.Fatal(err)
		}
		actual, exists := response["vm_installer_media_selected"]
		if selected == nil && exists || selected != nil && (!exists || actual != *selected) || response["cur_status"] != "closed" {
			t.Fatal("status compatibility or nullable media changed")
		}
	}
}

type mediaStatusServices struct {
	dbdao.TenantServiceDao
	vm bool
}

func (d mediaStatusServices) GetServiceByID(id string) (*dbmodel.TenantServices, error) {
	kind := "stateless"
	if d.vm {
		kind = "vm"
	}
	return &dbmodel.TenantServices{ServiceID: id, TenantID: "tenant", ServiceAlias: "component", ExtendMethod: kind, DeployVersion: "v1"}, nil
}

type mediaStatusManager struct {
	db.Manager
	vm bool
}

func (m mediaStatusManager) TenantServiceDao() dbdao.TenantServiceDao {
	return mediaStatusServices{vm: m.vm}
}

type mediaStatusRPC struct{ pb.AppRuntimeSyncClient }

func (mediaStatusRPC) GetAppStatusDeprecated(context.Context, *pb.ServicesRequest, ...grpc.CallOption) (*pb.StatusMessage, error) {
	return &pb.StatusMessage{Status: map[string]string{"component": "running"}}, nil
}
func (mediaStatusRPC) GetDeployInfo(context.Context, *pb.ServiceRequest, ...grpc.CallOption) (*pb.DeployInfo, error) {
	return &pb.DeployInfo{StartTime: "original-start"}, nil
}

// capability_id: rainbond.vm-runtime.installer-media-selection
func TestRealGetStatusProjectsVMInstallerOnlyForVMs(t *testing.T) {
	old := db.GetManager()
	defer db.SetTestManager(old)
	for _, isVM := range []bool{true, false} {
		db.SetTestManager(mediaStatusManager{vm: isVM})
		action := &ServiceAction{statusCli: &workerclient.AppRuntimeSyncClient{AppRuntimeSyncClient: mediaStatusRPC{}},
			getVirtualMachineByServiceIDHook: func(string) (*kv.VirtualMachine, error) {
				if !isVM {
					t.Fatal("container status read a VM")
				}
				return installerTemplate(), nil
			},
			getVirtualMachineInstanceByServiceIDHook: func(string) (*kv.VirtualMachineInstance, error) { return nil, nil },
		}
		status, err := action.GetStatus("component")
		if err != nil {
			t.Fatal(err)
		}
		encoded, err := json.Marshal(status)
		if err != nil {
			t.Fatal(err)
		}
		var response map[string]interface{}
		if err := json.Unmarshal(encoded, &response); err != nil {
			t.Fatal(err)
		}
		_, exists := response["vm_installer_media_selected"]
		if exists != isVM || isVM && !statusSelected(status) || response["cur_status"] != "running" || response["start_time"] != "original-start" {
			t.Fatalf("status/legacy shape changed: %s", encoded)
		}
		if strings.Contains(string(encoded), "registry.invalid/installer") {
			t.Fatal("native template escaped the boolean projection")
		}
	}
}
func statusSelected(status *apimodel.StatusList) bool {
	return status.VMInstallerMediaSelected != nil && *status.VMInstallerMediaSelected
}
