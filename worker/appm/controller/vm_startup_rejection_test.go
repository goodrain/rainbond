package controller

import (
	"context"
	"encoding/json"
	stderrors "errors"
	"fmt"
	"net/http"
	"net/http/httptest"
	"path/filepath"
	"sync/atomic"
	"testing"

	"github.com/golang/mock/gomock"
	"github.com/goodrain/rainbond/db"
	dbmodel "github.com/goodrain/rainbond/db/model"
	"github.com/goodrain/rainbond/event"
	"github.com/goodrain/rainbond/pkg/vmrestore"
	v1 "github.com/goodrain/rainbond/worker/appm/types/v1"
	"github.com/jinzhu/gorm"
	corev1 "k8s.io/api/core/v1"
	apierrors "k8s.io/apimachinery/pkg/api/errors"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/apimachinery/pkg/runtime"
	"k8s.io/apimachinery/pkg/runtime/schema"
	"k8s.io/apimachinery/pkg/types"
	"k8s.io/apimachinery/pkg/util/validation/field"
	kubefake "k8s.io/client-go/kubernetes/fake"
	"k8s.io/client-go/rest"
	kt "k8s.io/client-go/testing"
	kv "kubevirt.io/api/core/v1"
	"kubevirt.io/client-go/kubecli"
)

type rejectionFixture struct {
	created           map[string]metav1.ObjectMeta
	setVMProbe        func(func() (*kv.VirtualMachine, error))
	setCreateResponse func(func(*corev1.ConfigMap) *corev1.ConfigMap)
	probeCalls        func() int
	controller        *startController
	core              *kubefake.Clientset
	vms               *kubecli.MockVirtualMachineInterface
	scope             vmrestore.Scope
	database          *gorm.DB
	app               func() v1.AppService
}

func newRejectionFixture(t *testing.T) rejectionFixture {
	t.Helper()
	database, err := gorm.Open("sqlite3", filepath.Join(t.TempDir(), "rejection.db"))
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { database.Close() })
	database.LogMode(false)
	if err := database.AutoMigrate(&dbmodel.Tenants{}, &dbmodel.TenantServices{}, &dbmodel.ComponentK8sAttributes{}, &dbmodel.RecoveryObject{}).Error; err != nil {
		t.Fatal(err)
	}
	scope := vmrestore.Scope{TenantID: "tenant", ServiceID: "service", Namespace: "team"}
	if err := database.Create(&dbmodel.Tenants{UUID: scope.TenantID, Namespace: scope.Namespace}).Error; err != nil {
		t.Fatal(err)
	}
	if err := database.Create(&dbmodel.TenantServices{TenantID: scope.TenantID, ServiceID: scope.ServiceID, ExtendMethod: string(dbmodel.ServiceTypeVM)}).Error; err != nil {
		t.Fatal(err)
	}
	previous := db.GetManager()
	db.SetTestManager(restoreGuardDB{database: database})
	t.Cleanup(func() { db.SetTestManager(previous) })
	core := kubefake.NewSimpleClientset(&corev1.Namespace{ObjectMeta: metav1.ObjectMeta{Name: scope.Namespace, UID: "namespace-uid"}},
		&corev1.Secret{ObjectMeta: metav1.ObjectMeta{Name: "untouched", Namespace: scope.Namespace, UID: "secret-uid"}},
		&corev1.PersistentVolumeClaim{ObjectMeta: metav1.ObjectMeta{Name: "untouched", Namespace: scope.Namespace, UID: "pvc-uid"}})
	createdRefs := map[string]metav1.ObjectMeta{}
	responseHook := func(cm *corev1.ConfigMap) *corev1.ConfigMap { return cm }
	sequence := 0
	core.PrependReactor("create", "configmaps", func(action kt.Action) (bool, runtime.Object, error) {
		requested := action.(kt.CreateAction).GetObject().(*corev1.ConfigMap)
		created := requested.DeepCopy()
		sequence++
		created.UID = types.UID(fmt.Sprintf("%s-created-%d", created.Name, sequence))
		created.ResourceVersion = "10"
		if sequence > 2 {
			created.ResourceVersion = "20"
		}
		if err := core.Tracker().Create(corev1.SchemeGroupVersion.WithResource("configmaps"), created, scope.Namespace); err != nil {
			return true, nil, err
		}
		createdRefs[created.Name] = *created.ObjectMeta.DeepCopy()
		return true, responseHook(created), nil
	})
	mocks := gomock.NewController(t)
	client := kubecli.NewMockKubevirtClient(mocks)
	vms := kubecli.NewMockVirtualMachineInterface(mocks)
	client.EXPECT().VirtualMachine(scope.Namespace).Return(vms).AnyTimes()
	probe := func() (*kv.VirtualMachine, error) {
		return nil, apierrors.NewNotFound(schema.GroupResource{Group: "kubevirt.io", Resource: "virtualmachines"}, "vm")
	}
	probes := 0
	vms.EXPECT().Get(gomock.Any(), "vm", gomock.Any()).DoAndReturn(func(_ context.Context, _ string, _ metav1.GetOptions) (*kv.VirtualMachine, error) {
		probes++
		return probe()
	}).AnyTimes()
	logger := event.NewMockLogger(mocks)
	logger.EXPECT().Error(gomock.Any(), gomock.Any()).AnyTimes()
	app := func() v1.AppService {
		out := v1.AppService{AppServiceBase: v1.AppServiceBase{TenantID: scope.TenantID, ServiceID: scope.ServiceID, ServiceAlias: "service", VMStartupHints: &vmrestore.VMStartupHints{NoCloudVolumeName: "cloud", NoCloudDiskName: "cloud", ConfigMaps: []vmrestore.VMStartupConfigMap{{VolumeName: "env", DiskName: "env", Name: "environment"}}}}, Logger: logger}
		out.SetTenant(&corev1.Namespace{ObjectMeta: metav1.ObjectMeta{Name: scope.Namespace}})
		out.SetVirtualMachine(&kv.VirtualMachine{ObjectMeta: metav1.ObjectMeta{Name: "vm", Namespace: scope.Namespace}, Spec: kv.VirtualMachineSpec{Template: &kv.VirtualMachineInstanceTemplateSpec{Spec: kv.VirtualMachineInstanceSpec{Volumes: []kv.Volume{{Name: "cloud", VolumeSource: kv.VolumeSource{CloudInitNoCloud: &kv.CloudInitNoCloudSource{UserData: "INITIALIZATION_TEST"}}}, {Name: "env", VolumeSource: kv.VolumeSource{ConfigMap: &kv.ConfigMapVolumeSource{LocalObjectReference: corev1.LocalObjectReference{Name: "environment"}}}}}}}}})
		out.GetVirtualMachine().Spec.Template.Spec.Domain.Devices.Disks = []kv.Disk{{Name: "cloud"}, {Name: "env"}}
		out.SetConfigMap(&corev1.ConfigMap{ObjectMeta: metav1.ObjectMeta{Name: "environment", Namespace: scope.Namespace}, Data: map[string]string{"env": "NON_SENSITIVE_TEST"}})
		out.SetConfigMap(&corev1.ConfigMap{ObjectMeta: metav1.ObjectMeta{Name: "custom", Namespace: scope.Namespace}})
		return out
	}
	return rejectionFixture{created: createdRefs, setVMProbe: func(next func() (*kv.VirtualMachine, error)) { probe = next }, setCreateResponse: func(next func(*corev1.ConfigMap) *corev1.ConfigMap) { responseHook = next }, probeCalls: func() int { return probes }, controller: &startController{manager: &Manager{client: core, kubevirtCli: client, store: &vmFailureTestStore{}}, ctx: context.Background()}, core: core, vms: vms, scope: scope, database: database, app: app}
}

// capability_id: rainbond.vm-runtime.definitive-startup-rejection-cleanup
func TestVMAdmissionRejectionCleansOnlyCreatedMediaAndAllowsRetry(t *testing.T) {
	f := newRejectionFixture(t)
	deletes := 0
	f.core.PrependReactor("delete", "configmaps", func(action kt.Action) (bool, runtime.Object, error) {
		deletes++
		options := action.(kt.DeleteAction).GetDeleteOptions()
		ref := f.created[action.(kt.DeleteAction).GetName()]
		if options.Preconditions == nil || options.Preconditions.UID == nil || *options.Preconditions.UID != ref.UID || options.Preconditions.ResourceVersion == nil || *options.Preconditions.ResourceVersion != ref.ResourceVersion {
			t.Fatal("delete omitted exact observed UID/resourceVersion preconditions")
		}
		return false, nil, nil
	})
	rejected := apierrors.NewInvalid(schema.GroupKind{Group: "kubevirt.io", Kind: "VirtualMachine"}, "vm", field.ErrorList{field.Invalid(field.NewPath("spec", "memory"), "fixture", "rejected")})
	f.vms.EXPECT().Create(gomock.Any(), gomock.Any(), gomock.Any()).Return(nil, rejected)
	err := f.controller.startOne(f.app())
	var status apierrors.APIStatus
	if !stderrors.As(err, &status) || status.Status().Code != 422 {
		t.Fatal("typed admission rejection was lost")
	}
	if _, err := f.core.CoreV1().ConfigMaps(f.scope.Namespace).Get(context.Background(), "environment", metav1.GetOptions{}); !apierrors.IsNotFound(err) {
		t.Fatal("own renderer medium was left behind after definite rejection")
	}
	for _, name := range []string{"custom"} {
		if _, err := f.core.CoreV1().ConfigMaps(f.scope.Namespace).Get(context.Background(), name, metav1.GetOptions{}); err != nil {
			t.Fatal("custom medium was removed")
		}
	}
	for _, action := range f.core.Actions() {
		if action.GetVerb() == "delete" && action.GetResource().Resource != "configmaps" {
			t.Fatal("unrelated resource deleted")
		}
	}
	f.vms.EXPECT().Create(gomock.Any(), gomock.Any(), gomock.Any()).DoAndReturn(func(_ context.Context, vm *kv.VirtualMachine, _ metav1.CreateOptions) (*kv.VirtualMachine, error) {
		created := vm.DeepCopy()
		created.UID = "published-vm-uid"
		return created, nil
	})
	if err := f.controller.startOne(f.app()); err != nil {
		t.Fatal("same component cannot retry after known rejection", err)
	}
	if deletes != 1 {
		t.Fatal("success or custom media triggered additional cleanup")
	}
}

func assertRendererRetained(t *testing.T, f rejectionFixture) {
	t.Helper()
	if _, err := f.core.CoreV1().ConfigMaps(f.scope.Namespace).Get(context.Background(), "environment", metav1.GetOptions{}); err != nil {
		t.Fatal("unconfirmed publication media was removed")
	}
}

func countMediaDeletes(f rejectionFixture) int {
	count := 0
	for _, action := range f.core.Actions() {
		if action.GetVerb() == "delete" && action.GetResource().Resource == "configmaps" {
			count++
		}
	}
	return count
}

func knownRejection() error {
	return &apierrors.StatusError{ErrStatus: metav1.Status{Status: metav1.StatusFailure, Code: 422, Reason: metav1.StatusReasonInvalid}}
}

func TestVMStartupRejectionClassification(t *testing.T) {
	for _, tt := range []struct {
		name  string
		err   error
		clean bool
	}{
		{"bad request", &apierrors.StatusError{ErrStatus: metav1.Status{Code: 400, Reason: metav1.StatusReasonBadRequest}}, true},
		{"wrapped forbidden", fmt.Errorf("outer: %w", &apierrors.StatusError{ErrStatus: metav1.Status{Code: 403, Reason: metav1.StatusReasonForbidden}}), true},
		{"invalid", knownRejection(), true},
		{"timeout", context.DeadlineExceeded, false},
		{"plain admission text", fmt.Errorf("admission webhook denied request"), false},
		{"already exists", apierrors.NewAlreadyExists(schema.GroupResource{Resource: "virtualmachines"}, "vm"), false},
		{"server error", apierrors.NewInternalError(fmt.Errorf("fixed test error")), false},
		{"retryable", &apierrors.StatusError{ErrStatus: metav1.Status{Code: 429, Reason: metav1.StatusReasonTooManyRequests}}, false},
		{"mismatched reason", &apierrors.StatusError{ErrStatus: metav1.Status{Code: 400, Reason: metav1.StatusReasonInternalError}}, false},
	} {
		t.Run(tt.name, func(t *testing.T) {
			f := newRejectionFixture(t)
			f.vms.EXPECT().Create(gomock.Any(), gomock.Any(), gomock.Any()).Return(nil, tt.err)
			if err := f.controller.startOne(f.app()); err == nil {
				t.Fatal("VM rejection was swallowed")
			}
			if tt.clean {
				if countMediaDeletes(f) != 1 {
					t.Fatal("known rejection did not clean exact renderer medium")
				}
			} else {
				assertRendererRetained(t, f)
				if countMediaDeletes(f) != 0 || f.probeCalls() != 0 {
					t.Fatal("unknown result entered compensation")
				}
			}
		})
	}
}

func TestVMStartupRejectionPreservesChangedOrUnverifiableMedia(t *testing.T) {
	for _, change := range []string{"uid", "resourceVersion", "producer", "owner", "deleting", "missing response UID", "missing response RV"} {
		t.Run(change, func(t *testing.T) {
			f := newRejectionFixture(t)
			if change == "missing response UID" || change == "missing response RV" {
				f.setCreateResponse(func(cm *corev1.ConfigMap) *corev1.ConfigMap {
					out := cm.DeepCopy()
					if cm.Name == "environment" {
						if change == "missing response UID" {
							out.UID = ""
						} else {
							out.ResourceVersion = ""
						}
					}
					return out
				})
			}
			f.vms.EXPECT().Create(gomock.Any(), gomock.Any(), gomock.Any()).DoAndReturn(func(context.Context, *kv.VirtualMachine, metav1.CreateOptions) (*kv.VirtualMachine, error) {
				if change != "missing response UID" && change != "missing response RV" {
					cm, err := f.core.CoreV1().ConfigMaps(f.scope.Namespace).Get(context.Background(), "environment", metav1.GetOptions{})
					if err != nil {
						t.Fatal(err)
					}
					switch change {
					case "uid":
						cm.UID = "replacement-uid"
					case "resourceVersion":
						cm.ResourceVersion = "99"
					case "producer":
						cm.Annotations["rainbond.io/vm-startup-producer"] = "foreign-producer"
					case "owner":
						cm.OwnerReferences = []metav1.OwnerReference{{Kind: "VirtualMachine", Name: "foreign", UID: "foreign-uid"}}
					case "deleting":
						now := metav1.Now()
						cm.DeletionTimestamp = &now
					}
					if err := f.core.Tracker().Update(corev1.SchemeGroupVersion.WithResource("configmaps"), cm, f.scope.Namespace); err != nil {
						t.Fatal(err)
					}
				}
				return nil, knownRejection()
			})
			err := f.controller.startOne(f.app())
			if !stderrors.Is(err, vmrestore.ErrRestoreUnknown) {
				t.Fatal("unconfirmed cleanup lost unknown protection")
			}
			assertRendererRetained(t, f)
			if countMediaDeletes(f) != 0 {
				t.Fatal("changed medium was deleted")
			}
		})
	}
}

func TestVMStartupRejectionRequiresUnambiguousVMAbsence(t *testing.T) {
	for _, name := range []string{"existing VM", "nil result", "read error", "object and notfound", "create object and error"} {
		t.Run(name, func(t *testing.T) {
			f := newRejectionFixture(t)
			switch name {
			case "existing VM":
				f.setVMProbe(func() (*kv.VirtualMachine, error) {
					return &kv.VirtualMachine{ObjectMeta: metav1.ObjectMeta{Name: "vm", UID: "existing"}}, nil
				})
			case "nil result":
				f.setVMProbe(func() (*kv.VirtualMachine, error) { return nil, nil })
			case "read error":
				f.setVMProbe(func() (*kv.VirtualMachine, error) { return nil, context.DeadlineExceeded })
			case "object and notfound":
				f.setVMProbe(func() (*kv.VirtualMachine, error) {
					return &kv.VirtualMachine{ObjectMeta: metav1.ObjectMeta{UID: "unconfirmed-uid"}}, apierrors.NewNotFound(schema.GroupResource{Resource: "virtualmachines"}, "vm")
				})
			}
			var returned *kv.VirtualMachine
			if name == "create object and error" {
				returned = &kv.VirtualMachine{ObjectMeta: metav1.ObjectMeta{UID: "unconfirmed-uid"}}
			}
			f.vms.EXPECT().Create(gomock.Any(), gomock.Any(), gomock.Any()).Return(returned, knownRejection())
			if err := f.controller.startOne(f.app()); err == nil {
				t.Fatal("rejection was swallowed")
			}
			assertRendererRetained(t, f)
			if countMediaDeletes(f) != 0 {
				t.Fatal("VM absence was not proven before deletion")
			}
		})
	}
}

func TestVMStartupRejectionDeleteRaceAndTimeoutDoNotRetry(t *testing.T) {
	for _, name := range []string{"replacement", "timeout"} {
		t.Run(name, func(t *testing.T) {
			f := newRejectionFixture(t)
			f.vms.EXPECT().Create(gomock.Any(), gomock.Any(), gomock.Any()).Return(nil, knownRejection())
			f.core.PrependReactor("delete", "configmaps", func(action kt.Action) (bool, runtime.Object, error) {
				del := action.(kt.DeleteAction)
				options := del.GetDeleteOptions()
				ref := f.created[del.GetName()]
				if options.Preconditions == nil || options.Preconditions.UID == nil || *options.Preconditions.UID != ref.UID || options.Preconditions.ResourceVersion == nil || *options.Preconditions.ResourceVersion != ref.ResourceVersion {
					t.Fatal("delete lacks original UID/RV")
				}
				if name == "timeout" {
					return true, nil, context.DeadlineExceeded
				}
				object, getErr := f.core.Tracker().Get(corev1.SchemeGroupVersion.WithResource("configmaps"), f.scope.Namespace, del.GetName())
				if getErr != nil {
					t.Fatal(getErr)
				}
				cm := object.(*corev1.ConfigMap).DeepCopy()
				cm.UID = "replacement"
				cm.ResourceVersion = "99"
				if err := f.core.Tracker().Update(corev1.SchemeGroupVersion.WithResource("configmaps"), cm, f.scope.Namespace); err != nil {
					t.Fatal(err)
				}
				return true, nil, apierrors.NewConflict(schema.GroupResource{Resource: "configmaps"}, del.GetName(), fmt.Errorf("precondition conflict"))
			})
			if err := f.controller.startOne(f.app()); !stderrors.Is(err, vmrestore.ErrRestoreUnknown) {
				t.Fatal("failed delete released unknown protection")
			}
			assertRendererRetained(t, f)
			if countMediaDeletes(f) != 1 {
				t.Fatal("delete was retried or additional media were touched")
			}
		})
	}
}

func TestVMStartupRejectionNeverAdoptsPreexistingRendererMedia(t *testing.T) {
	f := newRejectionFixture(t)
	old := &corev1.ConfigMap{ObjectMeta: metav1.ObjectMeta{Name: "environment", Namespace: f.scope.Namespace, UID: "old-uid", ResourceVersion: "1", Annotations: map[string]string{"rainbond.io/vm-startup-producer": "older-publication"}}}
	if err := f.core.Tracker().Create(corev1.SchemeGroupVersion.WithResource("configmaps"), old, f.scope.Namespace); err != nil {
		t.Fatal(err)
	}
	if err := f.controller.startOne(f.app()); !stderrors.Is(err, vmrestore.ErrConflict) {
		t.Fatal("old medium was adopted", err)
	}
	assertRendererRetained(t, f)
	if countMediaDeletes(f) != 0 {
		t.Fatal("old medium was deleted")
	}
}

func TestSuccessfulVMSealDoesNotInvokeRejectionCompensation(t *testing.T) {
	f := newRejectionFixture(t)
	var created *kv.VirtualMachine
	f.vms.EXPECT().Create(gomock.Any(), gomock.Any(), gomock.Any()).DoAndReturn(func(_ context.Context, vm *kv.VirtualMachine, _ metav1.CreateOptions) (*kv.VirtualMachine, error) {
		cm, _ := f.core.CoreV1().ConfigMaps(f.scope.Namespace).Get(context.Background(), "environment", metav1.GetOptions{})
		cm.ResourceVersion = "99"
		if err := f.core.Tracker().Update(corev1.SchemeGroupVersion.WithResource("configmaps"), cm, f.scope.Namespace); err != nil {
			t.Fatal(err)
		}
		created = vm.DeepCopy()
		created.UID = "created-vm-uid"
		return created, nil
	})
	if err := f.controller.startOne(f.app()); err != nil {
		t.Fatal("successful sealing gained an RV restriction", err)
	}
	if _, err := vmrestore.NewStore(f.database).ReadVMStartup(context.Background(), f.core, f.scope, created); err != nil {
		t.Fatal("successful private source proof lost", err)
	}
	if countMediaDeletes(f) != 0 {
		t.Fatal("successful publication triggered compensation")
	}
}

func TestVMRejectionCleanupUsesRealKubevirtRESTErrorResults(t *testing.T) {
	f := newRejectionFixture(t)
	var posts, gets atomic.Int64
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.Header.Get("Authorization") != "" {
			t.Error("local regression unexpectedly used authentication")
		}
		w.Header().Set("Content-Type", "application/json")
		switch r.Method {
		case http.MethodPost:
			if posts.Add(1) == 1 {
				w.WriteHeader(http.StatusUnprocessableEntity)
				json.NewEncoder(w).Encode(&metav1.Status{TypeMeta: metav1.TypeMeta{Kind: "Status", APIVersion: "v1"}, Status: metav1.StatusFailure, Code: 422, Reason: metav1.StatusReasonInvalid, Message: "fixed admission rejection"})
				return
			}
			var vm kv.VirtualMachine
			if err := json.NewDecoder(r.Body).Decode(&vm); err != nil {
				t.Error("cannot decode local VM request")
				w.WriteHeader(400)
				return
			}
			vm.UID = "rest-published-vm-uid"
			vm.ResourceVersion = "1"
			w.WriteHeader(http.StatusCreated)
			json.NewEncoder(w).Encode(&vm)
		case http.MethodGet:
			gets.Add(1)
			w.WriteHeader(http.StatusNotFound)
			json.NewEncoder(w).Encode(&metav1.Status{TypeMeta: metav1.TypeMeta{Kind: "Status", APIVersion: "v1"}, Status: metav1.StatusFailure, Code: 404, Reason: metav1.StatusReasonNotFound, Message: "fixed VM absence"})
		default:
			w.WriteHeader(http.StatusMethodNotAllowed)
		}
	}))
	defer server.Close()
	client, err := kubecli.GetKubevirtClientFromRESTConfig(&rest.Config{Host: server.URL})
	if err != nil {
		t.Fatal(err)
	}
	f.controller.manager.kubevirtCli = client
	err = f.controller.startOne(f.app())
	var status apierrors.APIStatus
	if !stderrors.As(err, &status) || status.Status().Code != 422 {
		t.Fatal("real REST rejection lost status cause")
	}
	if _, err := f.core.CoreV1().ConfigMaps(f.scope.Namespace).Get(context.Background(), "environment", metav1.GetOptions{}); !apierrors.IsNotFound(err) {
		t.Fatal("real client error placeholders prevented cleanup")
	}
	if gets.Load() == 0 {
		t.Fatal("live VM absence was not checked")
	}
	if err := f.controller.startOne(f.app()); err != nil {
		t.Fatal("same SID REST retry failed", err)
	}
	if posts.Load() != 2 {
		t.Fatal("unexpected VM create retries")
	}
}

func addSecondRendererMedium(f rejectionFixture) v1.AppService {
	app := f.app()
	app.VMStartupHints.ConfigMaps = append(app.VMStartupHints.ConfigMaps, vmrestore.VMStartupConfigMap{VolumeName: "second", DiskName: "second", Name: "environment-second"})
	vm := app.GetVirtualMachine()
	vm.Spec.Template.Spec.Volumes = append(vm.Spec.Template.Spec.Volumes, kv.Volume{Name: "second", VolumeSource: kv.VolumeSource{ConfigMap: &kv.ConfigMapVolumeSource{LocalObjectReference: corev1.LocalObjectReference{Name: "environment-second"}}}})
	vm.Spec.Template.Spec.Domain.Devices.Disks = append(vm.Spec.Template.Spec.Domain.Devices.Disks, kv.Disk{Name: "second"})
	app.SetConfigMap(&corev1.ConfigMap{ObjectMeta: metav1.ObjectMeta{Name: "environment-second", Namespace: f.scope.Namespace}})
	return app
}

func TestVMStartupRejectionPreflightsWholeBatchAndStopsWhenVMAppears(t *testing.T) {
	for _, scenario := range []string{"one foreign before cleanup", "VM appears after first delete"} {
		t.Run(scenario, func(t *testing.T) {
			f := newRejectionFixture(t)
			app := addSecondRendererMedium(f)
			f.vms.EXPECT().Create(gomock.Any(), gomock.Any(), gomock.Any()).DoAndReturn(func(context.Context, *kv.VirtualMachine, metav1.CreateOptions) (*kv.VirtualMachine, error) {
				if scenario == "one foreign before cleanup" {
					object, err := f.core.Tracker().Get(corev1.SchemeGroupVersion.WithResource("configmaps"), f.scope.Namespace, "environment-second")
					if err != nil {
						t.Fatal(err)
					}
					cm := object.(*corev1.ConfigMap).DeepCopy()
					cm.UID = "foreign-uid"
					if err := f.core.Tracker().Update(corev1.SchemeGroupVersion.WithResource("configmaps"), cm, f.scope.Namespace); err != nil {
						t.Fatal(err)
					}
				}
				return nil, knownRejection()
			})
			if scenario == "VM appears after first delete" {
				f.core.PrependReactor("delete", "configmaps", func(kt.Action) (bool, runtime.Object, error) {
					f.setVMProbe(func() (*kv.VirtualMachine, error) {
						return &kv.VirtualMachine{ObjectMeta: metav1.ObjectMeta{Name: "vm", UID: "late-vm-uid"}}, nil
					})
					return false, nil, nil
				})
			}
			if err := f.controller.startOne(app); !stderrors.Is(err, vmrestore.ErrRestoreUnknown) {
				t.Fatal("partial or changed cleanup released protection")
			}
			want := 0
			if scenario == "VM appears after first delete" {
				want = 1
			}
			if countMediaDeletes(f) != want {
				t.Fatal("cleanup continued after observed uncertainty")
			}
			remaining := 0
			for _, name := range []string{"environment", "environment-second"} {
				if _, err := f.core.CoreV1().ConfigMaps(f.scope.Namespace).Get(context.Background(), name, metav1.GetOptions{}); err == nil {
					remaining++
				}
			}
			if remaining != 2-want {
				t.Fatal("unexpected renderer media removed")
			}
		})
	}
}

func TestVMStartupRejectionCancellationAndSealFailureKeepMedia(t *testing.T) {
	t.Run("canceled context", func(t *testing.T) {
		f := newRejectionFixture(t)
		ctx, cancel := context.WithCancel(context.Background())
		defer cancel()
		f.controller.ctx = ctx
		f.vms.EXPECT().Create(gomock.Any(), gomock.Any(), gomock.Any()).DoAndReturn(func(context.Context, *kv.VirtualMachine, metav1.CreateOptions) (*kv.VirtualMachine, error) {
			cancel()
			return nil, knownRejection()
		})
		if err := f.controller.startOne(f.app()); !stderrors.Is(err, vmrestore.ErrRestoreUnknown) {
			t.Fatal("canceled cleanup lost protection")
		}
		assertRendererRetained(t, f)
		if countMediaDeletes(f) != 0 {
			t.Fatal("canceled context deleted media")
		}
	})
	t.Run("VM created but seal fails", func(t *testing.T) {
		f := newRejectionFixture(t)
		f.vms.EXPECT().Create(gomock.Any(), gomock.Any(), gomock.Any()).DoAndReturn(func(_ context.Context, vm *kv.VirtualMachine, _ metav1.CreateOptions) (*kv.VirtualMachine, error) {
			object, err := f.core.Tracker().Get(corev1.SchemeGroupVersion.WithResource("configmaps"), f.scope.Namespace, "environment")
			if err != nil {
				t.Fatal(err)
			}
			cm := object.(*corev1.ConfigMap).DeepCopy()
			cm.Annotations["rainbond.io/vm-startup-producer"] = "foreign-after-vm-created"
			if err := f.core.Tracker().Update(corev1.SchemeGroupVersion.WithResource("configmaps"), cm, f.scope.Namespace); err != nil {
				t.Fatal(err)
			}
			created := vm.DeepCopy()
			created.UID = "created-vm-uid"
			return created, nil
		})
		if err := f.controller.startOne(f.app()); err == nil {
			t.Fatal("invalid startup seal was accepted")
		}
		assertRendererRetained(t, f)
		if countMediaDeletes(f) != 0 {
			t.Fatal("post-publication failure triggered compensation")
		}
	})
}

func TestVMStartupRejectionDoesNotAcceptErrorResultsWithEntityData(t *testing.T) {
	for _, vm := range []*kv.VirtualMachine{
		{ObjectMeta: metav1.ObjectMeta{Name: "vm"}},
		{ObjectMeta: metav1.ObjectMeta{Namespace: "team"}},
		{ObjectMeta: metav1.ObjectMeta{ResourceVersion: "9"}},
		{Spec: kv.VirtualMachineSpec{Template: &kv.VirtualMachineInstanceTemplateSpec{}}},
		{TypeMeta: metav1.TypeMeta{Kind: "Pod", APIVersion: "v1"}},
	} {
		f := newRejectionFixture(t)
		f.vms.EXPECT().Create(gomock.Any(), gomock.Any(), gomock.Any()).Return(vm, knownRejection())
		if err := f.controller.startOne(f.app()); err == nil {
			t.Fatal("contradictory create response was swallowed")
		}
		assertRendererRetained(t, f)
		if countMediaDeletes(f) != 0 {
			t.Fatal("response with entity data triggered cleanup")
		}
	}
}

type startupStatusEnvelope struct {
	cause    error
	status   metav1.Status
	timedOut bool
}

func (e startupStatusEnvelope) Error() string         { return "fixed status envelope" }
func (e startupStatusEnvelope) Unwrap() error         { return e.cause }
func (e startupStatusEnvelope) Status() metav1.Status { return e.status }
func (e startupStatusEnvelope) Timeout() bool         { return e.timedOut }

type startupUnknownAPIStatus struct{ status metav1.Status }

func (e startupUnknownAPIStatus) Error() string         { return "fixed explicit unknown status" }
func (e startupUnknownAPIStatus) Status() metav1.Status { return e.status }
func (e startupUnknownAPIStatus) Is(target error) bool  { return target == vmrestore.ErrRestoreUnknown }

func TestVMStartupRejectionMixedCreateErrorsKeepAllMedia(t *testing.T) {
	for _, cause := range []error{
		stderrors.Join(vmrestore.ErrRestoreUnknown, knownRejection()),
		startupUnknownAPIStatus{status: metav1.Status{Code: 422, Reason: metav1.StatusReasonInvalid}},
		fmt.Errorf("outer: %w", stderrors.Join(knownRejection(), context.DeadlineExceeded)),
		stderrors.Join(knownRejection(), context.Canceled),
		startupStatusEnvelope{cause: vmrestore.ErrRestoreUnknown, status: metav1.Status{Code: 422, Reason: metav1.StatusReasonInvalid}},
		startupStatusEnvelope{cause: knownRejection(), status: metav1.Status{Code: 422, Reason: metav1.StatusReasonInvalid}, timedOut: true},
	} {
		f := newRejectionFixture(t)
		f.vms.EXPECT().Create(gomock.Any(), gomock.Any(), gomock.Any()).Return(nil, cause)
		if err := f.controller.startOne(f.app()); err == nil {
			t.Fatal("mixed create failure was swallowed")
		}
		assertRendererRetained(t, f)
		if countMediaDeletes(f) != 0 || f.probeCalls() != 0 {
			t.Fatal("mixed create causes entered compensation")
		}
	}
}

func TestVMStartupRejectionMixedAbsenceErrorsKeepAllMedia(t *testing.T) {
	missing := apierrors.NewNotFound(schema.GroupResource{Group: "kubevirt.io", Resource: "virtualmachines"}, "vm")
	for _, cause := range []error{
		stderrors.Join(context.DeadlineExceeded, missing),
		startupUnknownAPIStatus{status: metav1.Status{Code: 404, Reason: metav1.StatusReasonNotFound}},
		fmt.Errorf("outer: %w", stderrors.Join(missing, vmrestore.ErrRestoreUnknown)),
		stderrors.Join(missing, context.Canceled),
		startupStatusEnvelope{cause: context.DeadlineExceeded, status: metav1.Status{Code: 404, Reason: metav1.StatusReasonNotFound}},
		startupStatusEnvelope{cause: missing, status: metav1.Status{Code: 404, Reason: metav1.StatusReasonNotFound}, timedOut: true},
	} {
		f := newRejectionFixture(t)
		f.setVMProbe(func() (*kv.VirtualMachine, error) {
			return &kv.VirtualMachine{TypeMeta: metav1.TypeMeta{Kind: "VirtualMachine", APIVersion: "kubevirt.io/v1"}}, cause
		})
		f.vms.EXPECT().Create(gomock.Any(), gomock.Any(), gomock.Any()).Return(nil, knownRejection())
		if err := f.controller.startOne(f.app()); !stderrors.Is(err, vmrestore.ErrRestoreUnknown) {
			t.Fatal("uncertain VM read lost protection")
		}
		assertRendererRetained(t, f)
		if countMediaDeletes(f) != 0 {
			t.Fatal("mixed absence causes authorized deletion")
		}
	}
}

func TestVMStartupRejectionSingleCauseWrappingStillCleansOwnMedia(t *testing.T) {
	f := newRejectionFixture(t)
	f.setVMProbe(func() (*kv.VirtualMachine, error) {
		return &kv.VirtualMachine{TypeMeta: metav1.TypeMeta{Kind: "VirtualMachine", APIVersion: "kubevirt.io/v1"}}, fmt.Errorf("outer: %w", apierrors.NewNotFound(schema.GroupResource{Resource: "virtualmachines"}, "vm"))
	})
	f.vms.EXPECT().Create(gomock.Any(), gomock.Any(), gomock.Any()).Return(nil, fmt.Errorf("outer: %w", knownRejection()))
	err := f.controller.startOne(f.app())
	var status apierrors.APIStatus
	if !stderrors.As(err, &status) || status.Status().Code != 422 {
		t.Fatal("single cause wrapping lost API status")
	}
	if countMediaDeletes(f) != 1 {
		t.Fatal("ordinary single-cause wrapping no longer authorizes exact cleanup")
	}
}

func TestStartOneRecoversOrphanVMEnvConfigMapWhenNoVMExists(t *testing.T) {
	f := newRejectionFixture(t)
	envName := fmt.Sprintf("vm-env-%s", f.scope.ServiceID)
	orphan := &corev1.ConfigMap{
		ObjectMeta: metav1.ObjectMeta{
			Name:            envName,
			Namespace:       f.scope.Namespace,
			UID:             "orphan-env-uid",
			ResourceVersion: "5",
			Annotations:     map[string]string{"rainbond.io/vm-startup-producer": "stale-attempt"},
		},
		Data: map[string]string{"rainbond.env": "OLD=1\n"},
	}
	if err := f.core.Tracker().Create(corev1.SchemeGroupVersion.WithResource("configmaps"), orphan, f.scope.Namespace); err != nil {
		t.Fatal(err)
	}

	app := f.app()
	app.VMStartupHints = &vmrestore.VMStartupHints{
		NoCloudVolumeName: "cloud",
		NoCloudDiskName:   "cloud",
		ConfigMaps:        []vmrestore.VMStartupConfigMap{{VolumeName: "rainbond-env", DiskName: "rainbond-env", Name: envName}},
	}
	app.GetVirtualMachine().Spec.Template.Spec.Volumes = []kv.Volume{
		{Name: "cloud", VolumeSource: kv.VolumeSource{CloudInitNoCloud: &kv.CloudInitNoCloudSource{UserData: "INITIALIZATION_TEST"}}},
		{Name: "rainbond-env", VolumeSource: kv.VolumeSource{ConfigMap: &kv.ConfigMapVolumeSource{LocalObjectReference: corev1.LocalObjectReference{Name: envName}}}},
	}
	app.GetVirtualMachine().Spec.Template.Spec.Domain.Devices.Disks = []kv.Disk{{Name: "cloud"}, {Name: "rainbond-env"}}
	app.SetConfigMap(&corev1.ConfigMap{
		ObjectMeta: metav1.ObjectMeta{
			Name:      envName,
			Namespace: f.scope.Namespace,
			Labels:    map[string]string{"creator": "Rainbond", "service_id": f.scope.ServiceID},
		},
		Data: map[string]string{"rainbond.env": "NEW=2\n"},
	})

	var created *kv.VirtualMachine
	f.vms.EXPECT().Create(gomock.Any(), gomock.Any(), gomock.Any()).DoAndReturn(func(_ context.Context, vm *kv.VirtualMachine, _ metav1.CreateOptions) (*kv.VirtualMachine, error) {
		created = vm.DeepCopy()
		created.UID = "recovered-vm-uid"
		return created, nil
	})

	if err := f.controller.startOne(app); err != nil {
		t.Fatalf("expected orphan vm-env configmap to be updated and start to succeed, got %v", err)
	}
	cm, err := f.core.CoreV1().ConfigMaps(f.scope.Namespace).Get(context.Background(), envName, metav1.GetOptions{})
	if err != nil {
		t.Fatal(err)
	}
	if cm.Data["rainbond.env"] != "NEW=2\n" {
		t.Fatalf("expected updated env data, got %q", cm.Data["rainbond.env"])
	}
	if cm.Labels["creator"] != "Rainbond" || cm.Labels["service_id"] != f.scope.ServiceID {
		t.Fatalf("expected recovered vm-env configmap to carry Rainbond GC labels, got %#v", cm.Labels)
	}
	if _, err := vmrestore.NewStore(f.database).ReadVMStartup(context.Background(), f.core, f.scope, created); err != nil {
		t.Fatalf("expected recovered startup to seal cleanly, got %v", err)
	}
}

func TestStartOneRejectsExistingVMEnvConfigMapWhenVMExists(t *testing.T) {
	f := newRejectionFixture(t)
	envName := fmt.Sprintf("vm-env-%s", f.scope.ServiceID)
	existing := &corev1.ConfigMap{
		ObjectMeta: metav1.ObjectMeta{
			Name:            envName,
			Namespace:       f.scope.Namespace,
			UID:             "live-env-uid",
			ResourceVersion: "5",
			Labels:          map[string]string{"creator": "Rainbond", "service_id": f.scope.ServiceID},
			Annotations:     map[string]string{"rainbond.io/vm-startup-producer": "live-attempt"},
		},
		Data: map[string]string{"rainbond.env": "LIVE=1\n"},
	}
	if err := f.core.Tracker().Create(corev1.SchemeGroupVersion.WithResource("configmaps"), existing, f.scope.Namespace); err != nil {
		t.Fatal(err)
	}
	f.setVMProbe(func() (*kv.VirtualMachine, error) {
		return &kv.VirtualMachine{ObjectMeta: metav1.ObjectMeta{Name: "vm", Namespace: f.scope.Namespace, UID: "live-vm-uid"}}, nil
	})

	app := f.app()
	app.VMStartupHints = &vmrestore.VMStartupHints{
		NoCloudVolumeName: "cloud",
		NoCloudDiskName:   "cloud",
		ConfigMaps:        []vmrestore.VMStartupConfigMap{{VolumeName: "rainbond-env", DiskName: "rainbond-env", Name: envName}},
	}
	app.GetVirtualMachine().Spec.Template.Spec.Volumes = []kv.Volume{
		{Name: "cloud", VolumeSource: kv.VolumeSource{CloudInitNoCloud: &kv.CloudInitNoCloudSource{UserData: "INITIALIZATION_TEST"}}},
		{Name: "rainbond-env", VolumeSource: kv.VolumeSource{ConfigMap: &kv.ConfigMapVolumeSource{LocalObjectReference: corev1.LocalObjectReference{Name: envName}}}},
	}
	app.GetVirtualMachine().Spec.Template.Spec.Domain.Devices.Disks = []kv.Disk{{Name: "cloud"}, {Name: "rainbond-env"}}
	app.SetConfigMap(&corev1.ConfigMap{
		ObjectMeta: metav1.ObjectMeta{Name: envName, Namespace: f.scope.Namespace},
		Data:       map[string]string{"rainbond.env": "NEW=2\n"},
	})

	if err := f.controller.startOne(app); !stderrors.Is(err, vmrestore.ErrConflict) {
		t.Fatalf("expected ErrConflict when VM already exists, got %v", err)
	}
	cm, err := f.core.CoreV1().ConfigMaps(f.scope.Namespace).Get(context.Background(), envName, metav1.GetOptions{})
	if err != nil {
		t.Fatal(err)
	}
	if cm.Data["rainbond.env"] != "LIVE=1\n" {
		t.Fatalf("expected existing live vm-env configmap not to be modified, got %q", cm.Data["rainbond.env"])
	}
}
