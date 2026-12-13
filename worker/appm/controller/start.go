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

package controller

import (
	"context"
	"encoding/base64"
	"encoding/json"
	"fmt"
	"maps"
	"strings"
	"sync"
	"time"

	"github.com/goodrain/rainbond/worker/appm/store"

	"github.com/goodrain/rainbond/db"
	"github.com/goodrain/rainbond/event"
	"github.com/goodrain/rainbond/pkg/vmrestore"
	"github.com/goodrain/rainbond/util"
	v1 "github.com/goodrain/rainbond/worker/appm/types/v1"
	"github.com/sirupsen/logrus"
	corev1 "k8s.io/api/core/v1"
	"k8s.io/apimachinery/pkg/api/errors"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/client-go/util/retry"
	kubevirtv1 "kubevirt.io/api/core/v1"
	"sigs.k8s.io/yaml"
)

type startController struct {
	stopChan     chan struct{}
	controllerID string
	appService   []v1.AppService
	manager      *Manager
	ctx          context.Context
}

func (s *startController) Begin() {
	var sourceIDs = make(map[string]*v1.AppService, len(s.appService))
	var list []*v1.AppService // should be delete when using foundsequence
	for _, a := range s.appService {
		sourceIDs[a.ServiceID] = &a
		list = append(list, &a) // should be delete when using foundsequence
	}
	var sl sequencelist
	sl = append(sl, list) // should be delete when using foundsequence
	for _, slist := range sl {
		var wait sync.WaitGroup
		for _, service := range slist {
			wait.Add(1)
			go func(service v1.AppService) {
				defer wait.Done()
				logrus.Debugf("App runtime begin start app service(%s)", service.ServiceAlias)
				service.Logger.Info("App runtime begin start app service "+service.ServiceAlias, event.GetLoggerOption("starting"))
				if err := s.startOne(service); err != nil {
					service.Logger.Error(
						fmt.Sprintf("start %s failure: %s", service.ServiceAlias, truncateErr(err, 1024)),
						event.GetLoggerOption("failure"))
					service.Logger.Error(util.Translation("start service error"), event.GetCallbackLoggerOption())
					logrus.Errorf("start service %s failure %s", service.ServiceAlias, err.Error())
					if !isRecoveryAdmissionError(err) {
						s.errorCallback(service)
					}
				} else {
					logrus.Debugf("Start service %s success", service.ServiceAlias)
					service.Logger.Info(fmt.Sprintf("Start service %s success", service.ServiceAlias), event.GetLastLoggerOption())
				}
			}(*service)
		}
		wait.Wait()
		s.manager.callback(s.controllerID, nil)
	}
}

func (s *startController) errorCallback(app v1.AppService) error {
	if app.VMStartupHints != nil {
		return vmrestore.ErrRestoreUnknown
	}
	app.Logger.Info("Begin clean resources that have been created", event.GetLoggerOption("starting"))
	stopController := stopController{
		manager: s.manager,
		ctx:     s.ctx,
	}
	if err := stopController.stopOne(app); err != nil {
		logrus.Errorf("stop app failure after start failure. %s", err.Error())
		app.Logger.Error(fmt.Sprintf("Stop app failure %s", app.ServiceAlias), event.GetLoggerOption("failure"))
		return err
	}
	return nil
}

func (s *startController) startOne(app v1.AppService) error {
	if err := guardLegacyVMLifecycle(app); err != nil {
		return err
	}
	if err := guardRecoveryLifecycle(app, true); err != nil {
		return err
	}
	var publication *vmrestore.VMStartupPublication
	var startupMedia []createdVMStartupConfigMap
	if app.VMStartupHints != nil && app.GetVirtualMachine() != nil {
		var err error
		publication, err = vmrestore.PrepareNewVMStartup(vmrestore.Scope{TenantID: app.TenantID, ServiceID: app.ServiceID, Namespace: app.GetNamespace()}, app.GetVirtualMachine(), *app.VMStartupHints)
		if err != nil {
			return err
		}
	}
	//first: check and create namespace
	_, err := s.manager.client.CoreV1().Namespaces().Get(s.ctx, app.GetNamespace(), metav1.GetOptions{})
	if err != nil {
		if errors.IsNotFound(err) {
			_, err = s.manager.client.CoreV1().Namespaces().Create(s.ctx, app.GetTenant(), metav1.CreateOptions{})
		}
		if err != nil {
			return fmt.Errorf("create or check namespace failure %s", err.Error())
		}
	}
	// for custom component
	if len(app.GetManifests()) > 0 {
		for _, manifest := range app.GetManifests() {
			if err := s.manager.apply.Apply(s.ctx, manifest); err != nil {
				return fmt.Errorf("apply custom component manifest %s/%s failure %s", manifest.GetKind(), manifest.GetName(), err.Error())
			}
		}
	}
	// for core component
	//step 1: create configmap
	if configs := app.GetConfigMaps(); configs != nil {
		for _, config := range configs {
			generated := publication != nil && publication.MarkConfigMap(config)
			configMaps := s.manager.client.CoreV1().ConfigMaps(app.GetNamespace())
			createdConfigMap, err := configMaps.Create(s.ctx, config, metav1.CreateOptions{})
			if generated && err == nil {
				startupMedia = append(startupMedia, recordCreatedStartupConfigMap(publication, config.Name, createdConfigMap))
			}
			if generated && errors.IsAlreadyExists(err) {
				recoveredConfigMap, recoverErr := s.recoverOrphanVMEnvConfigMap(app, publication, config)
				if recoverErr != nil {
					return recoverErr
				}
				startupMedia = append(startupMedia, recordCreatedStartupConfigMap(publication, config.Name, recoveredConfigMap))
				err = nil
			}
			if errors.IsAlreadyExists(err) && config.Annotations[v1.ConfigFileScopeAnnotation] == v1.ConfigFileScopeOwned {
				if err := retry.RetryOnConflict(retry.DefaultRetry, func() error {
					current, err := configMaps.Get(s.ctx, config.Name, metav1.GetOptions{})
					if err != nil {
						return err
					}
					owner := current.Labels["service_id"]
					if (owner != "" && owner != app.ServiceID) || !canAdoptConfigMap(current, config) {
						return fmt.Errorf("config map %q does not belong to component %q", config.Name, app.ServiceID)
					}
					if maps.Equal(current.Data, config.Data) {
						return nil
					}
					current.Data = config.Data
					_, err = configMaps.Update(s.ctx, current, metav1.UpdateOptions{})
					return err
				}); err != nil {
					return fmt.Errorf("refresh config file %q: %w", config.Name, err)
				}
			}
			if err != nil && !errors.IsAlreadyExists(err) {
				return fmt.Errorf("create config map failure:%s", err.Error())
			}
		}
	}
	// create claims
	for _, claim := range app.GetClaimsManually() {
		logrus.Debugf("create claim: %s", claim.Name)
		_, err := s.manager.client.CoreV1().PersistentVolumeClaims(app.GetNamespace()).Create(s.ctx, claim, metav1.CreateOptions{})
		if err != nil && !errors.IsAlreadyExists(err) {
			return fmt.Errorf("create claims: %v", err)
		}
	}
	//step 2: create statefulset or deployment or job or cronjob
	if statefulset := app.GetStatefulSet(); statefulset != nil {
		_, err = s.manager.client.AppsV1().StatefulSets(app.GetNamespace()).Create(s.ctx, statefulset, metav1.CreateOptions{})
		if err != nil {
			s.logWorkloadCreateError(app, "StatefulSet", err)
			return fmt.Errorf("create statefulset failure:%s", err.Error())
		}
	}
	if deployment := app.GetDeployment(); deployment != nil {
		_, err = s.manager.client.AppsV1().Deployments(app.GetNamespace()).Create(s.ctx, deployment, metav1.CreateOptions{})
		if err != nil {
			s.logWorkloadCreateError(app, "Deployment", err)
			return fmt.Errorf("create deployment failure:%s;", err.Error())
		}
	}
	if daemonSet := app.GetDaemonSet(); daemonSet != nil {
		_, err = s.manager.client.AppsV1().DaemonSets(app.GetNamespace()).Create(s.ctx, daemonSet, metav1.CreateOptions{})
		if err != nil {
			s.logWorkloadCreateError(app, "DaemonSet", err)
			return fmt.Errorf("create daemonset failure:%s;", err.Error())
		}
	}
	if vm := app.GetVirtualMachine(); vm != nil {
		created, createErr := s.manager.kubevirtCli.VirtualMachine(app.GetNamespace()).Create(s.ctx, vm, metav1.CreateOptions{})
		err = createErr
		if err != nil {
			cleanupUnconfirmed := false
			if publication != nil && unpublishedVMErrorResult(created) && definitiveVMCreateRejection(createErr) {
				cleanupUnconfirmed = s.cleanupRejectedVMStartup(s.ctx, vm, publication, startupMedia) != nil
			}
			err = redactVMCloudInitError(err, vm)
			if cleanupUnconfirmed {
				err = fmt.Errorf("%w: %w", vmrestore.ErrRestoreUnknown, err)
			}
			s.logVirtualMachineCreateFailure(app, err)
			return fmt.Errorf("create vm failure:%w;", err)
		}
		if publication != nil {
			manager := db.GetManager()
			if manager == nil || manager.DB() == nil {
				return vmrestore.ErrReferenceUnavailable
			}
			if err := vmrestore.NewStore(manager.DB()).SealNewVMStartup(s.ctx, s.manager.client, created, *publication); err != nil {
				return err
			}
		}
	}
	if job := app.GetJob(); job != nil {
		_, err = s.manager.client.BatchV1().Jobs(app.GetNamespace()).Create(s.ctx, job, metav1.CreateOptions{})
		if err != nil {
			s.logWorkloadCreateError(app, "Job", err)
			return fmt.Errorf("create job failure:%s;", err.Error())
		}
	}
	if cronjob := app.GetCronJob(); cronjob != nil {
		_, err = s.manager.client.BatchV1().CronJobs(app.GetNamespace()).Create(s.ctx, cronjob, metav1.CreateOptions{})
		if err != nil {
			s.logWorkloadCreateError(app, "CronJob", err)
			return fmt.Errorf("create cronjob failure:%s;", err.Error())
		}
	}
	if cronjob := app.GetBetaCronJob(); cronjob != nil {
		_, err = s.manager.client.BatchV1beta1().CronJobs(app.GetNamespace()).Create(s.ctx, cronjob, metav1.CreateOptions{})
		if err != nil {
			s.logWorkloadCreateError(app, "CronJob", err)
			return fmt.Errorf("create beta cronjob failure:%s;", err.Error())
		}
	}
	//step 3: create services
	if services := app.GetServices(true); services != nil {
		if err := CreateKubeService(s.manager.client, app.GetNamespace(), services...); err != nil {
			return fmt.Errorf("create service failure %s", err.Error())
		}
	}
	//step 4: create secrets
	if secrets := append(app.GetSecrets(true), app.GetEnvVarSecrets(true)...); secrets != nil {
		for _, secret := range secrets {
			if len(secret.ResourceVersion) == 0 {
				_, err := s.manager.client.CoreV1().Secrets(app.GetNamespace()).Create(s.ctx, secret, metav1.CreateOptions{})
				if err != nil && !errors.IsAlreadyExists(err) {
					return fmt.Errorf("create secret failure:%s", err.Error())
				}
			}
		}
	}
	//step 5: create ingress
	ingresses, betaIngresses := app.GetIngress(true)
	for _, ingress := range ingresses {
		if len(ingress.ResourceVersion) == 0 {
			_, err := s.manager.client.NetworkingV1().Ingresses(app.GetNamespace()).Create(s.ctx, ingress, metav1.CreateOptions{})
			if err != nil && !errors.IsAlreadyExists(err) {
				return fmt.Errorf("create ingress failure:%s", err.Error())
			}
		}
	}
	for _, ingress := range betaIngresses {
		if len(ingress.ResourceVersion) == 0 {
			_, err := s.manager.client.NetworkingV1beta1().Ingresses(app.GetNamespace()).Create(s.ctx, ingress, metav1.CreateOptions{})
			if err != nil && !errors.IsAlreadyExists(err) {
				return fmt.Errorf("create ingress failure:%s", err.Error())
			}
		}
	}

	//step 6: create hpa
	if hpas := app.GetHPAs(); len(hpas) != 0 {
		for _, hpa := range hpas {
			if len(hpa.ResourceVersion) == 0 {
				_, err := s.manager.client.AutoscalingV2().HorizontalPodAutoscalers(hpa.GetNamespace()).Create(s.ctx, hpa, metav1.CreateOptions{})
				if err != nil && !errors.IsAlreadyExists(err) {
					logrus.Debugf("hpa: %#v", hpa)
					return fmt.Errorf("create hpa: %v", err)
				}
			}
		}
	}
	if hpas := app.GetHPABeta2s(); len(hpas) != 0 {
		for _, hpa := range hpas {
			if len(hpa.ResourceVersion) == 0 {
				_, err := s.manager.client.AutoscalingV2beta2().HorizontalPodAutoscalers(hpa.GetNamespace()).Create(s.ctx, hpa, metav1.CreateOptions{})
				if err != nil && !errors.IsAlreadyExists(err) {
					logrus.Debugf("hpa: %#v", hpa)
					return fmt.Errorf("create hpa: %v", err)
				}
			}
		}
	}
	//step 7: create CR resource
	if crd, _ := s.manager.store.GetCrd(store.ServiceMonitor); crd != nil {
		if sms := app.GetServiceMonitors(true); len(sms) > 0 {
			smClient, err := s.manager.store.GetServiceMonitorClient()
			if err != nil {
				logrus.Errorf("create service monitor client failure %s", err.Error())
			}
			if smClient != nil {
				for _, sm := range sms {
					if len(sm.ResourceVersion) == 0 {
						_, err := smClient.MonitoringV1().ServiceMonitors(sm.GetNamespace()).Create(s.ctx, sm, metav1.CreateOptions{})
						if err != nil && !errors.IsAlreadyExists(err) {
							logrus.Errorf("create service monitor failure: %s", err.Error())
						}
					}
				}
			}
		}
	}

	// Workload created successfully
	// No longer wait for pod ready - let probe health detection handle it
	// If there are issues, ReadinessUnhealthy/LivenessRestart/StartupProbeFailure events will be created
	return nil
}

// WaitingReady wait app start or upgrade ready
func (s *startController) WaitingReady(app v1.AppService) error {
	storeAppService := s.manager.store.GetAppService(app.ServiceID)
	var initTime int32
	if podt := app.GetPodTemplate(); podt != nil {
		for _, c := range podt.Spec.Containers {
			if c.ReadinessProbe != nil {
				initTime = c.ReadinessProbe.InitialDelaySeconds
				break
			}
			if c.LivenessProbe != nil {
				initTime = c.LivenessProbe.InitialDelaySeconds
				break
			}
		}
	}
	//at least waiting time is 40 second
	initTime += 40
	timeout := time.Duration(initTime * int32(app.Replicas))
	if timeout.Seconds() < 40 {
		timeout = time.Second * 40
	}
	if err := WaitReadyWithClient(s.manager.store, storeAppService, timeout, app.Logger, s.stopChan, s.manager.client); err != nil {
		return err
	}
	return nil
}
func (s *startController) Stop() error {
	close(s.stopChan)
	return nil
}

// logWorkloadCreateError logs user-friendly error messages when workload creation fails
func (s *startController) logWorkloadCreateError(app v1.AppService, workloadType string, err error) {
	if err == nil {
		return
	}

	errMsg := err.Error()
	var userMessage string

	// Analyze error and provide user-friendly messages
	if errors.IsInvalid(err) {
		userMessage = util.Translation("Deployment failed: container configuration error")
	} else if errors.IsForbidden(err) {
		if containsIgnoreCase(errMsg, "quota") || containsIgnoreCase(errMsg, "exceeded quota") {
			userMessage = util.Translation("Deployment failed: namespace resource quota exceeded")
		} else {
			userMessage = util.Translation("Deployment failed: insufficient permissions")
		}
	} else if errors.IsAlreadyExists(err) {
		// This shouldn't happen but handle it gracefully
		userMessage = fmt.Sprintf("%s already exists", workloadType)
	} else if containsIgnoreCase(errMsg, "admission webhook") {
		userMessage = util.Translation("Deployment failed: security policy violation")
	} else if containsIgnoreCase(errMsg, "timeout") {
		userMessage = util.Translation("Deployment timeout: Pod not created")
	} else {
		// Generic error with details
		userMessage = fmt.Sprintf("%s: %s", util.Translation("Create workload failed"), errMsg)
	}

	// Log to application logger so user can see it
	app.Logger.Error(userMessage, event.GetLoggerOption("failure"))
	logrus.Errorf("Service %s: %s creation failed: %v", app.ServiceAlias, workloadType, err)
}

func (s *startController) logVirtualMachineCreateFailure(app v1.AppService, err error) {
	err = redactVMCloudInitError(err, app.GetVirtualMachine())
	s.logWorkloadCreateError(app, "VirtualMachine", err)
	s.logWorkloadCreateManifest(app.ServiceAlias, "VirtualMachine", app.GetVirtualMachine())
}

func (s *startController) logWorkloadCreateManifest(serviceAlias, workloadType string, workload interface{}) {
	if workload == nil {
		return
	}
	manifest, err := marshalWorkloadManifestYAML(workload)
	if err != nil {
		logrus.Errorf("Service %s: %s create request manifest marshal failed: %v", serviceAlias, workloadType, err)
		return
	}
	logrus.Errorf("Service %s: %s create request manifest:\n%s", serviceAlias, workloadType, manifest)
}

func marshalWorkloadManifestYAML(workload interface{}) (string, error) {
	workload = redactVMCloudInitUserData(workload)
	manifestBytes, err := yaml.Marshal(workload)
	if err != nil {
		return "", err
	}
	return strings.TrimSpace(string(manifestBytes)), nil
}

func redactVMCloudInitUserData(workload interface{}) interface{} {
	vm, ok := workload.(*kubevirtv1.VirtualMachine)
	if !ok || vm == nil || vm.Spec.Template == nil {
		return workload
	}

	redactedVM := vm.DeepCopy()
	for i := range redactedVM.Spec.Template.Spec.Volumes {
		cloudInit := redactedVM.Spec.Template.Spec.Volumes[i].CloudInitNoCloud
		if cloudInit == nil {
			continue
		}
		if cloudInit.UserData != "" {
			cloudInit.UserData = "[REDACTED]"
		}
		if cloudInit.UserDataBase64 != "" {
			cloudInit.UserDataBase64 = "[REDACTED]"
		}
	}
	return redactedVM
}

type redactedVMCreateError struct {
	message  string
	original error
}

func (e redactedVMCreateError) Error() string { return e.message }

func (e redactedVMCreateError) Unwrap() error { return e.original }

func redactVMCloudInitError(err error, vm *kubevirtv1.VirtualMachine) error {
	if err == nil || vm == nil || vm.Spec.Template == nil {
		return err
	}

	message := err.Error()
	for i := range vm.Spec.Template.Spec.Volumes {
		cloudInit := vm.Spec.Template.Spec.Volumes[i].CloudInitNoCloud
		if cloudInit == nil {
			continue
		}
		if cloudInit.UserData != "" {
			message = redactVMCloudInitContent(message, cloudInit.UserData)
			for _, credential := range vmCloudInitSensitiveValues(cloudInit.UserData) {
				message = redactVMCloudInitContent(message, credential)
			}
		}
		if cloudInit.UserDataBase64 != "" {
			message = redactVMCloudInitContent(message, cloudInit.UserDataBase64)
			if decoded, decodeErr := base64.StdEncoding.DecodeString(cloudInit.UserDataBase64); decodeErr == nil {
				userData := string(decoded)
				message = redactVMCloudInitContent(message, userData)
				for _, credential := range vmCloudInitSensitiveValues(userData) {
					message = redactVMCloudInitContent(message, credential)
				}
			}
		}
	}
	if message == err.Error() {
		return err
	}
	return redactedVMCreateError{message: message, original: err}
}

func redactVMCloudInitContent(message, content string) string {
	if content == "" {
		return message
	}
	return strings.ReplaceAll(message, content, "[REDACTED]")
}

func vmCloudInitSensitiveValues(userData string) []string {
	userData = strings.TrimSpace(userData)
	userData = strings.TrimSpace(strings.TrimPrefix(userData, "#cloud-config"))
	var config struct {
		Users    []json.RawMessage `json:"users"`
		Password string            `json:"password"`
		Chpasswd struct {
			Users []struct {
				Password string `json:"password"`
			} `json:"users"`
		} `json:"chpasswd"`
	}
	if err := json.Unmarshal([]byte(userData), &config); err != nil {
		return nil
	}
	credentials := []string{config.Password}
	for _, item := range config.Users {
		var user struct {
			AuthorizedKeys  []string `json:"ssh_authorized_keys"`
			HashedPassword  string   `json:"hashed_passwd"`
			PasswordHash    string   `json:"passwd"`
			PlainTextPasswd string   `json:"plain_text_passwd"`
		}
		if err := json.Unmarshal(item, &user); err != nil {
			continue
		}
		credentials = append(credentials, user.AuthorizedKeys...)
		credentials = append(credentials, user.HashedPassword, user.PasswordHash, user.PlainTextPasswd)
	}
	for _, user := range config.Chpasswd.Users {
		credentials = append(credentials, user.Password)
	}
	return credentials
}

// containsIgnoreCase checks if s contains substr (case insensitive)
func containsIgnoreCase(s, substr string) bool {
	return strings.Contains(strings.ToLower(s), strings.ToLower(substr))
}

func (s *startController) recoverOrphanVMEnvConfigMap(app v1.AppService, publication *vmrestore.VMStartupPublication, desired *corev1.ConfigMap) (*corev1.ConfigMap, error) {
	if publication == nil || desired == nil || strings.TrimSpace(app.ServiceID) == "" || desired.Name != fmt.Sprintf("vm-env-%s", app.ServiceID) {
		return nil, vmrestore.ErrConflict
	}
	vm := app.GetVirtualMachine()
	if vm == nil || s.manager == nil || s.manager.kubevirtCli == nil {
		return nil, vmrestore.ErrConflict
	}
	if manager := db.GetManager(); manager != nil && manager.DB() != nil {
		currentState, readErr := vmrestore.NewStore(manager.DB()).Read(publication.Scope, "")
		if readErr != nil || currentState.State.StartupOperationID != "" || currentState.Receipt != nil || currentState.State.Fence != nil || currentState.State.Admission != nil {
			return nil, vmrestore.ErrConflict
		}
	}
	currentVM, vmErr := s.manager.kubevirtCli.VirtualMachine(vm.Namespace).Get(s.ctx, vm.Name, metav1.GetOptions{})
	status, ok := singleVMAPIStatus(vmErr)
	if !unpublishedVMErrorResult(currentVM) || !ok || status.Code != 404 || status.Reason != metav1.StatusReasonNotFound {
		return nil, vmrestore.ErrConflict
	}
	configMaps := s.manager.client.CoreV1().ConfigMaps(app.GetNamespace())
	existing, err := configMaps.Get(s.ctx, desired.Name, metav1.GetOptions{})
	if err != nil || existing == nil || existing.DeletionTimestamp != nil || len(existing.OwnerReferences) != 0 {
		return nil, vmrestore.ErrConflict
	}
	if owner := existing.Labels["service_id"]; owner != "" && owner != app.ServiceID {
		return nil, vmrestore.ErrConflict
	}
	updated := existing.DeepCopy()
	updated.Data = desired.Data
	if updated.Labels == nil {
		updated.Labels = map[string]string{}
	}
	for k, v := range desired.Labels {
		updated.Labels[k] = v
	}
	if updated.Annotations == nil {
		updated.Annotations = map[string]string{}
	}
	for k, v := range desired.Annotations {
		updated.Annotations[k] = v
	}
	saved, err := configMaps.Update(s.ctx, updated, metav1.UpdateOptions{})
	if err != nil {
		return nil, vmrestore.ErrConflict
	}
	return saved, nil
}
