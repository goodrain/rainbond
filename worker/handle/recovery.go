package handle

import (
	"encoding/json"
	"strings"

	dbmodel "github.com/goodrain/rainbond/db/model"
	"github.com/goodrain/rainbond/pkg/recoveryguard"
	"github.com/goodrain/rainbond/worker/discover/model"
	"github.com/jinzhu/gorm"
)

// checkRecoveryTask reloads authority at consumption time. API admission alone
// cannot reject work already waiting in MQ when an import begins.
func (m *Manager) checkRecoveryTask(task *model.Task) error {
	if task == nil {
		return nil
	}
	var refs struct {
		TenantID  string `json:"tenant_id"`
		ServiceID string `json:"service_id"`
		Services  []struct {
			ServiceID string `json:"service_id"`
		} `json:"services"`
	}
	body, err := json.Marshal(task.Body)
	if err != nil {
		return recoveryguard.ErrAdmissionState
	}
	if err := json.Unmarshal(body, &refs); err != nil {
		return recoveryguard.ErrAdmissionState
	}
	if refs.TenantID == "" && refs.ServiceID == "" && len(refs.Services) == 0 {
		return nil
	}
	if m.dbmanager == nil {
		return recoveryguard.ErrAdmissionUnavailable
	}
	database := m.dbmanager.DB()
	if task.Type == "delete_tenant" || task.Type == "apply_registry_auth_secret" {
		return recoveryguard.CheckTenantMutation(database, refs.TenantID)
	}
	mutation := task.Type == "stop" || task.Type == "group_stop" || task.Type == "service_gc"
	check := recoveryguard.CheckServiceDeployment
	if mutation {
		check = recoveryguard.CheckServiceMutation
	}
	if refs.ServiceID != "" {
		if err := check(database, refs.ServiceID); err != nil {
			return err
		}
	}
	for _, service := range refs.Services {
		if err := check(database, service.ServiceID); err != nil {
			return err
		}
	}
	if refs.TenantID != "" {
		subject := recoveryguard.Subject{TenantID: refs.TenantID}
		if mutation {
			return recoveryguard.CheckMutation(database, subject)
		}
		return recoveryguard.CheckDeployment(database, subject)
	}
	return nil
}

// A legacy raw-manifest task has no component identity. Resolve its actual
// namespace before deletion rather than treating absent service_id as admission.
func (m *Manager) checkRecoveryResource(namespace string) error {
	if m.dbmanager == nil || m.dbmanager.DB() == nil {
		return recoveryguard.ErrAdmissionUnavailable
	}
	database := m.dbmanager.DB()
	if namespace == "" {
		var markers []dbmodel.RecoveryObject
		if err := database.Select("state, scope_id, job_id").Find(&markers).Error; err != nil {
			return recoveryguard.ErrAdmissionUnavailable
		}
		for _, marker := range markers {
			if strings.TrimSpace(marker.ScopeID) == "" || strings.TrimSpace(marker.JobID) == "" {
				return recoveryguard.ErrAdmissionState
			}
			switch marker.State {
			case "importing":
				return recoveryguard.ErrMutationBlocked
			case "released":
			default:
				return recoveryguard.ErrAdmissionState
			}
		}
		return nil
	}
	var tenant dbmodel.Tenants
	err := database.Where("namespace = ?", namespace).First(&tenant).Error
	if gorm.IsRecordNotFoundError(err) {
		return nil
	}
	if err != nil {
		return recoveryguard.ErrAdmissionUnavailable
	}
	return recoveryguard.CheckTenantMutation(database, tenant.UUID)
}
