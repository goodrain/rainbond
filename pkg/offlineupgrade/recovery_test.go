package offlineupgrade

import (
	"context"
	"encoding/json"
	"errors"
	"strings"
	"sync"
	"sync/atomic"
	"testing"
	"time"

	"github.com/goodrain/rainbond/pkg/offlinebundle"
	batchv1 "k8s.io/api/batch/v1"
	coordinationv1 "k8s.io/api/coordination/v1"
	corev1 "k8s.io/api/core/v1"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
)

func recoveryPlan(t *testing.T, s *Service) *Plan {
	t.Helper()
	id := newID()
	manifest := &offlinebundle.Manifest{Kind: offlinebundle.KindPlatform, Protocol: 1, Version: "v6.12.0", PlatformRange: ">=6.12.0 <6.13.0", Components: map[string]offlinebundle.Image{"rbd-worker": {Reference: "registry.invalid/rbd-worker:v6.12.0@sha256:" + strings.Repeat("a", 64)}}}
	if err := s.create(context.Background(), "package", id, Package{ID: id, Status: "ready", Kind: manifest.Kind, Version: manifest.Version, Manifest: manifest, ManifestSHA256: strings.Repeat("b", 64)}); err != nil {
		t.Fatal(err)
	}
	plan, err := s.CreatePlan(context.Background(), id, "platform")
	if err != nil || !plan.CanExecute {
		t.Fatalf("plan: %#v %v", plan, err)
	}
	return plan
}

func fakeOperationJob(t *testing.T, s *Service, id string, attempt int, terminal bool) {
	t.Helper()
	job := &batchv1.Job{ObjectMeta: metav1.ObjectMeta{Name: operationJobName(id, attempt), Namespace: s.Config.Namespace, Labels: map[string]string{"rainbond.io/offline-operation": id}}}
	if terminal {
		job.Status.Conditions = []batchv1.JobCondition{{Type: batchv1.JobFailed, Status: corev1.ConditionTrue}}
	}
	if _, err := s.Kube.BatchV1().Jobs(s.Config.Namespace).Create(context.Background(), job, metav1.CreateOptions{}); err != nil {
		t.Fatal(err)
	}
}

// capability_id: rainbond.offline.execution-recovery
func TestPendingRetryCannotCreateConcurrentExecutionAttempt(t *testing.T) {
	s := testService(t)
	id := newID()
	record := storedOperation{Operation: Operation{ID: id, Attempt: 1, Status: "pending", Phase: "submitted"}}
	if err := s.create(context.Background(), "operation", id, record); err != nil {
		t.Fatal(err)
	}
	fakeOperationJob(t, s, id, 1, false)
	called := false
	s.Submit = func(context.Context, *Operation) error { called = true; return nil }
	got, err := s.Retry(context.Background(), id)
	if err != nil || got.Attempt != 1 || called {
		t.Fatalf("pending live execution was duplicated: %#v %v submitted=%v", got, err, called)
	}
}

// capability_id: rainbond.offline.execution-recovery
func TestSameKeyRecoversCrashAfterRecordBeforeSubmission(t *testing.T) {
	s := testService(t)
	plan := recoveryPlan(t, s)
	key := "recover-crash-after-record"
	id := fingerprint(key)[:32]
	if err := s.create(context.Background(), "operation", id, storedOperation{Operation: Operation{ID: id, PackageID: plan.PackageID, Action: plan.Action, Status: "pending", Phase: "pending", Attempt: 1, Plan: *plan}}); err != nil {
		t.Fatal(err)
	}
	if err := s.acquire(context.Background(), id); err != nil {
		t.Fatal(err)
	}
	var calls atomic.Int32
	s.Submit = func(context.Context, *Operation) error { calls.Add(1); return nil }
	got, err := s.CreateOperation(context.Background(), plan.ID, key)
	if err != nil || got.ID != id || got.Attempt != 1 || calls.Load() != 1 {
		t.Fatalf("record was not resumed: %#v %v calls=%d", got, err, calls.Load())
	}
	if _, err := s.CreateOperation(context.Background(), plan.ID, key); err != nil || calls.Load() != 1 {
		t.Fatalf("resumed submission was duplicated: %v %d", err, calls.Load())
	}
}

// capability_id: rainbond.offline.execution-recovery
func TestConcurrentSameKeySubmissionRetainsWinningLease(t *testing.T) {
	s := testService(t)
	plan := recoveryPlan(t, s)
	key := "concurrent-same-operation-key"
	id := fingerprint(key)[:32]
	var calls atomic.Int32
	s.Submit = func(context.Context, *Operation) error { calls.Add(1); time.Sleep(10 * time.Millisecond); return nil }
	var wg sync.WaitGroup
	errs := make(chan error, 8)
	for i := 0; i < 8; i++ {
		wg.Add(1)
		go func() { defer wg.Done(); _, err := s.CreateOperation(context.Background(), plan.ID, key); errs <- err }()
	}
	wg.Wait()
	close(errs)
	for err := range errs {
		if err != nil {
			t.Fatal(err)
		}
	}
	lease, err := s.Kube.CoordinationV1().Leases(s.Config.Namespace).Get(context.Background(), "rbd-offline-operation", metav1.GetOptions{})
	if err != nil || lease.Spec.HolderIdentity == nil || *lease.Spec.HolderIdentity != id || calls.Load() != 1 {
		t.Fatalf("concurrent admission lost ownership: %#v %v calls=%d", lease, err, calls.Load())
	}
}

// capability_id: rainbond.offline.execution-recovery
func TestStaleExecutionAttemptCannotWriteOrRelease(t *testing.T) {
	s := testService(t)
	id := newID()
	record := storedOperation{Operation: Operation{ID: id, Attempt: 2, Status: "running", Phase: "verified"}}
	if err := s.create(context.Background(), "operation", id, record); err != nil {
		t.Fatal(err)
	}
	if err := s.acquire(context.Background(), id); err != nil {
		t.Fatal(err)
	}
	stale := WithOperationAttempt(context.Background(), id, 1)
	for _, action := range []func() error{func() error { return s.progress(stale, id, "completed", "old") }, func() error { return s.fail(stale, id, errors.New("old failure")) }, func() error { return s.finish(stale, id) }, func() error { return s.release(stale, id) }} {
		if err := action(); !errors.Is(err, ErrConflict) {
			t.Fatalf("stale attempt write was not fenced: %v", err)
		}
	}
	var got storedOperation
	if err := s.read(context.Background(), "operation", id, &got); err != nil || got.Attempt != 2 || got.Status != "running" || got.Phase != "verified" {
		t.Fatalf("new execution state was corrupted: %#v %v", got, err)
	}
}

// capability_id: rainbond.offline.execution-recovery
func TestOrphanedAdmissionLeaseCanRecoverOnlyWithoutLiveJobs(t *testing.T) {
	s := testService(t)
	orphan := newID()
	other := newID()
	duration := int32(180)
	if _, err := s.Kube.CoordinationV1().Leases(s.Config.Namespace).Create(context.Background(), &coordinationv1.Lease{ObjectMeta: metav1.ObjectMeta{Name: "rbd-offline-operation"}, Spec: coordinationv1.LeaseSpec{HolderIdentity: &orphan, LeaseDurationSeconds: &duration}}, metav1.CreateOptions{}); err != nil {
		t.Fatal(err)
	}
	fakeOperationJob(t, s, orphan, 1, false)
	if err := s.acquire(context.Background(), other); !errors.Is(err, ErrConflict) {
		t.Fatal("lease stolen from live executor with missing record")
	}
	if err := s.Kube.BatchV1().Jobs(s.Config.Namespace).Delete(context.Background(), operationJobName(orphan, 1), metav1.DeleteOptions{}); err != nil {
		t.Fatal(err)
	}
	if err := s.acquire(context.Background(), other); err != nil {
		t.Fatal("orphaned lease could not be recovered", err)
	}
}

// capability_id: rainbond.offline.execution-recovery
func TestConcurrentFailedRetryAdvancesAttemptOnlyOnce(t *testing.T) {
	s := testService(t)
	id := newID()
	record := storedOperation{Operation: Operation{ID: id, Attempt: 1, Status: "failed"}}
	if err := s.create(context.Background(), "operation", id, record); err != nil {
		t.Fatal(err)
	}
	fakeOperationJob(t, s, id, 1, true)
	var calls atomic.Int32
	s.Submit = func(ctx context.Context, op *Operation) error {
		calls.Add(1)
		_, err := s.Kube.BatchV1().Jobs(s.Config.Namespace).Create(ctx, &batchv1.Job{ObjectMeta: metav1.ObjectMeta{Name: operationJobName(op.ID, op.Attempt), Labels: map[string]string{"rainbond.io/offline-operation": op.ID}}}, metav1.CreateOptions{})
		return err
	}
	var wg sync.WaitGroup
	for i := 0; i < 4; i++ {
		wg.Add(1)
		go func() { defer wg.Done(); _, _ = s.Retry(context.Background(), id) }()
	}
	wg.Wait()
	var got storedOperation
	if err := s.read(context.Background(), "operation", id, &got); err != nil {
		t.Fatal(err)
	}
	if got.Attempt != 2 || calls.Load() != 1 {
		data, _ := json.Marshal(got)
		t.Fatalf("retry raced into extra attempts: %s calls=%d", data, calls.Load())
	}
}

// capability_id: rainbond.offline.execution-recovery
func TestRetryDelegatesPartiallyAppliedBaselineChecksToExecutor(t *testing.T) {
	s := testService(t)
	id := newID()
	// A component was already patched by this operation. Reapplying the plan's
	// initial full-baseline fingerprint would prevent every legitimate retry.
	record := storedOperation{Operation: Operation{ID: id, Attempt: 1, Action: "platform", Status: "partial_failed", Phase: "component_rbd-worker", Steps: []Step{{Name: "component_rbd-worker", Status: "completed"}}, Plan: Plan{ID: newID(), PackageID: newID(), SourceID: "original-baseline-before-own-patch"}}}
	if err := s.create(context.Background(), "operation", id, record); err != nil {
		t.Fatal(err)
	}
	fakeOperationJob(t, s, id, 1, true)
	called := false
	s.Submit = func(context.Context, *Operation) error { called = true; return nil }
	op, err := s.Retry(context.Background(), id)
	if err != nil || !called || op.Attempt != 2 {
		t.Fatalf("partially applied operation cannot resume: %#v %v", op, err)
	}
}

// capability_id: rainbond.offline.execution-recovery
func TestStatusReadRecoversUnsubmittedDurableRecord(t *testing.T) {
	s := testService(t)
	plan := recoveryPlan(t, s)
	id := newID()
	if err := s.create(context.Background(), "operation", id, storedOperation{Operation: Operation{ID: id, PackageID: plan.PackageID, Action: plan.Action, Status: "pending", Phase: "pending", Attempt: 1, Plan: *plan}}); err != nil {
		t.Fatal(err)
	}
	called := false
	s.Submit = func(context.Context, *Operation) error { called = true; return nil }
	op, err := s.GetOperation(context.Background(), id)
	if err != nil || !called || op.Phase != "submitted" || op.Attempt != 1 {
		t.Fatalf("status recovery = %#v %v", op, err)
	}
}
