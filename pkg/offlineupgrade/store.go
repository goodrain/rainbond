package offlineupgrade

import (
	"context"
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"errors"
	"fmt"
	"os"
	"path/filepath"
	"sort"
	"strings"
	"time"

	"github.com/gofrs/flock"
	batchv1 "k8s.io/api/batch/v1"
	coordinationv1 "k8s.io/api/coordination/v1"
	corev1 "k8s.io/api/core/v1"
	apierrors "k8s.io/apimachinery/pkg/api/errors"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/client-go/util/retry"
)

// ErrConflict means the input baseline or operation ownership has changed.
var ErrConflict = errors.New("offline update state changed or another operation is active")

// ErrInvalid identifies malformed administrator input.
var ErrInvalid = errors.New("invalid offline update input")

// ErrUnavailable means persistent storage or a safe execution baseline is missing.
var ErrUnavailable = errors.New("offline update storage or executor is unavailable")

func recordName(kind, id string) string { return "rbd-offline-" + kind + "-" + id }
func (s *Service) create(ctx context.Context, kind, id string, v interface{}) error {
	value, err := encode(v)
	if err != nil {
		return err
	}
	if len(value) > 700<<10 {
		return fmt.Errorf("offline metadata exceeds limit")
	}
	_, err = s.Kube.CoreV1().ConfigMaps(s.Config.Namespace).Create(ctx, &corev1.ConfigMap{ObjectMeta: metav1.ObjectMeta{Name: recordName(kind, id), Labels: map[string]string{"rainbond.io/offline-kind": kind}}, Data: map[string]string{"record": value}}, metav1.CreateOptions{})
	return err
}
func (s *Service) read(ctx context.Context, kind, id string, v interface{}) error {
	if !validID(id) {
		return ErrInvalid
	}
	cm, err := s.Kube.CoreV1().ConfigMaps(s.Config.Namespace).Get(ctx, recordName(kind, id), metav1.GetOptions{})
	if err != nil {
		return err
	}
	if kind == "operation" {
		if err := checkAttempt(ctx, id, cm.Data["record"]); err != nil {
			return err
		}
	}
	return json.Unmarshal([]byte(cm.Data["record"]), v)
}
func (s *Service) update(ctx context.Context, kind, id string, fn func(string) (interface{}, error)) error {
	return retry.RetryOnConflict(retry.DefaultRetry, func() error {
		cm, err := s.Kube.CoreV1().ConfigMaps(s.Config.Namespace).Get(ctx, recordName(kind, id), metav1.GetOptions{})
		if err != nil {
			return err
		}
		if kind == "operation" {
			if err := checkAttempt(ctx, id, cm.Data["record"]); err != nil {
				return err
			}
		}
		v, err := fn(cm.Data["record"])
		if err != nil {
			return err
		}
		value, err := encode(v)
		if err != nil {
			return err
		}
		if len(value) > 700<<10 {
			return ErrInvalid
		}
		cm.Data["record"] = value
		_, err = s.Kube.CoreV1().ConfigMaps(s.Config.Namespace).Update(ctx, cm, metav1.UpdateOptions{})
		return err
	})
}
func (s *Service) list(ctx context.Context, kind string) ([]json.RawMessage, error) {
	return s.listRecords(ctx, kind, 100)
}
func (s *Service) listRecords(ctx context.Context, kind string, limit int) ([]json.RawMessage, error) {
	rows, err := s.Kube.CoreV1().ConfigMaps(s.Config.Namespace).List(ctx, metav1.ListOptions{LabelSelector: "rainbond.io/offline-kind=" + kind})
	if err != nil {
		return nil, err
	}
	sort.Slice(rows.Items, func(i, j int) bool {
		return rows.Items[i].CreationTimestamp.After(rows.Items[j].CreationTimestamp.Time)
	})
	out := make([]json.RawMessage, 0)
	for i, cm := range rows.Items {
		if limit > 0 && i >= limit {
			break
		}
		out = append(out, json.RawMessage(cm.Data["record"]))
	}
	return out, nil
}
func (s *Service) acquire(ctx context.Context, id string) error {
	if err := s.assertAttempt(ctx, id); err != nil {
		return err
	}
	now := metav1.NewMicroTime(time.Now().UTC())
	duration := int32(180)
	leases := s.Kube.CoordinationV1().Leases(s.Config.Namespace)
	lease, err := leases.Get(ctx, "rbd-offline-operation", metav1.GetOptions{})
	if apierrors.IsNotFound(err) {
		_, err = leases.Create(ctx, &coordinationv1.Lease{ObjectMeta: metav1.ObjectMeta{Name: "rbd-offline-operation"}, Spec: coordinationv1.LeaseSpec{HolderIdentity: &id, LeaseDurationSeconds: &duration, AcquireTime: &now, RenewTime: &now}}, metav1.CreateOptions{})
		return err
	}
	if err != nil {
		return err
	}
	if lease.Spec.HolderIdentity != nil && *lease.Spec.HolderIdentity != "" && *lease.Spec.HolderIdentity != id {
		var old storedOperation
		previous := *lease.Spec.HolderIdentity
		readErr := s.read(context.WithValue(ctx, attemptContextKey{}, nil), "operation", previous, &old)
		if readErr != nil && !apierrors.IsNotFound(readErr) {
			return ErrConflict
		}
		// A vanished pre-admission record can only be reclaimed after proving no
		// associated execution still exists. A worker missing a heartbeat is not
		// proof that it stopped mutating the cluster.
		if readErr == nil && old.Status != "succeeded" && old.Status != "failed" && old.Status != "partial_failed" {
			return ErrConflict
		}
		active, e := s.hasActiveExecution(ctx, previous, old.Attempt)
		if e != nil {
			return e
		}
		if active {
			return ErrConflict
		}
	}
	lease.Spec.HolderIdentity = &id
	lease.Spec.RenewTime = &now
	lease.Spec.LeaseDurationSeconds = &duration
	_, err = leases.Update(ctx, lease, metav1.UpdateOptions{})
	return err
}
func (s *Service) release(ctx context.Context, id string) error {
	if err := s.assertAttempt(ctx, id); err != nil {
		return err
	}
	lease, err := s.Kube.CoordinationV1().Leases(s.Config.Namespace).Get(ctx, "rbd-offline-operation", metav1.GetOptions{})
	if err != nil {
		return err
	}
	if lease.Spec.HolderIdentity == nil || *lease.Spec.HolderIdentity != id {
		return ErrConflict
	}
	empty := ""
	lease.Spec.HolderIdentity = &empty
	_, err = s.Kube.CoordinationV1().Leases(s.Config.Namespace).Update(ctx, lease, metav1.UpdateOptions{})
	return err
}

type attemptContextKey struct{}
type attemptFence struct {
	ID      string
	Attempt int
}

// WithOperationAttempt fences every durable mutation and lease release to the
// immutable execution attempt carried in a coordinator Job's arguments.
func WithOperationAttempt(ctx context.Context, id string, attempt int) context.Context {
	return context.WithValue(ctx, attemptContextKey{}, attemptFence{ID: id, Attempt: attempt})
}

func checkAttempt(ctx context.Context, id, raw string) error {
	fence, ok := ctx.Value(attemptContextKey{}).(attemptFence)
	if !ok {
		return nil
	}
	if fence.ID != id || fence.Attempt < 1 {
		return ErrConflict
	}
	var op storedOperation
	if err := json.Unmarshal([]byte(raw), &op); err != nil {
		return err
	}
	if op.Attempt != fence.Attempt {
		return ErrConflict
	}
	return nil
}

func (s *Service) assertAttempt(ctx context.Context, id string) error {
	if _, ok := ctx.Value(attemptContextKey{}).(attemptFence); !ok {
		return nil
	}
	var op storedOperation
	return s.read(ctx, "operation", id, &op)
}

func (s *Service) withSubmissionLock(ctx context.Context, id string, fn func() error) error {
	if !validID(id) {
		return ErrInvalid
	}
	root := filepath.Join(s.Config.Root, "operation-locks")
	if err := os.MkdirAll(root, 0700); err != nil {
		return err
	}
	lock := flock.New(filepath.Join(root, id+".lock"))
	locked, err := lock.TryLockContext(ctx, 25*time.Millisecond)
	if err != nil {
		return err
	}
	if !locked {
		return ErrConflict
	}
	defer lock.Unlock()
	return fn()
}

func operationJobName(id string, attempt int) string {
	return fmt.Sprintf("rbd-offline-%s-%d", id, attempt)
}

func terminalJob(job *batchv1.Job) bool {
	for _, condition := range job.Status.Conditions {
		if (condition.Type == batchv1.JobComplete || condition.Type == batchv1.JobFailed) && condition.Status == corev1.ConditionTrue {
			return true
		}
	}
	return job.Status.Succeeded > 0 && job.Status.Active == 0
}

func (s *Service) hasActiveExecution(ctx context.Context, id string, attempt int) (bool, error) {
	jobs, err := s.Kube.BatchV1().Jobs(s.Config.Namespace).List(ctx, metav1.ListOptions{LabelSelector: "rainbond.io/offline-operation=" + id})
	if err != nil {
		return false, err
	}
	ownedNames := map[string]bool{}
	for i := range jobs.Items {
		ownedNames[jobs.Items[i].Name] = true
		if !terminalJob(&jobs.Items[i]) {
			return true, nil
		}
	}
	if attempt > 0 {
		name := operationJobName(id, attempt)
		ownedNames[name] = true
		job, e := s.Kube.BatchV1().Jobs(s.Config.Namespace).Get(ctx, name, metav1.GetOptions{})
		if e != nil && !apierrors.IsNotFound(e) {
			return false, e
		}
		if e == nil && !terminalJob(job) {
			return true, nil
		}
	}
	pods, err := s.Kube.CoreV1().Pods(s.Config.Namespace).List(ctx, metav1.ListOptions{})
	if err != nil {
		return false, err
	}
	for _, pod := range pods.Items {
		if pod.Status.Phase == corev1.PodSucceeded || pod.Status.Phase == corev1.PodFailed {
			continue
		}
		jobName := pod.Labels["job-name"]
		if ownedNames[jobName] || strings.HasPrefix(jobName, "rbd-offline-"+id+"-") {
			return true, nil
		}
	}
	return false, nil
}
func fingerprint(v interface{}) string {
	b, _ := json.Marshal(v)
	sum := sha256.Sum256(b)
	return hex.EncodeToString(sum[:])
}
