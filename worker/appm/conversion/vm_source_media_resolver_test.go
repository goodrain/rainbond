package conversion

import (
	"context"
	"path/filepath"
	"testing"

	"github.com/goodrain/rainbond/db/model"
	"github.com/goodrain/rainbond/pkg/vmrestore"
	"github.com/jinzhu/gorm"
	corev1 "k8s.io/api/core/v1"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/apimachinery/pkg/apis/meta/v1/unstructured"
	"k8s.io/apimachinery/pkg/runtime"
	"k8s.io/apimachinery/pkg/runtime/schema"
	dynamicfake "k8s.io/client-go/dynamic/fake"
	corefake "k8s.io/client-go/kubernetes/fake"
)

func vmSourceResolverFixture(t *testing.T) (*gorm.DB, *vmrestore.Store, vmrestore.Scope) {
	t.Helper()
	database, err := gorm.Open("sqlite3", filepath.Join(t.TempDir(), "audit.db"))
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { database.Close() })
	database.LogMode(false)
	if err := database.AutoMigrate(&model.Tenants{}, &model.TenantServices{}, &model.TenantServiceVolume{}, &model.TenantServiceMountRelation{}, &model.ComponentK8sAttributes{}).Error; err != nil {
		t.Fatal(err)
	}
	scope := vmrestore.Scope{TenantID: "tenant", ServiceID: "service-1", Namespace: "team"}
	for _, row := range []interface{}{
		&model.Tenants{UUID: scope.TenantID, Name: scope.Namespace, Namespace: scope.Namespace},
		&model.TenantServices{TenantID: scope.TenantID, ServiceID: scope.ServiceID, ExtendMethod: "vm"},
		&model.TenantServiceVolume{Model: model.Model{ID: 11}, ServiceID: scope.ServiceID, VolumeName: "disk", VolumePath: "/disk", VolumeType: "nfs-storage", AccessMode: "RWX", VolumeCapacity: 1},
	} {
		if err := database.Create(row).Error; err != nil {
			t.Fatal(err)
		}
	}
	return database, vmrestore.NewStore(database), scope
}
func vmSourceResolverDynamic(objects ...runtime.Object) *dynamicfake.FakeDynamicClient {
	kinds := map[schema.GroupVersionResource]string{}
	for _, item := range []struct{ group, version, resource, kind string }{
		{"kubevirt.io", "v1", "virtualmachines", "VirtualMachineList"}, {"kubevirt.io", "v1", "virtualmachineinstances", "VirtualMachineInstanceList"},
		{"cdi.kubevirt.io", "v1beta1", "datavolumes", "DataVolumeList"}, {"cdi.kubevirt.io", "v1beta1", "datasources", "DataSourceList"},
		{"snapshot.kubevirt.io", "v1beta1", "virtualmachinesnapshots", "VirtualMachineSnapshotList"}, {"snapshot.kubevirt.io", "v1beta1", "virtualmachinesnapshotcontents", "VirtualMachineSnapshotContentList"},
		{"snapshot.storage.k8s.io", "v1", "volumesnapshots", "VolumeSnapshotList"}, {"snapshot.storage.k8s.io", "v1", "volumesnapshotcontents", "VolumeSnapshotContentList"},
		{"longhorn.io", "v1beta2", "volumes", "VolumeList"},
	} {
		kinds[schema.GroupVersionResource{Group: item.group, Version: item.version, Resource: item.resource}] = item.kind
	}
	return dynamicfake.NewSimpleDynamicClientWithCustomListKinds(runtime.NewScheme(), kinds, objects...)
}

// capability_id: rainbond.vm-runtime.trusted-source-media
func TestVMSourceMediaDefaultResolverFindsUnprovisionedRootBeforeFirstISO(t *testing.T) {
	database, store, scope := vmSourceResolverFixture(t)
	current, err := store.Read(scope, "")
	if err != nil {
		t.Fatal(err)
	}
	if len(current.State.Bindings) != 0 {
		t.Fatal("fixture was not a first VM")
	}
	core := corefake.NewSimpleClientset()
	dynamic := vmSourceResolverDynamic()
	resolver := vmrestore.NewResolver(store, core, dynamic)
	view, err := resolver.ReadBindingView(context.Background(), scope)
	if err != nil {
		t.Fatal(err)
	}
	if len(view.Volumes) != 1 || view.Volumes[0].Role != "root" || view.Volumes[0].DiskKey != "disk" || view.Volumes[0].Mapped || view.Volumes[0].Provisioning != "not_provisioned" || view.Volumes[0].ActivePVC != nil || view.Volumes[0].ActiveDV != nil {
		t.Fatalf("unexpected first view: %#v", view)
	}
	as := newVMAppServiceForImportValidationTest()
	version := sourceMediaVersion(as)
	as.TenantID = scope.TenantID
	as.SetTenant(&corev1.Namespace{ObjectMeta: metav1.ObjectMeta{Name: scope.Namespace}})
	as.VMStorageView = &view
	as.ExtensionSet = map[string]string{"vm_boot_source_format": "img", "vm_disk_layout": `[{"disk_key":"disk","disk_role":"root","device_type":"disk","source_kind":"volume","order_index":0}]`}
	if err := applyEffectiveVMSourceMedia(as, version); err != nil {
		t.Fatal(err)
	}
	if err := database.Create(&model.ComponentK8sAttributes{TenantID: scope.TenantID, ComponentID: scope.ServiceID, Name: "vm_disk_imports", AttributeValue: `{"disk":{"image_url":"goodrain.me/team:vm","source_type":"registry","format":"img"}}`}).Error; err != nil {
		t.Fatal(err)
	}
	define, err := createVolumes(as, version, nil, nil, restoreRenderSQL{database: database})
	if err != nil {
		t.Fatal(err)
	}
	templates := define.GetVMDataVolumeTemplates()
	if len(templates) != 1 || templates[0].Spec.Source.Blank == nil {
		t.Fatal("first ISO did not get independent blank root")
	}
	for _, action := range core.Actions() {
		if action.GetVerb() != "get" && action.GetVerb() != "list" {
			t.Fatal("resolver wrote Kubernetes")
		}
	}
	for _, action := range dynamic.Actions() {
		if action.GetVerb() != "get" && action.GetVerb() != "list" {
			t.Fatal("resolver wrote Kubernetes")
		}
	}
}

// capability_id: rainbond.vm-runtime.trusted-source-media
func TestVMSourceMediaBoundRegistryRootKeepsDiskBootWhenSourceBecomesISO(t *testing.T) {
	database, store, scope := vmSourceResolverFixture(t)
	current, err := store.Read(scope, "")
	if err != nil {
		t.Fatal(err)
	}
	pvcRef := vmrestore.ObjectRef{Kind: "PersistentVolumeClaim", Namespace: scope.Namespace, Name: "old-imported-root", UID: "original-pvc-uid"}
	dvRef := vmrestore.ObjectRef{Kind: "DataVolume", Namespace: scope.Namespace, Name: "old-registry-import", UID: "original-dv-uid"}
	_, err = store.Mutate(scope, vmrestore.Expectation{ControlRevision: current.State.ControlRevision, BindingGeneration: current.State.BindingGeneration}, func(c vmrestore.Current) (vmrestore.Mutation, error) {
		c.State.Bindings["11"] = vmrestore.Binding{VolumeID: 11, DiskKey: "disk", CanonicalName: "manual11", Role: "root", Attached: true, ActivePVC: pvcRef, ActiveDV: &dvRef}
		c.State.BindingGeneration++
		return vmrestore.Mutation{State: c.State}, nil
	})
	if err != nil {
		t.Fatal(err)
	}
	pvc := &corev1.PersistentVolumeClaim{ObjectMeta: metav1.ObjectMeta{Name: pvcRef.Name, Namespace: scope.Namespace, UID: "original-pvc-uid", Labels: map[string]string{"service_id": scope.ServiceID, "tenant_id": scope.TenantID}, OwnerReferences: []metav1.OwnerReference{{Kind: "DataVolume", Name: dvRef.Name, UID: "original-dv-uid"}}}, Status: corev1.PersistentVolumeClaimStatus{Phase: corev1.ClaimBound}}
	dv := &unstructured.Unstructured{Object: map[string]interface{}{"apiVersion": "cdi.kubevirt.io/v1beta1", "kind": "DataVolume", "metadata": map[string]interface{}{"name": dvRef.Name, "namespace": scope.Namespace, "uid": dvRef.UID, "labels": map[string]interface{}{"service_id": scope.ServiceID, "tenant_id": scope.TenantID}}, "spec": map[string]interface{}{"source": map[string]interface{}{"registry": map[string]interface{}{"url": "docker://goodrain.me/team:old-disk"}}}, "status": map[string]interface{}{"claimName": pvcRef.Name, "phase": "Succeeded"}}}
	core := corefake.NewSimpleClientset(pvc)
	dynamic := vmSourceResolverDynamic(dv)
	view, err := vmrestore.NewResolver(store, core, dynamic).ReadBindingView(context.Background(), scope)
	if err != nil {
		t.Fatal(err)
	}
	as := newVMAppServiceForImportValidationTest()
	version := sourceMediaVersion(as)
	version.ImageName = "team:new-iso"
	version.DeliveredPath = "goodrain.me/team:new-iso"
	as.TenantID = scope.TenantID
	as.SetTenant(&corev1.Namespace{ObjectMeta: metav1.ObjectMeta{Name: scope.Namespace}})
	as.VMStorageView = &view
	originalLayout := `[{"disk_key":"disk","disk_role":"root","device_type":"disk","source_kind":"volume","order_index":0}]`
	as.ExtensionSet = map[string]string{"vm_boot_source_format": "img", "vm_disk_layout": originalLayout}
	if err := applyEffectiveVMSourceMedia(as, version); err != nil {
		t.Fatal(err)
	}
	if as.ExtensionSet["vm_disk_layout"] != originalLayout {
		t.Fatal("bound selection changed")
	}
	if err := database.Create(&model.ComponentK8sAttributes{TenantID: scope.TenantID, ComponentID: scope.ServiceID, Name: "vm_disk_imports", AttributeValue: `{"disk":{"image_url":"goodrain.me/team:old-disk","source_type":"registry","format":"qcow2"}}`}).Error; err != nil {
		t.Fatal(err)
	}
	define, err := createVolumes(as, version, nil, nil, restoreRenderSQL{database: database})
	if err != nil {
		t.Fatal(err)
	}
	templates := define.GetVMDataVolumeTemplates()
	boot := resolveVMBootPath(as.ExtensionSet, templates)
	volumes, templates, _ := prepareVMImageBootVolumes(boot, vmVersionImage(version), define.GetVMVolume(), templates)
	disks := appendISOInstallerDisk(define.GetVMDisk(), nil)
	disks, err = applyVMDiskLayout(as.ExtensionSet, disks, define.GetVMDiskMeta(), boot)
	if err != nil {
		t.Fatal(err)
	}
	volumes, err = applyVMBootVolumeLayout(as.ExtensionSet, volumes, boot)
	if err != nil {
		t.Fatal(err)
	}
	if len(templates) != 0 || len(volumes) != 1 || len(disks) != 1 || volumes[0].PersistentVolumeClaim == nil || volumes[0].PersistentVolumeClaim.ClaimName != pvcRef.Name || disks[0].Disk == nil || disks[0].CDRom != nil || disks[0].BootOrder == nil || *disks[0].BootOrder != 1 {
		t.Fatalf("bound render changed boot/root: volumes=%#v disks=%#v", volumes, disks)
	}
	actualPVC, err := core.CoreV1().PersistentVolumeClaims(scope.Namespace).Get(context.Background(), pvcRef.Name, metav1.GetOptions{})
	if err != nil || string(actualPVC.UID) != pvcRef.UID {
		t.Fatal("PVC identity changed", err)
	}
	originalDV, err := dynamic.Resource(schema.GroupVersionResource{Group: "cdi.kubevirt.io", Version: "v1beta1", Resource: "datavolumes"}).Namespace(scope.Namespace).Get(context.Background(), dvRef.Name, metav1.GetOptions{})
	if err != nil {
		t.Fatal(err)
	}
	source, _, _ := unstructured.NestedString(originalDV.Object, "spec", "source", "registry", "url")
	if source != "docker://goodrain.me/team:old-disk" {
		t.Fatal("old source overwritten")
	}
	for _, action := range core.Actions() {
		if action.GetVerb() != "get" && action.GetVerb() != "list" {
			t.Fatal("Kubernetes write")
		}
	}
	for _, action := range dynamic.Actions() {
		if action.GetVerb() != "get" && action.GetVerb() != "list" {
			t.Fatal("Kubernetes write")
		}
	}
}
