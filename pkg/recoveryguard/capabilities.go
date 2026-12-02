package recoveryguard

import "github.com/jinzhu/gorm"

// BridgeCapabilities describes only the platform's generic admission bridge.
// It does not advertise a plugin, backup profile, user, or database connection.
type BridgeCapabilities struct {
	ObjectAdmissionContract int  `json:"object_admission_contract"`
	ReadOnlyBridge          bool `json:"read_only_bridge"`
	Available               bool `json:"available"`
}

// PluginCapabilities reports whether the platform admission contract is available.
func PluginCapabilities(database *gorm.DB) BridgeCapabilities {
	return BridgeCapabilities{ObjectAdmissionContract: 1, ReadOnlyBridge: true, Available: BridgeAvailable(database)}
}

// BridgeAvailable probes every contract column without reading marker values.
func BridgeAvailable(database *gorm.DB) bool {
	if database == nil {
		return false
	}
	columns := []string{"ID", "object_type", "object_id", "scope_id", "job_id", "tenant_id", "state", "deployment_ready", "created_at"}
	// Read result metadata rather than quoting possibly missing names: SQLite
	// can interpret an unknown double-quoted identifier as a string literal.
	rows, err := database.New().LogMode(false).Table("rbd_recovery_objects").Where("1 = 0").Rows()
	if err != nil || rows == nil {
		return false
	}
	names, err := rows.Columns()
	closeErr := rows.Close()
	if err != nil || closeErr != nil {
		return false
	}
	available := make(map[string]bool, len(names))
	for _, name := range names {
		available[name] = true
	}
	for _, column := range columns {
		if !available[column] {
			return false
		}
	}
	return true
}
