// RAINBOND, Application Management Platform
// Copyright (C) 2022-2022 Goodrain Co., Ltd.

// This program is free software: you can redistribute it and/or modify
// it under the terms of the GNU General Public License as published by
// the Free Software Foundation, either version 3 of the License, or
// (at your option) any later version. For any non-GPL usage of Rainbond,
// one or multiple Commercial Licenses authorized by Goodrain Co., Ltd.
// must be obtained first.

// This program is distributed in the hope that it will be useful,
// but WITHOUT ANY WARRANTY; without even the implied warranty of
// MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE. See the
// GNU General Public License for more details.

// You should have received a copy of the GNU General Public License
// along with this program. If not, see <http://www.gnu.org/licenses/>.

package handler

import (
	"context"
	"encoding/json"
	"fmt"
	"reflect"
	"strings"

	vmrestore "github.com/goodrain/rainbond/pkg/vmrestore"

	apimodel "github.com/goodrain/rainbond/api/model"
	"github.com/goodrain/rainbond/api/util/bcode"
	"github.com/goodrain/rainbond/db"
	dbmodel "github.com/goodrain/rainbond/db/model"
	"github.com/goodrain/rainbond/worker/appm/conversion"
	appv1 "github.com/goodrain/rainbond/worker/appm/types/v1"
	"github.com/jinzhu/gorm"
	corev1 "k8s.io/api/core/v1"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/client-go/util/retry"
	kubevirtv1 "kubevirt.io/api/core/v1"
	"sigs.k8s.io/yaml"
)

// ReviseAttributeAffinityByArch -
func (s *ServiceAction) ReviseAttributeAffinityByArch(attributeValue string, arch string) (string, error) {
	var affinity corev1.Affinity
	if attributeValue != "" {
		AffinityAttributeJSON, err := yaml.YAMLToJSON([]byte(attributeValue))
		if err != nil {
		}
		err = json.Unmarshal(AffinityAttributeJSON, &affinity)
		if err != nil {
			return "", err
		}
		if affinity.NodeAffinity == nil {
			affinity.NodeAffinity = &corev1.NodeAffinity{
				RequiredDuringSchedulingIgnoredDuringExecution: &corev1.NodeSelector{
					NodeSelectorTerms: []corev1.NodeSelectorTerm{{
						MatchExpressions: []corev1.NodeSelectorRequirement{
							{
								Key:      "kubernetes.io/arch",
								Operator: corev1.NodeSelectorOpIn,
								Values:   []string{arch},
							},
						},
					},
					},
				},
			}
		} else {
			if affinity.NodeAffinity.RequiredDuringSchedulingIgnoredDuringExecution == nil {
				affinity.NodeAffinity.RequiredDuringSchedulingIgnoredDuringExecution = &corev1.NodeSelector{
					NodeSelectorTerms: []corev1.NodeSelectorTerm{{
						MatchExpressions: []corev1.NodeSelectorRequirement{
							{
								Key:      "kubernetes.io/arch",
								Operator: corev1.NodeSelectorOpIn,
								Values:   []string{arch},
							},
						},
					},
					},
				}
			} else {
				affinity.NodeAffinity.RequiredDuringSchedulingIgnoredDuringExecution.NodeSelectorTerms = []corev1.NodeSelectorTerm{
					{
						MatchExpressions: []corev1.NodeSelectorRequirement{
							{
								Key:      "kubernetes.io/arch",
								Operator: corev1.NodeSelectorOpIn,
								Values:   []string{arch},
							},
						},
					},
				}
			}
		}
	} else {

		affinity = corev1.Affinity{
			NodeAffinity: &corev1.NodeAffinity{
				RequiredDuringSchedulingIgnoredDuringExecution: &corev1.NodeSelector{
					NodeSelectorTerms: []corev1.NodeSelectorTerm{{
						MatchExpressions: []corev1.NodeSelectorRequirement{
							{
								Key:      "kubernetes.io/arch",
								Operator: corev1.NodeSelectorOpIn,
								Values:   []string{arch},
							},
						},
					},
					},
				},
			},
		}
	}
	affinityByte, err := yaml.Marshal(affinity)
	return string(affinityByte), err
}

// GetK8sAttribute -
func (s *ServiceAction) GetK8sAttribute(componentID, name string) (*dbmodel.ComponentK8sAttributes, error) {
	if err := vmrestore.CheckPublicAttribute(name); err != nil {
		return nil, err
	}
	attr, err := s.getDBManager().ComponentK8sAttributeDao().GetByComponentIDAndName(componentID, name)
	if err != nil || attr == nil {
		return attr, err
	}
	if err := vmrestore.CheckPublicAttribute(attr.Name); err != nil {
		return nil, err
	}
	return attr, nil
}

// CreateK8sAttribute -
func (s *ServiceAction) CreateK8sAttribute(tenantID, componentID string, k8sAttr *apimodel.ComponentK8sAttribute) error {
	if err := normalizeVMLoginCredentialAttribute(k8sAttr); err != nil {
		return err
	}
	if err := s.getDBManager().ComponentK8sAttributeDao().AddModel(k8sAttr.DbModel(tenantID, componentID)); err != nil {
		return err
	}
	return s.syncVMRuntimeDevicesForAttribute(componentID, k8sAttr.Name)
}

// UpdateK8sAttribute -
func (s *ServiceAction) UpdateK8sAttribute(componentID string, k8sAttributes *apimodel.ComponentK8sAttribute) error {
	if err := normalizeVMLoginCredentialAttribute(k8sAttributes); err != nil {
		return err
	}
	attr, err := s.getDBManager().ComponentK8sAttributeDao().GetByComponentIDAndName(componentID, k8sAttributes.Name)
	if err != nil {
		return err
	}
	if attr == nil {
		return gorm.ErrRecordNotFound
	}
	if err := vmrestore.CheckPublicAttribute(attr.Name); err != nil {
		return err
	}
	if k8sAttributes.SaveType != "" {
		attr.SaveType = k8sAttributes.SaveType
	}
	attr.AttributeValue = k8sAttributes.AttributeValue
	if err := s.getDBManager().ComponentK8sAttributeDao().UpdateModel(attr); err != nil {
		return err
	}
	return s.syncVMRuntimeDevicesForAttribute(componentID, k8sAttributes.Name)
}

// ValidateVMLoginCredentialAttributes validates managed login inputs before request side effects.
func ValidateVMLoginCredentialAttributes(attributes []apimodel.ComponentK8sAttribute) error {
	return normalizeVMLoginCredentialAttributes(attributes)
}

func normalizeVMLoginCredentialAttributes(attributes []apimodel.ComponentK8sAttribute) error {
	for i := range attributes {
		if err := normalizeVMLoginCredentialAttribute(&attributes[i]); err != nil {
			return err
		}
	}
	return nil
}

func normalizeVMLoginCredentialAttribute(attribute *apimodel.ComponentK8sAttribute) error {
	if attribute == nil {
		return nil
	}
	if err := vmrestore.CheckPublicAttribute(attribute.Name); err != nil {
		return err
	}
	switch attribute.Name {
	case "vm_ssh_username":
		username := strings.TrimSpace(attribute.AttributeValue)
		if strings.HasPrefix(username, `"`) {
			var decoded string
			if json.Unmarshal([]byte(username), &decoded) == nil {
				username = strings.TrimSpace(decoded)
			}
		}
		if username == "root" {
			return bcode.NewBadRequest(conversion.VMLoginNonRootMessage)
		}
	case "login_password", "vm_login_password":
		return bcode.NewBadRequest("plain VM login password attributes are forbidden")
	case conversion.VMLoginPasswordHashAttribute:
		hash, err := conversion.NormalizeVMLoginPasswordHash(attribute.AttributeValue)
		if err != nil {
			return bcode.NewBadRequest("invalid VM login password hash attribute")
		}
		attribute.AttributeValue = hash
		attribute.SaveType = "string"
	}
	return nil
}

// DeleteK8sAttribute -
func (s *ServiceAction) DeleteK8sAttribute(componentID, name string) error {
	attr, err := s.GetK8sAttribute(componentID, name)
	if err != nil {
		return err
	}
	if attr == nil {
		// An earlier deletion may have committed before runtime synchronization failed.
		return s.syncVMRuntimeDevicesForAttribute(componentID, name)
	}
	if err := vmrestore.DeletePublicAttribute(s.getDBManager().DB(), componentID, attr.ID); err != nil {
		return err
	}
	return s.syncVMRuntimeDevicesForAttribute(componentID, attr.Name)
}

var vmRuntimeDeviceAttributeNames = []string{
	"vm_gpu_enabled",
	"vm_gpu_resources",
	"vm_gpu_count",
	"vm_usb_enabled",
	"vm_usb_resources",
}

var vmRuntimeSpecAttributeNames = []string{
	"vm_os_name",
	"vm_disk_layout",
	dbmodel.K8sAttributeNameLiveNessProbe,
	dbmodel.K8sAttributeNameReadinessProbe,
}

func (s *ServiceAction) getDBManager() db.Manager {
	if s.dbmanager != nil {
		return s.dbmanager
	}
	return db.GetManager()
}

func isVMRuntimeDeviceAttribute(name string) bool {
	for _, candidate := range vmRuntimeDeviceAttributeNames {
		if name == candidate {
			return true
		}
	}
	return false
}

func isVMRuntimeSpecAttribute(name string) bool {
	for _, candidate := range vmRuntimeSpecAttributeNames {
		if name == candidate {
			return true
		}
	}
	return false
}

func (s *ServiceAction) syncVMRuntimeDevicesForAttribute(componentID, name string) error {
	switch {
	case isVMRuntimeDeviceAttribute(name):
		return s.syncVMRuntimeDevices(componentID)
	case isVMRuntimeSpecAttribute(name):
		return s.syncVirtualMachineSpecForService(componentID)
	default:
		return nil
	}
}

func (s *ServiceAction) syncVMRuntimeDevices(componentID string) error {
	service, err := s.getDBManager().TenantServiceDao().GetServiceByID(componentID)
	if err != nil {
		if err == gorm.ErrRecordNotFound {
			return nil
		}
		return err
	}
	if service == nil || !service.IsVM() {
		return nil
	}
	vm, err := s.getVirtualMachineByServiceID(componentID)
	if err != nil || vm == nil {
		return err
	}
	extensionSet, err := s.loadVMRuntimeDeviceExtensionSet(componentID)
	if err != nil {
		return err
	}
	return s.syncVMRuntimeDeviceConfig(vm, extensionSet)
}

func (s *ServiceAction) loadVMRuntimeDeviceExtensionSet(componentID string) (map[string]string, error) {
	extensionSet := make(map[string]string, len(vmRuntimeDeviceAttributeNames))
	dao := s.getDBManager().ComponentK8sAttributeDao()
	for _, name := range vmRuntimeDeviceAttributeNames {
		attr, err := dao.GetByComponentIDAndName(componentID, name)
		if err != nil {
			if err == gorm.ErrRecordNotFound {
				continue
			}
			return nil, err
		}
		if attr != nil && attr.AttributeValue != "" {
			extensionSet[name] = attr.AttributeValue
		}
	}
	return extensionSet, nil
}

func (s *ServiceAction) syncVMRuntimeDeviceConfig(vm *kubevirtv1.VirtualMachine, extensionSet map[string]string) error {
	updatedVM, changed := applyVMRuntimeDeviceConfig(vm, extensionSet)
	if !changed {
		return nil
	}
	_, err := vmrestore.UpdateObservedRuntimeVM(context.Background(), s.kubevirtClient.DynamicClient(), vm, updatedVM)
	return err
}

func applyVMRuntimeDeviceConfig(vm *kubevirtv1.VirtualMachine, extensionSet map[string]string) (*kubevirtv1.VirtualMachine, bool) {
	if vm == nil || vm.Spec.Template == nil {
		return vm, false
	}
	gpus, hostDevices := conversion.BuildVMAccelerationDevices(extensionSet)
	devices := vm.Spec.Template.Spec.Domain.Devices
	if reflect.DeepEqual(devices.GPUs, gpus) && reflect.DeepEqual(devices.HostDevices, hostDevices) {
		return vm, false
	}
	updatedVM := vm.DeepCopy()
	updatedVM.Spec.Template.Spec.Domain.Devices.GPUs = gpus
	updatedVM.Spec.Template.Spec.Domain.Devices.HostDevices = hostDevices
	return updatedVM, true
}

func (s *ServiceAction) syncVirtualMachineSpecForService(serviceID string) error {
	service, err := s.getDBManager().TenantServiceDao().GetServiceByID(serviceID)
	if err != nil {
		if err == gorm.ErrRecordNotFound {
			return nil
		}
		return err
	}
	if service == nil || !service.IsVM() {
		return nil
	}
	existingVM, err := s.getVirtualMachineByServiceID(serviceID)
	if err != nil || existingVM == nil {
		return err
	}
	extensionSet, err := s.loadVMRuntimeSpecExtensionSet(serviceID)
	if err != nil {
		return err
	}
	if shouldDeferVirtualMachineSpecSync(extensionSet) {
		return nil
	}
	rendered, err := conversion.RenderVMForRuntimeSync(s.getDBManager(), serviceID, existingVM)
	if err != nil || rendered == nil {
		return err
	}
	if err := s.syncRenderedVirtualMachineConfigMaps(rendered); err != nil {
		return err
	}
	return s.syncVirtualMachineSpec(existingVM, rendered.GetVirtualMachine())
}

func (s *ServiceAction) loadVMRuntimeSpecExtensionSet(componentID string) (map[string]string, error) {
	extensionSet := make(map[string]string, len(vmRuntimeSpecAttributeNames))
	dao := s.getDBManager().ComponentK8sAttributeDao()
	for _, name := range vmRuntimeSpecAttributeNames {
		attr, err := dao.GetByComponentIDAndName(componentID, name)
		if err != nil {
			if err == gorm.ErrRecordNotFound {
				continue
			}
			return nil, err
		}
		if attr != nil && attr.AttributeValue != "" {
			extensionSet[name] = attr.AttributeValue
		}
	}
	return extensionSet, nil
}

func shouldDeferVirtualMachineSpecSync(extensionSet map[string]string) bool {
	return false
}

func (s *ServiceAction) syncRenderedVirtualMachineConfigMaps(appService *appv1.AppService) error {
	if s == nil || s.kubeClient == nil || appService == nil {
		return nil
	}
	vm := appService.GetVirtualMachine()
	if vm == nil || vm.Spec.Template == nil {
		return nil
	}
	referenced := map[string]bool{}
	for _, volume := range vm.Spec.Template.Spec.Volumes {
		if volume.ConfigMap != nil {
			referenced[volume.ConfigMap.Name] = true
		}
	}
	namespace := vm.Namespace
	for _, cm := range appService.GetConfigMaps() {
		if cm == nil || !referenced[cm.Name] {
			continue
		}
		existing, err := s.kubeClient.CoreV1().ConfigMaps(namespace).Get(context.Background(), cm.Name, metav1.GetOptions{})
		if err == nil && existing != nil {
			vmrestore.PreserveStartupMediaMetadata(existing, cm)
			cm.ResourceVersion = existing.ResourceVersion
			cm.UID = existing.UID
			if _, err = s.kubeClient.CoreV1().ConfigMaps(namespace).Update(context.Background(), cm, metav1.UpdateOptions{}); err != nil {
				return fmt.Errorf("update vm configmap %s/%s: %w", namespace, cm.Name, err)
			}
			continue
		}
		if _, err = s.kubeClient.CoreV1().ConfigMaps(namespace).Create(context.Background(), cm, metav1.CreateOptions{}); err != nil {
			return fmt.Errorf("create vm configmap %s/%s: %w", namespace, cm.Name, err)
		}
	}
	return nil
}

func (s *ServiceAction) syncVirtualMachineSpec(existingVM, desiredVM *kubevirtv1.VirtualMachine) error {
	if existingVM == nil || desiredVM == nil {
		return nil
	}
	preservedVM, err := s.pinRunningVMNetworkIdentity(existingVM)
	if err != nil {
		return err
	}
	existingVM = preservedVM
	return retry.RetryOnConflict(retry.DefaultRetry, func() error {
		currentVM, err := s.kubevirtClient.VirtualMachine(existingVM.Namespace).Get(context.Background(), existingVM.Name, metav1.GetOptions{})
		if err != nil {
			return err
		}
		if currentVM.UID != existingVM.UID {
			return fmt.Errorf("VM identity changed before synchronizing its specification")
		}
		if !sameObservedVMStorage(existingVM, currentVM) {
			return vmrestore.ErrConflict
		}
		updatedVM, changed := applyVirtualMachineSpec(currentVM, desiredVM)
		if !changed {
			return nil
		}
		_, err = vmrestore.UpdateObservedRuntimeVM(context.Background(), s.kubevirtClient.DynamicClient(), currentVM, updatedVM)
		return err
	})
}

func sameObservedVMStorage(observed, current *kubevirtv1.VirtualMachine) bool {
	if observed == nil || current == nil || !reflect.DeepEqual(observed.Spec.DataVolumeTemplates, current.Spec.DataVolumeTemplates) {
		return false
	}
	if observed.Spec.Template == nil || current.Spec.Template == nil {
		return observed.Spec.Template == nil && current.Spec.Template == nil
	}
	persistent := func(vm *kubevirtv1.VirtualMachine) map[string]kubevirtv1.Volume {
		result := map[string]kubevirtv1.Volume{}
		for _, volume := range vm.Spec.Template.Spec.Volumes {
			if volume.DataVolume != nil || volume.PersistentVolumeClaim != nil {
				result[volume.Name] = volume
			}
		}
		return result
	}
	return reflect.DeepEqual(persistent(observed), persistent(current)) && reflect.DeepEqual(observed.Spec.DataVolumeTemplates, current.Spec.DataVolumeTemplates)
}

func applyVirtualMachineSpec(existingVM, desiredVM *kubevirtv1.VirtualMachine) (*kubevirtv1.VirtualMachine, bool) {
	if existingVM == nil || desiredVM == nil {
		return existingVM, false
	}
	updatedVM := existingVM.DeepCopy()
	desiredSpec := desiredVM.Spec.DeepCopy()
	desiredSpec.RunStrategy = updatedVM.Spec.RunStrategy
	desiredSpec.Running = updatedVM.Spec.Running
	if existingVM.Spec.Template != nil && desiredSpec.Template != nil {
		// Resource rendering has no explicit network-edit intent. Preserve the
		// complete stored binding, including MACs pinned before upgrading older VMs.
		currentSpec := &updatedVM.Spec.Template.Spec
		interfaces := currentSpec.Domain.Devices.Interfaces
		for i := range interfaces {
			if interfaces[i].MacAddress != "" {
				continue
			}
			for _, next := range desiredSpec.Template.Spec.Domain.Devices.Interfaces {
				if interfaces[i].Name == next.Name {
					interfaces[i].MacAddress = next.MacAddress
					break
				}
			}
		}
		if len(interfaces) > 0 {
			desiredSpec.Template.Spec.Domain.Devices.Interfaces = interfaces
		}
		if len(currentSpec.Networks) > 0 {
			desiredSpec.Template.Spec.Networks = currentSpec.Networks
		}
		currentFirmware := existingVM.Spec.Template.Spec.Domain.Firmware
		newFirmware := desiredSpec.Template.Spec.Domain.Firmware
		if currentFirmware != nil {
			if newFirmware == nil {
				desiredSpec.Template.Spec.Domain.Firmware = currentFirmware.DeepCopy()
			} else if currentFirmware.UUID != "" && newFirmware.UUID == "" {
				newFirmware.UUID = currentFirmware.UUID
			}
		}
	}
	if reflect.DeepEqual(existingVM.Spec, *desiredSpec) {
		return existingVM, false
	}
	updatedVM.Spec = *desiredSpec
	return updatedVM, true
}
