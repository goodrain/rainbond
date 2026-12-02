package controller

import (
	"context"
	stderrors "errors"
	"reflect"

	"github.com/goodrain/rainbond/pkg/vmrestore"
	corev1 "k8s.io/api/core/v1"
	apierrors "k8s.io/apimachinery/pkg/api/errors"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/apimachinery/pkg/types"
	kv "kubevirt.io/api/core/v1"
)

// These references exist only in the current publication. They never contain
// ConfigMap data and cannot authorize adoption of an earlier startup's media.
type createdVMStartupConfigMap struct {
	namespace       string
	name            string
	uid             types.UID
	resourceVersion string
	producerID      string
	verified        bool
}

// The real client allocates an empty VM on 4xx responses and sets its GVK.
// A non-nil result is therefore not publication evidence unless it carries
// metadata, spec or status. Any such entity still makes compensation unsafe.
func unpublishedVMErrorResult(vm *kv.VirtualMachine) bool {
	if vm == nil {
		return true
	}
	if vm.Kind != "" && vm.Kind != "VirtualMachine" || vm.APIVersion != "" && vm.APIVersion != kv.SchemeGroupVersion.String() {
		return false
	}
	return reflect.DeepEqual(vm.ObjectMeta, metav1.ObjectMeta{}) &&
		reflect.DeepEqual(vm.Spec, kv.VirtualMachineSpec{}) && reflect.DeepEqual(vm.Status, kv.VirtualMachineStatus{})
}

// A status is authoritative only at the end of an ordinary single-cause
// wrapping chain. Multi-cause errors cannot discard an unknown/timeout sibling.
func singleVMAPIStatus(err error) (metav1.Status, bool) {
	for depth := 0; err != nil && depth < 64; depth++ {
		if _, multi := err.(interface{ Unwrap() []error }); multi {
			return metav1.Status{}, false
		}
		if err == vmrestore.ErrRestoreUnknown || err == context.Canceled || err == context.DeadlineExceeded {
			return metav1.Status{}, false
		}
		if timeout, ok := err.(interface{ Timeout() bool }); ok && timeout.Timeout() {
			return metav1.Status{}, false
		}
		if marker, ok := err.(interface{ Is(error) bool }); ok &&
			(marker.Is(vmrestore.ErrRestoreUnknown) || marker.Is(context.Canceled) || marker.Is(context.DeadlineExceeded)) {
			return metav1.Status{}, false
		}
		if next := stderrors.Unwrap(err); next != nil {
			err = next
			continue
		}
		if status, ok := err.(apierrors.APIStatus); ok {
			return status.Status(), true
		}
		return metav1.Status{}, false
	}
	return metav1.Status{}, false
}

func definitiveVMCreateRejection(err error) bool {
	s, ok := singleVMAPIStatus(err)
	if !ok {
		return false
	}
	return s.Code == 400 && s.Reason == metav1.StatusReasonBadRequest ||
		s.Code == 403 && s.Reason == metav1.StatusReasonForbidden ||
		s.Code == 422 && s.Reason == metav1.StatusReasonInvalid
}

func startupConfigMapMarker(publication *vmrestore.VMStartupPublication, name string) map[string]string {
	marker := &corev1.ConfigMap{ObjectMeta: metav1.ObjectMeta{Name: name}}
	if publication == nil || !publication.MarkConfigMap(marker) {
		return nil
	}
	return marker.Annotations
}

func recordCreatedStartupConfigMap(publication *vmrestore.VMStartupPublication, name string, created *corev1.ConfigMap) createdVMStartupConfigMap {
	ref := createdVMStartupConfigMap{namespace: publication.Scope.Namespace, name: name}
	if created == nil {
		return ref
	}
	ref.uid, ref.resourceVersion = created.UID, created.ResourceVersion
	marker := startupConfigMapMarker(publication, name)
	if len(marker) != 1 {
		return ref
	}
	for key := range marker {
		ref.producerID = created.Annotations[key]
	}
	ref.verified = created.Name == name && created.Namespace == ref.namespace && ref.uid != "" &&
		ref.resourceVersion != "" && ref.producerID == publication.ProducerID() &&
		created.DeletionTimestamp == nil && len(created.OwnerReferences) == 0
	return ref
}

func matchesCreatedStartupConfigMap(publication *vmrestore.VMStartupPublication, ref createdVMStartupConfigMap, current *corev1.ConfigMap) bool {
	if !ref.verified || publication == nil || ref.namespace != publication.Scope.Namespace ||
		ref.producerID != publication.ProducerID() || current == nil || current.Namespace != ref.namespace ||
		current.Name != ref.name || current.UID != ref.uid || current.ResourceVersion != ref.resourceVersion ||
		current.DeletionTimestamp != nil || len(current.OwnerReferences) != 0 {
		return false
	}
	marker := startupConfigMapMarker(publication, ref.name)
	if len(marker) != 1 {
		return false
	}
	for key, producer := range marker {
		if current.Annotations[key] != producer {
			return false
		}
	}
	return true
}

// Rejecting a VM before admission does not publish a VM UID. Confirm that fact
// live and remove only media created by this exact attempt. A read or delete
// conflict leaves the remaining objects untouched; no ownership is refreshed.
func (s *startController) cleanupRejectedVMStartup(ctx context.Context, vm *kv.VirtualMachine, publication *vmrestore.VMStartupPublication, refs []createdVMStartupConfigMap) error {
	if len(refs) == 0 {
		return nil
	}
	if publication == nil || vm == nil || vm.Namespace != publication.Scope.Namespace || vm.UID != "" {
		return vmrestore.ErrRestoreUnknown
	}
	absent := func() bool {
		if ctx.Err() != nil {
			return false
		}
		current, err := s.manager.kubevirtCli.VirtualMachine(vm.Namespace).Get(ctx, vm.Name, metav1.GetOptions{})
		status, ok := singleVMAPIStatus(err)
		return unpublishedVMErrorResult(current) && ok &&
			status.Code == 404 && status.Reason == metav1.StatusReasonNotFound
	}
	if !absent() {
		return vmrestore.ErrRestoreUnknown
	}
	// Preflight the entire batch so an already-observed replacement prevents
	// all compensation, then repeat checks immediately before each deletion.
	for _, ref := range refs {
		current, err := s.manager.client.CoreV1().ConfigMaps(ref.namespace).Get(ctx, ref.name, metav1.GetOptions{})
		if err != nil || !matchesCreatedStartupConfigMap(publication, ref, current) {
			return vmrestore.ErrRestoreUnknown
		}
	}
	for _, ref := range refs {
		if !absent() {
			return vmrestore.ErrRestoreUnknown
		}
		maps := s.manager.client.CoreV1().ConfigMaps(ref.namespace)
		current, err := maps.Get(ctx, ref.name, metav1.GetOptions{})
		if err != nil || !matchesCreatedStartupConfigMap(publication, ref, current) {
			return vmrestore.ErrRestoreUnknown
		}
		if err := maps.Delete(ctx, ref.name, metav1.DeleteOptions{Preconditions: &metav1.Preconditions{
			UID: &ref.uid, ResourceVersion: &ref.resourceVersion,
		}}); err != nil {
			return vmrestore.ErrRestoreUnknown
		}
	}
	return nil
}
