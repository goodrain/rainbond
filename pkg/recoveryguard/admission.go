package recoveryguard

import (
	"errors"
	"strings"

	dbmodel "github.com/goodrain/rainbond/db/model"
	"github.com/jinzhu/gorm"
)

// Admission errors distinguish blocked operations from unreadable recovery state.
var (
	ErrMutationBlocked      = errors.New("object metadata is being restored")
	ErrDeploymentBlocked    = errors.New("restored object is not ready for deployment")
	ErrAdmissionState       = errors.New("invalid recovery admission state")
	ErrAdmissionUnavailable = errors.New("recovery admission authority is unavailable")
)

// Subject carries the current business ancestry, not a caller's source IDs.
// A parent marker applies to all children, including children without a marker.
type Subject struct {
	TenantID       string
	ApplicationID  string
	ServiceID      string
	serviceMissing bool
}

type admissionObject struct {
	ObjectType      string
	ObjectID        string
	TenantID        string
	ScopeID         string
	JobID           string
	State           string
	DeploymentReady bool
}

// CheckMutation permits editing released metadata to resolve its dependencies.
// It deliberately fails closed on unreadable or unknown admission state.
func CheckMutation(database *gorm.DB, subject Subject) error {
	return checkAdmission(database, subject, false)
}

// CheckDeployment also requires deployment readiness for every marked ancestor.
func CheckDeployment(database *gorm.DB, subject Subject) error {
	if subject.serviceMissing {
		return ErrAdmissionState
	}
	return checkAdmission(database, subject, true)
}

func checkAdmission(database *gorm.DB, subject Subject, deployment bool) error {
	if database == nil {
		return ErrAdmissionUnavailable
	}
	var clauses []string
	var args []interface{}
	for _, ref := range []struct{ kind, id string }{{"tenant", subject.TenantID}, {"application", subject.ApplicationID}, {"service", subject.ServiceID}} {
		if ref.id == "" {
			continue
		}
		if strings.TrimSpace(ref.id) == "" {
			return ErrAdmissionState
		}
		clauses = append(clauses, "(object_type = ? AND object_id = ?)")
		args = append(args, ref.kind, ref.id)
	}
	if len(clauses) == 0 {
		return ErrAdmissionState
	}
	var markers []admissionObject
	if err := database.Table("rbd_recovery_objects").Select("object_type, object_id, tenant_id, scope_id, job_id, state, deployment_ready").Where(strings.Join(clauses, " OR "), args...).Find(&markers).Error; err != nil {
		return ErrAdmissionUnavailable
	}
	seen := make(map[string]bool, len(markers))
	for _, marker := range markers {
		key := marker.ObjectType + "\x00" + marker.ObjectID
		if seen[key] || !hasAdmissionOwner(marker) || subject.TenantID != "" && marker.TenantID != subject.TenantID {
			return ErrAdmissionState
		}
		seen[key] = true
		switch marker.State {
		case "importing":
			if deployment {
				return ErrDeploymentBlocked
			}
			return ErrMutationBlocked
		case "released":
			if deployment && !marker.DeploymentReady {
				return ErrDeploymentBlocked
			}
		default:
			return ErrAdmissionState
		}
	}
	return nil
}

// ServiceSubject reloads the current parents so queued work cannot rely on an
// old in-memory app object. Missing services can be legitimate GC targets; their
// own marker is still checked before any cleanup is allowed.
func ServiceSubject(database *gorm.DB, serviceID string) (Subject, error) {
	if database == nil {
		return Subject{}, ErrAdmissionUnavailable
	}
	if strings.TrimSpace(serviceID) == "" {
		return Subject{}, ErrAdmissionState
	}
	var service dbmodel.TenantServices
	err := database.Select("service_id, tenant_id, app_id").Where("service_id = ?", serviceID).First(&service).Error
	if gorm.IsRecordNotFoundError(err) {
		return Subject{ServiceID: serviceID, serviceMissing: true}, nil
	}
	if err != nil {
		return Subject{}, ErrAdmissionUnavailable
	}
	return Subject{TenantID: service.TenantID, ApplicationID: service.AppID, ServiceID: service.ServiceID}, nil
}

// CheckServiceMutation reloads a service and checks its current recovery ancestry.
func CheckServiceMutation(database *gorm.DB, serviceID string) error {
	subject, err := ServiceSubject(database, serviceID)
	if err != nil {
		return err
	}
	return CheckMutation(database, subject)
}

// CheckServiceDeployment also requires readiness for the current service ancestry.
func CheckServiceDeployment(database *gorm.DB, serviceID string) error {
	subject, err := ServiceSubject(database, serviceID)
	if err != nil {
		return err
	}
	return CheckDeployment(database, subject)
}

// CheckTenantMutation protects a namespace-wide destructive action from deleting
// a child import inside an otherwise ordinary, existing target tenant.
func CheckTenantMutation(database *gorm.DB, tenantID string) error {
	if database == nil {
		return ErrAdmissionUnavailable
	}
	if strings.TrimSpace(tenantID) == "" {
		return ErrAdmissionState
	}
	var markers []admissionObject
	if err := database.Table("rbd_recovery_objects").Where("tenant_id = ?", tenantID).Find(&markers).Error; err != nil {
		return ErrAdmissionUnavailable
	}
	for _, marker := range markers {
		if !hasAdmissionOwner(marker) {
			return ErrAdmissionState
		}
		if marker.State == "importing" {
			return ErrMutationBlocked
		}
		if marker.State != "released" {
			return ErrAdmissionState
		}
	}
	return nil
}

func hasAdmissionOwner(marker admissionObject) bool {
	return strings.TrimSpace(marker.ScopeID) != "" && strings.TrimSpace(marker.JobID) != ""
}
