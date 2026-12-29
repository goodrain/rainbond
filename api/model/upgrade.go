package model

// UpgradeResult reports whether all requested image changes were accepted.
// Callers must poll status with the same targets before reporting completion.
type UpgradeResult struct {
	PreflightCode  string                   `json:"preflight_code,omitempty"`
	Success        bool                     `json:"success"`
	UpgradeID      string                   `json:"upgrade_id,omitempty"`
	WatchdogStatus string                   `json:"watchdog_status,omitempty"`
	WatchdogJob    string                   `json:"watchdog_job,omitempty"`
	Components     []UpgradeComponentResult `json:"components"`
}

// UpgradeComponentResult is the outcome of updating one component specification.
type UpgradeComponentResult struct {
	Name          string `json:"name"`
	TargetImage   string `json:"target_image"`
	PreviousImage string `json:"previous_image,omitempty"`
	Status        string `json:"status"`
	Message       string `json:"message,omitempty"`
	Generation    int64  `json:"generation"`
}
