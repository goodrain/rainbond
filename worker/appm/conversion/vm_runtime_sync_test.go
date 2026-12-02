package conversion

import (
	"encoding/json"
	"errors"
	"net/http"
	"net/http/httptest"
	"path/filepath"
	"reflect"
	"strings"
	"testing"

	k8scomponent "github.com/goodrain/rainbond/pkg/component/k8s"
	"github.com/goodrain/rainbond/pkg/vmrestore"
	"k8s.io/client-go/dynamic"
	"k8s.io/client-go/kubernetes"
	"k8s.io/client-go/rest"

	dbmodel "github.com/goodrain/rainbond/db/model"
	"github.com/jinzhu/gorm"
	corev1 "k8s.io/api/core/v1"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	kv "kubevirt.io/api/core/v1"
	cdi "kubevirt.io/containerized-data-importer-api/pkg/apis/core/v1beta1"
)

func isoRuntimeSyncFixture(t *testing.T) (restoreRenderSQL, *kv.VirtualMachine) {
	t.Helper()
	database, err := gorm.Open("sqlite3", filepath.Join(t.TempDir(), "runtime.db"))
	if err != nil {
		t.Fatal(err)
	}
	database.LogMode(false)
	t.Cleanup(func() { database.Close() })
	for _, m := range []interface{}{&dbmodel.Application{}, &dbmodel.Tenants{}, &dbmodel.TenantServices{}, &dbmodel.TenantServiceLable{}, &dbmodel.ComponentK8sAttributes{}, &dbmodel.VersionInfo{}, &dbmodel.TenantServiceRelation{}, &dbmodel.TenantServiceEnvVar{}, &dbmodel.TenantServicesPort{}, &dbmodel.TenantServiceVolume{}, &dbmodel.TenantServiceMountRelation{}, &dbmodel.TenantServiceProbe{}, &dbmodel.HTTPRule{}, &dbmodel.TenantServicePluginRelation{}, &dbmodel.ApplicationConfigGroup{}, &dbmodel.ConfigGroupService{}, &dbmodel.TenantServiceConfigFile{}} {
		if err := database.AutoMigrate(m).Error; err != nil {
			t.Fatal(err)
		}
	}
	for _, m := range []interface{}{
		&dbmodel.Tenants{UUID: "tenant", Name: "team", Namespace: "team"},
		&dbmodel.Application{AppID: "app", TenantID: "tenant", K8sApp: "group", GovernanceMode: dbmodel.GovernanceModeBuildInServiceMesh},
		&dbmodel.TenantServices{TenantID: "tenant", AppID: "app", ServiceID: "service-1", ServiceAlias: "vm", K8sComponentName: "vm", DeployVersion: "v1", ExtendMethod: "vm", ContainerCPU: 1000, ContainerMemory: 1024},
		&dbmodel.VersionInfo{ServiceID: "service-1", BuildVersion: "v1", EventID: "event", Kind: "build_from_vm", DeliveredType: "image", DeliveredPath: "goodrain.me/team:installer", ImageName: "team:installer", FinalStatus: "success", VMSourceMedia: "iso"},
		&dbmodel.TenantServiceVolume{Model: dbmodel.Model{ID: 11}, ServiceID: "service-1", VolumeName: "disk", VolumePath: "/disk", VolumeType: "nfs-storage", AccessMode: "RWX", VolumeCapacity: 1},
		&dbmodel.ComponentK8sAttributes{TenantID: "tenant", ComponentID: "service-1", Name: "vm_boot_source_format", AttributeValue: "iso"},
		&dbmodel.ComponentK8sAttributes{TenantID: "tenant", ComponentID: "service-1", Name: "vm_disk_layout", AttributeValue: `[{"disk_key":"disk","disk_role":"root","device_type":"disk","source_kind":"volume","order_index":0,"boot":true}]`},
	} {
		if err := database.Create(m).Error; err != nil {
			t.Fatal(err)
		}
	}
	one, two := uint(1), uint(2)
	readOnly := true
	halted := kv.RunStrategyHalted
	vm := &kv.VirtualMachine{ObjectMeta: metav1.ObjectMeta{Name: "group-vm", Namespace: "team", UID: "current-vm", Labels: map[string]string{"service_id": "service-1"}}, Spec: kv.VirtualMachineSpec{RunStrategy: &halted, DataVolumeTemplates: []kv.DataVolumeTemplateSpec{{ObjectMeta: metav1.ObjectMeta{Name: "manual11"}, Spec: cdi.DataVolumeSpec{Source: &cdi.DataVolumeSource{Blank: &cdi.DataVolumeBlankImage{}}}}}, Template: &kv.VirtualMachineInstanceTemplateSpec{Spec: kv.VirtualMachineInstanceSpec{Volumes: []kv.Volume{
		{Name: "vmimage", VolumeSource: kv.VolumeSource{ContainerDisk: &kv.ContainerDiskSource{Image: "goodrain.me/team:installer"}}},
		{Name: "manual11", VolumeSource: kv.VolumeSource{DataVolume: &kv.DataVolumeSource{Name: "manual11"}}},
		{Name: "rainbond-env", VolumeSource: kv.VolumeSource{ConfigMap: &kv.ConfigMapVolumeSource{LocalObjectReference: corev1.LocalObjectReference{Name: "existing-startup-env"}}}},
	}, Domain: kv.DomainSpec{Devices: kv.Devices{Disks: []kv.Disk{
		{Name: "vmimage", BootOrder: &one, DiskDevice: kv.DiskDevice{CDRom: &kv.CDRomTarget{Bus: kv.DiskBusSATA, ReadOnly: &readOnly}}},
		{Name: "manual11", BootOrder: &two, DiskDevice: kv.DiskDevice{Disk: &kv.DiskTarget{Bus: kv.DiskBusSATA}}},
		{Name: "rainbond-env", DiskDevice: kv.DiskDevice{CDRom: &kv.CDRomTarget{Bus: kv.DiskBusSATA, ReadOnly: &readOnly}}},
	}}}}}}}
	return restoreRenderSQL{database: database}, vm
}

// capability_id: rainbond.vm-runtime.native-storage-spec-sync
func TestRuntimeSyncEjectReusesUnmappedISOStorageAndOtherStartupMedia(t *testing.T) {
	manager, current := isoRuntimeSyncFixture(t)
	before, _ := json.Marshal(current)
	app, err := RenderVMForRuntimeSync(manager, "service-1", current)
	if err != nil {
		t.Fatal(err)
	}
	vm := app.GetVirtualMachine()
	if !reflect.DeepEqual(vm.Spec.DataVolumeTemplates, current.Spec.DataVolumeTemplates) {
		t.Fatal("existing DV templates were recreated")
	}
	if len(app.GetClaims()) != 0 || len(app.GetClaimsManually()) != 0 {
		t.Fatal("RuntimeSync prepared PVC provisioning")
	}
	seen := map[string]kv.Volume{}
	for _, v := range vm.Spec.Template.Spec.Volumes {
		seen[v.Name] = v
	}
	if _, exists := seen["vmimage"]; exists {
		t.Fatal("installer remained selected")
	}
	if !reflect.DeepEqual(seen["manual11"], current.Spec.Template.Spec.Volumes[1]) || !reflect.DeepEqual(seen["rainbond-env"], current.Spec.Template.Spec.Volumes[2]) {
		t.Fatal("root or unrelated startup CD source changed")
	}
	disks := map[string]kv.Disk{}
	for _, d := range vm.Spec.Template.Spec.Domain.Devices.Disks {
		disks[d.Name] = d
	}
	if _, exists := disks["vmimage"]; exists {
		t.Fatal("CDROM remained selected")
	}
	if disks["manual11"].BootOrder == nil || *disks["manual11"].BootOrder != 1 || !reflect.DeepEqual(disks["rainbond-env"], current.Spec.Template.Spec.Domain.Devices.Disks[2]) {
		t.Fatal("root boot order or other CD changed")
	}
	after, _ := json.Marshal(current)
	if string(before) != string(after) {
		t.Fatal("observed VM was mutated by renderer")
	}
}

// capability_id: rainbond.vm-runtime.native-storage-spec-sync
func TestInitialISOInitStillRejectsTheSameUnmappedBoundRoot(t *testing.T) {
	manager, current := isoRuntimeSyncFixture(t)
	writes := 0
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.Method != "GET" {
			writes++
			http.Error(w, "unexpected write", 500)
			return
		}
		root := &corev1.PersistentVolumeClaim{TypeMeta: metav1.TypeMeta{APIVersion: "v1", Kind: "PersistentVolumeClaim"}, ObjectMeta: metav1.ObjectMeta{Name: "manual11", Namespace: "team", UID: "root-pvc", Labels: map[string]string{"service_id": "service-1", "tenant_id": "tenant"}, OwnerReferences: []metav1.OwnerReference{{Kind: "DataVolume", Name: "manual11", UID: "root-dv"}}}, Status: corev1.PersistentVolumeClaimStatus{Phase: corev1.ClaimBound}}
		var value interface{}
		switch {
		case strings.HasSuffix(r.URL.Path, "/persistentvolumeclaims/manual11"):
			value = root
		case strings.HasSuffix(r.URL.Path, "/persistentvolumeclaims"):
			value = &corev1.PersistentVolumeClaimList{TypeMeta: metav1.TypeMeta{APIVersion: "v1", Kind: "PersistentVolumeClaimList"}, Items: []corev1.PersistentVolumeClaim{*root}}
		case strings.HasSuffix(r.URL.Path, "/datavolumes/manual11"):
			value = map[string]interface{}{"apiVersion": "cdi.kubevirt.io/v1beta1", "kind": "DataVolume", "metadata": map[string]interface{}{"name": "manual11", "namespace": "team", "uid": "root-dv", "labels": map[string]string{"service_id": "service-1"}}, "status": map[string]string{"claimName": "manual11", "phase": "Succeeded"}}
		case strings.HasSuffix(r.URL.Path, "/virtualmachines"):
			value = &kv.VirtualMachineList{TypeMeta: metav1.TypeMeta{APIVersion: "kubevirt.io/v1", Kind: "VirtualMachineList"}, Items: []kv.VirtualMachine{*current}}
		default:
			value = map[string]interface{}{"apiVersion": "v1", "kind": "List", "items": []interface{}{}}
		}
		w.Header().Set("Content-Type", "application/json")
		json.NewEncoder(w).Encode(value)
	}))
	defer server.Close()
	clients := k8scomponent.Default()
	if clients == nil {
		clients = k8scomponent.New()
	}
	saved := *clients
	defer func() { *clients = saved }()
	var err error
	clients.Clientset, err = kubernetes.NewForConfig(&rest.Config{Host: server.URL})
	if err != nil {
		t.Fatal(err)
	}
	clients.DynamicClient, err = dynamic.NewForConfig(&rest.Config{Host: server.URL})
	if err != nil {
		t.Fatal(err)
	}
	_, err = InitAppService(false, manager, "service-1", nil, "TenantServiceVersion")
	if !errors.Is(err, vmrestore.ErrConflict) {
		t.Fatalf("the old API render entry no longer reproduces the exact conflict: %v", err)
	}
	if writes != 0 {
		t.Fatal("failed initial render mutated Kubernetes")
	}
	app, err := RenderVMForRuntimeSync(manager, "service-1", current)
	if err != nil {
		t.Fatal(err)
	}
	if len(app.GetClaims()) != 0 || len(app.GetClaimsManually()) != 0 || writes != 0 {
		t.Fatal("new RuntimeSync entry provisioned storage")
	}
}

// capability_id: rainbond.vm-runtime.native-storage-spec-sync
func TestRuntimeSyncCannotInventOrAdoptAnUnobservedPersistentSource(t *testing.T) {
	for _, condition := range []string{"foreign service", "different namespace", "different VM name", "missing UID", "missing root source"} {
		t.Run(condition, func(t *testing.T) {
			manager, current := isoRuntimeSyncFixture(t)
			switch condition {
			case "foreign service":
				current.Labels["service_id"] = "foreign"
			case "different namespace":
				current.Namespace = "foreign"
			case "different VM name":
				current.Name = "foreign"
			case "missing UID":
				current.UID = ""
			case "missing root source":
				current.Spec.Template.Spec.Volumes = append(current.Spec.Template.Spec.Volumes[:1], current.Spec.Template.Spec.Volumes[2:]...)
			}
			if _, err := RenderVMForRuntimeSync(manager, "service-1", current); err == nil || !strings.Contains(err.Error(), vmrestore.ErrConflict.Error()) {
				t.Fatalf("unobserved storage accepted: %v", err)
			}
		})
	}
}

// capability_id: rainbond.vm-runtime.native-storage-spec-sync
func TestRuntimeSyncDoesNotResurrectDeletedConfigFileCD(t *testing.T) {
	manager, current := isoRuntimeSyncFixture(t)
	readOnly := true
	current.Spec.Template.Spec.Volumes = append(current.Spec.Template.Spec.Volumes, kv.Volume{Name: "advanced-config", VolumeSource: kv.VolumeSource{ConfigMap: &kv.ConfigMapVolumeSource{LocalObjectReference: corev1.LocalObjectReference{Name: "deleted-config-file"}}}})
	current.Spec.Template.Spec.Domain.Devices.Disks = append(current.Spec.Template.Spec.Domain.Devices.Disks, kv.Disk{Name: "advanced-config", DiskDevice: kv.DiskDevice{CDRom: &kv.CDRomTarget{ReadOnly: &readOnly}}})
	// Region config-file row has already been deleted by the ordinary API.
	app, err := RenderVMForRuntimeSync(manager, "service-1", current)
	if err != nil {
		t.Fatal(err)
	}
	vm := app.GetVirtualMachine()
	for _, volume := range vm.Spec.Template.Spec.Volumes {
		if volume.Name == "advanced-config" {
			t.Fatal("deleted config-file volume was resurrected")
		}
	}
	for _, disk := range vm.Spec.Template.Spec.Domain.Devices.Disks {
		if disk.Name == "advanced-config" {
			t.Fatal("deleted config-file CD was resurrected")
		}
	}
	env := false
	for _, volume := range vm.Spec.Template.Spec.Volumes {
		env = env || volume.Name == "rainbond-env"
	}
	if !env {
		t.Fatal("environment startup CD was removed")
	}
}

// capability_id: rainbond.vm-runtime.native-storage-spec-sync
func TestRuntimeSyncHaltedNewDataDiskUsesNormalProvisioningWithoutChangingRoot(t *testing.T) {
	manager, current := isoRuntimeSyncFixture(t)
	row := dbmodel.TenantServiceVolume{Model: dbmodel.Model{ID: 12}, ServiceID: "service-1", VolumeName: "data", VolumePath: "/disk-data", VolumeType: "nfs-storage", AccessMode: "RWX", VolumeCapacity: 1}
	if err := manager.database.Create(&row).Error; err != nil {
		t.Fatal(err)
	}
	app, err := RenderVMForRuntimeSync(manager, "service-1", current)
	if err != nil {
		t.Fatal(err)
	}
	vm := app.GetVirtualMachine()
	if len(vm.Spec.DataVolumeTemplates) != 2 || !reflect.DeepEqual(vm.Spec.DataVolumeTemplates[0], current.Spec.DataVolumeTemplates[0]) {
		t.Fatal("old root template replaced or new data DV missing")
	}
	found := false
	for _, tpl := range vm.Spec.DataVolumeTemplates {
		if tpl.Name == "manual12" {
			found = tpl.Spec.Source.Blank != nil
		}
	}
	if !found {
		t.Fatal("new data disk did not use original blank-DV path")
	}
	if len(app.GetClaims()) != 1 || app.GetClaims()[0].Name != "manual12" {
		t.Fatal("root was reprovisioned or new data provisioning was blocked")
	}
	for _, v := range vm.Spec.Template.Spec.Volumes {
		if v.Name == "manual11" && !reflect.DeepEqual(v, current.Spec.Template.Spec.Volumes[1]) {
			t.Fatal("root source changed")
		}
	}
}
