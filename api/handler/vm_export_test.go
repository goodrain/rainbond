package handler

import (
	"context"
	"testing"

	"github.com/golang/mock/gomock"
	"github.com/goodrain/rainbond/pkg/component/k8s"
	kubecli "kubevirt.io/client-go/kubecli"

	corev1 "k8s.io/api/core/v1"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/apimachinery/pkg/apis/meta/v1/unstructured"
	"k8s.io/apimachinery/pkg/runtime"
	"k8s.io/apimachinery/pkg/types"
	"k8s.io/client-go/dynamic"
	"k8s.io/client-go/dynamic/fake"
	k8sfake "k8s.io/client-go/kubernetes/fake"
	ktesting "k8s.io/client-go/testing"
	kubevirtv1 "kubevirt.io/api/core/v1"
)

// capability_id: rainbond.vm-export.root-disk-url
func TestResolveVMRootPVC(t *testing.T) {
	vm := &kubevirtv1.VirtualMachine{
		Spec: kubevirtv1.VirtualMachineSpec{
			Template: &kubevirtv1.VirtualMachineInstanceTemplateSpec{
				Spec: kubevirtv1.VirtualMachineInstanceSpec{
					Domain: kubevirtv1.DomainSpec{
						Devices: kubevirtv1.Devices{
							Disks: []kubevirtv1.Disk{
								{
									Name: "manual22",
									BootOrder: func() *uint {
										value := uint(1)
										return &value
									}(),
								},
							},
						},
					},
					Volumes: []kubevirtv1.Volume{
						{
							Name: "manual22",
							VolumeSource: kubevirtv1.VolumeSource{
								DataVolume: &kubevirtv1.DataVolumeSource{Name: "manual22"},
							},
						},
					},
				},
			},
		},
	}

	pvc, err := resolveVMRootPVC(vm)
	if err != nil {
		t.Fatalf("expected no error, got %v", err)
	}
	if pvc != "manual22" {
		t.Fatalf("expected manual22, got %s", pvc)
	}
}

func TestCreateVMExport(t *testing.T) {
	ctrl := gomock.NewController(t)
	defer ctrl.Finish()

	mockClient := kubecli.NewMockKubevirtClient(ctrl)
	mockVMInterface := kubecli.NewMockVirtualMachineInterface(ctrl)
	vmExportDynamicClient = func() dynamic.Interface {
		return fake.NewSimpleDynamicClient(runtime.NewScheme())
	}
	defer func() {
		vmExportDynamicClient = func() dynamic.Interface {
			if k8s.Default() == nil {
				return nil
			}
			return k8s.Default().DynamicClient
		}
	}()

	mockClient.EXPECT().VirtualMachine("").Return(mockVMInterface)
	mockVMInterface.EXPECT().List(gomock.Any(), metav1.ListOptions{LabelSelector: "service_id=service-1"}).Return(&kubevirtv1.VirtualMachineList{
		Items: []kubevirtv1.VirtualMachine{
			{
				ObjectMeta: metav1.ObjectMeta{
					Name:      "demo-vm",
					Namespace: "demo-ns",
				},
				Spec: kubevirtv1.VirtualMachineSpec{
					Template: &kubevirtv1.VirtualMachineInstanceTemplateSpec{
						Spec: kubevirtv1.VirtualMachineInstanceSpec{
							Domain: kubevirtv1.DomainSpec{
								Devices: kubevirtv1.Devices{
									Disks: []kubevirtv1.Disk{
										{
											Name: "manual22",
											BootOrder: func() *uint {
												value := uint(1)
												return &value
											}(),
										},
									},
								},
							},
							Volumes: []kubevirtv1.Volume{
								{
									Name: "manual22",
									VolumeSource: kubevirtv1.VolumeSource{
										DataVolume: &kubevirtv1.DataVolumeSource{Name: "manual22"},
									},
								},
							},
						},
					},
				},
			},
		},
	}, nil)

	kubeClient := k8sfake.NewSimpleClientset()
	action := &ServiceAction{
		kubevirtClient: mockClient,
		kubeClient:     kubeClient,
	}

	status, err := action.CreateVMExport("service-1", &VMExportRequest{
		Name:        "osdisk-export",
		Description: "root disk export",
	})
	if err != nil {
		t.Fatalf("expected no error, got %v", err)
	}
	if status.ExportName != "osdisk-export" {
		t.Fatalf("unexpected export name: %#v", status)
	}
	if status.SourcePVC != "manual22" {
		t.Fatalf("unexpected source pvc: %#v", status)
	}
	secret, err := kubeClient.CoreV1().Secrets("demo-ns").Get(context.Background(), "osdisk-export-token", metav1.GetOptions{})
	if err != nil {
		t.Fatalf("expected token secret, got %v", err)
	}
	if len(secret.Data["token"]) == 0 {
		t.Fatalf("expected token secret to contain token")
	}
	if status.DownloadToken != string(secret.Data["token"]) {
		t.Fatalf("expected export status to include download token")
	}
	if secret.Labels["creator"] != "Rainbond" || secret.Labels["service_id"] != "service-1" {
		t.Fatalf("expected token secret to carry Rainbond GC labels, got %#v", secret.Labels)
	}
}

func TestExtractVMExportDownloadURLPrefersGzip(t *testing.T) {
	url := extractVMExportDownloadURL(map[string]interface{}{
		"status": map[string]interface{}{
			"links": map[string]interface{}{
				"internal": map[string]interface{}{
					"volumes": []interface{}{
						map[string]interface{}{
							"formats": []interface{}{
								map[string]interface{}{
									"format": "raw",
									"url":    "https://export.default.svc/volumes/root/disk.img",
								},
								map[string]interface{}{
									"format": "gzip",
									"url":    "https://export.default.svc/volumes/root/disk.img.gz",
								},
							},
						},
					},
				},
			},
		},
	})

	if url != "https://export.default.svc/volumes/root/disk.img.gz" {
		t.Fatalf("expected gzip url, got %s", url)
	}
}

func TestGetVMExport(t *testing.T) {
	ctrl := gomock.NewController(t)
	defer ctrl.Finish()

	export := buildVMExport("demo-ns", "osdisk-export", "root disk export", "service-1", "manual22", "osdisk-export-token")
	export.Object["status"] = map[string]interface{}{
		"phase": "Ready",
		"links": map[string]interface{}{
			"internal": map[string]interface{}{
				"volumes": []interface{}{
					map[string]interface{}{
						"formats": []interface{}{
							map[string]interface{}{
								"format": "gzip",
								"url":    "https://virt-export-osdisk-export.default.svc/volumes/manual22/disk.img.gz",
							},
						},
					},
				},
			},
		},
	}
	vmExportDynamicClient = func() dynamic.Interface {
		return fake.NewSimpleDynamicClient(runtime.NewScheme(), export)
	}
	defer func() {
		vmExportDynamicClient = func() dynamic.Interface {
			if k8s.Default() == nil {
				return nil
			}
			return k8s.Default().DynamicClient
		}
	}()

	mockClient := kubecli.NewMockKubevirtClient(ctrl)
	mockVMInterface := kubecli.NewMockVirtualMachineInterface(ctrl)
	mockClient.EXPECT().VirtualMachine("").Return(mockVMInterface)
	mockVMInterface.EXPECT().List(gomock.Any(), metav1.ListOptions{LabelSelector: "service_id=service-1"}).Return(&kubevirtv1.VirtualMachineList{
		Items: []kubevirtv1.VirtualMachine{
			{
				ObjectMeta: metav1.ObjectMeta{
					Name:      "demo-vm",
					Namespace: "demo-ns",
				},
			},
		},
	}, nil)

	kubeClient := k8sfake.NewSimpleClientset(&corev1.Secret{
		ObjectMeta: metav1.ObjectMeta{
			Name:      "osdisk-export-token",
			Namespace: "demo-ns",
		},
		Data: map[string][]byte{
			"token": []byte("download-token"),
		},
	})
	action := &ServiceAction{kubevirtClient: mockClient, kubeClient: kubeClient}
	status, err := action.GetVMExport("service-1", "osdisk-export")
	if err != nil {
		t.Fatalf("expected no error, got %v", err)
	}
	if status.Phase != "Ready" {
		t.Fatalf("expected Ready phase, got %#v", status)
	}
	if status.SourcePVC != "manual22" {
		t.Fatalf("expected manual22 source pvc, got %#v", status)
	}
	if status.DownloadURL != "https://virt-export-osdisk-export.default.svc/volumes/manual22/disk.img.gz" {
		t.Fatalf("unexpected download url: %#v", status)
	}
	if status.DownloadToken != "download-token" {
		t.Fatalf("unexpected download token: %#v", status)
	}
}

func TestResolveVMRootPVCSkipsCDRomDisk(t *testing.T) {
	first, second := uint(1), uint(2)
	vm := &kubevirtv1.VirtualMachine{
		Spec: kubevirtv1.VirtualMachineSpec{
			Template: &kubevirtv1.VirtualMachineInstanceTemplateSpec{
				Spec: kubevirtv1.VirtualMachineInstanceSpec{
					Domain: kubevirtv1.DomainSpec{
						Devices: kubevirtv1.Devices{
							Disks: []kubevirtv1.Disk{
								{
									Name:      "vmimage",
									BootOrder: &first,
									DiskDevice: kubevirtv1.DiskDevice{
										CDRom: &kubevirtv1.CDRomTarget{Bus: kubevirtv1.DiskBusSATA},
									},
								},
								{
									Name:      "manual22",
									BootOrder: &second,
									DiskDevice: kubevirtv1.DiskDevice{
										Disk: &kubevirtv1.DiskTarget{Bus: kubevirtv1.DiskBusSATA},
									},
								},
							},
						},
					},
					Volumes: []kubevirtv1.Volume{
						{
							Name: "vmimage",
							VolumeSource: kubevirtv1.VolumeSource{
								ContainerDisk: &kubevirtv1.ContainerDiskSource{Image: "installer:iso"},
							},
						},
						{
							Name: "manual22",
							VolumeSource: kubevirtv1.VolumeSource{
								DataVolume: &kubevirtv1.DataVolumeSource{Name: "manual22"},
							},
						},
					},
				},
			},
		},
	}

	pvc, err := resolveVMRootPVC(vm)
	if err != nil {
		t.Fatalf("expected no error skipping iso cdrom disk, got %v", err)
	}
	if pvc != "manual22" {
		t.Fatalf("expected manual22, got %q", pvc)
	}
}

func TestVMExportOwnershipEnforcedOnCreateAndGet(t *testing.T) {
	ctrl := gomock.NewController(t)
	defer ctrl.Finish()

	foreignExport := buildVMExport("demo-ns", "shared-export", "other vm export", "service-other", "manual99", "shared-export-token")
	dynClient := fake.NewSimpleDynamicClient(runtime.NewScheme(), foreignExport)
	vmExportDynamicClient = func() dynamic.Interface { return dynClient }
	defer func() {
		vmExportDynamicClient = func() dynamic.Interface {
			if k8s.Default() == nil {
				return nil
			}
			return k8s.Default().DynamicClient
		}
	}()

	mockClient := kubecli.NewMockKubevirtClient(ctrl)
	mockVMInterface := kubecli.NewMockVirtualMachineInterface(ctrl)
	mockClient.EXPECT().VirtualMachine("").Return(mockVMInterface).Times(2)
	mockVMInterface.EXPECT().List(gomock.Any(), metav1.ListOptions{LabelSelector: "service_id=service-1"}).Return(&kubevirtv1.VirtualMachineList{
		Items: []kubevirtv1.VirtualMachine{
			{
				ObjectMeta: metav1.ObjectMeta{Name: "demo-vm", Namespace: "demo-ns"},
				Spec: kubevirtv1.VirtualMachineSpec{
					Template: &kubevirtv1.VirtualMachineInstanceTemplateSpec{
						Spec: kubevirtv1.VirtualMachineInstanceSpec{
							Domain: kubevirtv1.DomainSpec{
								Devices: kubevirtv1.Devices{
									Disks: []kubevirtv1.Disk{{Name: "manual22"}},
								},
							},
							Volumes: []kubevirtv1.Volume{
								{
									Name: "manual22",
									VolumeSource: kubevirtv1.VolumeSource{
										DataVolume: &kubevirtv1.DataVolumeSource{Name: "manual22"},
									},
								},
							},
						},
					},
				},
			},
		},
	}, nil).Times(2)

	kubeClient := k8sfake.NewSimpleClientset()
	action := &ServiceAction{kubevirtClient: mockClient, kubeClient: kubeClient}

	if _, err := action.CreateVMExport("service-1", &VMExportRequest{Name: "shared-export"}); err == nil {
		t.Fatal("expected CreateVMExport to reject export owned by another service")
	}
	if _, err := dynClient.Resource(vmExportGVR).Namespace("demo-ns").Get(context.Background(), "shared-export", metav1.GetOptions{}); err != nil {
		t.Fatalf("expected foreign export not to be deleted, got %v", err)
	}
	if _, err := action.GetVMExport("service-1", "shared-export"); err == nil {
		t.Fatal("expected GetVMExport to reject export owned by another service")
	}
}

func TestCreateVMExportAttachesOwnerReferenceToTokenSecret(t *testing.T) {
	ctrl := gomock.NewController(t)
	defer ctrl.Finish()

	dynClient := fake.NewSimpleDynamicClient(runtime.NewScheme())
	dynClient.PrependReactor("create", "virtualmachineexports", func(action ktesting.Action) (bool, runtime.Object, error) {
		obj := action.(ktesting.CreateAction).GetObject().(*unstructured.Unstructured).DeepCopy()
		obj.SetUID(types.UID("export-uid-1"))
		if err := dynClient.Tracker().Create(vmExportGVR, obj, "demo-ns"); err != nil {
			return true, nil, err
		}
		return true, obj, nil
	})
	vmExportDynamicClient = func() dynamic.Interface { return dynClient }
	defer func() {
		vmExportDynamicClient = func() dynamic.Interface {
			if k8s.Default() == nil {
				return nil
			}
			return k8s.Default().DynamicClient
		}
	}()

	mockClient := kubecli.NewMockKubevirtClient(ctrl)
	mockVMInterface := kubecli.NewMockVirtualMachineInterface(ctrl)
	mockClient.EXPECT().VirtualMachine("").Return(mockVMInterface)
	mockVMInterface.EXPECT().List(gomock.Any(), metav1.ListOptions{LabelSelector: "service_id=service-1"}).Return(&kubevirtv1.VirtualMachineList{
		Items: []kubevirtv1.VirtualMachine{
			{
				ObjectMeta: metav1.ObjectMeta{Name: "demo-vm", Namespace: "demo-ns"},
				Spec: kubevirtv1.VirtualMachineSpec{
					Template: &kubevirtv1.VirtualMachineInstanceTemplateSpec{
						Spec: kubevirtv1.VirtualMachineInstanceSpec{
							Domain: kubevirtv1.DomainSpec{
								Devices: kubevirtv1.Devices{
									Disks: []kubevirtv1.Disk{{Name: "manual22"}},
								},
							},
							Volumes: []kubevirtv1.Volume{
								{
									Name: "manual22",
									VolumeSource: kubevirtv1.VolumeSource{
										DataVolume: &kubevirtv1.DataVolumeSource{Name: "manual22"},
									},
								},
							},
						},
					},
				},
			},
		},
	}, nil)

	kubeClient := k8sfake.NewSimpleClientset()
	action := &ServiceAction{kubevirtClient: mockClient, kubeClient: kubeClient}
	if _, err := action.CreateVMExport("service-1", &VMExportRequest{Name: "osdisk-export"}); err != nil {
		t.Fatalf("expected no error, got %v", err)
	}
	secret, err := kubeClient.CoreV1().Secrets("demo-ns").Get(context.Background(), "osdisk-export-token", metav1.GetOptions{})
	if err != nil {
		t.Fatalf("expected token secret, got %v", err)
	}
	if len(secret.OwnerReferences) != 1 || secret.OwnerReferences[0].Kind != "VirtualMachineExport" || secret.OwnerReferences[0].Name != "osdisk-export" || secret.OwnerReferences[0].UID != "export-uid-1" {
		t.Fatalf("expected token secret to have VirtualMachineExport owner reference, got %#v", secret.OwnerReferences)
	}
}
