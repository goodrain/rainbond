package model

import "time"

// Recovery object states distinguish imports in progress from released metadata.
const (
	RecoveryObjectImporting = "importing"
	RecoveryObjectReleased  = "released"
)

// RecoveryObject is written alongside a newly imported business object. Native
// API/worker admission checks this stable contract before mutation or deployment.
// Selection, transactions, receipts, leases, and S3 execution live in the plugin.
type RecoveryObject struct {
	ID              uint64    `gorm:"column:ID;primary_key"`
	ObjectType      string    `gorm:"column:object_type;size:32;unique_index:idx_recovery_object"`
	ObjectID        string    `gorm:"column:object_id;size:128;unique_index:idx_recovery_object"`
	ScopeID         string    `gorm:"column:scope_id;size:128;index"`
	JobID           string    `gorm:"column:job_id;size:128;index"`
	TenantID        string    `gorm:"column:tenant_id;size:128;index"`
	State           string    `gorm:"column:state;size:32;not null;default:'importing'"`
	DeploymentReady bool      `gorm:"column:deployment_ready;not null;default:false"`
	CreatedAt       time.Time `gorm:"column:created_at"`
}

// TableName returns the table shared with the recovery plugin.
func (RecoveryObject) TableName() string { return "rbd_recovery_objects" }
