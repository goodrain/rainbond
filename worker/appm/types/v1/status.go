// RAINBOND, Application Management Platform
// Copyright (C) 2014-2017 Goodrain Co., Ltd.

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

package v1

import (
	"crypto/sha256"
	"encoding/json"
	"fmt"
	v1 "kubevirt.io/api/core/v1"
	"time"

	"github.com/goodrain/rainbond/pkg/apis/rainbond/v1alpha1"
	"github.com/sirupsen/logrus"

	corev1 "k8s.io/api/core/v1"
	"k8s.io/apimachinery/pkg/apis/meta/v1/unstructured"
	"k8s.io/apimachinery/pkg/runtime"
)

// IsEmpty is empty
func (a *AppService) IsEmpty() bool {
	empty := len(a.pods) == 0
	if !empty {
		//The remaining pod is at the missing node and is considered closed successfully
		for _, pod := range a.pods {
			if !IsPodNodeLost(pod) {
				return false
			}
		}
		return true
	}
	return empty
}

// IsClosed is closed
func (a *AppService) IsClosed() bool {
	if a.IsCustomComponent() {
		return a.workload == nil
	}
	if a.IsThirdComponent() {
		if a.endpoints == nil || len(a.endpoints) == 0 {
			return true
		}
	} else {
		if a.IsEmpty() && a.statefulset == nil && a.deployment == nil && a.daemonset == nil && a.cronjob == nil && a.betaCronJob == nil && a.virtualmachine == nil {
			return true
		}
		if a.IsEmpty() && a.statefulset != nil && a.statefulset.ResourceVersion == "" {
			return true
		}
		if a.IsEmpty() && a.deployment != nil && a.deployment.ResourceVersion == "" {
			return true
		}
		if a.IsEmpty() && a.daemonset != nil && a.daemonset.ResourceVersion == "" {
			return true
		}
		if a.IsEmpty() && a.virtualmachine != nil && a.virtualmachine.ResourceVersion == "" {
			return true
		}
	}
	return false
}

var (
	//RUNNING if stateful or deployment exist and ready pod number is equal to the service Replicas
	RUNNING = "running"
	//CLOSED if app service is not in store
	CLOSED = "closed"
	//STARTING if stateful or deployment exist and ready pod number is less than service Replicas
	STARTING = "starting"
	//WAITING if workload created but pods are not ready yet
	WAITING = "waiting"
	//STOPPING if stateful and deployment is nil and pod number is not 0
	STOPPING = "stopping"
	//ABNORMAL if stateful or deployment exist and ready pod number is less than service Replicas and all pod status is Error
	ABNORMAL = "abnormal"
	//SOMEABNORMAL if stateful or deployment exist and ready pod number is less than service Replicas and some pod status is Error
	SOMEABNORMAL = "some_abnormal"
	//UNKNOW indeterminacy status
	UNKNOW = "unknow"
	//UPGRADE if store have more than 1 app service
	UPGRADE = "upgrade"
	//BUILDING app service is building
	BUILDING = "building"
	//BUILDEFAILURE app service is build failure
	BUILDEFAILURE = "build_failure"
	//UNDEPLOY init status
	UNDEPLOY = "undeploy"
	//SUCCEEDED if job and cronjob is succeeded
	SUCCEEDED = "succeeded"
	//PAUSED -
	PAUSED = "paused"
)

func conversionThirdComponent(obj runtime.Object) *v1alpha1.ThirdComponent {
	if third, ok := obj.(*v1alpha1.ThirdComponent); ok {
		return third
	}
	if struc, ok := obj.(*unstructured.Unstructured); ok {
		data, _ := struc.MarshalJSON()
		var third v1alpha1.ThirdComponent
		if err := json.Unmarshal(data, &third); err != nil {
			logrus.Errorf("unmarshal object to ThirdComponent failure")
			return nil
		}
		return &third
	}
	return nil
}

// GetServiceStatus get service status
func (a *AppService) GetServiceStatus() string {
	if a.ServiceType == TypeKubeBlocks {
		return RUNNING
	}

	if a.IsThirdComponent() {
		endpoints := a.GetEndpoints(false)
		if len(endpoints) == 0 {
			return CLOSED
		}
		var readyEndpointSize int
		for _, ed := range endpoints {
			for _, s := range ed.Subsets {
				readyEndpointSize += len(s.Addresses)
			}
		}
		if readyEndpointSize > 0 {
			return RUNNING
		}
		return ABNORMAL
	}
	//TODO: support custom component status
	if a.IsCustomComponent() {
		if a.workload != nil {
			switch a.workload.GetObjectKind().GroupVersionKind().Kind {
			case "ThirdComponent":
				third := conversionThirdComponent(a.workload)
				if third != nil {
					switch third.Status.Phase {
					case v1alpha1.ComponentFailed:
						return ABNORMAL
					case v1alpha1.ComponentRunning:
						return RUNNING
					case v1alpha1.ComponentPending:
						return STARTING
					}
				}
				return RUNNING
			default:
				return RUNNING
			}
		}
		return CLOSED
	}
	if a == nil {
		return CLOSED
	}
	if a.virtualmachine != nil && a.virtualmachine.Status.PrintableStatus == v1.VirtualMachineStatusStopped {
		return CLOSED
	}
	if a.IsClosed() {
		return CLOSED
	}
	if a.virtualmachine != nil {
		switch a.virtualmachine.Status.PrintableStatus {
		case v1.VirtualMachineStatusPaused:
			return PAUSED
		case v1.VirtualMachineStatusProvisioning,
			v1.VirtualMachineStatusStarting,
			v1.VirtualMachineStatusWaitingForVolumeBinding:
			return STARTING
		case v1.VirtualMachineStatusStopping,
			v1.VirtualMachineStatusTerminating:
			return STOPPING
		case v1.VirtualMachineStatusDataVolumeError,
			v1.VirtualMachineStatusCrashLoopBackOff,
			v1.VirtualMachineStatusUnschedulable,
			v1.VirtualMachineStatusErrImagePull,
			v1.VirtualMachineStatusImagePullBackOff,
			v1.VirtualMachineStatusPvcNotFound:
			return ABNORMAL
		case v1.VirtualMachineStatusMigrating:
			return RUNNING
		}
		if len(a.pods) == 0 {
			if a.virtualmachine.Status.PrintableStatus == v1.VirtualMachineStatusRunning {
				return RUNNING
			}
			return STARTING
		}
		succeed := 0
		failed := 0
		pending := 0
		running := 0
		for _, po := range a.pods {
			switch po.Status.Phase {
			case corev1.PodSucceeded:
				succeed++
			case corev1.PodFailed:
				failed++
			case corev1.PodPending:
				if hasAbnormalPods([]*corev1.Pod{po}) {
					failed++
				} else {
					pending++
				}
			case corev1.PodRunning:
				running++
			}
		}
		if failed > 0 {
			return ABNORMAL
		}
		if len(a.pods) == succeed {
			return SUCCEEDED
		}
		if running > 0 {
			return RUNNING
		}
		if pending > 0 {
			return STARTING
		}
		return RUNNING
	}
	if a.cronjob != nil {
		succeed := 0
		failed := 0
		if len(a.pods) == 0 {
			return RUNNING
		}
		for _, po := range a.pods {
			if po.Status.Phase == "Succeeded" {
				succeed++
			}
			if po.Status.Phase == "Failed" {
				failed++
			}
		}
		if len(a.pods) == succeed {
			return RUNNING
		}
		if failed > 0 {
			return ABNORMAL
		}
		return RUNNING
	}

	if a.job != nil {
		succeed := 0
		failed := 0
		for _, po := range a.pods {
			if po.Status.Phase == "Succeeded" {
				succeed++
			}
			if po.Status.Phase == "Failed" {
				failed++
			}
		}
		if len(a.pods) == succeed {
			return SUCCEEDED
		}
		if failed > 0 {
			return ABNORMAL
		}
		return RUNNING
	}

	if a.statefulset == nil && a.deployment == nil && a.daemonset == nil && len(a.pods) > 0 {
		return STOPPING
	}

	if a.daemonset != nil {
		desired := a.daemonset.Status.DesiredNumberScheduled
		ready := a.daemonset.Status.NumberReady
		if desired == 0 {
			if hasAbnormalPods(a.pods) {
				return ABNORMAL
			}
			return RUNNING
		}
		if ready >= desired && a.UpgradeComlete() {
			if hasCurrentVersionUnreadyPods(a.pods, a.DeployVersion) {
				return WAITING
			}
			return RUNNING
		}
		if len(a.pods) > 0 {
			hasOldVersion := false
			hasNewVersion := false
			for _, pod := range a.pods {
				if pod.Labels["version"] == a.DeployVersion {
					hasNewVersion = true
				} else {
					hasOldVersion = true
				}
			}
			if hasOldVersion && hasNewVersion {
				return UPGRADE
			}
		}
		if hasAbnormalPods(a.pods) {
			if ready > 0 && ready < desired {
				return SOMEABNORMAL
			}
			return ABNORMAL
		}
		return WAITING
	}

	// Deployment exists - determine status based on pod readiness and version
	if a.deployment != nil {
		// All pods ready and version matches
		if a.deployment.Status.ReadyReplicas >= int32(a.Replicas) && a.UpgradeComlete() {
			if hasCurrentVersionUnreadyPods(a.pods, a.DeployVersion) {
				return WAITING
			}
			return RUNNING
		}

		// Check if this is an upgrade scenario (old and new version pods coexist)
		if len(a.pods) > 0 {
			hasOldVersion := false
			hasNewVersion := false
			for _, pod := range a.pods {
				if pod.Labels["version"] == a.DeployVersion {
					hasNewVersion = true
				} else {
					hasOldVersion = true
				}
			}
			// Old and new versions coexist - this is upgrade
			if hasOldVersion && hasNewVersion {
				return UPGRADE
			}
		}

		// Check if there are any pods in abnormal state before returning WAITING
		if hasAbnormalPods(a.pods) {
			// Check if we have any ready pods
			readyReplicas := a.deployment.Status.ReadyReplicas
			if readyReplicas > 0 && readyReplicas < int32(a.Replicas) {
				// Some pods are ready, some are abnormal
				return SOMEABNORMAL
			}
			// All pods are abnormal or no pods are ready
			return ABNORMAL
		}

		// Deployment exists, but pods not ready yet - waiting for pods to be ready
		// This covers: initial start, restart, or scaling up
		return WAITING
	}

	// StatefulSet exists - same logic
	if a.statefulset != nil {
		// All pods ready and version matches
		if a.statefulset.Status.ReadyReplicas >= int32(a.Replicas) && a.UpgradeComlete() {
			if hasCurrentVersionUnreadyPods(a.pods, a.DeployVersion) {
				return WAITING
			}
			return RUNNING
		}

		// Check if this is an upgrade scenario
		if len(a.pods) > 0 {
			hasOldVersion := false
			hasNewVersion := false
			for _, pod := range a.pods {
				if pod.Labels["version"] == a.DeployVersion {
					hasNewVersion = true
				} else {
					hasOldVersion = true
				}
			}
			// Old and new versions coexist - this is upgrade
			if hasOldVersion && hasNewVersion {
				return UPGRADE
			}
		}

		// Check if there are any pods in abnormal state before returning WAITING
		if hasAbnormalPods(a.pods) {
			// Check if we have any ready pods
			readyReplicas := a.statefulset.Status.ReadyReplicas
			if readyReplicas > 0 && readyReplicas < int32(a.Replicas) {
				// Some pods are ready, some are abnormal
				return SOMEABNORMAL
			}
			// All pods are abnormal or no pods are ready
			return ABNORMAL
		}

		// StatefulSet exists, but pods not ready yet
		return WAITING
	}

	return UNKNOW
}

func isHaveTerminatedContainer(pods []*corev1.Pod) bool {
	for _, pod := range pods {
		for _, con := range pod.Status.ContainerStatuses {
			//have Terminated container
			if con.State.Terminated != nil && con.State.Terminated.ExitCode != 0 {
				return true
			}
			if con.LastTerminationState.Terminated != nil {
				return true
			}
		}
	}
	return false
}
func isHaveNormalTerminatedContainer(pods []*corev1.Pod) bool {
	for _, pod := range pods {
		for _, con := range pod.Status.ContainerStatuses {
			//have Terminated container
			if con.State.Terminated != nil && con.State.Terminated.ExitCode == 0 {
				return true
			}
		}
	}
	return false
}

// hasAbnormalPods checks if there are any pods in abnormal state
// This is used for Deployment and StatefulSet workloads
func hasAbnormalPods(pods []*corev1.Pod) bool {
	if len(pods) == 0 {
		return false
	}
	for _, pod := range pods {
		// Skip pods on lost nodes
		if IsPodNodeLost(pod) {
			continue
		}
		// Pending pods that cannot be scheduled should be treated as abnormal
		// so both component and app status reflect the scheduling failure.
		if pod.Status.Phase == corev1.PodPending {
			for _, condition := range pod.Status.Conditions {
				if condition.Type == corev1.PodScheduled &&
					condition.Status == corev1.ConditionFalse &&
					condition.Reason == "Unschedulable" {
					return true
				}
			}
		}
		// Check if pod phase is Failed
		if pod.Status.Phase == corev1.PodFailed {
			return true
		}
		// Check if pod has containers with non-zero exit code
		for _, con := range pod.Status.ContainerStatuses {
			if con.State.Terminated != nil && con.State.Terminated.ExitCode != 0 {
				return true
			}
			if con.LastTerminationState.Terminated != nil && con.LastTerminationState.Terminated.ExitCode != 0 {
				return true
			}
		}
	}
	return false
}

func hasCurrentVersionUnreadyPods(pods []*corev1.Pod, deployVersion string) bool {
	if deployVersion == "" || len(pods) == 0 {
		return false
	}
	for _, pod := range pods {
		if pod == nil || pod.DeletionTimestamp != nil || IsPodNodeLost(pod) {
			continue
		}
		// Terminal pods (such as historical Evicted/Failed tombstones or Succeeded pods)
		// are no longer active workload replicas and must not hold a Ready deployment in WAITING forever.
		if pod.Status.Phase == corev1.PodFailed || pod.Status.Phase == corev1.PodSucceeded {
			continue
		}
		if pod.Labels["version"] != deployVersion {
			continue
		}
		if !isPodReady(pod) {
			return true
		}
	}
	return false
}

func isPodReady(pod *corev1.Pod) bool {
	for _, condition := range pod.Status.Conditions {
		if condition.Type == corev1.PodReady {
			return condition.Status == corev1.ConditionTrue
		}
	}
	return false
}

// Ready Whether ready
func (a *AppService) Ready() bool {
	if a.statefulset != nil {
		if a.statefulset.Status.ReadyReplicas >= int32(a.Replicas) {
			return true
		}
	}
	if a.deployment != nil {
		if a.deployment.Status.ReadyReplicas >= int32(a.Replicas) {
			return true
		}
	}
	if a.daemonset != nil {
		desired := a.daemonset.Status.DesiredNumberScheduled
		if desired == 0 || a.daemonset.Status.NumberReady >= desired {
			return true
		}
	}
	if a.virtualmachine != nil {
		if a.virtualmachine.Status.Ready {
			return true
		}
	}
	if a.job != nil {
		// Check if Job has actually succeeded
		if a.job.Status.Succeeded > 0 {
			return true
		}
		// Job is still running or pending
		return false
	}
	if a.cronjob != nil {
		// CronJob is ready if it's created successfully
		// We don't check job execution status for CronJob
		return true
	}
	if a.betaCronJob != nil {
		// BetaCronJob is ready if it's created successfully
		return true
	}
	return false
}

// IsWaitting service status is waitting
// init container init-probe is running
func (a *AppService) IsWaitting() bool {
	var initcontainer []corev1.Container
	if a.statefulset != nil {
		initcontainer = a.statefulset.Spec.Template.Spec.InitContainers
		if len(initcontainer) == 0 {
			return false
		}
	}
	if a.deployment != nil {
		initcontainer = a.deployment.Spec.Template.Spec.InitContainers
		if len(initcontainer) == 0 {
			return false
		}
	}
	var haveProbeInitContainer bool
	for _, init := range initcontainer {
		if init.Image == GetProbeMeshImageName() || init.Image == GetOnlineProbeMeshImageName() {
			haveProbeInitContainer = true
			break
		}
	}
	if haveProbeInitContainer {
		if len(a.pods) == 0 {
			return true
		}
		firstPod := a.pods[0]
		for _, initconteir := range firstPod.Status.InitContainerStatuses {
			if initconteir.Image == GetProbeMeshImageName() || initconteir.Image == GetOnlineProbeMeshImageName() {
				if initconteir.State.Terminated == nil || initconteir.State.Terminated.ExitCode != 0 {
					return true
				}
			}
		}
	}
	return false
}

// GetReadyReplicas get already ready pod number
func (a *AppService) GetReadyReplicas() int32 {
	if a.statefulset != nil {
		return a.statefulset.Status.ReadyReplicas
	}
	if a.deployment != nil {
		return a.deployment.Status.ReadyReplicas
	}
	if a.daemonset != nil {
		return a.daemonset.Status.NumberReady
	}
	return 0
}

// GetRunningVersion get running version
func (a *AppService) GetRunningVersion() string {
	if a.statefulset != nil {
		return a.statefulset.Labels["version"]
	}
	if a.deployment != nil {
		return a.deployment.Labels["version"]
	}
	if a.daemonset != nil {
		return a.daemonset.Labels["version"]
	}
	return ""
}

// UpgradeComlete upgrade comlete
func (a *AppService) UpgradeComlete() bool {
	for _, pod := range a.pods {
		if pod == nil || pod.DeletionTimestamp != nil || IsPodNodeLost(pod) {
			continue
		}
		if pod.Status.Phase == corev1.PodFailed || pod.Status.Phase == corev1.PodSucceeded {
			continue
		}
		if pod.Labels["version"] != a.DeployVersion {
			return false
		}
	}
	return a.Ready()
}

// AbnormalInfo pod Abnormal info
// Record the container exception exit information in pod.
type AbnormalInfo struct {
	ServiceID     string    `json:"service_id"`
	TenantID      string    `json:"tenant_id"`
	ServiceAlias  string    `json:"service_alias"`
	PodName       string    `json:"pod_name"`
	ContainerName string    `json:"container_name"`
	Reason        string    `json:"reson"`
	Message       string    `json:"message"`
	CreateTime    time.Time `json:"create_time"`
	Count         int       `json:"count"`
}

// Hash get AbnormalInfo hash
func (a AbnormalInfo) Hash() string {
	hash := sha256.New()
	hash.Write([]byte(a.ServiceID + a.ServiceAlias))
	return fmt.Sprintf("%x", hash.Sum(nil))
}
func (a AbnormalInfo) String() string {
	return fmt.Sprintf("ServiceID: %s;ServiceAlias: %s;PodName: %s ; ContainerName: %s; Reason: %s; Message: %s",
		a.ServiceID, a.ServiceAlias, a.PodName, a.ContainerName, a.Reason, a.Message)
}
