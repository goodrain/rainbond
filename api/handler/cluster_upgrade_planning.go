package handler

import (
	"context"
	"errors"
	"fmt"

	"github.com/distribution/reference"
	operator "github.com/goodrain/rainbond-operator/api/v1alpha1"
	"github.com/goodrain/rainbond/api/model"
	appsv1 "k8s.io/api/apps/v1"
	apierrors "k8s.io/apimachinery/pkg/api/errors"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/apimachinery/pkg/runtime/schema"
	"k8s.io/apimachinery/pkg/types"
	"k8s.io/apimachinery/pkg/util/validation"
)

// GetUpgradeTargetPlanning observes the current installation in the same
// configured namespace used by upgrade status. Targets select additional known
// components; their future images do not change current readiness checks.
func (c *clusterAction) GetUpgradeTargetPlanning(ctx context.Context, targets map[string]string) (*model.UpgradeTargetPlanning, error) {
	if err := ctx.Err(); err != nil {
		return nil, err
	}
	if c.client == nil || c.clientset == nil {
		return nil, fmt.Errorf("upgrade planning clients are unavailable")
	}
	if c.namespace == "" || len(validation.IsDNS1123Label(c.namespace)) > 0 {
		return nil, fmt.Errorf("upgrade planning namespace is unavailable")
	}
	names := []string{ComponentRBDAPI, ComponentRBDWorker, ComponentRBDChaos, ComponentRBDAPPUI}
	for name := range targets {
		switch name {
		case ComponentRBDAPI, ComponentRBDWorker, ComponentRBDChaos, ComponentRBDAPPUI, ComponentRBDMQ:
		default:
			return nil, fmt.Errorf("unsupported upgrade planning component %s", name)
		}
	}
	if _, requested := targets[ComponentRBDMQ]; requested {
		names = append(names, ComponentRBDMQ)
	}
	planning := &model.UpgradeTargetPlanning{ProtocolVersion: 1, Namespace: c.namespace, Components: make([]model.UpgradePlanningComponent, 0, len(names))}
	for _, name := range names {
		if err := ctx.Err(); err != nil {
			return nil, err
		}
		component, err := c.observeUpgradePlanningComponent(ctx, name)
		if err != nil {
			return nil, err
		}
		planning.Components = append(planning.Components, component)
	}
	return planning, nil
}

func planningResourceIdentity(object metav1.Object, namespace, name string) error {
	if object.GetName() != name || object.GetNamespace() != namespace || object.GetUID() == "" {
		return fmt.Errorf("invalid upgrade planning resource identity")
	}
	return nil
}

// planningObjectNotFound rejects endpoint/CRD/namespace failures that happen to
// use HTTP 404, including errors synthesized by client-go for unstructured
// responses. Only a structured response for the requested object proves absence.
func planningObjectNotFound(err error, resource schema.GroupResource, name string) bool {
	if !apierrors.IsNotFound(err) || apierrors.IsUnexpectedServerError(err) {
		return false
	}
	var status apierrors.APIStatus
	if !errors.As(err, &status) {
		return false
	}
	response := status.Status()
	details := response.Details
	return response.Code == 404 && response.Reason == metav1.StatusReasonNotFound && details != nil &&
		details.Group == resource.Group && details.Kind == resource.Resource && details.Name == name
}

func (c *clusterAction) observeUpgradePlanningComponent(ctx context.Context, name string) (model.UpgradePlanningComponent, error) {
	result := model.UpgradePlanningComponent{Name: name}
	var component operator.RbdComponent
	err := c.client.Get(ctx, types.NamespacedName{Namespace: c.namespace, Name: name}, &component)
	if err != nil && !planningObjectNotFound(err, schema.GroupResource{Group: operator.GroupVersion.Group, Resource: "rbdcomponents"}, name) {
		return result, fmt.Errorf("observe component %s: %w", name, err)
	}
	result.CRPresent = err == nil
	if result.CRPresent {
		if err := planningResourceIdentity(&component, c.namespace, name); err != nil {
			return result, err
		}
		if _, err := reference.ParseNormalizedNamed(component.Spec.Image); err != nil {
			return result, fmt.Errorf("invalid current image for upgrade planning component %s", name)
		}
	}
	workloadResource := schema.GroupResource{Group: "apps", Resource: "deployments"}
	if name == ComponentRBDChaos {
		workloadResource.Resource = "daemonsets"
		var workload *appsv1.DaemonSet
		workload, err = c.clientset.AppsV1().DaemonSets(c.namespace).Get(ctx, name, metav1.GetOptions{})
		if err == nil {
			err = planningResourceIdentity(workload, c.namespace, name)
			if err != nil {
				return result, err
			}
		}
	} else {
		var workload *appsv1.Deployment
		workload, err = c.clientset.AppsV1().Deployments(c.namespace).Get(ctx, name, metav1.GetOptions{})
		if err == nil {
			err = planningResourceIdentity(workload, c.namespace, name)
			if err != nil {
				return result, err
			}
		}
	}
	if err != nil && !planningObjectNotFound(err, workloadResource, name) {
		return result, fmt.Errorf("observe workload %s: %w", name, err)
	}
	result.WorkloadPresent = err == nil
	if !result.CRPresent || !result.WorkloadPresent || component.DeletionTimestamp != nil {
		return result, nil
	}
	// Reuse the strict generation/owned-Pod/image checks for the current CR
	// image. A failure to observe that state is not evidence of unreadiness.
	var status model.ComponentStatus
	if name == ComponentRBDChaos {
		status, err = c.checkDaemonSetStatusEvidence(name, true)
	} else {
		status, err = c.checkDeploymentStatusEvidence(name, true)
	}
	if err != nil {
		return result, fmt.Errorf("verify current component %s: %w", name, err)
	}
	if err := ctx.Err(); err != nil {
		return result, err
	}
	result.Ready = status.Status == "Completed"
	return result, nil
}
