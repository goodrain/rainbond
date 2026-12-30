package model

import "github.com/goodrain/rainbond/pkg/upgradesupervisor"

// UpgradeTargetPlanning describes current component presence for an online plan.
// It does not claim that the future target images have been applied.
type UpgradeTargetPlanning struct {
	ProtocolVersion int                        `json:"protocol_version"`
	Namespace       string                     `json:"namespace"`
	Components      []UpgradePlanningComponent `json:"components"`
}

// UpgradePlanningComponent separates a missing optional component from a broken
// installation. Presence is false only after a named-object Kubernetes NotFound response.
type UpgradePlanningComponent struct {
	Name            string `json:"name"`
	CRPresent       bool   `json:"cr_present"`
	WorkloadPresent bool   `json:"workload_present"`
	Ready           bool   `json:"ready"`
}

// UpgradePreflightCheck records one read-only preflight check result.
type UpgradePreflightCheck struct {
	Name    string `json:"name"`
	Status  string `json:"status"`
	Code    string `json:"code,omitempty"`
	Message string `json:"message,omitempty"`
}

// UpgradePreflightReport summarizes read-only cluster preflight checks returned
// during multi-cluster planning before any cluster image is changed.
type UpgradePreflightReport struct {
	Ready   bool                    `json:"ready"`
	Status  string                  `json:"status"`
	Code    string                  `json:"code,omitempty"`
	Message string                  `json:"message,omitempty"`
	Checks  []UpgradePreflightCheck `json:"checks"`
}

// UpgradeStatusPlanningBean supplements the existing upgrade status list.
type UpgradeStatusPlanningBean struct {
	TargetPlanning  *UpgradeTargetPlanning             `json:"target_planning"`
	Preflight       *UpgradePreflightReport            `json:"preflight,omitempty"`
	SupervisorState *upgradesupervisor.SupervisorState `json:"supervisor_state,omitempty"`
}
