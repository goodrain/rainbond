package handler

import (
	"errors"
	"fmt"

	"github.com/goodrain/rainbond/worker/server/pb"
)

// ErrFileTargetForbidden identifies a target outside the authorized component.
var ErrFileTargetForbidden = errors.New("file target is not authorized")

// ValidateFileTarget checks the namespace, pod and container against region-owned
// component records and the same worker inventory used by the component UI.
func (s *ServiceAction) ValidateFileTarget(serviceID, tenantID, podName, namespace, containerName string) error {
	if serviceID == "" || tenantID == "" || podName == "" || namespace == "" || containerName == "" {
		return ErrFileTargetForbidden
	}
	service, err := s.dbmanager.TenantServiceDao().GetServiceByID(serviceID)
	if err != nil {
		return fmt.Errorf("load file target component: %w", err)
	}
	if service == nil || service.TenantID != tenantID {
		return ErrFileTargetForbidden
	}
	tenant, err := s.dbmanager.TenantDao().GetTenantByUUID(tenantID)
	if err != nil {
		return fmt.Errorf("load file target tenant: %w", err)
	}
	if tenant == nil || tenant.UUID != tenantID {
		return ErrFileTargetForbidden
	}
	// Match the worker's tenant-owned runtime namespace. Legacy component
	// records may use service.Namespace for the image publishing namespace.
	expectedNamespace := tenant.Namespace
	if expectedNamespace == "" {
		expectedNamespace = tenantID
	}
	if namespace != expectedNamespace {
		return ErrFileTargetForbidden
	}
	pods, err := s.getServicePods(serviceID)
	if err != nil {
		return fmt.Errorf("load file target pods: %w", err)
	}
	if pods != nil {
		for _, list := range [][]*pb.ServiceAppPod{pods.NewPods, pods.OldPods} {
			for _, pod := range list {
				if pod != nil && pod.PodName == podName {
					if container, ok := pod.Containers[containerName]; ok && container != nil {
						return nil
					}
				}
			}
		}
	}
	return ErrFileTargetForbidden
}
