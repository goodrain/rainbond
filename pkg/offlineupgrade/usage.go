package offlineupgrade

import (
	"context"
	"fmt"
	"sort"
	"strings"
	"time"

	"github.com/Masterminds/semver/v3"

	"github.com/goodrain/rainbond/builder/parser/code"
	"github.com/goodrain/rainbond/util/cnbruntime"
)

// RuntimeUsage is populated by the authenticated Console service from its own
// enterprise/region inventory. Browser-supplied inventory is never forwarded.
type RuntimeUsage struct {
	SchemaVersion int          `json:"schema_version"`
	Complete      bool         `json:"complete"`
	Components    []RuntimeUse `json:"components"`
}

// RuntimeUse describes a component's server-owned explicit runtime selection.
type RuntimeUse struct {
	ServiceID string `json:"service_id"`
	Language  string `json:"language"`
	Version   string `json:"version"`
	Unknown   bool   `json:"unknown"`
	Arch      string `json:"arch,omitempty"`
}

type usageContextKey struct{}

func normalizedUsage(input *RuntimeUsage) (*RuntimeUsage, error) {
	if input == nil {
		return nil, nil
	}
	if input.SchemaVersion != 1 || !input.Complete || len(input.Components) > 5000 {
		return nil, fmt.Errorf("%w: complete runtime usage inventory required", ErrInvalid)
	}
	out := &RuntimeUsage{SchemaVersion: 1, Complete: true, Components: append([]RuntimeUse{}, input.Components...)}
	seen := map[string]bool{}
	for _, use := range out.Components {
		if use.ServiceID == "" || len(use.ServiceID) > 64 || strings.ContainsAny(use.ServiceID, "\x00\r\n") || len(use.Version) > 128 || seen[use.ServiceID] {
			return nil, fmt.Errorf("%w: invalid runtime usage component", ErrInvalid)
		}
		seen[use.ServiceID] = true
		switch use.Language {
		case "java", "nodejs", "python", "golang", "dotnet", "php":
		default:
			return nil, fmt.Errorf("%w: component language cannot be verified", ErrInvalid)
		}
		if use.Version == "" && !use.Unknown {
			return nil, fmt.Errorf("%w: missing runtime selection must be marked unknown", ErrInvalid)
		}
	}
	sort.Slice(out.Components, func(i, j int) bool { return out.Components[i].ServiceID < out.Components[j].ServiceID })
	return out, nil
}

func validateRuntimeUsage(current, target *cnbruntime.Snapshot, proof *RuntimeUsage) error {
	usage, err := normalizedUsage(proof)
	if err != nil {
		return err
	}
	if usage == nil {
		return fmt.Errorf("runtime usage inventory is unavailable")
	}
	for _, use := range usage.Components {
		targetVersions := target.Languages[use.Language]
		if use.Arch != "" {
			supported := false
			for _, arch := range target.Architectures[use.Language] {
				if arch == use.Arch {
					supported = true
				}
			}
			if !supported {
				return fmt.Errorf("component %s requires %s on %s, which the target environment does not support", use.ServiceID, use.Language, use.Arch)
			}
		}
		if len(targetVersions) == 0 {
			return fmt.Errorf("component %s uses %s, which the target environment does not support", use.ServiceID, use.Language)
		}
		if !use.Unknown {
			if code.MatchCNBVersionFromInventory(use.Language, use.Version, targetVersions) == "" {
				return fmt.Errorf("component %s requires %s %s, which is unavailable in the target environment", use.ServiceID, use.Language, use.Version)
			}
			continue
		}
		// Without a stored explicit choice, source constraints may select any old
		// supported runtime. Retain that language's choices rather than guessing.
		for _, old := range current.Languages[use.Language] {
			retained := false
			for _, next := range targetVersions {
				if old.Version == next.Version && (!old.Default || next.Default) {
					retained = true
				}
			}
			if !retained {
				return fmt.Errorf("component %s has no verified explicit %s selection; retain version %s and its default or configure a supported runtime before activation", use.ServiceID, use.Language, old.Version)
			}
		}
	}
	return nil
}

func runtimeUsageIn(ctx context.Context) *RuntimeUsage {
	proof, _ := ctx.Value(usageContextKey{}).(*RuntimeUsage)
	return proof
}

// CreatePlanWithUsage accepts only service-side inventory from the Console proxy.
func (s *Service) CreatePlanWithUsage(ctx context.Context, id, action string, proof *RuntimeUsage) (*Plan, error) {
	if action != "activate" {
		return s.CreatePlan(ctx, id, action)
	}
	usage, err := normalizedUsage(proof)
	if err != nil {
		return nil, err
	}
	return s.CreatePlan(context.WithValue(ctx, usageContextKey{}, usage), id, action)
}

func (s *Service) validateActivationUsage(ctx context.Context, target *cnbruntime.Snapshot, proof *RuntimeUsage) error {
	if proof == nil {
		return s.validateLanguageUse(ctx, target)
	}
	current, _, err := s.Snapshots.Active(ctx)
	if err != nil {
		return err
	}
	if current == nil {
		current = &cnbruntime.Snapshot{Languages: map[string][]code.CNBVersion{}}
		for key, cap := range cnbruntime.CompiledCatalog() {
			current.Languages[key] = cap.Versions
		}
	}
	return validateRuntimeUsage(current, target, proof)
}

// CreateOperationWithUsage rechecks the service-owned inventory after the user
// reviews a plan. Changes to component selections require a fresh plan.
func (s *Service) CreateOperationWithUsage(ctx context.Context, planID, key string, proof *RuntimeUsage) (*Operation, error) {
	if len(key) >= 16 && len(key) <= 128 {
		var existing storedOperation
		if s.read(ctx, "operation", fingerprint(key)[:32], &existing) == nil && existing.Plan.ID == planID {
			return s.CreateOperation(ctx, planID, key)
		}
	}
	var plan Plan
	if err := s.read(ctx, "plan", planID, &plan); err != nil {
		return nil, err
	}
	if plan.Action == "activate" && plan.RuntimeUsage != nil {
		usage, err := normalizedUsage(proof)
		if err != nil {
			return nil, err
		}
		if usage == nil || fingerprint(usage) != fingerprint(plan.RuntimeUsage) {
			return nil, fmt.Errorf("%w: component runtime selections changed; refresh the compatibility plan", ErrConflict)
		}
	}
	return s.CreateOperation(ctx, planID, key)
}

// RetryWithUsage rejects a stale activation inventory before resuming its task.
func (s *Service) RetryWithUsage(ctx context.Context, id string, proof *RuntimeUsage) (*Operation, error) {
	var record storedOperation
	if err := s.read(ctx, "operation", id, &record); err != nil {
		return nil, err
	}
	if record.Action == "activate" && record.Plan.RuntimeUsage != nil {
		usage, err := normalizedUsage(proof)
		if err != nil {
			return nil, err
		}
		if usage == nil || fingerprint(usage) != fingerprint(record.Plan.RuntimeUsage) {
			return nil, fmt.Errorf("%w: component runtime selections changed; create a new compatibility plan before retrying", ErrConflict)
		}
	}
	return s.Retry(ctx, id)
}

// EnvironmentPlanWithUsage plans an imported environment or saved baseline switch.
func (s *Service) EnvironmentPlanWithUsage(ctx context.Context, id string, proof *RuntimeUsage) (*Plan, error) {
	usage, err := normalizedUsage(proof)
	if err != nil {
		return nil, err
	}
	target, loadErr := s.Snapshots.Get(ctx, id)
	if loadErr != nil {
		return nil, loadErr
	}
	if target.Bootstrap == nil {
		return s.EnvironmentPlan(context.WithValue(ctx, usageContextKey{}, usage), id)
	}
	baseline, baseErr := s.baseline(ctx)
	if baseErr != nil {
		return nil, baseErr
	}
	active, revision, activeErr := s.Snapshots.Active(ctx)
	if activeErr != nil {
		return nil, activeErr
	}
	plan := &Plan{ID: newID(), Action: "activate", SnapshotID: id, SourcePlatformVersion: s.Config.PlatformVersion, RuntimeUsage: usage, Baseline: baseline, ActiveRevision: revision, CanExecute: true, ExpiresAt: time.Now().UTC().Add(15 * time.Minute), Changes: []Change{{Component: "build-environment", Current: activeID(active), Target: target.Version, Action: "activate"}}}
	check := func(name string, err error) {
		status, message := "passed", "verified"
		if err != nil {
			status, message = "failed", err.Error()
			plan.CanExecute = false
		}
		plan.Checks = append(plan.Checks, Check{Name: name, Status: status, Message: message})
	}
	check("imported", target.Validate())
	version, versionErr := semver.NewVersion(strings.TrimSuffix(s.Config.PlatformVersion, "-release"))
	constraint, rangeErr := semver.NewConstraint(target.PlatformRange)
	if versionErr != nil || rangeErr != nil || !constraint.Check(version) {
		check("platform_compatibility", fmt.Errorf("current platform does not support the saved environment"))
	} else {
		check("platform_compatibility", nil)
	}
	check("language_constraints", s.validateActivationUsage(ctx, target, usage))
	plan.SourceID = fingerprint(struct {
		Base     map[string]string
		Revision string
		Manifest string
	}{baseline, revision, target.ID})
	if err := s.create(ctx, "plan", plan.ID, plan); err != nil {
		return nil, err
	}
	return plan, nil
}
