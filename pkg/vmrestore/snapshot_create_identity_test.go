package vmrestore

import (
	"context"
	"errors"
	"reflect"
	"strings"
	"sync"
	"sync/atomic"
	"testing"
	"time"

	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/apimachinery/pkg/apis/meta/v1/unstructured"
	"k8s.io/apimachinery/pkg/runtime"
	"k8s.io/apimachinery/pkg/types"
	dynamicfake "k8s.io/client-go/dynamic/fake"
	kubefake "k8s.io/client-go/kubernetes/fake"
	kv "kubevirt.io/api/core/v1"
	native "kubevirt.io/api/snapshot/v1beta1"
)

type snapshotStartupFixture struct {
	vm      *kv.VirtualMachine
	core    *kubefake.Clientset
	dynamic *dynamicfake.FakeDynamicClient
	reads   atomic.Int32
}

// wireSnapshotStartup uses the ordinary private publication/reader contract;
// no snapshot identity or qualification is inserted by the test.
func wireSnapshotStartup(t *testing.T, engine *SnapshotEngine, backend *fakeSnapshotBackend, scope Scope, publish bool) *snapshotStartupFixture {
	t.Helper()
	vm := nativeAsVM(backend.fixture.content.Spec.Source.VirtualMachine).DeepCopy()
	vm.UID = ""
	vm.ResourceVersion = "1"
	strategy := kv.RunStrategyHalted
	if backend.running {
		strategy = kv.RunStrategyAlways
	}
	vm.Spec.RunStrategy = &strategy
	vm.Spec.Template.Spec.Domain.Firmware = &kv.Firmware{UUID: "11111111-1111-4111-8111-111111111111"}
	// Ordinary RAW imports need no bootstrap medium for this regression.
	vm.Spec.Template.Spec.Volumes = vm.Spec.Template.Spec.Volumes[:1]
	vm.Spec.Template.Spec.Domain.Devices.Disks = vm.Spec.Template.Spec.Domain.Devices.Disks[:1]
	publication, err := PrepareNewVMStartup(scope, vm, VMStartupHints{})
	if err != nil {
		t.Fatal(err)
	}
	vm.UID = types.UID(backend.fixture.intent.SourceVM.UID)
	f := &snapshotStartupFixture{vm: vm, core: kubefake.NewSimpleClientset()}
	if publish {
		if err = engine.store.SealNewVMStartup(context.Background(), f.core, vm, *publication); err != nil {
			t.Fatal(err)
		}
	}
	u, err := EncodeRuntimeVM(vm)
	if err != nil {
		t.Fatal(err)
	}
	f.dynamic = dynamicfake.NewSimpleDynamicClient(runtime.NewScheme(), u)
	backend.fixture.content.Spec.Source.VirtualMachine = &native.VirtualMachine{ObjectMeta: vm.ObjectMeta, Spec: vm.Spec}
	engine.Identity = &SnapshotFirmwareMaterializer{Store: engine.store, Dynamic: f.dynamic, ProveStartup: func(ctx context.Context, actualScope Scope, actual *kv.VirtualMachine, _ string) (RestoreStartupPolicy, error) {
		f.reads.Add(1)
		return engine.store.ReadVMStartup(ctx, f.core, actualScope, actual)
	}}
	return f
}

func stoppedSnapshotStartupFixture(t *testing.T, publish bool) (*SnapshotEngine, *fakeSnapshotBackend, Scope, SnapshotOperationDTO, *snapshotStartupFixture) {
	t.Helper()
	engine, backend, scope := snapshotEngineFixture(t)
	backend.stopped, backend.running = true, false
	startup := wireSnapshotStartup(t, engine, backend, scope, publish)
	prepared := enginePrepare(t, engine, scope, backend)
	backend.fixture.snapshot.Annotations[SnapshotCoreAnnotation] = prepared.CoreHash
	return engine, backend, scope, prepared, startup
}

// capability_id: rainbond.vm-snapshot.stopped-create-startup-identity
func TestStoppedSnapshotCreateSupportsManagedNativeRestore(t *testing.T) {
	f := newManagedNativeSnapshotFixture(t, true)
	result, err := f.engine.Start(context.Background(), f.scope, "snapshot-a", "restore-stopped")
	if err != nil || result.Complete || !result.RequiresAdvance || f.backend.creates != 1 {
		current, _ := f.managed.Store.ReadOnly(f.scope, "operation-a")
		t.Fatalf("ready offline snapshot could not enter managed native restore: result=%+v err=%v snapshot_identity=%+v", result, err, current.Receipt.SnapshotIdentity)
	}
	if f.snapshots.halts != 0 {
		t.Fatal("already-stopped snapshot unnecessarily halted the source")
	}
}

// capability_id: rainbond.vm-snapshot.stopped-create-startup-identity
func TestStoppedSnapshotCreateRejectsMissingStartupBeforeNativeClaim(t *testing.T) {
	engine, backend, scope, prepared, startup := stoppedSnapshotStartupFixture(t, false)
	before, _ := engine.store.ReadOnly(scope, prepared.OperationID)
	_, err := engine.Create(context.Background(), scope, engineAction("create", prepared))
	current, _ := engine.store.ReadOnly(scope, prepared.OperationID)
	if !errors.Is(err, ErrSnapshotConfig) || backend.creates != 0 || startup.reads.Load() != 1 || current.Receipt.SnapshotIdentity != nil || current.Receipt.Steps["snapshot-create-intent"].Applied || current.State.ControlRevision != before.State.ControlRevision || current.State.Fence == nil {
		t.Fatal("unpublished startup produced a native snapshot or private authority", err, backend.creates, startup.reads.Load())
	}
}

// capability_id: rainbond.vm-snapshot.stopped-create-startup-identity
func TestStoppedSnapshotCreateRejectsChangedPublishedSource(t *testing.T) {
	for _, changed := range []string{"source-uid", "firmware-uuid"} {
		t.Run(changed, func(t *testing.T) {
			engine, backend, scope, prepared, startup := stoppedSnapshotStartupFixture(t, true)
			u, err := startup.dynamic.Resource(restoreVMGVR).Namespace(scope.Namespace).Get(context.Background(), startup.vm.Name, metav1.GetOptions{})
			if err != nil {
				t.Fatal(err)
			}
			if changed == "source-uid" {
				u.SetUID("replacement-source-vm")
			} else if err := unstructured.SetNestedField(u.Object, "", "spec", "template", "spec", "domain", "firmware", "uuid"); err != nil {
				t.Fatal(err)
			}
			if _, err := startup.dynamic.Resource(restoreVMGVR).Namespace(scope.Namespace).Update(context.Background(), u, metav1.UpdateOptions{}); err != nil {
				t.Fatal(err)
			}
			startup.dynamic.ClearActions()
			before, _ := engine.store.ReadOnly(scope, prepared.OperationID)
			if _, err := engine.Create(context.Background(), scope, engineAction("create", prepared)); !errors.Is(err, ErrConflict) {
				t.Fatal("unproven stopped source was accepted", err)
			}
			after, _ := engine.store.ReadOnly(scope, prepared.OperationID)
			if backend.creates != 0 || after.Receipt.SnapshotIdentity != nil || after.State.ControlRevision != before.State.ControlRevision {
				t.Fatal("source mismatch changed authority or created a snapshot")
			}
			for _, action := range startup.dynamic.Actions() {
				if action.GetVerb() != "get" {
					t.Fatal("source mismatch was repaired instead of rejected")
				}
			}
		})
	}
}

// capability_id: rainbond.vm-snapshot.stopped-create-startup-identity
func TestStoppedSnapshotCreateWaitsForUnsettledIdentity(t *testing.T) {
	for _, cause := range []error{ErrRestorePending, ErrRestoreUnknown, ErrRestoreCapability, ErrConflict} {
		t.Run(cause.Error(), func(t *testing.T) {
			engine, backend, scope, prepared, _ := stoppedSnapshotStartupFixture(t, true)
			engine.Identity.ProveStartup = func(context.Context, Scope, *kv.VirtualMachine, string) (RestoreStartupPolicy, error) {
				return RestoreStartupPolicy{}, cause
			}
			got, err := engine.Create(context.Background(), scope, engineAction("create", prepared))
			if errors.Is(cause, ErrRestorePending) || errors.Is(cause, ErrRestoreUnknown) {
				want := "vm_snapshot_identity_pending"
				if errors.Is(cause, ErrRestoreUnknown) {
					want = "vm_snapshot_identity_outcome_unknown"
				}
				if err != nil || got.ErrorCode != want || got.ReadyToUse || got.Coverage.Complete {
					t.Fatal("unsettled identity lost its safe pending response", got, err)
				}
			} else if errors.Is(cause, ErrRestoreCapability) {
				if !errors.Is(err, ErrSnapshotConfig) {
					t.Fatal(err)
				}
			} else if !errors.Is(err, cause) {
				t.Fatal(err)
			}
			current, _ := engine.store.ReadOnly(scope, prepared.OperationID)
			if backend.creates != 0 || current.Receipt.Steps["snapshot-create-intent"].Applied || current.State.Fence == nil {
				t.Fatal("identity failure reached native Create")
			}
		})
	}
}

// capability_id: rainbond.vm-snapshot.stopped-create-startup-identity
func TestStoppedSnapshotCreatePinsOnceAndReplayStaysReadOnly(t *testing.T) {
	engine, backend, scope, prepared, startup := stoppedSnapshotStartupFixture(t, true)
	request := engineAction("create", prepared)
	got, err := engine.Create(context.Background(), scope, request)
	if err != nil || !got.ReadyToUse || backend.creates != 1 {
		t.Fatal(got, err, backend.creates)
	}
	before, _ := engine.store.ReadOnly(scope, request.OperationID)
	identity := before.Receipt.SnapshotIdentity
	if identity == nil || !identity.Pinned || identity.Startup == nil || identity.Startup.ProducerUID != before.State.StartupOperationID || startup.reads.Load() != 1 {
		t.Fatal("offline Create did not capture actual publication authority", identity)
	}
	startup.dynamic.ClearActions()
	if _, err = engine.Create(context.Background(), scope, request); err != nil {
		t.Fatal(err)
	}
	after, _ := engine.store.ReadOnly(scope, request.OperationID)
	if backend.creates != 1 || startup.reads.Load() != 1 || after.State.ControlRevision != before.State.ControlRevision || len(startup.dynamic.Actions()) != 0 {
		t.Fatal("completed Create replay repeated identity or snapshot side effects")
	}
}

// capability_id: rainbond.vm-snapshot.stopped-create-startup-identity
func TestSnapshotCreatePreservesIdentityPinnedByHalt(t *testing.T) {
	engine, _, scope, prepared, startup := stoppedSnapshotStartupFixture(t, true)
	if _, err := engine.Halt(context.Background(), scope, engineAction("halt", prepared)); err != nil {
		t.Fatal(err)
	}
	before, _ := engine.store.ReadOnly(scope, prepared.OperationID)
	if _, err := engine.Create(context.Background(), scope, engineAction("create", prepared)); err != nil {
		t.Fatal(err)
	}
	after, _ := engine.store.ReadOnly(scope, prepared.OperationID)
	if startup.reads.Load() != 1 || before.Receipt.SnapshotIdentity == nil || !reflect.DeepEqual(before.Receipt.SnapshotIdentity, after.Receipt.SnapshotIdentity) {
		t.Fatal("Create replaced previously pinned startup authority")
	}
	for _, action := range startup.dynamic.Actions() {
		if action.GetVerb() != "get" {
			t.Fatal("identity revalidation wrote the source", action.GetVerb())
		}
	}
}

// capability_id: rainbond.vm-snapshot.stopped-create-startup-identity
func TestSnapshotCreateDoesNotEnrichLegacyPinnedIdentity(t *testing.T) {
	for _, pinned := range []bool{false, true} {
		t.Run(map[bool]string{false: "partial", true: "pinned"}[pinned], func(t *testing.T) {
			engine, backend, scope, prepared, startup := stoppedSnapshotStartupFixture(t, true)
			_, err := engine.mutate(scope, prepared.OperationID, "fixture-legacy-firmware", strings.Repeat("a", 64), func(c Current) (Mutation, error) {
				c.Receipt.SnapshotIdentity = &SnapshotFirmwareIdentity{VM: c.Receipt.Snapshot.SourceVM, VMResourceVersion: "1", FirmwareUUID: string(startup.vm.Spec.Template.Spec.Domain.Firmware.UUID), Pinned: pinned}
				return Mutation{State: c.State, Receipt: c.Receipt}, nil
			})
			if err != nil {
				t.Fatal(err)
			}
			before, _ := engine.store.ReadOnly(scope, prepared.OperationID)
			_, err = engine.Create(context.Background(), scope, engineAction("create", prepared))
			after, _ := engine.store.ReadOnly(scope, prepared.OperationID)
			if !errors.Is(err, ErrSnapshotConfig) || backend.creates != 0 || startup.reads.Load() != 0 || after.State.ControlRevision != before.State.ControlRevision || after.Receipt.SnapshotIdentity.Startup != nil {
				t.Fatal("firmware-only legacy proof was adopted or enriched", err)
			}
		})
	}
}

type countingSnapshotCreate struct {
	SnapshotBackend
	calls int
}

func (b *countingSnapshotCreate) Create(ctx context.Context, scope Scope, intent SnapshotIntent, operationID, coreHash string) (ObjectRef, error) {
	b.calls++
	return b.SnapshotBackend.Create(ctx, scope, intent, operationID, coreHash)
}

// capability_id: rainbond.vm-snapshot.stopped-create-startup-identity
func TestSnapshotCreateDoesNotBackfillLegacyNativeOutcomes(t *testing.T) {
	for _, complete := range []bool{false, true} {
		t.Run(map[bool]string{false: "unsettled", true: "completed"}[complete], func(t *testing.T) {
			engine, backend, scope := snapshotEngineFixture(t)
			backend.stopped, backend.running = true, false
			prepared := enginePrepare(t, engine, scope, backend)
			backend.fixture.snapshot.Annotations[SnapshotCoreAnnotation] = prepared.CoreHash
			counted := &countingSnapshotCreate{SnapshotBackend: backend}
			engine.backend = counted
			if !complete {
				backend.createError = ErrRestoreUnknown
			}
			request := engineAction("create", prepared)
			if _, err := engine.Create(context.Background(), scope, request); complete && err != nil || !complete && !errors.Is(err, ErrRestoreUnknown) {
				t.Fatal(err)
			}
			before, _ := engine.store.ReadOnly(scope, prepared.OperationID)
			startup := wireSnapshotStartup(t, engine, backend, scope, false)
			got, err := engine.Create(context.Background(), scope, request)
			if complete && err != nil || !complete && !errors.Is(err, ErrSnapshotPending) {
				t.Fatal("legacy outcome changed", got.ErrorCode, err)
			}
			after, _ := engine.store.ReadOnly(scope, prepared.OperationID)
			if counted.calls != 1 || startup.reads.Load() != 0 || after.State.ControlRevision != before.State.ControlRevision || after.Receipt.SnapshotIdentity != nil {
				t.Fatal("legacy native outcome acquired a later identity or repeated Create")
			}
			request.RequestID = "different-create"
			if _, err = engine.Create(context.Background(), scope, request); !errors.Is(err, ErrConflict) {
				t.Fatal("legacy request hash changed", err)
			}
		})
	}
}

// capability_id: rainbond.vm-snapshot.stopped-create-startup-identity
func TestSnapshotCreateIdentityMutationRechecksConcurrentClaimAndCancel(t *testing.T) {
	for _, action := range []string{"native-claim", "cancel", "cancel-finalize"} {
		t.Run(action, func(t *testing.T) {
			engine, backend, scope, prepared, _ := stoppedSnapshotStartupFixture(t, true)
			counted := &countingSnapshotCreate{SnapshotBackend: backend}
			engine.backend = counted
			prove := engine.Identity.ProveStartup
			entered, release := make(chan struct{}), make(chan struct{})
			var once sync.Once
			releasePin := func() { once.Do(func() { close(release) }) }
			defer releasePin()
			engine.Identity.ProveStartup = func(ctx context.Context, actualScope Scope, vm *kv.VirtualMachine, firmware string) (RestoreStartupPolicy, error) {
				policy, err := prove(ctx, actualScope, vm, firmware)
				close(entered)
				<-release
				return policy, err
			}
			type result struct {
				dto SnapshotOperationDTO
				err error
			}
			done := make(chan result, 1)
			request := engineAction("create", prepared)
			go func() { dto, err := engine.Create(context.Background(), scope, request); done <- result{dto, err} }()
			select {
			case <-entered:
			case <-time.After(5 * time.Second):
				t.Fatal("startup proof did not reach race gate")
			}
			if action == "native-claim" {
				// Model a native claim issued by the old API during a rolling update.
				legacy := NewSnapshotEngine(engine.store, counted)
				backend.createError = ErrRestoreUnknown
				if _, err := legacy.Create(context.Background(), scope, request); !errors.Is(err, ErrRestoreUnknown) {
					t.Fatal(err)
				}
			} else {
				if _, err := engine.Cancel(context.Background(), scope, engineAction("cancel", prepared)); err != nil {
					t.Fatal(err)
				}
				if action == "cancel-finalize" {
					ack := engineAction("finalize", prepared)
					ack.AckKind, ack.DocumentHash = "cancelled", strings.Repeat("e", 64)
					if _, err := engine.Finalize(context.Background(), scope, ack); err != nil {
						t.Fatal(err)
					}
				}
			}
			before, _ := engine.store.ReadOnly(scope, prepared.OperationID)
			releasePin()
			var got result
			select {
			case got = <-done:
			case <-time.After(5 * time.Second):
				t.Fatal("Create did not resolve race gate")
			}
			if action == "native-claim" && (got.err != nil || got.dto.ErrorCode != "vm_snapshot_identity_outcome_unknown") {
				t.Fatal("old native claim did not remain protected", got.err, got.dto.ErrorCode)
			}
			if action == "cancel" && !errors.Is(got.err, ErrConflict) {
				t.Fatal("cancelled snapshot continued identity capture", got.err)
			}
			if action == "cancel-finalize" && !errors.Is(got.err, ErrBusy) {
				t.Fatal("released snapshot continued identity capture", got.err)
			}
			after, _ := engine.store.ReadOnly(scope, prepared.OperationID)
			wantCreates := 0
			if action == "native-claim" {
				wantCreates = 1
			}
			if after.Receipt.SnapshotIdentity != nil || after.State.ControlRevision != before.State.ControlRevision || counted.calls != wantCreates {
				t.Fatal("identity was backfilled after a native claim or cancellation")
			}
		})
	}
}
