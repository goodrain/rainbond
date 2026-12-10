package offlineupgrade

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"strings"
	"time"

	"github.com/goodrain/rainbond/util/cnbruntime"
	"github.com/goodrain/rainbond/util/constants"
	apierrors "k8s.io/apimachinery/pkg/api/errors"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
)

// CreateOperation admits exactly one immutable plan and submits its independent runner.
func (s *Service) CreateOperation(ctx context.Context, planID, key string) (*Operation, error) {
	if len(key) < 16 || len(key) > 128 {
		return nil, fmt.Errorf("%w: Idempotency-Key is required", ErrInvalid)
	}
	id := fingerprint(key)[:32]
	var result *Operation
	err := s.withSubmissionLock(ctx, id, func() error {
		var existing storedOperation
		if err := s.read(ctx, "operation", id, &existing); err == nil {
			if existing.Plan.ID != planID {
				return ErrConflict
			}
			result = &existing.Operation
			if result.Status == "pending" && result.Phase != "submitted" {
				var err error
				result, err = s.resumeSubmission(ctx, result)
				return err
			}
			return nil
		} else if !apierrors.IsNotFound(err) {
			return err
		}
		var plan Plan
		if err := s.read(ctx, "plan", planID, &plan); err != nil {
			return err
		}
		if !plan.CanExecute || time.Now().After(plan.ExpiresAt) {
			return ErrConflict
		}
		if err := s.validatePlan(ctx, &plan); err != nil {
			return err
		}
		now := time.Now().UTC()
		op := Operation{ID: id, PackageID: plan.PackageID, Action: plan.Action, Status: "pending", Phase: "pending", Steps: []Step{}, Plan: plan, CreatedAt: now, UpdatedAt: now, Attempt: 1}
		// Persist before taking admission ownership: a crashed API must never leave
		// a lease whose operation identity cannot be recovered by its idempotency key.
		if err := s.create(ctx, "operation", id, &storedOperation{Operation: op}); err != nil {
			if !apierrors.IsAlreadyExists(err) {
				return err
			}
			if err = s.read(ctx, "operation", id, &existing); err != nil {
				return err
			}
			if existing.Plan.ID != planID {
				return ErrConflict
			}
			op = existing.Operation
		}
		var err error
		result, err = s.resumeSubmission(ctx, &op)
		return err
	})
	return result, err
}

func (s *Service) validatePlan(ctx context.Context, p *Plan) error {
	base, err := s.baseline(ctx)
	if err != nil {
		return err
	}
	_, revision, err := s.Snapshots.Active(ctx)
	if err != nil {
		return err
	}
	manifest := ""
	if p.PackageID == "" && p.Action == "activate" {
		snapshot, loadErr := s.Snapshots.Get(ctx, p.SnapshotID)
		if loadErr != nil {
			return loadErr
		}
		if snapshot.Bootstrap == nil {
			return ErrInvalid
		}
		manifest = snapshot.ID
	} else {
		pkg, loadErr := s.GetPackage(ctx, p.PackageID)
		if loadErr != nil {
			return loadErr
		}
		manifest = pkg.ManifestSHA256
	}
	if fingerprint(struct {
		Base     map[string]string
		Revision string
		Manifest string
	}{base, revision, manifest}) != p.SourceID {
		return ErrConflict
	}
	return nil
}

// GetOperation reads durable progress and reconciles an exhausted runner.
func (s *Service) GetOperation(ctx context.Context, id string) (*Operation, error) {
	var op storedOperation
	if err := s.read(ctx, "operation", id, &op); err != nil {
		return nil, err
	}
	if op.Status == "pending" || op.Status == "running" {
		name := fmt.Sprintf("rbd-offline-%s-%d", id, op.Attempt)
		job, e := s.Kube.BatchV1().Jobs(s.Config.Namespace).Get(ctx, name, metav1.GetOptions{})
		if e == nil {
			for _, condition := range job.Status.Conditions {
				if string(condition.Type) == "Failed" && string(condition.Status) == "True" {
					reason := fmt.Errorf("upgrade executor stopped: %s; retry resumes the durable task", condition.Reason)
					if e = s.fail(ctx, id, reason); e != nil {
						return nil, e
					}
					op.Status = "partial_failed"
					op.Error = reason.Error()
				}
			}
		}
	}
	if op.Status == "pending" && op.Phase == "pending" {
		active, probeErr := s.hasActiveExecution(ctx, id, op.Attempt)
		if probeErr != nil || active {
			return &op.Operation, nil
		}
		// An API can disappear after the durable record commit but before Job
		// submission. Resume that exact attempt on a subsequent status request.
		_ = s.withSubmissionLock(ctx, id, func() error {
			var latest storedOperation
			if err := s.read(ctx, "operation", id, &latest); err != nil {
				return err
			}
			if latest.Status != "pending" || latest.Phase != "pending" {
				op = latest
				return nil
			}
			resumed, err := s.resumeSubmission(ctx, &latest.Operation)
			if resumed != nil {
				op.Operation = *resumed
			}
			return err
		})
	}
	return &op.Operation, nil
}

// ListOperations returns the newest bounded operation history.
func (s *Service) ListOperations(ctx context.Context) ([]Operation, error) {
	rows, err := s.list(ctx, "operation")
	if err != nil {
		return nil, err
	}
	out := []Operation{}
	for _, raw := range rows {
		var op storedOperation
		if json.Unmarshal(raw, &op) == nil {
			if op.Status == "pending" || op.Status == "running" {
				refreshed, readErr := s.GetOperation(ctx, op.ID)
				if readErr != nil {
					return nil, readErr
				}
				out = append(out, *refreshed)
			} else {
				out = append(out, op.Operation)
			}
		}
	}
	return out, nil
}

// Logs returns bounded messages retained beyond the lifetime of runner Pods.
func (s *Service) Logs(ctx context.Context, id string) (string, error) {
	var op storedOperation
	if err := s.read(ctx, "operation", id, &op); err != nil {
		return "", err
	}
	return strings.Join(op.Entries, "\n"), nil
}

// Retry resumes a failed task without creating a second operation identity.
func (s *Service) Retry(ctx context.Context, id string) (*Operation, error) {
	var result *Operation
	err := s.withSubmissionLock(ctx, id, func() error {
		var stored storedOperation
		if err := s.read(ctx, "operation", id, &stored); err != nil {
			return err
		}
		op := &stored.Operation
		if op.Status != "failed" && op.Status != "partial_failed" && op.Status != "pending" {
			return ErrConflict
		}
		active, err := s.hasActiveExecution(ctx, id, op.Attempt)
		if err != nil {
			return err
		}
		if active {
			if op.Status == "pending" {
				result = op
				return nil
			}
			return fmt.Errorf("%w: previous executor or its child jobs are still active", ErrConflict)
		}
		if op.Status == "pending" {
			result, err = s.resumeSubmission(ctx, op)
			return err
		}
		previousAttempt := op.Attempt
		if err = s.update(ctx, "operation", id, func(raw string) (interface{}, error) {
			var record storedOperation
			if e := json.Unmarshal([]byte(raw), &record); e != nil {
				return nil, e
			}
			if record.Attempt != previousAttempt || (record.Status != "failed" && record.Status != "partial_failed") {
				return nil, ErrConflict
			}
			record.Status = "pending"
			record.Phase = "pending"
			record.Error = ""
			record.Attempt++
			record.UpdatedAt = time.Now().UTC()
			op = &record.Operation
			return record, nil
		}); err != nil {
			return err
		}
		result, err = s.resumeSubmission(ctx, op)
		return err
	})
	return result, err
}

func (s *Service) resumeSubmission(ctx context.Context, op *Operation) (*Operation, error) {
	active, err := s.hasActiveExecution(ctx, op.ID, op.Attempt)
	if err != nil {
		return op, err
	}
	if active {
		return op, nil
	}
	// Once execution has started, its own validated mutations legitimately
	// differ from the original plan. Execute rechecks old-or-target component
	// state (or an already activated target) before resuming those steps.
	if op.Plan.ID != "" && len(op.Steps) == 0 {
		if err = s.validatePlan(ctx, &op.Plan); err != nil {
			if errors.Is(err, ErrConflict) {
				_ = s.fail(ctx, op.ID, fmt.Errorf("%w: the unstarted plan baseline changed; create a new plan", ErrConflict))
				var latest storedOperation
				if s.read(ctx, "operation", op.ID, &latest) == nil {
					op = &latest.Operation
				}
			}
			return op, err
		}
	}
	if err = s.acquire(ctx, op.ID); err != nil {
		return op, err
	}
	if err = s.Submit(ctx, op); err != nil {
		// A lost create response is ambiguous. If the Job exists, retain the same
		// attempt; otherwise persist a resumable pending record and free admission.
		active, probeErr := s.hasActiveExecution(ctx, op.ID, op.Attempt)
		if probeErr != nil {
			return op, err
		}
		if !active {
			_ = s.update(ctx, "operation", op.ID, func(raw string) (interface{}, error) {
				var current storedOperation
				if e := json.Unmarshal([]byte(raw), &current); e != nil {
					return nil, e
				}
				if current.Attempt != op.Attempt {
					return nil, ErrConflict
				}
				current.Error = err.Error()
				return current, nil
			})
			_ = s.release(ctx, op.ID)
			return op, err
		}
	}
	if err = s.update(ctx, "operation", op.ID, func(raw string) (interface{}, error) {
		var current storedOperation
		if e := json.Unmarshal([]byte(raw), &current); e != nil {
			return nil, e
		}
		if current.Attempt != op.Attempt {
			return nil, ErrConflict
		}
		if current.Status == "pending" {
			current.Phase = "submitted"
			current.Error = ""
			current.UpdatedAt = time.Now().UTC()
		}
		op = &current.Operation
		return current, nil
	}); err != nil {
		return op, err
	}
	return op, nil
}

func (s *Service) progress(ctx context.Context, id, phase, message string) error {
	return s.update(ctx, "operation", id, func(raw string) (interface{}, error) {
		var op storedOperation
		if err := json.Unmarshal([]byte(raw), &op); err != nil {
			return nil, err
		}
		op.Status = "running"
		op.Phase = phase
		op.UpdatedAt = time.Now().UTC()
		found := false
		for i := range op.Steps {
			if op.Steps[i].Name == phase {
				op.Steps[i] = Step{phase, "completed", message}
				found = true
			}
		}
		if !found {
			op.Steps = append(op.Steps, Step{phase, "completed", message})
		}
		op.Entries = append(op.Entries, time.Now().UTC().Format(time.RFC3339)+" "+phase+": "+message)
		if len(op.Entries) > 200 {
			op.Entries = op.Entries[len(op.Entries)-200:]
		}
		return op, nil
	})
}
func (s *Service) fail(ctx context.Context, id string, cause error) error {
	return s.update(ctx, "operation", id, func(raw string) (interface{}, error) {
		var op storedOperation
		if err := json.Unmarshal([]byte(raw), &op); err != nil {
			return nil, err
		}
		op.Status = "failed"
		if len(op.Steps) > 0 {
			op.Status = "partial_failed"
		}
		op.Error = cause.Error()
		op.UpdatedAt = time.Now().UTC()
		return op, nil
	})
}
func (s *Service) finish(ctx context.Context, id string) error {
	return s.update(ctx, "operation", id, func(raw string) (interface{}, error) {
		var op storedOperation
		if err := json.Unmarshal([]byte(raw), &op); err != nil {
			return nil, err
		}
		op.Status = "succeeded"
		op.Phase = "completed"
		op.Error = ""
		op.UpdatedAt = time.Now().UTC()
		return op, nil
	})
}

// Environments reports imported snapshots and the actual active environment.
func (s *Service) Environments(ctx context.Context) (map[string]interface{}, error) {
	rows, err := s.Snapshots.List(ctx)
	if err != nil {
		return nil, err
	}
	active, _, err := s.Snapshots.Active(ctx)
	if err != nil {
		return nil, err
	}
	out := []Environment{}
	pkgs, _ := s.ListPackages(ctx)
	for _, row := range rows {
		env := Environment{ID: row.ID, Version: row.Version, Status: "imported", Languages: row.Languages, Architectures: row.Architectures}
		if active != nil && active.ID == row.ID {
			env.Status = "active"
		}
		for _, p := range pkgs {
			if p.ManifestSHA256 == row.ID {
				env.PackageID = p.ID
			}
		}
		out = append(out, env)
	}
	return map[string]interface{}{"active_id": activeID(active), "environments": out}, nil
}

// EnvironmentPlan preflights activation of a previously imported snapshot.
func (s *Service) EnvironmentPlan(ctx context.Context, id string) (*Plan, error) {
	pkg, err := s.packageForSnapshot(ctx, id)
	if err != nil {
		return nil, err
	}
	return s.CreatePlan(ctx, pkg.ID, "activate")
}

// activationGuard rejects removals from the current catalog until the caller has
// explicitly migrated components. Retaining the whole current inventory is a
// conservative guarantee even when Console-owned source selections are absent
// from the Region database.
func (s *Service) validateLanguageUse(ctx context.Context, target *cnbruntime.Snapshot) error {
	current, _, err := s.Snapshots.Active(ctx)
	if err != nil {
		return err
	}
	if current == nil {
		current = &cnbruntime.Snapshot{Languages: map[string][]constants.CNBVersion{}}
		for lang, capability := range cnbruntime.CompiledCatalog() {
			current.Languages[lang] = capability.Versions
		}
	}
	for lang, versions := range current.Languages {
		for _, v := range versions {
			found := false
			for _, next := range target.Languages[lang] {
				if next.Version == v.Version {
					found = true
				}
			}
			if !found {
				return fmt.Errorf("current %s version %s is removed; component migration is required", lang, v.Version)
			}
		}
	}
	return nil
}
func (s *Service) jobExists(ctx context.Context, name string) bool {
	_, err := s.Kube.BatchV1().Jobs(s.Config.Namespace).Get(ctx, name, metav1.GetOptions{})
	return err == nil
}
