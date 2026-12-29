// Copyright (C) 2014-2018 Goodrain Co., Ltd.
// RAINBOND, Application Management Platform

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
	"bytes"
	"context"
	"encoding/json"
	"fmt"
	"io"
	"net/http"
	"os"
	"regexp"
	"sort"
	"strconv"
	"strings"
	"time"

	"github.com/goodrain/rainbond/pkg/filemanager"
	vmrestore "github.com/goodrain/rainbond/pkg/vmrestore"

	"github.com/goodrain/rainbond/util/portprotocol"

	apisixversioned "github.com/apache/apisix-ingress-controller/pkg/kube/apisix/client/clientset/versioned"
	"github.com/goodrain/rainbond/builder/sources/registry"
	"github.com/goodrain/rainbond/config/configs"
	"github.com/goodrain/rainbond/pkg/component/grpc"
	"github.com/goodrain/rainbond/pkg/component/hubregistry"
	"github.com/goodrain/rainbond/pkg/component/k8s"
	"github.com/goodrain/rainbond/pkg/component/mq"
	"github.com/goodrain/rainbond/pkg/component/prom"
	"github.com/goodrain/rainbond/util/constants"
	appmvolume "github.com/goodrain/rainbond/worker/appm/volume"
	"k8s.io/client-go/dynamic"
	"k8s.io/client-go/kubernetes/scheme"
	"k8s.io/client-go/rest"
	"k8s.io/client-go/tools/remotecommand"
	k8sexec "k8s.io/client-go/util/exec"
	v1 "kubevirt.io/api/core/v1"
	"kubevirt.io/client-go/kubecli"

	"github.com/goodrain/rainbond/api/client/prometheus"
	apimodel "github.com/goodrain/rainbond/api/model"
	"github.com/goodrain/rainbond/api/util"
	"github.com/goodrain/rainbond/api/util/bcode"
	ctxutil "github.com/goodrain/rainbond/api/util/ctx"
	"github.com/goodrain/rainbond/builder/parser"
	"github.com/goodrain/rainbond/db"
	dberr "github.com/goodrain/rainbond/db/errors"
	dbmodel "github.com/goodrain/rainbond/db/model"
	"github.com/goodrain/rainbond/event"
	gclient "github.com/goodrain/rainbond/mq/client"
	cleanupguard "github.com/goodrain/rainbond/pkg/cleanup"
	"github.com/goodrain/rainbond/pkg/generated/clientset/versioned"
	core_util "github.com/goodrain/rainbond/util"
	"github.com/goodrain/rainbond/worker/client"
	"github.com/goodrain/rainbond/worker/discover/model"
	"github.com/goodrain/rainbond/worker/server"
	"github.com/goodrain/rainbond/worker/server/pb"
	"github.com/google/uuid"
	"github.com/jinzhu/gorm"
	"github.com/pkg/errors"
	"github.com/pquerna/ffjson/ffjson"
	"github.com/sirupsen/logrus"
	corev1 "k8s.io/api/core/v1"
	networkingv1 "k8s.io/api/networking/v1"
	rbacv1 "k8s.io/api/rbac/v1"
	k8sErrors "k8s.io/apimachinery/pkg/api/errors"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/apimachinery/pkg/apis/meta/v1/unstructured"
	"k8s.io/apiserver/pkg/util/flushwriter"
	"k8s.io/client-go/kubernetes"
)

// ErrServiceNotClosed -
var ErrServiceNotClosed = errors.New("Service has not been closed")

const vmStartRetryAttempts = 3

var vmStartRetryDelay = 200 * time.Millisecond

// ServiceAction service act
type ServiceAction struct {
	restoreStorageProvider                   vmrestore.RestoreStorageProvider
	restoreEngineFactory                     func(context.Context, string) (*vmrestore.RestoreEngine, vmrestore.Scope, error)
	snapshotEngineFactory                    func(string) (*vmrestore.SnapshotEngine, vmrestore.Scope, error)
	MQClient                                 gclient.MQClient
	statusCli                                *client.AppRuntimeSyncClient
	prometheusCli                            prometheus.Interface
	rainbondClient                           versioned.Interface
	kubeClient                               kubernetes.Interface
	kubevirtClient                           kubecli.KubevirtClient
	vmSnapshotDynamicClient                  dynamic.Interface
	dbmanager                                db.Manager
	registryCli                              *registry.Registry
	config                                   *rest.Config
	apisixClient                             *apisixversioned.Clientset
	syncVirtualMachineSpecHook               func(serviceID string) error
	getServicePodsHook                       func(serviceID string) (*pb.ServiceAppPodList, error)
	getVirtualMachineByServiceIDHook         func(serviceID string) (*v1.VirtualMachine, error)
	getVirtualMachineInstanceByServiceIDHook func(serviceID string) (*v1.VirtualMachineInstance, error)
	getDataVolumePhasesByNamesHook           func(namespace string, names []string) (map[string]string, error)
	getDataVolumeDetailsByNamesHook          func(namespace string, names []string) ([]vmDataVolumeDetail, error)
	isVMLiveUpdateClusterConfiguredHook      func(ctx context.Context) bool
	resolveTenantNamespaceHook               func(tenantID string) (string, error)
	loadVMRuntimeDeviceExtensionSetHook      func(componentID string) (map[string]string, error)
	loadVMRuntimeSpecExtensionSetHook        func(componentID string) (map[string]string, error)
	hotplugVMDataDiskHook                    func(tenantID string, volume *dbmodel.TenantServiceVolume) error
	hotunplugVMDataDiskHook                  func(volume *dbmodel.TenantServiceVolume) error
}

type dCfg struct {
	Type     string   `json:"type"`
	Servers  []string `json:"servers"`
	Key      string   `json:"key"`
	Username string   `json:"username"`
	Password string   `json:"password"`
}

type vmDataVolumeDetail struct {
	Name     string
	Phase    string
	Progress string
	Message  string
}

// CreateManager create Manger
func CreateManager() *ServiceAction {
	return &ServiceAction{
		MQClient:                mq.Default().MqClient,
		statusCli:               grpc.Default().StatusClient,
		prometheusCli:           prom.Default().PrometheusCli,
		rainbondClient:          k8s.Default().RainbondClient,
		apisixClient:            k8s.Default().ApiSixClient,
		kubeClient:              k8s.Default().Clientset,
		kubevirtClient:          k8s.Default().KubevirtCli,
		vmSnapshotDynamicClient: k8s.Default().DynamicClient,
		dbmanager:               db.GetManager(),
		registryCli:             hubregistry.Default().RegistryCli,
		config:                  k8s.Default().RestConfig,
		resolveTenantNamespaceHook: func(tenantID string) (string, error) {
			tenant, err := db.GetManager().TenantDao().GetTenantByUUID(tenantID)
			if err != nil {
				return "", err
			}
			if tenant == nil {
				return "", nil
			}
			return tenant.Namespace, nil
		},
	}
}

func (s *ServiceAction) syncVirtualMachineSpecAfterResourceUpdate(serviceID string) error {
	if s.syncVirtualMachineSpecHook != nil {
		return s.syncVirtualMachineSpecHook(serviceID)
	}
	return s.syncVirtualMachineSpecForService(serviceID)
}

// ServiceBuild service build
func (s *ServiceAction) ServiceBuild(tenantID, serviceID string, r *apimodel.BuildServiceStruct) error {
	eventID := r.Body.EventID
	logger := event.GetManager().GetLogger(eventID)
	defer event.CloseManager()

	// 检查 chaos 服务健康状态
	if err := s.checkChaosHealth(); err != nil {
		logger.Error("chaos service is not ready: "+err.Error(), map[string]string{"step": "health-check", "status": "failure"})
		return errors.New("build service is not ready, please try again later")
	}

	service, err := db.GetManager().TenantServiceDao().GetServiceByID(serviceID)
	db.GetManager().TenantServiceDao().UpdateModel(service)
	if err != nil {
		return err
	}
	if r.Body.Kind == "" {
		r.Body.Kind = "source"
	}
	switch r.Body.Kind {
	case "build_from_image":
		if err := s.buildFromImage(r, service); err != nil {
			logger.Error("The image build application task failed to send: "+err.Error(), map[string]string{"step": "callback", "status": "failure"})
			return err
		}
		logger.Info("The mirror build application task successed to send ", map[string]string{"step": "image-service", "status": "starting"})
		return nil
	case "build_from_source_code":
		if err := s.buildFromSourceCode(r, service); err != nil {
			logger.Error("The source code build application task failed to send "+err.Error(), map[string]string{"step": "callback", "status": "failure"})
			return err
		}
		logger.Info("The source code build application task successed to send ", map[string]string{"step": "source-service", "status": "starting"})
		return nil
	case "build_from_market_image":
		if err := s.buildFromImage(r, service); err != nil {
			logger.Error("The cloud image build application task failed to send "+err.Error(), map[string]string{"step": "callback", "status": "failure"})
			return err
		}
		logger.Info("The cloud image build application task successed to send ", map[string]string{"step": "image-service", "status": "starting"})
		return nil
	case "build_from_market_slug":
		if err := s.buildFromMarketSlug(r, service); err != nil {
			logger.Error("The cloud slug build application task failed to send "+err.Error(), map[string]string{"step": "callback", "status": "failure"})
			return err
		}
		logger.Info("The cloud slug build application task successed to send ", map[string]string{"step": "image-service", "status": "starting"})
		return nil
	default:
		return fmt.Errorf("unexpect kind")
	}
}
func (s *ServiceAction) buildFromMarketSlug(r *apimodel.BuildServiceStruct, service *dbmodel.TenantServices) error {
	body := make(map[string]interface{})
	if r.Body.Operator == "" {
		body["operator"] = "define"
	} else {
		body["operator"] = r.Body.Operator
	}
	body["deploy_version"] = r.Body.DeployVersion
	body["event_id"] = r.Body.EventID
	body["action"] = r.Body.Action
	body["tenant_name"] = r.Body.TenantName
	body["tenant_id"] = service.TenantID
	body["service_id"] = service.ServiceID
	body["service_alias"] = r.Body.ServiceAlias
	body["slug_info"] = r.Body.SlugInfo

	topic := gclient.BuilderTopic
	if s.isWindowsService(service.ServiceID) {
		topic = gclient.WindowsBuilderTopic
	}
	return s.MQClient.SendBuilderTopic(gclient.TaskStruct{
		Topic:    topic,
		TaskType: "build_from_market_slug",
		TaskBody: body,
	})
}

func (s *ServiceAction) buildFromImage(r *apimodel.BuildServiceStruct, service *dbmodel.TenantServices) error {
	dependIds, err := db.GetManager().TenantServiceRelationDao().GetTenantServiceRelations(service.ServiceID)
	if err != nil {
		return err
	}
	body := make(map[string]interface{})
	if r.Body.Operator == "" {
		body["operator"] = "define"
	} else {
		body["operator"] = r.Body.Operator
	}
	body["image"] = r.Body.ImageURL
	body["service_id"] = service.ServiceID
	body["deploy_version"] = r.Body.DeployVersion
	body["namespace"] = service.Namespace
	body["operator"] = r.Body.Operator
	body["event_id"] = r.Body.EventID
	body["tenant_name"] = r.Body.TenantName
	body["service_alias"] = r.Body.ServiceAlias
	body["action"] = r.Body.Action
	body["dep_sids"] = dependIds
	body["code_from"] = "image_manual"
	if r.Body.User != "" && r.Body.Password != "" {
		body["user"] = r.Body.User
		body["password"] = r.Body.Password
	}
	topic := gclient.BuilderTopic
	if s.isWindowsService(service.ServiceID) {
		topic = gclient.WindowsBuilderTopic
	}
	return s.MQClient.SendBuilderTopic(gclient.TaskStruct{
		Topic:    topic,
		TaskType: "build_from_image",
		TaskBody: body,
	})
}

func (s *ServiceAction) buildFromSourceCode(r *apimodel.BuildServiceStruct, service *dbmodel.TenantServices) error {
	logrus.Debugf("build_from_source_code")
	if r.Body.RepoURL == "" || r.Body.Branch == "" || r.Body.DeployVersion == "" || r.Body.EventID == "" {
		return fmt.Errorf("args error")
	}
	body := make(map[string]interface{})
	if r.Body.Operator == "" {
		body["operator"] = "define"
	} else {
		body["operator"] = r.Body.Operator
	}
	body["tenant_id"] = service.TenantID
	body["service_id"] = service.ServiceID
	body["repo_url"] = r.Body.RepoURL
	body["action"] = r.Body.Action
	body["lang"] = r.Body.Lang
	body["runtime"] = r.Body.Runtime
	body["deploy_version"] = r.Body.DeployVersion
	body["event_id"] = r.Body.EventID
	body["envs"] = r.Body.ENVS
	body["tenant_name"] = r.Body.TenantName
	body["branch"] = r.Body.Branch
	body["server_type"] = r.Body.ServerType
	body["service_alias"] = r.Body.ServiceAlias
	if r.Body.User != "" && r.Body.Password != "" {
		body["user"] = r.Body.User
		body["password"] = r.Body.Password
	}
	body["expire"] = 180
	topic := gclient.BuilderTopic
	if s.isWindowsService(service.ServiceID) {
		topic = gclient.WindowsBuilderTopic
	}
	return s.MQClient.SendBuilderTopic(gclient.TaskStruct{
		Topic:    topic,
		TaskType: "build_from_source_code",
		TaskBody: body,
	})
}

func (s *ServiceAction) isWindowsService(serviceID string) bool {
	label, err := db.GetManager().TenantServiceLabelDao().GetLabelByNodeSelectorKey(serviceID, "windows")
	if label == nil || err != nil {
		return false
	}
	return true
}

// AddLabel add labels
func (s *ServiceAction) AddLabel(l *apimodel.LabelsStruct, serviceID string) error {

	tx := db.GetManager().Begin()
	defer func() {
		if r := recover(); r != nil {
			logrus.Errorf("Unexpected panic occurred, rollback transaction: %v", r)
			tx.Rollback()
		}
	}()
	//V5.2: do not support service type label
	for _, label := range l.Labels {
		labelModel := dbmodel.TenantServiceLable{
			ServiceID:  serviceID,
			LabelKey:   label.LabelKey,
			LabelValue: label.LabelValue,
		}
		if err := db.GetManager().TenantServiceLabelDaoTransactions(tx).AddModel(&labelModel); err != nil {
			tx.Rollback()
			return err
		}
	}
	if err := tx.Commit().Error; err != nil {
		tx.Rollback()
		return err
	}
	return nil
}

// UpdateLabel updates labels
func (s *ServiceAction) UpdateLabel(l *apimodel.LabelsStruct, serviceID string) error {
	tx := db.GetManager().Begin()
	defer func() {
		if r := recover(); r != nil {
			logrus.Errorf("Unexpected panic occurred, rollback transaction: %v", r)
			tx.Rollback()
		}
	}()
	for _, label := range l.Labels {
		// delete old labels
		err := db.GetManager().TenantServiceLabelDaoTransactions(tx).
			DelTenantServiceLabelsByServiceIDKey(serviceID, label.LabelKey)
		if err != nil {
			logrus.Errorf("error deleting old labels: %v", err)
			tx.Rollback()
			return err
		}
		// V5.2 do not support service type label
		// add new labels
		labelModel := dbmodel.TenantServiceLable{
			ServiceID:  serviceID,
			LabelKey:   label.LabelKey,
			LabelValue: label.LabelValue,
		}
		if err := db.GetManager().TenantServiceLabelDaoTransactions(tx).AddModel(&labelModel); err != nil {
			logrus.Errorf("error adding new labels: %v", err)
			tx.Rollback()
			return err

		}
	}
	if err := tx.Commit().Error; err != nil {
		tx.Rollback()
		return err
	}
	return nil
}

// DeleteLabel deletes label
func (s *ServiceAction) DeleteLabel(l *apimodel.LabelsStruct, serviceID string) error {
	tx := db.GetManager().Begin()
	defer func() {
		if r := recover(); r != nil {
			logrus.Errorf("Unexpected panic occurred, rollback transaction: %v", r)
			tx.Rollback()
		}
	}()
	for _, label := range l.Labels {
		err := db.GetManager().TenantServiceLabelDaoTransactions(tx).
			DelTenantServiceLabelsByServiceIDKeyValue(serviceID, label.LabelKey, label.LabelValue)
		if err != nil {
			logrus.Errorf("error deleting label: %v", err)
			tx.Rollback()
			return err
		}
	}
	if err := tx.Commit().Error; err != nil {
		tx.Rollback()
		return err
	}
	return nil
}

// StartStopService start service
func (s *ServiceAction) StartStopService(sss *apimodel.StartStopStruct) error {
	services, err := db.GetManager().TenantServiceDao().GetServiceByID(sss.ServiceID)
	if err != nil {
		logrus.Errorf("get service by id error, %v", err)
		return err
	}
	TaskBody := model.StopTaskBody{
		TenantID:      sss.TenantID,
		ServiceID:     sss.ServiceID,
		DeployVersion: services.DeployVersion,
		EventID:       sss.EventID,
	}
	err = s.MQClient.SendBuilderTopic(gclient.TaskStruct{
		TaskType: sss.TaskType,
		TaskBody: TaskBody,
		Topic:    gclient.WorkerTopic,
	})
	if err != nil {
		logrus.Errorf("equque mq error, %v", err)
		return err
	}
	logrus.Debugf("equeue mq startstop task success")
	return nil
}

func markDirectVMOperationEvent(ctx context.Context, status dbmodel.EventStatus) error {
	if ctx == nil {
		return nil
	}
	event, _ := ctx.Value(ctxutil.ContextKey("event")).(*dbmodel.ServiceEvent)
	if event == nil {
		return nil
	}
	if err := db.GetManager().ServiceEventDao().SetEventStatus(ctx, status); err != nil {
		logrus.Errorf("update direct vm operation event status to %s failure: %v", status, err)
		return err
	}
	return nil
}

func (s *ServiceAction) enqueueVMStartTask(sss *apimodel.StartStopStruct, deployVersion string) error {
	return s.MQClient.SendBuilderTopic(gclient.TaskStruct{
		TaskType: "start",
		TaskBody: model.StopTaskBody{
			TenantID:      sss.TenantID,
			ServiceID:     sss.ServiceID,
			DeployVersion: deployVersion,
			EventID:       sss.EventID,
		},
		Topic: gclient.WorkerTopic,
	})
}

func isTransientVMStartError(err error) bool {
	return err != nil && (k8sErrors.IsConflict(err) || k8sErrors.IsNotFound(err))
}

func isMissingVMRootImportSpecSyncError(err error) bool {
	if err == nil {
		return false
	}
	message := strings.ToLower(err.Error())
	return strings.Contains(message, "validate vm boot path failure") &&
		strings.Contains(message, "missing imported root data volume")
}

func (s *ServiceAction) ensureVMStarted(sss *apimodel.StartStopStruct, deployVersion string, vm *v1.VirtualMachine) error {
	currentVM := vm
	var lastErr error
	for attempt := 0; attempt < vmStartRetryAttempts; attempt++ {
		if attempt > 0 {
			time.Sleep(vmStartRetryDelay)
			refreshedVM, err := s.getVirtualMachineByServiceID(sss.ServiceID)
			if err != nil {
				return err
			}
			currentVM = refreshedVM
		}
		if currentVM == nil {
			return s.enqueueVMStartTask(sss, deployVersion)
		}
		if isVMStartRequestedOrRunning(currentVM.Status.PrintableStatus) {
			return nil
		}
		if err := s.kubevirtClient.VirtualMachine(currentVM.Namespace).Start(context.Background(), currentVM.Name, &v1.StartOptions{}); err != nil {
			if !isTransientVMStartError(err) {
				return err
			}
			lastErr = err
			continue
		}
		return nil
	}
	return lastErr
}

// StartOrCreateVM starts an existing virtual machine or queues its creation.
func (s *ServiceAction) StartOrCreateVM(ctx context.Context, sss *apimodel.StartStopStruct, deployVersion string) error {
	if handled, err := s.restoredPower(ctx, sss.ServiceID, "start"); handled {
		return err
	}
	vm, err := s.getVirtualMachineByServiceID(sss.ServiceID)
	if err != nil {
		return err
	}
	if vm == nil {
		return s.enqueueVMStartTask(sss, deployVersion)
	}
	if vm.Status.PrintableStatus == v1.VirtualMachineStatusPaused {
		if err := s.kubevirtClient.VirtualMachineInstance(vm.Namespace).Unpause(context.Background(), vm.Name, &v1.UnpauseOptions{}); err != nil {
			_ = markDirectVMOperationEvent(ctx, dbmodel.EventStatusFailure)
			return err
		}
		return markDirectVMOperationEvent(ctx, dbmodel.EventStatusSuccess)
	}
	if isVMStartRequestedOrRunning(vm.Status.PrintableStatus) {
		return markDirectVMOperationEvent(ctx, dbmodel.EventStatusSuccess)
	}
	if s.syncVirtualMachineSpecHook != nil || s.dbmanager != nil {
		if err := s.syncVirtualMachineSpecAfterResourceUpdate(sss.ServiceID); err != nil {
			if !isMissingVMRootImportSpecSyncError(err) {
				_ = markDirectVMOperationEvent(ctx, dbmodel.EventStatusFailure)
				return err
			}
			logrus.Warnf("skip vm spec sync before start for existing vm with missing imported root disk: service_id=%s err=%v", sss.ServiceID, err)
		}
	}
	if err := s.ensureVMStarted(sss, deployVersion, vm); err != nil {
		_ = markDirectVMOperationEvent(ctx, dbmodel.EventStatusFailure)
		return err
	}
	return markDirectVMOperationEvent(ctx, dbmodel.EventStatusSuccess)
}

func isVMStartRequestedOrRunning(status v1.VirtualMachinePrintableStatus) bool {
	switch status {
	case v1.VirtualMachineStatusProvisioning,
		v1.VirtualMachineStatusStarting,
		v1.VirtualMachineStatusRunning,
		v1.VirtualMachineStatusMigrating,
		v1.VirtualMachineStatusWaitingForVolumeBinding:
		return true
	default:
		return false
	}
}

// RestartVM restarts the component virtual machine, creating it when absent.
func (s *ServiceAction) RestartVM(ctx context.Context, sss *apimodel.StartStopStruct, deployVersion string) error {
	if handled, err := s.restoredPower(ctx, sss.ServiceID, "restart"); handled {
		return err
	}
	vm, err := s.getVirtualMachineByServiceID(sss.ServiceID)
	if err != nil {
		return err
	}
	if vm == nil {
		startReq := *sss
		startReq.TaskType = "start"
		return s.StartOrCreateVM(ctx, &startReq, deployVersion)
	}
	if vm.Status.PrintableStatus == v1.VirtualMachineStatusStopped {
		if s.syncVirtualMachineSpecHook != nil || s.dbmanager != nil {
			if err := s.syncVirtualMachineSpecAfterResourceUpdate(sss.ServiceID); err != nil {
				if !isMissingVMRootImportSpecSyncError(err) {
					_ = markDirectVMOperationEvent(ctx, dbmodel.EventStatusFailure)
					return err
				}
				logrus.Warnf("skip vm spec sync before restart-start for existing vm with missing imported root disk: service_id=%s err=%v", sss.ServiceID, err)
			}
		}
		if err := s.ensureVMStarted(sss, deployVersion, vm); err != nil {
			_ = markDirectVMOperationEvent(ctx, dbmodel.EventStatusFailure)
			return err
		}
		return markDirectVMOperationEvent(ctx, dbmodel.EventStatusSuccess)
	}
	vm, err = s.pinRunningVMNetworkIdentity(vm)
	if err != nil {
		_ = markDirectVMOperationEvent(ctx, dbmodel.EventStatusFailure)
		return err
	}
	if err := s.kubevirtClient.VirtualMachine(vm.Namespace).Restart(context.Background(), vm.Name, &v1.RestartOptions{}); err != nil {
		_ = markDirectVMOperationEvent(ctx, dbmodel.EventStatusFailure)
		return err
	}
	return markDirectVMOperationEvent(ctx, dbmodel.EventStatusSuccess)
}

// StopVM stops the component virtual machine and records the operation result.
func (s *ServiceAction) StopVM(ctx context.Context, serviceID string) error {
	if handled, err := s.restoredPower(ctx, serviceID, "stop"); handled {
		return err
	}
	vm, err := s.getVirtualMachineByServiceID(serviceID)
	if err != nil {
		return err
	}
	if vm == nil {
		return markDirectVMOperationEvent(ctx, dbmodel.EventStatusSuccess)
	}
	if vm.Status.PrintableStatus == v1.VirtualMachineStatusStopped {
		return markDirectVMOperationEvent(ctx, dbmodel.EventStatusSuccess)
	}
	vm, err = s.pinRunningVMNetworkIdentity(vm)
	if err != nil {
		_ = markDirectVMOperationEvent(ctx, dbmodel.EventStatusFailure)
		return err
	}
	if err := s.kubevirtClient.VirtualMachine(vm.Namespace).Stop(context.Background(), vm.Name, &v1.StopOptions{}); err != nil {
		if fallbackErr := s.haltTransientVM(vm, err); fallbackErr == nil {
			return markDirectVMOperationEvent(ctx, dbmodel.EventStatusSuccess)
		}
		_ = markDirectVMOperationEvent(ctx, dbmodel.EventStatusFailure)
		return err
	}
	return markDirectVMOperationEvent(ctx, dbmodel.EventStatusSuccess)
}

func (s *ServiceAction) haltTransientVM(vm *v1.VirtualMachine, stopErr error) error {
	if s == nil || s.kubevirtClient == nil || vm == nil {
		return stopErr
	}
	switch vm.Status.PrintableStatus {
	case v1.VirtualMachineStatusProvisioning,
		v1.VirtualMachineStatusStarting,
		v1.VirtualMachineStatusStopping,
		v1.VirtualMachineStatusDataVolumeError,
		v1.VirtualMachineStatusWaitingForVolumeBinding,
		v1.VirtualMachineStatusCrashLoopBackOff,
		v1.VirtualMachineStatusImagePullBackOff,
		v1.VirtualMachineStatusErrImagePull,
		v1.VirtualMachineStatusUnschedulable,
		v1.VirtualMachineStatusPvcNotFound:
	default:
		return stopErr
	}
	updatedVM := vm.DeepCopy()
	halted := v1.RunStrategyHalted
	updatedVM.Spec.RunStrategy = &halted
	updatedVM.Spec.Running = nil
	_, err := vmrestore.UpdateObservedRuntimeVM(context.Background(), s.kubevirtClient.DynamicClient(), vm, updatedVM)
	if err != nil {
		return stopErr
	}
	return nil
}

func (s *ServiceAction) getVirtualMachineByServiceID(serviceID string) (*v1.VirtualMachine, error) {
	if s != nil && s.getVirtualMachineByServiceIDHook != nil {
		return s.getVirtualMachineByServiceIDHook(serviceID)
	}
	vms, err := s.kubevirtClient.VirtualMachine("").List(context.Background(), metav1.ListOptions{
		LabelSelector: "service_id=" + serviceID,
	})
	if err != nil {
		return nil, err
	}
	if len(vms.Items) == 0 {
		return nil, nil
	}
	vm := vms.Items[0]
	return &vm, nil
}

func (s *ServiceAction) resolveVMServiceRuntimeStatus(serviceID string) (string, bool) {
	status, ok, _ := s.resolveVMServiceRuntimeStatusWithGuest(serviceID)
	return status, ok
}

func (s *ServiceAction) resolveVMServiceRuntimeStatusWithGuest(serviceID string) (string, bool, *apimodel.VMGuestStatus) {
	status, ok, guest, _ := s.resolveVMServiceRuntimeStatusWithMedia(serviceID)
	return status, ok, guest
}

func (s *ServiceAction) resolveVMServiceRuntimeStatusWithMedia(serviceID string) (string, bool, *apimodel.VMGuestStatus, *bool) {
	if s == nil || (s.kubevirtClient == nil && (s.getVirtualMachineByServiceIDHook == nil || s.getVirtualMachineInstanceByServiceIDHook == nil)) {
		return "", false, resolveVMGuestStatus(nil, nil, true), nil
	}
	vm, vmErr := s.getVirtualMachineByServiceID(serviceID)
	if vmErr != nil {
		logrus.Warningf("service id: %s; failed to get virtual machine: %v", serviceID, vmErr)
	}
	vmi, vmiErr := s.getVirtualMachineInstanceByServiceID(serviceID)
	if vmiErr != nil {
		logrus.Warningf("service id: %s; failed to get virtual machine instance: %v", serviceID, vmiErr)
	}
	guest := resolveVMGuestStatus(vm, vmi, vmErr != nil || vmiErr != nil)
	selected := resolveVMInstallerMediaSelected(vm, vmErr != nil)
	// Importing disks can keep printableStatus at Provisioning after Stop.
	// Report the observed power state only when both reads succeeded and no
	// instance remains; a failed VMI lookup must not enable deletion.
	if vmErr == nil && vmiErr == nil && vm != nil && vmi == nil &&
		(vm.Spec.RunStrategy != nil && *vm.Spec.RunStrategy == v1.RunStrategyHalted ||
			vm.Spec.Running != nil && !*vm.Spec.Running) {
		return "closed", true, guest, selected
	}
	transitionStatus, hasTransitionStatus := resolveVMTransitionStatus(vm, vmi)
	if transitionStatus == "abnormal" {
		return transitionStatus, true, guest, selected
	}
	if restoreStatus, ok := s.resolveVMDataVolumeRuntimeStatus(vm, vmi, transitionStatus); ok {
		return restoreStatus, true, guest, selected
	}
	return transitionStatus, hasTransitionStatus, guest, selected
}

func resolveVMTransitionStatus(vm *v1.VirtualMachine, vmi *v1.VirtualMachineInstance) (string, bool) {
	if vm != nil {
		switch vm.Status.PrintableStatus {
		case v1.VirtualMachineStatusProvisioning,
			v1.VirtualMachineStatusStarting,
			v1.VirtualMachineStatusWaitingForVolumeBinding:
			return "starting", true
		case v1.VirtualMachineStatusDataVolumeError,
			v1.VirtualMachineStatusCrashLoopBackOff,
			v1.VirtualMachineStatusUnschedulable,
			v1.VirtualMachineStatusErrImagePull,
			v1.VirtualMachineStatusImagePullBackOff,
			v1.VirtualMachineStatusPvcNotFound:
			return "abnormal", true
		case v1.VirtualMachineStatusRunning,
			v1.VirtualMachineStatusMigrating:
			return "running", true
		case v1.VirtualMachineStatusPaused:
			return "paused", true
		case v1.VirtualMachineStatusStopping,
			v1.VirtualMachineStatusTerminating:
			return "stopping", true
		}
	}
	if vmi == nil {
		return "", false
	}
	for _, condition := range vmi.Status.Conditions {
		if condition.Type == v1.VirtualMachineInstanceDataVolumesReady && condition.Status == "False" {
			return "starting", true
		}
	}
	if isConditionTrue(vmi.Status.Conditions, v1.VirtualMachineInstanceProvisioning) {
		return "starting", true
	}
	switch vmi.Status.Phase {
	case v1.Pending, v1.Scheduling, v1.Scheduled, v1.VmPhaseUnset:
		return "starting", true
	case v1.Running:
		return "running", true
	case v1.Succeeded:
		return "closed", true
	case v1.Failed:
		return "abnormal", true
	}
	return "", false
}

func (s *ServiceAction) resolveVMDataVolumeRuntimeStatus(vm *v1.VirtualMachine, vmi *v1.VirtualMachineInstance, transitionStatus string) (string, bool) {
	if vm == nil || vm.Namespace == "" || vmi != nil && transitionStatus == "running" {
		return "", false
	}
	names := vmRestoreDataVolumeNames(vm)
	if len(names) == 0 {
		return "", false
	}
	phases, err := s.getDataVolumePhasesByNames(vm.Namespace, names)
	if err != nil {
		logrus.Warningf("vm %s/%s; failed to get data volume phases: %v", vm.Namespace, vm.Name, err)
		return "", false
	}
	return resolveVMDataVolumeRuntimeStatus(phases)
}

func (s *ServiceAction) resolveVMDataVolumeRestore(serviceID string) *apimodel.VMRestore {
	if s == nil || (s.kubevirtClient == nil && s.getVirtualMachineByServiceIDHook == nil) {
		return nil
	}
	vm, err := s.getVirtualMachineByServiceID(serviceID)
	if err != nil {
		logrus.Warningf("service id: %s; failed to get virtual machine for restore status: %v", serviceID, err)
		return nil
	}
	if vm == nil || vm.Namespace == "" {
		return nil
	}
	names := vmRestoreDataVolumeNames(vm)
	if len(names) == 0 {
		return nil
	}
	details, err := s.getDataVolumeDetailsByNames(vm.Namespace, names)
	if err != nil {
		logrus.Warningf("vm %s/%s; failed to get data volume restore details: %v", vm.Namespace, vm.Name, err)
		return nil
	}
	return resolveVMDataVolumeRestoreStatus(vm.Namespace, details)
}

func (s *ServiceAction) getDataVolumePhasesByNames(namespace string, names []string) (map[string]string, error) {
	if s != nil && s.getDataVolumePhasesByNamesHook != nil {
		return s.getDataVolumePhasesByNamesHook(namespace, names)
	}
	if len(names) == 0 || k8s.Default() == nil || k8s.Default().DynamicClient == nil {
		return nil, nil
	}
	phases := make(map[string]string, len(names))
	for _, name := range names {
		obj, err := k8s.Default().DynamicClient.Resource(dataVolumeGVR).Namespace(namespace).Get(context.Background(), name, metav1.GetOptions{})
		if k8sErrors.IsNotFound(err) {
			phases[name] = "Pending"
			continue
		}
		if err != nil {
			return nil, err
		}
		phase, _, _ := unstructured.NestedString(obj.Object, "status", "phase")
		phases[name] = strings.TrimSpace(phase)
	}
	return phases, nil
}

func (s *ServiceAction) getDataVolumeDetailsByNames(namespace string, names []string) ([]vmDataVolumeDetail, error) {
	if s != nil && s.getDataVolumeDetailsByNamesHook != nil {
		return s.getDataVolumeDetailsByNamesHook(namespace, names)
	}
	if len(names) == 0 || k8s.Default() == nil || k8s.Default().DynamicClient == nil {
		return nil, nil
	}
	details := make([]vmDataVolumeDetail, 0, len(names))
	for _, name := range names {
		detail := vmDataVolumeDetail{Name: name}
		obj, err := k8s.Default().DynamicClient.Resource(dataVolumeGVR).Namespace(namespace).Get(context.Background(), name, metav1.GetOptions{})
		if k8sErrors.IsNotFound(err) {
			detail.Phase = "Pending"
			details = append(details, detail)
			continue
		}
		if err != nil {
			return nil, err
		}
		phase, _, _ := unstructured.NestedString(obj.Object, "status", "phase")
		progress, _, _ := unstructured.NestedString(obj.Object, "status", "progress")
		detail.Phase = strings.TrimSpace(phase)
		detail.Progress = strings.TrimSpace(progress)
		detail.Message = dataVolumeStatusMessage(obj.Object)
		details = append(details, detail)
	}
	return details, nil
}

func dataVolumeStatusMessage(obj map[string]interface{}) string {
	conditions, _, _ := unstructured.NestedSlice(obj, "status", "conditions")
	for i := len(conditions) - 1; i >= 0; i-- {
		condition, ok := conditions[i].(map[string]interface{})
		if !ok {
			continue
		}
		message, _, _ := unstructured.NestedString(condition, "message")
		message = strings.TrimSpace(message)
		if message != "" {
			return message
		}
		reason, _, _ := unstructured.NestedString(condition, "reason")
		reason = strings.TrimSpace(reason)
		if reason != "" {
			return reason
		}
	}
	return ""
}

func vmDataVolumeNames(vm *v1.VirtualMachine) []string {
	if vm == nil {
		return nil
	}
	seen := map[string]struct{}{}
	volumeCount := 0
	if vm.Spec.Template != nil {
		volumeCount = len(vm.Spec.Template.Spec.Volumes)
	}
	names := make([]string, 0, len(vm.Spec.DataVolumeTemplates)+volumeCount)
	add := func(name string) {
		name = strings.TrimSpace(name)
		if name == "" {
			return
		}
		if _, ok := seen[name]; ok {
			return
		}
		seen[name] = struct{}{}
		names = append(names, name)
	}
	for _, template := range vm.Spec.DataVolumeTemplates {
		add(template.Name)
	}
	if vm.Spec.Template != nil {
		for _, volume := range vm.Spec.Template.Spec.Volumes {
			if volume.DataVolume != nil {
				add(volume.DataVolume.Name)
			}
		}
	}
	return names
}

func vmRestoreDataVolumeNames(vm *v1.VirtualMachine) []string {
	if vm == nil {
		return nil
	}
	seen := map[string]struct{}{}
	names := make([]string, 0, len(vm.Spec.DataVolumeTemplates))
	add := func(name string) {
		name = strings.TrimSpace(name)
		if name == "" {
			return
		}
		if _, ok := seen[name]; ok {
			return
		}
		seen[name] = struct{}{}
		names = append(names, name)
	}
	restoreTemplates := map[string]struct{}{}
	for _, template := range vm.Spec.DataVolumeTemplates {
		if !isVMRestoreDataVolumeTemplate(template) {
			continue
		}
		name := strings.TrimSpace(template.Name)
		if name == "" {
			continue
		}
		restoreTemplates[name] = struct{}{}
		add(name)
	}
	if vm.Spec.Template != nil {
		for _, volume := range vm.Spec.Template.Spec.Volumes {
			if volume.DataVolume == nil {
				continue
			}
			name := strings.TrimSpace(volume.DataVolume.Name)
			if _, ok := restoreTemplates[name]; ok {
				add(name)
			}
		}
	}
	return names
}

func isVMRestoreDataVolumeTemplate(template v1.DataVolumeTemplateSpec) bool {
	annotations := template.Annotations
	if strings.TrimSpace(annotations[appmvolume.VMArtifactImageAnnotation]) != "" {
		return true
	}
	if strings.TrimSpace(annotations[appmvolume.VMArtifactServiceAnnotation]) != "" {
		return true
	}
	return template.Spec.Source != nil && template.Spec.Source.Registry != nil
}

func resolveVMDataVolumeRestoreStatus(namespace string, details []vmDataVolumeDetail) *apimodel.VMRestore {
	if len(details) == 0 {
		return nil
	}
	restore := &apimodel.VMRestore{
		Status:      "success",
		StatusCN:    "恢复完成",
		Progress:    "100.0%",
		DataVolumes: make([]apimodel.VMRestoreDataVolume, 0, len(details)),
	}
	minProgress := 100.0
	hasNumericProgress := false
	hasUnknownProgress := false
	for _, detail := range details {
		phase := strings.TrimSpace(detail.Phase)
		progress := strings.TrimSpace(detail.Progress)
		message := strings.TrimSpace(detail.Message)
		restore.DataVolumes = append(restore.DataVolumes, apimodel.VMRestoreDataVolume{
			Name:     detail.Name,
			Phase:    phase,
			Progress: progress,
			Message:  message,
		})
		switch phase {
		case "", "Succeeded":
			continue
		case "Failed":
			restore.Status = "failure"
			restore.StatusCN = "恢复失败"
			if restore.Message == "" {
				restore.Message = formatVMRestoreMessage(detail.Name, message)
			}
		default:
			if restore.Status != "failure" {
				restore.Status = "restoring"
				restore.StatusCN = "恢复中"
			}
			if restore.Message == "" {
				restore.Message = formatVMRestoreMessage(detail.Name, message)
			}
			restore.ImporterPods = append(restore.ImporterPods, apimodel.VMRestoreImporterPod{
				Name:      "importer-" + detail.Name,
				Volume:    detail.Name,
				Namespace: namespace,
			})
		}
		if value, ok := parseVMRestoreProgress(progress); ok {
			hasNumericProgress = true
			if value < minProgress {
				minProgress = value
			}
		} else if phase != "" && phase != "Succeeded" {
			hasUnknownProgress = true
		}
	}
	if restore.Status == "restoring" || restore.Status == "failure" {
		if hasNumericProgress {
			restore.Progress = fmt.Sprintf("%.2f%%", minProgress)
		} else if hasUnknownProgress {
			restore.Progress = "N/A"
		}
	}
	return restore
}

func formatVMRestoreMessage(name, message string) string {
	name = strings.TrimSpace(name)
	message = strings.TrimSpace(message)
	if name == "" {
		return message
	}
	if message == "" {
		return name
	}
	return fmt.Sprintf("%s: %s", name, message)
}

func parseVMRestoreProgress(progress string) (float64, bool) {
	progress = strings.TrimSpace(strings.TrimSuffix(progress, "%"))
	if progress == "" || strings.EqualFold(progress, "N/A") {
		return 0, false
	}
	value, err := strconv.ParseFloat(progress, 64)
	if err != nil {
		return 0, false
	}
	return value, true
}

func resolveVMDataVolumeRuntimeStatus(phases map[string]string) (string, bool) {
	if len(phases) == 0 {
		return "", false
	}
	for _, phase := range phases {
		switch strings.TrimSpace(phase) {
		case "", "Succeeded":
			continue
		case "Failed":
			return "abnormal", true
		default:
			return "restoring", true
		}
	}
	return "", false
}

// PauseUNPauseService -
func (s *ServiceAction) PauseUNPauseService(serviceID string, pauseORunpause string) error {
	vmis, err := s.kubevirtClient.VirtualMachineInstance("").List(context.Background(), metav1.ListOptions{LabelSelector: "service_id=" + serviceID})
	if err != nil {
		return err
	}
	if vmis.Items != nil && len(vmis.Items) > 0 {
		vm := vmis.Items[0]
		if pauseORunpause == "pause" {
			err = s.kubevirtClient.VirtualMachineInstance(vm.Namespace).Pause(context.Background(), vm.Name, &v1.PauseOptions{})
		} else if pauseORunpause == "unpause" {
			err = s.kubevirtClient.VirtualMachineInstance(vm.Namespace).Unpause(context.Background(), vm.Name, &v1.UnpauseOptions{})
		}
		if err != nil {
			return err
		}
	} else {
		return fmt.Errorf("service id is %v vm is not exist", serviceID)
	}
	return nil
}

// ServiceVertical vertical service
func (s *ServiceAction) ServiceVertical(ctx context.Context, vs *model.VerticalScalingTaskBody) error {
	service, err := db.GetManager().TenantServiceDao().GetServiceByID(vs.ServiceID)
	if err != nil {
		logrus.Errorf("get service by id %s error, %s", vs.ServiceID, err)
		db.GetManager().ServiceEventDao().SetEventStatus(ctx, dbmodel.EventStatusFailure)
		return err
	}
	oldMemory := service.ContainerMemory
	oldCPU := service.ContainerCPU
	oldGPU := service.ContainerGPU
	var rollback = func(syncVM bool) {
		service.ContainerMemory = oldMemory
		service.ContainerCPU = oldCPU
		service.ContainerGPU = oldGPU
		if err := db.GetManager().TenantServiceDao().UpdateModel(service); err != nil {
			logrus.Errorf("rollback service resources failure. %v", err)
		}
		if syncVM && service.IsVM() {
			if err := s.syncVirtualMachineSpecAfterResourceUpdate(service.ServiceID); err != nil {
				logrus.Errorf("rollback vm spec sync failure. %v", err)
			}
		}
	}
	if vs.ContainerCPU != nil {
		service.ContainerCPU = *vs.ContainerCPU
	}
	if vs.ContainerMemory != nil {
		service.ContainerMemory = *vs.ContainerMemory
	}
	if vs.ContainerGPU != nil {
		service.ContainerGPU = *vs.ContainerGPU
	}
	if service.ContainerMemory == oldMemory && service.ContainerCPU == oldCPU && service.ContainerGPU == oldGPU {
		db.GetManager().ServiceEventDao().SetEventStatus(ctx, dbmodel.EventStatusSuccess)
		return nil
	}
	err = db.GetManager().TenantServiceDao().UpdateModel(service)
	if err != nil {
		db.GetManager().ServiceEventDao().SetEventStatus(ctx, dbmodel.EventStatusFailure)
		logrus.Errorf("update service memory and cpu failure. %v", err)
		return fmt.Errorf("vertical service faliure:%s", err.Error())
	}
	if service.IsVM() {
		if err := s.applyVMLiveUpdateIfPossible(service, oldCPU, oldMemory); err != nil {
			rollback(true)
			db.GetManager().ServiceEventDao().SetEventStatus(ctx, dbmodel.EventStatusFailure)
			return err
		}
		db.GetManager().ServiceEventDao().SetEventStatus(ctx, dbmodel.EventStatusSuccess)
		return nil
	}
	err = s.MQClient.SendBuilderTopic(gclient.TaskStruct{
		TaskType: "vertical_scaling",
		TaskBody: vs,
		Topic:    gclient.WorkerTopic,
	})
	if err != nil {
		// roll back service
		rollback(service.IsVM())
		logrus.Errorf("equque mq error, %v", err)
		db.GetManager().ServiceEventDao().SetEventStatus(ctx, dbmodel.EventStatusFailure)
		return err
	}
	logrus.Debugf("equeue mq vertical task success")
	return nil
}

// ServiceHorizontal Service Horizontal
func (s *ServiceAction) ServiceHorizontal(hs *model.HorizontalScalingTaskBody) error {
	service, err := db.GetManager().TenantServiceDao().GetServiceByID(hs.ServiceID)
	if err != nil {
		logrus.Errorf("get service by id %s error, %s", hs.ServiceID, err)
		return err
	}

	// for rollback database
	oldReplicas := service.Replicas
	pods, err := s.statusCli.GetServicePods(service.ServiceID)
	if err != nil {
		logrus.Errorf("get service pods error: %v", err)
		return fmt.Errorf("horizontal service faliure:%s", err.Error())
	}
	if int32(len(pods.NewPods)) == hs.Replicas {
		return bcode.ErrHorizontalDueToNoChange
	}

	service.Replicas = int(hs.Replicas)
	err = db.GetManager().TenantServiceDao().UpdateModel(service)
	if err != nil {
		logrus.Errorf("updtae service replicas failure. %v", err)
		return fmt.Errorf("horizontal service faliure:%s", err.Error())
	}

	var rollback = func() {
		service.Replicas = oldReplicas
		_ = db.GetManager().TenantServiceDao().UpdateModel(service)
	}

	err = s.MQClient.SendBuilderTopic(gclient.TaskStruct{
		TaskType: "horizontal_scaling",
		TaskBody: hs,
		Topic:    gclient.WorkerTopic,
	})
	if err != nil {
		// roll back service
		rollback()
		logrus.Errorf("equque mq error, %v", err)
		return err
	}

	// if send task success, return nil
	logrus.Debugf("enqueue mq horizontal task success")
	return nil
}

// ServiceUpgrade service upgrade
func (s *ServiceAction) ServiceUpgrade(ru *model.RollingUpgradeTaskBody) error {
	services, err := db.GetManager().TenantServiceDao().GetServiceByID(ru.ServiceID)
	if err != nil {
		logrus.Errorf("get service by id %s error %s", ru.ServiceID, err.Error())
		return err
	}
	version, err := db.GetManager().VersionInfoDao().GetVersionByDeployVersion(ru.NewDeployVersion, ru.ServiceID)
	if err != nil {
		logrus.Errorf("get service version by id %s version %s error, %s", ru.ServiceID, ru.NewDeployVersion, err.Error())
		return err
	}
	oldDeployVersion := services.DeployVersion
	var rollback = func() {
		services.DeployVersion = oldDeployVersion
		_ = db.GetManager().TenantServiceDao().UpdateModel(services)
	}
	if version.FinalStatus != "success" {
		logrus.Warnf("deploy version %s is not build success,can not change deploy version in this upgrade event", ru.NewDeployVersion)
	} else {
		services.DeployVersion = ru.NewDeployVersion
		err = db.GetManager().TenantServiceDao().UpdateModel(services)
		if err != nil {
			logrus.Errorf("update service deploy version error. %v", err)
			return fmt.Errorf("horizontal service faliure:%s", err.Error())
		}
	}
	err = s.MQClient.SendBuilderTopic(gclient.TaskStruct{
		TaskBody: ru,
		TaskType: "rolling_upgrade",
		Topic:    gclient.WorkerTopic,
	})
	if err != nil {
		// roll back service deploy version
		rollback()
		logrus.Errorf("equque upgrade message error, %v", err)
		return err
	}
	return nil
}

// ServiceCreate create service
func (s *ServiceAction) ServiceCreate(sc *apimodel.ServiceStruct) error {
	if err := normalizeVMLoginCredentialAttributes(sc.ComponentK8sAttributes); err != nil {
		return err
	}
	jsonSC, err := ffjson.Marshal(sc)
	if err != nil {
		logrus.Errorf("trans service struct to json failed. %v", err)
		return err
	}
	var ts dbmodel.TenantServices
	if err := ffjson.Unmarshal(jsonSC, &ts); err != nil {
		logrus.Errorf("trans json to tenant service error, %v", err)
		return err
	}
	if ts.ServiceName == "" {
		ts.ServiceName = ts.ServiceAlias
	}
	if ts.ContainerCPU < 0 {
		ts.ContainerCPU = 0
	}
	if ts.ContainerMemory < 0 {
		ts.ContainerMemory = 0
	}
	if ts.ContainerGPU < 0 {
		ts.ContainerGPU = 0
	}
	if ts.K8sComponentName != "" {
		if db.GetManager().TenantServiceDao().IsK8sComponentNameDuplicate(ts.AppID, ts.ServiceID, ts.K8sComponentName) {
			return bcode.ErrK8sComponentNameExists
		}
	}
	ts.UpdateTime = time.Now()
	var (
		ports         = sc.PortsInfo
		envs          = sc.EnvsInfo
		volumns       = sc.VolumesInfo
		dependVolumes = sc.DepVolumesInfo
		dependIds     = sc.DependIDs
		probes        = sc.ComponentProbes
		monitors      = sc.ComponentMonitors
		httpRules     = sc.HTTPRules
		tcpRules      = sc.TCPRules
	)
	ts.AppID = sc.AppID
	ts.DeployVersion = ""
	tx := db.GetManager().Begin()
	defer func() {
		if r := recover(); r != nil {
			logrus.Errorf("Unexpected panic occurred, rollback transaction: %v", r)
			tx.Rollback()
		}
	}()
	//create app
	if err := db.GetManager().TenantServiceDaoTransactions(tx).AddModel(&ts); err != nil {
		logrus.Errorf("add service error, %v", err)
		tx.Rollback()
		return err
	}
	//set app envs
	if len(envs) > 0 {
		var batchEnvs []*dbmodel.TenantServiceEnvVar
		for _, env := range envs {
			env := env
			env.ServiceID = ts.ServiceID
			env.TenantID = ts.TenantID
			batchEnvs = append(batchEnvs, &env)
		}
		if err := db.GetManager().TenantServiceEnvVarDaoTransactions(tx).CreateOrUpdateEnvsInBatch(batchEnvs); err != nil {
			logrus.Errorf("batch add env error, %v", err)
			tx.Rollback()
			return err
		}
	}
	//set app port
	if len(ports) > 0 {
		var batchPorts []*dbmodel.TenantServicesPort
		for _, port := range ports {
			port := port
			port.ServiceID = ts.ServiceID
			port.TenantID = ts.TenantID
			batchPorts = append(batchPorts, &port)
		}
		if err := db.GetManager().TenantServicesPortDaoTransactions(tx).CreateOrUpdatePortsInBatch(batchPorts); err != nil {
			logrus.Errorf("batch add port error, %v", err)
			tx.Rollback()
			return err
		}
	}
	//set app volumns
	if len(volumns) > 0 {
		localPath := os.Getenv("LOCAL_DATA_PATH")
		sharePath := os.Getenv("SHARE_DATA_PATH")
		if localPath == "" {
			localPath = "/grlocaldata"
		}
		if sharePath == "" {
			sharePath = "/grdata"
		}

		for _, volumn := range volumns {
			v := dbmodel.TenantServiceVolume{
				ServiceID:      ts.ServiceID,
				Category:       volumn.Category,
				VolumeType:     volumn.VolumeType,
				VolumeName:     volumn.VolumeName,
				HostPath:       volumn.HostPath,
				VolumePath:     volumn.VolumePath,
				IsReadOnly:     volumn.IsReadOnly,
				VolumeCapacity: volumn.VolumeCapacity,
				// AccessMode 读写模式（Important! A volume can only be mounted using one access mode at a time, even if it supports many. For example, a GCEPersistentDisk can be mounted as ReadWriteOnce by a single node or ReadOnlyMany by many nodes, but not at the same time. #https://kubernetes.io/docs/concepts/storage/persistent-volumes/#access-modes）
				AccessMode: volumn.AccessMode,
				// SharePolicy 共享模式
				SharePolicy: volumn.SharePolicy,
				// BackupPolicy 备份策略
				BackupPolicy: volumn.BackupPolicy,
				// ReclaimPolicy 回收策略
				ReclaimPolicy: volumn.ReclaimPolicy,
				// AllowExpansion 是否支持扩展
				AllowExpansion: volumn.AllowExpansion,
				// VolumeProviderName 使用的存储驱动别名
				VolumeProviderName: volumn.VolumeProviderName,
				// Mode 配置文件权限模式
				Mode: volumn.Mode,
			}
			v.ServiceID = ts.ServiceID
			if volumn.VolumeType == "" {
				v.VolumeType = dbmodel.ShareFileVolumeType.String()
			}
			if volumn.HostPath == "" {
				//step 1 设置主机目录
				switch volumn.VolumeType {
				//共享文件存储
				case dbmodel.ShareFileVolumeType.String():
					v.HostPath = fmt.Sprintf("%s/tenant/%s/service/%s%s", sharePath, sc.TenantID, ts.ServiceID, volumn.VolumePath)
				//本地文件存储
				case dbmodel.LocalVolumeType.String():
					if !dbmodel.ServiceType(sc.ExtendMethod).IsState() {
						tx.Rollback()
						return util.CreateAPIHandleError(400, fmt.Errorf("local volume type only support state component"))
					}
					v.HostPath = fmt.Sprintf("%s/tenant/%s/service/%s%s", localPath, sc.TenantID, ts.ServiceID, volumn.VolumePath)
				case dbmodel.ConfigFileVolumeType.String(), dbmodel.MemoryFSVolumeType.String():
					logrus.Debug("simple volume type : ", volumn.VolumeType)
				default:
					if !dbmodel.ServiceType(sc.ExtendMethod).IsState() {
						tx.Rollback()
						return util.CreateAPIHandleError(400, fmt.Errorf("custom volume type only support state component"))
					}
				}
			}
			if volumn.VolumeName == "" {
				v.VolumeName = uuid.New().String()
			}
			if err := db.GetManager().TenantServiceVolumeDaoTransactions(tx).AddModel(&v); err != nil {
				logrus.Errorf("add volumn %v error, %v", volumn.HostPath, err)
				tx.Rollback()
				return err
			}
			if volumn.FileContent != "" {
				cf := &dbmodel.TenantServiceConfigFile{
					ServiceID:   sc.ServiceID,
					VolumeName:  volumn.VolumeName,
					FileContent: volumn.FileContent,
				}
				if err := db.GetManager().TenantServiceConfigFileDaoTransactions(tx).AddModel(cf); err != nil {
					tx.Rollback()
					return util.CreateAPIHandleErrorFromDBError("error creating config file", err)
				}
			}
		}
	}
	//set app dependVolumes
	if len(dependVolumes) > 0 {
		for _, depVolume := range dependVolumes {
			depVolume.ServiceID = ts.ServiceID
			depVolume.TenantID = ts.TenantID
			volume, err := db.GetManager().TenantServiceVolumeDaoTransactions(tx).GetVolumeByServiceIDAndName(depVolume.DependServiceID, depVolume.VolumeName)
			if err != nil {
				tx.Rollback()
				return fmt.Errorf("find volume %s error %s", depVolume.VolumeName, err.Error())
			}
			depVolume.VolumeType = volume.VolumeType
			depVolume.HostPath = volume.HostPath
			if err := db.GetManager().TenantServiceMountRelationDaoTransactions(tx).AddModel(&depVolume); err != nil {
				tx.Rollback()
				return fmt.Errorf("add dep volume %s error %s", depVolume.VolumeName, err.Error())
			}
		}
	}
	//set app depends
	if len(dependIds) > 0 {
		for _, id := range dependIds {
			if err := db.GetManager().TenantServiceRelationDaoTransactions(tx).AddModel(&id); err != nil {
				logrus.Errorf("add depend_id %v error, %v", id.DependServiceID, err)
				tx.Rollback()
				return err
			}
		}
	}
	//set app label
	if sc.OSType == "windows" {
		if err := db.GetManager().TenantServiceLabelDaoTransactions(tx).AddModel(&dbmodel.TenantServiceLable{
			ServiceID:  ts.ServiceID,
			LabelKey:   dbmodel.LabelKeyNodeSelector,
			LabelValue: sc.OSType,
		}); err != nil {
			logrus.Errorf("add label %s=%s  %v error, %v", dbmodel.LabelKeyNodeSelector, sc.OSType, ts.ServiceID, err)
			tx.Rollback()
			return err
		}
	}
	// sc.Endpoints can't be nil
	// sc.Endpoints.Discovery or sc.Endpoints.Static can't be nil
	if sc.Kind == dbmodel.ServiceKindThirdParty.String() { // TODO: validate request data
		if sc.Endpoints == nil {
			tx.Rollback()
			return fmt.Errorf("endpoints can not be empty for third-party service")
		}
		if sc.Endpoints.Kubernetes != nil {
			c := &dbmodel.ThirdPartySvcDiscoveryCfg{
				ServiceID:   sc.ServiceID,
				Type:        string(dbmodel.DiscorveryTypeKubernetes),
				Namespace:   sc.Endpoints.Kubernetes.Namespace,
				ServiceName: sc.Endpoints.Kubernetes.ServiceName,
			}
			if err := db.GetManager().ThirdPartySvcDiscoveryCfgDaoTransactions(tx).
				AddModel(c); err != nil {
				logrus.Errorf("error saving discover center configuration: %v", err)
				tx.Rollback()
				return err
			}
		}
		if sc.Endpoints.Static != nil {
			for _, o := range sc.Endpoints.Static {
				ep := &dbmodel.Endpoint{
					ServiceID: sc.ServiceID,
					UUID:      core_util.NewUUID(),
				}
				address := o
				port := 0
				prefix := ""
				if strings.HasPrefix(address, "https://") {
					address = strings.Split(address, "https://")[1]
					prefix = "https://"
				}
				if strings.HasPrefix(address, "http://") {
					address = strings.Split(address, "http://")[1]
					prefix = "http://"
				}
				if strings.Contains(address, ":") {
					addressL := strings.Split(address, ":")
					address = addressL[0]
					port, _ = strconv.Atoi(addressL[1])
				}
				ep.IP = prefix + address
				ep.Port = port

				logrus.Debugf("add new endpoint: %v", ep)

				if err := db.GetManager().EndpointsDaoTransactions(tx).AddModel(ep); err != nil {
					tx.Rollback()
					logrus.Errorf("error saving o endpoint: %v", err)
					return err
				}
			}
		}
	}
	if len(probes) > 0 {
		for _, pb := range probes {
			probe := s.convertProbeModel(&pb, ts.ServiceID)
			if err := db.GetManager().ServiceProbeDaoTransactions(tx).AddModel(probe); err != nil {
				logrus.Errorf("add probe %v error, %v", probe.ProbeID, err)
				tx.Rollback()
				return err
			}
		}
	}
	if len(monitors) > 0 {
		for _, m := range monitors {
			monitor := dbmodel.TenantServiceMonitor{
				Name:            m.Name,
				TenantID:        ts.TenantID,
				ServiceID:       ts.ServiceID,
				ServiceShowName: m.ServiceShowName,
				Port:            m.Port,
				Path:            m.Path,
				Interval:        m.Interval,
			}
			if err := db.GetManager().TenantServiceMonitorDaoTransactions(tx).AddModel(&monitor); err != nil {
				logrus.Errorf("add monitor %v error, %v", monitor.Name, err)
				tx.Rollback()
				return err
			}
		}
	}
	if len(httpRules) > 0 {
		for _, httpRule := range httpRules {
			if err := GetGatewayHandler().CreateHTTPRule(tx, &httpRule); err != nil {
				logrus.Errorf("add service http rule error %v", err)
				tx.Rollback()
				return err
			}
		}
	}
	if len(tcpRules) > 0 {
		for _, tcpRule := range tcpRules {
			if GetGatewayHandler().TCPIPPortExists(tcpRule.IP, tcpRule.Port) {
				logrus.Debugf("tcp rule %v:%v exists", tcpRule.IP, tcpRule.Port)
				continue
			}
			if err := GetGatewayHandler().CreateTCPRule(tx, &tcpRule); err != nil {
				logrus.Errorf("add service tcp rule error %v", err)
				tx.Rollback()
				return err
			}
		}
	}
	if len(sc.ComponentK8sAttributes) > 0 {
		var batchAttrs []*dbmodel.ComponentK8sAttributes
		for _, k8sAttr := range sc.ComponentK8sAttributes {
			attr := k8sAttr
			batchAttrs = append(batchAttrs, attr.DbModel(ts.TenantID, ts.ServiceID))
		}
		if err := db.GetManager().ComponentK8sAttributeDaoTransactions(tx).CreateOrUpdateAttributesInBatch(batchAttrs); err != nil {
			tx.Rollback()
			return err
		}
	}
	labelModel := dbmodel.TenantServiceLable{
		ServiceID:  ts.ServiceID,
		LabelKey:   dbmodel.LabelKeyServiceType,
		LabelValue: core_util.StatelessServiceType,
	}
	if ts.IsState() {
		labelModel.LabelValue = core_util.StatefulServiceType
	}
	if err := db.GetManager().TenantServiceLabelDaoTransactions(tx).AddModel(&labelModel); err != nil {
		tx.Rollback()
		return err
	}

	// TODO: create default probe for third-party service.
	if err := tx.Commit().Error; err != nil {
		tx.Rollback()
		return err
	}
	logrus.Debugf("create a new app %s success", ts.ServiceAlias)

	return nil
}

func (s *ServiceAction) convertProbeModel(req *apimodel.ServiceProbe, serviceID string) *dbmodel.TenantServiceProbe {
	return &dbmodel.TenantServiceProbe{
		ServiceID:          serviceID,
		Cmd:                req.Cmd,
		FailureThreshold:   req.FailureThreshold,
		HTTPHeader:         req.HTTPHeader,
		InitialDelaySecond: req.InitialDelaySecond,
		IsUsed:             &req.IsUsed,
		Mode:               req.Mode,
		Path:               req.Path,
		PeriodSecond:       req.PeriodSecond,
		Port:               req.Port,
		ProbeID:            req.ProbeID,
		Scheme:             req.Scheme,
		SuccessThreshold:   req.SuccessThreshold,
		TimeoutSecond:      req.TimeoutSecond,
		FailureAction:      req.FailureAction,
	}
}

// ServiceUpdate update service
func (s *ServiceAction) ServiceUpdate(sc map[string]interface{}) error {
	ts, err := db.GetManager().TenantServiceDao().GetServiceByID(sc["service_id"].(string))
	if err != nil {
		return err
	}
	oldMemory := ts.ContainerMemory
	oldCPU := ts.ContainerCPU
	oldGPU := ts.ContainerGPU
	if memory, ok := sc["container_memory"].(int); ok && memory >= 0 {
		ts.ContainerMemory = memory
	}
	if cpu, ok := sc["container_cpu"].(int); ok && cpu >= 0 {
		ts.ContainerCPU = cpu
	}
	if gpu, ok := sc["container_gpu"].(int); ok {
		ts.ContainerCPU = gpu
	}
	if name, ok := sc["service_name"].(string); ok && name != "" {
		ts.ServiceName = name
	}
	if appID, ok := sc["app_id"].(string); ok && appID != "" {
		ts.AppID = appID
	}
	if k8sComponentName, ok := sc["k8s_component_name"].(string); ok && k8sComponentName != "" {
		if db.GetManager().TenantServiceDao().IsK8sComponentNameDuplicate(ts.AppID, ts.ServiceID, k8sComponentName) {
			return bcode.ErrK8sComponentNameExists
		}
		ts.K8sComponentName = k8sComponentName
	}
	if sc["extend_method"] != nil {
		extendMethod := sc["extend_method"].(string)
		ts.ExtendMethod = extendMethod
		// if component replicas is more than 1, so can't change service type to singleton
		if ts.Replicas > 1 && ts.IsSingleton() {
			err := fmt.Errorf("service[%s] replicas > 1, can't change service typ to stateless_singleton", ts.ServiceAlias)
			return err
		}
		volumes, err := db.GetManager().TenantServiceVolumeDao().GetTenantServiceVolumesByServiceID(ts.ServiceID)
		if err != nil {
			return err
		}
		for _, vo := range volumes {
			if vo.VolumeType == dbmodel.ShareFileVolumeType.String() || vo.VolumeType == dbmodel.MemoryFSVolumeType.String() {
				continue
			}
			if vo.VolumeType == dbmodel.LocalVolumeType.String() && !ts.IsState() {
				err := fmt.Errorf("service[%s] has local volume type, can't change type to stateless", ts.ServiceAlias)
				return err
			}
			// if component use volume, what it accessMode is rwo, can't change volume type to stateless
			if vo.AccessMode == "RWO" && !ts.IsState() {
				err := fmt.Errorf("service[%s] volume[%s] access_mode is RWO, can't change type to stateless", ts.ServiceAlias, vo.VolumeName)
				return err
			}
		}
		ts.ExtendMethod = extendMethod
		ts.ServiceType = extendMethod
	}
	if js, ok := sc["job_strategy"].(string); ok {
		ts.JobStrategy = js
	}
	resourceChanged := ts.ContainerMemory != oldMemory || ts.ContainerCPU != oldCPU || ts.ContainerGPU != oldGPU
	//update component
	if err := db.GetManager().TenantServiceDao().UpdateModel(ts); err != nil {
		logrus.Errorf("update service error, %v", err)
		return err
	}
	if resourceChanged && ts.IsVM() {
		if err := s.syncVirtualMachineSpecAfterResourceUpdate(ts.ServiceID); err != nil {
			ts.ContainerMemory = oldMemory
			ts.ContainerCPU = oldCPU
			ts.ContainerGPU = oldGPU
			if rollbackErr := db.GetManager().TenantServiceDao().UpdateModel(ts); rollbackErr != nil {
				logrus.Errorf("rollback service resource update failure. %v", rollbackErr)
			}
			return err
		}
	}
	return nil
}

// LanguageSet language set
func (s *ServiceAction) LanguageSet(langS *apimodel.LanguageSet) error {
	logrus.Debugf("service id is %s, language is %s", langS.ServiceID, langS.Language)
	services, err := db.GetManager().TenantServiceDao().GetServiceByID(langS.ServiceID)
	if err != nil {
		logrus.Errorf("get service by id error, %v, %v", services, err)
		return err
	}
	if langS.Language == "java" {
		services.ContainerMemory = 512
		if err := db.GetManager().TenantServiceDao().UpdateModel(services); err != nil {
			logrus.Errorf("update tenant service error %v", err)
			return err
		}
	}
	return nil
}

// GetService get service(s)
func (s *ServiceAction) GetService(tenantID string) ([]*dbmodel.TenantServices, error) {
	services, err := db.GetManager().TenantServiceDao().GetServicesAllInfoByTenantID(tenantID)
	if err != nil {
		logrus.Errorf("get service by id error, %v, %v", services, err)
		return nil, err
	}
	var serviceIDs []string
	for _, s := range services {
		serviceIDs = append(serviceIDs, s.ServiceID)
	}
	status := s.statusCli.GetStatuss(strings.Join(serviceIDs, ","))
	for _, s := range services {
		if status, ok := status[s.ServiceID]; ok {
			s.CurStatus = status
		}
	}
	return services, nil
}

// GetServicesByAppID get service(s) by appID
func (s *ServiceAction) GetServicesByAppID(appID string, page, pageSize int) (*apimodel.ListServiceResponse, error) {
	var resp apimodel.ListServiceResponse
	services, total, err := db.GetManager().TenantServiceDao().GetServicesInfoByAppID(appID, page, pageSize)
	if err != nil {
		logrus.Errorf("get service by application id error, %v, %v", services, err)
		return nil, err
	}
	var serviceIDs []string
	for _, s := range services {
		serviceIDs = append(serviceIDs, s.ServiceID)
	}
	status := s.statusCli.GetStatuss(strings.Join(serviceIDs, ","))
	for _, s := range services {
		if status, ok := status[s.ServiceID]; ok {
			s.CurStatus = status
		}
	}
	if services != nil {
		resp.Services = services
	} else {
		resp.Services = make([]*dbmodel.TenantServices, 0)
	}

	resp.Page = page
	resp.Total = total
	resp.PageSize = pageSize
	return &resp, nil
}

// GetPagedTenantRes get pagedTenantServiceRes(s)
func (s *ServiceAction) GetPagedTenantRes(offset, len int) ([]*apimodel.TenantResource, int, error) {
	allstatus := s.statusCli.GetAllStatus()
	var serviceIDs []string
	for k, v := range allstatus {
		if !s.statusCli.IsClosedStatus(v) {
			serviceIDs = append(serviceIDs, k)
		}
	}
	services, count, err := db.GetManager().TenantServiceDao().GetPagedTenantService(offset, len, serviceIDs)
	if err != nil {
		logrus.Errorf("get service by id error, %v, %v", services, err)
		return nil, count, err
	}
	var result []*apimodel.TenantResource
	for _, v := range services {
		var res apimodel.TenantResource
		res.UUID, _ = v["tenant"].(string)
		res.Name, _ = v["tenant_name"].(string)
		res.EID, _ = v["eid"].(string)
		res.AllocatedCPU, _ = v["capcpu"].(int)
		res.AllocatedMEM, _ = v["capmem"].(int)
		res.UsedCPU, _ = v["usecpu"].(int)
		res.UsedMEM, _ = v["usemem"].(int)
		result = append(result, &res)
	}
	return result, count, nil
}

// GetTenantRes get pagedTenantServiceRes(s)
func (s *ServiceAction) GetTenantRes(uuid string) (*apimodel.TenantResource, error) {
	if logrus.IsLevelEnabled(logrus.DebugLevel) {
		defer core_util.Elapsed("[ServiceAction] get tenant resource")()
	}

	tenant, err := db.GetManager().TenantDao().GetTenantByUUID(uuid)
	if err != nil {
		logrus.Errorf("get tenant %s info failure %v", uuid, err.Error())
		return nil, err
	}
	services, err := db.GetManager().TenantServiceDao().GetServicesByTenantID(uuid)
	if err != nil {
		logrus.Errorf("get service by id error, %v, %v", services, err.Error())
		return nil, err
	}
	var serviceIDs string
	var AllocatedCPU, AllocatedMEM int
	for _, ser := range services {
		if serviceIDs == "" {
			serviceIDs += ser.ServiceID
		} else {
			serviceIDs += "," + ser.ServiceID
		}
		AllocatedCPU += ser.ContainerCPU * ser.Replicas
		AllocatedMEM += ser.ContainerMemory * ser.Replicas
	}
	tenantResUesd, err := s.statusCli.GetTenantResource(uuid)
	if err != nil {
		logrus.Errorf("get tenant %s resource failure %s", uuid, err.Error())
	}
	disks := GetServicesDiskDeprecated(strings.Split(serviceIDs, ","), s.prometheusCli)
	var value float64
	for _, v := range disks {
		value += v
	}
	var res apimodel.TenantResource
	res.UUID = uuid
	res.Name = tenant.Name
	res.EID = tenant.EID
	res.AllocatedCPU = AllocatedCPU
	res.AllocatedMEM = AllocatedMEM
	if tenantResUesd != nil {
		res.UsedCPU = int(tenantResUesd.CpuRequest)
		res.UsedMEM = int(tenantResUesd.MemoryRequest)
	}
	res.UsedDisk = value
	return &res, nil
}

// GetServicesDiskDeprecated -
func GetServicesDiskDeprecated(ids []string, prometheusCli prometheus.Interface) map[string]float64 {
	if logrus.IsLevelEnabled(logrus.DebugLevel) {
		defer core_util.Elapsed("[GetServicesDiskDeprecated] get tenant resource")()
	}

	result := make(map[string]float64)
	uniqueIDs := make(map[string]struct{}, len(ids))
	for _, id := range ids {
		if id != "" {
			uniqueIDs[id] = struct{}{}
		}
	}
	if len(uniqueIDs) == 0 {
		return result
	}
	rawIDs := make([]string, 0, len(uniqueIDs))
	for id := range uniqueIDs {
		rawIDs = append(rawIDs, id)
	}
	sort.Strings(rawIDs)
	//query disk used in prometheus
	query := fmt.Sprintf(`max(app_resource_appfs{%s}) by(service_id)`, buildExactPrometheusLabelMatcher("service_id", rawIDs))
	metric := prometheusCli.GetMetric(query, time.Now())
	for _, re := range metric.MetricData.MetricValues {
		var serviceID = re.Metadata["service_id"]
		if re.Sample != nil {
			result[serviceID] = re.Sample.Value()
		}
	}
	return result
}

// CodeCheck code check
func (s *ServiceAction) CodeCheck(c *apimodel.CheckCodeStruct) error {
	err := s.MQClient.SendBuilderTopic(gclient.TaskStruct{
		TaskType: "code_check",
		TaskBody: c.Body,
		Topic:    gclient.BuilderTopic,
	})
	if err != nil {
		logrus.Errorf("equque mq error, %v", err)
		return err
	}
	return nil
}

// ServiceDepend service depend
func (s *ServiceAction) ServiceDepend(action string, ds *apimodel.DependService) error {
	defer func() {
		if ds == nil || ds.ServiceID == "" {
			return
		}
		if err := s.syncVirtualMachineSpecAfterResourceUpdate(ds.ServiceID); err != nil {
			logrus.Warningf("sync vm spec after dependency change failed for %s: %v", ds.ServiceID, err)
		}
	}()
	switch action {
	case "add":
		tsr := &dbmodel.TenantServiceRelation{
			TenantID:          ds.TenantID,
			ServiceID:         ds.ServiceID,
			DependServiceID:   ds.DepServiceID,
			DependServiceType: ds.DepServiceType,
			DependOrder:       1,
		}
		if err := db.GetManager().TenantServiceRelationDao().AddModel(tsr); err != nil {
			logrus.Errorf("add depend error, %v", err)
			if err == dberr.ErrRecordAlreadyExist {
				return nil
			}
			return err
		}
	case "delete":
		logrus.Debugf("serviceid is %v, depid is %v", ds.ServiceID, ds.DepServiceID)
		if err := db.GetManager().TenantServiceRelationDao().DeleteRelationByDepID(ds.ServiceID, ds.DepServiceID); err != nil {
			logrus.Errorf("delete depend error, %v", err)
			return err
		}
	}
	return nil
}

// EnvAttr env attr
func (s *ServiceAction) EnvAttr(action string, at *dbmodel.TenantServiceEnvVar, oldAttrNames ...string) error {
	switch action {
	case "add":
		if err := db.GetManager().TenantServiceEnvVarDao().AddModel(at); err != nil {
			logrus.Errorf("add env %v error, %v", at.AttrName, err)
			return err
		}
	case "delete":
		if err := db.GetManager().TenantServiceEnvVarDao().DeleteModel(at.ServiceID, at.AttrName); err != nil {
			logrus.Errorf("delete env %v error, %v", at.AttrName, err)
			return err
		}
	case "update":
		oldAttrName := at.AttrName
		if len(oldAttrNames) > 0 && oldAttrNames[0] != "" {
			oldAttrName = oldAttrNames[0]
		}
		if err := db.GetManager().TenantServiceEnvVarDao().UpdateModelByAttrName(at, oldAttrName); err != nil {
			logrus.Errorf("update env %v error,%v", at.AttrName, err)
			return err
		}
	}
	if at != nil && at.ServiceID != "" {
		service, err := s.getDBManager().TenantServiceDao().GetServiceByID(at.ServiceID)
		if err != nil {
			return err
		}
		if service != nil && service.IsVM() {
			if err := s.syncVirtualMachineSpecAfterResourceUpdate(at.ServiceID); err != nil {
				return err
			}
		}
	}
	return nil
}

// CreatePorts -
func (s *ServiceAction) CreatePorts(tenantID, serviceID string, vps *apimodel.ServicePorts) error {
	tx := db.GetManager().Begin()
	defer func() {
		if r := recover(); r != nil {
			logrus.Errorf("Unexpected panic occurred, rollback transaction: %v", r)
			tx.Rollback()
		}
	}()

	for _, vp := range vps.Port {
		// make sure K8sServiceName is unique
		if vp.K8sServiceName != "" {
			port, err := db.GetManager().TenantServicesPortDaoTransactions(tx).GetByTenantAndName(tenantID, vp.K8sServiceName)
			if err != nil && err != gorm.ErrRecordNotFound {
				tx.Rollback()
				return err
			}
			if port != nil && port.ServiceID != serviceID {
				tx.Rollback()
				return bcode.ErrK8sServiceNameExists
			}
		}

		var vpD dbmodel.TenantServicesPort
		vpD.ServiceID = serviceID
		vpD.TenantID = tenantID
		vpD.IsInnerService = &vp.IsInnerService
		vpD.IsOuterService = &vp.IsOuterService
		vpD.ContainerPort = vp.ContainerPort
		vpD.MappingPort = vp.MappingPort
		vpD.Protocol = vp.Protocol
		vpD.PortAlias = vp.PortAlias
		vpD.K8sServiceName = vp.K8sServiceName
		if err := db.GetManager().TenantServicesPortDaoTransactions(tx).AddModel(&vpD); err != nil {
			// A previous request may have saved the port but failed to enqueue
			// its access rules. Only an identical request can resume that work.
			if !errors.Is(err, dberr.ErrRecordAlreadyExist) {
				tx.Rollback()
				return err
			}
			existing, lookupErr := db.GetManager().TenantServicesPortDaoTransactions(tx).GetPort(serviceID, vp.ContainerPort)
			if lookupErr != nil || !sameServicePort(existing, &vpD) {
				tx.Rollback()
				return err
			}
		}
	}

	if err := tx.Commit().Error; err != nil {
		tx.Rollback()
		return err
	}

	// Creation must apply enabled access just like the existing open action.
	// Persist first so the worker observes the complete port configuration.
	for _, port := range vps.Port {
		for _, inner := range []bool{true, false} {
			if (inner && !port.IsInnerService) || (!inner && !port.IsOuterService) {
				continue
			}
			if err := GetGatewayHandler().SendTaskDeprecated(map[string]interface{}{
				"service_id": serviceID,
				"action":     "port-open",
				"port":       port.ContainerPort,
				"is_inner":   inner,
			}); err != nil {
				return fmt.Errorf("port %d saved but access synchronization could not be queued; retry the request: %w", port.ContainerPort, err)
			}
		}
	}
	return nil
}

func sameServicePort(existing, requested *dbmodel.TenantServicesPort) bool {
	return existing != nil && existing.TenantID == requested.TenantID &&
		existing.ServiceID == requested.ServiceID && existing.ContainerPort == requested.ContainerPort &&
		existing.MappingPort == requested.MappingPort && existing.Protocol == requested.Protocol &&
		existing.PortAlias == requested.PortAlias && existing.K8sServiceName == requested.K8sServiceName &&
		existing.IsInnerService != nil && existing.IsOuterService != nil &&
		*existing.IsInnerService == *requested.IsInnerService && *existing.IsOuterService == *requested.IsOuterService
}

func (s *ServiceAction) deletePorts(componentID string, tenantID string, ports *apimodel.ServicePorts) error {
	component, err := db.GetManager().TenantServiceDao().GetServiceByID(componentID)
	if err != nil {
		return err
	}
	tenant, err := db.GetManager().TenantDao().GetTenantByUUID(tenantID)
	if err != nil {
		return err
	}
	return db.GetManager().DB().Transaction(func(tx *gorm.DB) error {
		for _, port := range ports.Port {
			err = k8s.Default().ApiSixClient.ApisixV2().ApisixRoutes(tenant.Namespace).DeleteCollection(context.Background(), metav1.DeleteOptions{}, metav1.ListOptions{
				LabelSelector: "component_sort=" + component.ServiceAlias + ",port=" + strconv.Itoa(port.ContainerPort),
			})
			if err != nil {
				return err
			}
			if err := db.GetManager().TenantServicesPortDaoTransactions(tx).DeleteModel(componentID, port.ContainerPort); err != nil {
				return err
			}

			// delete related ingress rules
			if err := GetGatewayHandler().DeleteIngressRulesByComponentPort(tx, componentID, port.ContainerPort); err != nil {
				return err
			}
		}

		return nil
	})
}

// SyncComponentPorts -
func (s *ServiceAction) SyncComponentPorts(tx *gorm.DB, app *dbmodel.Application, components []*apimodel.Component) error {
	var (
		componentIDs []string
		ports        []*dbmodel.TenantServicesPort
	)
	for _, component := range components {
		if component.Ports == nil {
			continue
		}
		componentIDs = append(componentIDs, component.ComponentBase.ComponentID)
		for _, port := range component.Ports {
			ports = append(ports, port.DbModel(app.TenantID, component.ComponentBase.ComponentID))
		}
	}
	if err := db.GetManager().TenantServicesPortDaoTransactions(tx).DeleteByComponentIDs(componentIDs); err != nil {
		return err
	}
	return db.GetManager().TenantServicesPortDaoTransactions(tx).CreateOrUpdatePortsInBatch(ports)
}

// PortVar port var
func (s *ServiceAction) PortVar(action, tenantID, serviceID string, vps *apimodel.ServicePorts, oldPort int) error {
	crt, err := db.GetManager().TenantServicePluginRelationDao().CheckSomeModelPluginByServiceID(
		serviceID,
		dbmodel.InBoundNetPlugin,
	)
	if err != nil {
		return err
	}
	switch action {
	case "delete":
		return s.deletePorts(serviceID, tenantID, vps)
	case "update":
		tx := db.GetManager().Begin()
		defer func() {
			if r := recover(); r != nil {
				logrus.Errorf("Unexpected panic occurred, rollback transaction: %v", r)
				tx.Rollback()
			}
		}()
		for _, vp := range vps.Port {
			//port更新单个请求
			oldPort = vp.ContainerPort
			vpD, err := db.GetManager().TenantServicesPortDaoTransactions(tx).GetPort(serviceID, oldPort)
			if err != nil {
				tx.Rollback()
				return err
			}
			if vp.Protocol != vpD.Protocol {
				rules, ruleErr := db.GetManager().TCPRuleDaoTransactions(tx).GetTCPRuleByServiceIDAndContainerPort(serviceID, oldPort)
				if ruleErr != nil && ruleErr != gorm.ErrRecordNotFound {
					tx.Rollback()
					return ruleErr
				}
				for _, rule := range rules {
					if !portprotocol.Allows(vp.Protocol, rule.Protocol) {
						tx.Rollback()
						return bcode.NewBadRequest("remove incompatible external mappings before changing the component protocol")
					}
				}
				if vp.Protocol != "http" && vpD.IsOuterService != nil && *vpD.IsOuterService {
					httpRules, ruleErr := db.GetManager().HTTPRuleDaoTransactions(tx).GetHTTPRuleByServiceIDAndContainerPort(serviceID, oldPort)
					if ruleErr != nil && ruleErr != gorm.ErrRecordNotFound {
						tx.Rollback()
						return ruleErr
					}
					if len(httpRules) > 0 {
						tx.Rollback()
						return bcode.NewBadRequest("remove HTTP routes before changing the component protocol")
					}
				}
			}
			// make sure K8sServiceName is unique
			if vp.K8sServiceName != "" {
				port, err := db.GetManager().TenantServicesPortDaoTransactions(tx).GetByTenantAndName(tenantID, vp.K8sServiceName)
				if err != nil && err != gorm.ErrRecordNotFound {
					tx.Rollback()
					return err
				}
				if port != nil && vpD.K8sServiceName != vp.K8sServiceName && port.ServiceID != serviceID {
					tx.Rollback()
					return bcode.ErrK8sServiceNameExists
				}
			}

			vpD.ServiceID = serviceID
			vpD.TenantID = tenantID
			vpD.IsInnerService = &vp.IsInnerService
			vpD.IsOuterService = &vp.IsOuterService
			vpD.ContainerPort = vp.ContainerPort
			vpD.MappingPort = vp.MappingPort
			vpD.Protocol = vp.Protocol
			vpD.PortAlias = vp.PortAlias
			vpD.K8sServiceName = vp.K8sServiceName
			if err := db.GetManager().TenantServicesPortDaoTransactions(tx).UpdateModel(vpD); err != nil {
				logrus.Errorf("update port var error, %v", err)
				tx.Rollback()
				return err
			}
			if crt {
				pluginPort, err := db.GetManager().TenantServicesStreamPluginPortDaoTransactions(tx).GetPluginMappingPortByServiceIDAndContainerPort(
					serviceID,
					dbmodel.InBoundNetPlugin,
					oldPort,
				)
				goon := true
				if err != nil {
					if strings.Contains(err.Error(), "record not found") {
						goon = false
					} else {
						logrus.Errorf("get plugin mapping port error:(%s)", err)
						tx.Rollback()
						return err
					}
				}
				if goon {
					pluginPort.ContainerPort = vp.ContainerPort
					if err := db.GetManager().TenantServicesStreamPluginPortDaoTransactions(tx).UpdateModel(pluginPort); err != nil {
						logrus.Errorf("update plugin mapping port error:(%s)", err)
						tx.Rollback()
						return err
					}
				}
			}
		}
		if err := tx.Commit().Error; err != nil {
			tx.Rollback()
			logrus.Debugf("commit update port error, %v", err)
			return err
		}
	}
	return nil
}

// PortOuter 端口对外服务操作
func (s *ServiceAction) PortOuter(tenantName, serviceID string, containerPort int,
	servicePort *apimodel.ServicePortInnerOrOuter) (*dbmodel.TenantServiceLBMappingPort, string, error) {
	p, err := db.GetManager().TenantServicesPortDao().GetPort(serviceID, containerPort)
	if err != nil {
		return nil, "", fmt.Errorf("find service port error:%s", err.Error())
	}
	_, err = db.GetManager().TenantServiceDao().GetServiceByID(serviceID)
	if err != nil {
		return nil, "", fmt.Errorf("find service error:%s", err.Error())
	}
	hasUpStream, err := db.GetManager().TenantServicePluginRelationDao().CheckSomeModelPluginByServiceID(
		serviceID,
		dbmodel.InBoundNetPlugin,
	)
	if err != nil {
		return nil, "", fmt.Errorf("get plugin relations error: %s", err.Error())
	}
	//if stream 创建vs端口
	vsPort := &dbmodel.TenantServiceLBMappingPort{}
	switch servicePort.Body.Operation {
	case "close":
		if *p.IsOuterService { //如果端口已经开了对外
			falsev := false
			p.IsOuterService = &falsev
			tx := db.GetManager().Begin()
			defer func() {
				if r := recover(); r != nil {
					logrus.Errorf("Unexpected panic occurred, rollback transaction: %v", r)
					tx.Rollback()
				}
			}()
			if err = db.GetManager().TenantServicesPortDaoTransactions(tx).UpdateModel(p); err != nil {
				tx.Rollback()
				return nil, "", err
			}

			if hasUpStream {
				pluginPort, err := db.GetManager().TenantServicesStreamPluginPortDaoTransactions(tx).GetPluginMappingPortByServiceIDAndContainerPort(
					serviceID,
					dbmodel.InBoundNetPlugin,
					containerPort,
				)
				if err != nil {
					if err.Error() == gorm.ErrRecordNotFound.Error() {
						logrus.Debugf("outer, plugin port (%d) is not exist, do not need delete", containerPort)
						goto OUTERCLOSEPASS
					}
					tx.Rollback()
					return nil, "", fmt.Errorf("outer, get plugin mapping port error:(%s)", err)
				}
				if *p.IsInnerService {
					//发现内网未关闭则不删除该映射
					logrus.Debugf("outer, close outer, but plugin inner port (%d) is exist, do not need delete", containerPort)
					goto OUTERCLOSEPASS
				}
				if err := db.GetManager().TenantServicesStreamPluginPortDaoTransactions(tx).DeletePluginMappingPortByContainerPort(
					serviceID,
					dbmodel.InBoundNetPlugin,
					containerPort,
				); err != nil {
					tx.Rollback()
					return nil, "", fmt.Errorf("outer, delete plugin mapping port %d error:(%s)", containerPort, err)
				}
				logrus.Debugf("outer, delete plugin port %d->%d", containerPort, pluginPort.PluginPort)
			OUTERCLOSEPASS:
			}
			if err := tx.Commit().Error; err != nil {
				tx.Rollback()
				return nil, "", err
			}
		} else {
			return vsPort, p.Protocol, nil
		}

	case "open":
		truev := true
		p.IsOuterService = &truev
		tx := db.GetManager().Begin()
		defer func() {
			if r := recover(); r != nil {
				logrus.Errorf("Unexpected panic occurred, rollback transaction: %v", r)
				tx.Rollback()
			}
		}()
		if err = db.GetManager().TenantServicesPortDaoTransactions(tx).UpdateModel(p); err != nil {
			tx.Rollback()
			return nil, "", err
		}
		if hasUpStream {
			pluginPort, err := db.GetManager().TenantServicesStreamPluginPortDaoTransactions(tx).GetPluginMappingPortByServiceIDAndContainerPort(
				serviceID,
				dbmodel.InBoundNetPlugin,
				containerPort,
			)
			var pPort int
			if err != nil {
				if err.Error() == gorm.ErrRecordNotFound.Error() {
					ppPort, err := db.GetManager().TenantServicesStreamPluginPortDaoTransactions(tx).SetPluginMappingPort(
						p.TenantID,
						serviceID,
						dbmodel.InBoundNetPlugin,
						containerPort,
					)
					if err != nil {
						tx.Rollback()
						logrus.Errorf("outer, set plugin mapping port error:(%s)", err)
						return nil, "", fmt.Errorf("outer, set plugin mapping port error:(%s)", err)
					}
					pPort = ppPort
					goto OUTEROPENPASS
				}
				tx.Rollback()
				return nil, "", fmt.Errorf("outer, in setting plugin mapping port, get plugin mapping port error:(%s)", err)
			}
			logrus.Debugf("outer, plugin mapping port is already exist, %d->%d", pluginPort.ContainerPort, pluginPort.PluginPort)
		OUTEROPENPASS:
			logrus.Debugf("outer, set plugin mapping port %d->%d", containerPort, pPort)
		}
		if err := tx.Commit().Error; err != nil {
			tx.Rollback()
			return nil, "", err
		}
	}
	return vsPort, p.Protocol, nil
}

// PortInner 端口对内服务操作
// TODO: send task to worker
func (s *ServiceAction) PortInner(tenantName, serviceID, operation string, port int) error {
	p, err := db.GetManager().TenantServicesPortDao().GetPort(serviceID, port)
	if err != nil {
		return err
	}
	_, err = db.GetManager().TenantServiceDao().GetServiceByID(serviceID)
	if err != nil {
		return fmt.Errorf("get service error:%s", err.Error())
	}
	hasUpStream, err := db.GetManager().TenantServicePluginRelationDao().CheckSomeModelPluginByServiceID(
		serviceID,
		dbmodel.InBoundNetPlugin,
	)
	if err != nil {
		return fmt.Errorf("get plugin relations error: %s", err.Error())
	}
	tx := db.GetManager().Begin()
	defer func() {
		if r := recover(); r != nil {
			logrus.Errorf("Unexpected panic occurred, rollback transaction: %v", r)
			tx.Rollback()
		}
	}()
	switch operation {
	case "close":
		if *p.IsInnerService { //如果端口已经开了对内
			falsev := false
			p.IsInnerService = &falsev
			if err = db.GetManager().TenantServicesPortDaoTransactions(tx).UpdateModel(p); err != nil {
				tx.Rollback()
				return fmt.Errorf("update service port error: %s", err.Error())
			}
			if hasUpStream {
				pluginPort, err := db.GetManager().TenantServicesStreamPluginPortDaoTransactions(tx).GetPluginMappingPortByServiceIDAndContainerPort(
					serviceID,
					dbmodel.InBoundNetPlugin,
					port,
				)
				if err != nil {
					if err.Error() == gorm.ErrRecordNotFound.Error() {
						logrus.Debugf("inner, plugin port (%d) is not exist, do not need delete", port)
						goto INNERCLOSEPASS
					}
					tx.Rollback()
					return fmt.Errorf("inner, get plugin mapping port error:(%s)", err)
				}
				if *p.IsOuterService {
					logrus.Debugf("inner, close inner, but plugin outerport (%d) is exist, do not need delete", port)
					goto INNERCLOSEPASS
				}
				if err := db.GetManager().TenantServicesStreamPluginPortDaoTransactions(tx).DeletePluginMappingPortByContainerPort(
					serviceID,
					dbmodel.InBoundNetPlugin,
					port,
				); err != nil {
					tx.Rollback()
					return fmt.Errorf("inner, delete plugin mapping port %d error:(%s)", port, err)
				}
				logrus.Debugf("inner, delete plugin port %d->%d", port, pluginPort.PluginPort)
			INNERCLOSEPASS:
			}
		} else {
			tx.Rollback()
			return fmt.Errorf("already close")
		}
	case "open":
		if *p.IsInnerService {
			tx.Rollback()
			return fmt.Errorf("already open")
		}
		truv := true
		p.IsInnerService = &truv
		if err = db.GetManager().TenantServicesPortDaoTransactions(tx).UpdateModel(p); err != nil {
			tx.Rollback()
			return err
		}
		if hasUpStream {
			pluginPort, err := db.GetManager().TenantServicesStreamPluginPortDaoTransactions(tx).GetPluginMappingPortByServiceIDAndContainerPort(
				serviceID,
				dbmodel.InBoundNetPlugin,
				port,
			)
			var pPort int
			if err != nil {
				if err.Error() == gorm.ErrRecordNotFound.Error() {
					ppPort, err := db.GetManager().TenantServicesStreamPluginPortDaoTransactions(tx).SetPluginMappingPort(
						p.TenantID,
						serviceID,
						dbmodel.InBoundNetPlugin,
						port,
					)
					if err != nil {
						tx.Rollback()
						logrus.Errorf("inner, set plugin mapping port error:(%s)", err)
						return fmt.Errorf("inner, set plugin mapping port error:(%s)", err)
					}
					pPort = ppPort
					goto INNEROPENPASS
				}
				tx.Rollback()
				return fmt.Errorf("inner, in setting plugin mapping port, get plugin mapping port error:(%s)", err)
			}
			logrus.Debugf("inner, plugin mapping port is already exist, %d->%d", pluginPort.ContainerPort, pluginPort.PluginPort)
		INNEROPENPASS:
			logrus.Debugf("inner, set plugin mapping port %d->%d", port, pPort)
		}
	}
	if err := tx.Commit().Error; err != nil {
		tx.Rollback()
		return err
	}
	return nil
}

// VolumnVar var volumn
func (s *ServiceAction) volumnVarLegacy(tsv *dbmodel.TenantServiceVolume, tenantID, fileContent, action string, skipGC bool, beforeCommit ...func(*gorm.DB) error) *util.APIHandleError {
	dbm := s.getDBManager()
	localPath := os.Getenv("LOCAL_DATA_PATH")
	sharePath := os.Getenv("SHARE_DATA_PATH")
	if localPath == "" {
		localPath = "/grlocaldata"
	}
	if sharePath == "" {
		sharePath = "/grdata"
	}

	switch action {
	case "add":
		if tsv.HostPath == "" {
			//step 1 设置主机目录
			switch tsv.VolumeType {
			//共享文件存储
			case dbmodel.ShareFileVolumeType.String():
				tsv.HostPath = fmt.Sprintf("%s/tenant/%s/service/%s%s", sharePath, tenantID, tsv.ServiceID, tsv.VolumePath)
			//本地文件存储
			case dbmodel.LocalVolumeType.String():
				serviceInfo, err := dbm.TenantServiceDao().GetServiceTypeByID(tsv.ServiceID)
				if err != nil {
					return util.CreateAPIHandleErrorFromDBError("service type", err)
				}
				// local volume just only support state component
				if serviceInfo == nil || !serviceInfo.IsState() {
					return util.CreateAPIHandleError(400, fmt.Errorf("应用类型为'无状态'.不支持本地存储"))
				}
				tsv.HostPath = fmt.Sprintf("%s/tenant/%s/service/%s%s", localPath, tenantID, tsv.ServiceID, tsv.VolumePath)
			case dbmodel.VMVolumeType.String():
				tsv.HostPath = fmt.Sprintf("%s/tenant/%s/service/%s%s", sharePath, tenantID, tsv.ServiceID, tsv.VolumePath)
			}
		}
		util.SetVolumeDefaultValue(tsv)
		// begin transaction
		tx := dbm.Begin()
		defer func() {
			if r := recover(); r != nil {
				logrus.Errorf("Unexpected panic occurred, rollback transaction: %v", r)
				tx.Rollback()
			}
		}()
		if err := dbm.TenantServiceVolumeDaoTransactions(tx).AddModel(tsv); err != nil {
			tx.Rollback()
			return util.CreateAPIHandleErrorFromDBError("add volume", err)
		}
		if fileContent != "" {
			cf := &dbmodel.TenantServiceConfigFile{
				ServiceID:   tsv.ServiceID,
				VolumeName:  tsv.VolumeName,
				FileContent: fileContent,
			}
			if err := dbm.TenantServiceConfigFileDaoTransactions(tx).AddModel(cf); err != nil {
				tx.Rollback()
				return util.CreateAPIHandleErrorFromDBError("error creating config file", err)
			}
		}
		for _, checkpoint := range beforeCommit {
			if err := checkpoint(tx); err != nil {
				tx.Rollback()
				return util.CreateAPIHandleErrorFromDBError("record config transaction", err)
			}
		}
		// end transaction
		if err := tx.Commit().Error; err != nil {
			tx.Rollback()
			return util.CreateAPIHandleErrorFromDBError("error ending transaction", err)
		}
		serviceInfo, err := dbm.TenantServiceDao().GetServiceByID(tsv.ServiceID)
		if err != nil {
			return util.CreateAPIHandleErrorFromDBError("get service", err)
		}
		if serviceInfo != nil && serviceInfo.IsVM() {
			if tsv.VolumeType == dbmodel.ConfigFileVolumeType.String() {
				if err := s.syncVirtualMachineSpecAfterResourceUpdate(tsv.ServiceID); err != nil {
					return util.CreateAPIHandleError(500, fmt.Errorf("sync vm config-file to virtualmachine: %w", err))
				}
				return nil
			}
			if err := s.hotplugVMDataDisk(tenantID, tsv); err != nil {
				return util.CreateAPIHandleError(500, fmt.Errorf("hotplug vm data disk: %w", err))
			}
		} else if err := s.syncVirtualMachineSpecAfterResourceUpdate(tsv.ServiceID); err != nil {
			return util.CreateAPIHandleError(500, fmt.Errorf("sync vm storage to virtualmachine: %w", err))
		}
	case "delete":
		var deletedVolume *dbmodel.TenantServiceVolume
		// begin transaction
		tx := dbm.Begin()
		defer func() {
			if r := recover(); r != nil {
				logrus.Errorf("Unexpected panic occurred, rollback transaction: %v", r)
				tx.Rollback()
			}
		}()
		if tsv.VolumeName != "" {
			volume, err := dbm.TenantServiceVolumeDaoTransactions(tx).GetVolumeByServiceIDAndName(tsv.ServiceID, tsv.VolumeName)
			if err != nil {
				tx.Rollback()
				return util.CreateAPIHandleErrorFromDBError("find volume", err)
			}
			deletedVolume = volume

			mountRelations, err := dbm.TenantServiceMountRelationDaoTransactions(tx).GetTenantServiceMountRelationsByDepServiceAndVolumeName(volume.ServiceID, volume.VolumeName)
			if err != nil {
				tx.Rollback()
				return util.CreateAPIHandleErrorFromDBError("get volume mount relation", err)
			}
			if len(mountRelations) > 0 {
				tx.Rollback()
				return util.CreateAPIHandleError(400, fmt.Errorf("组件存储已被共享挂载，不允许删除"))
			}

			// Keep the durable retry record until detach and storage reclamation succeed.
			if err := s.hotunplugVMDataDisk(volume); err != nil {
				tx.Rollback()
				code := 500
				if k8sErrors.IsConflict(err) {
					code = 409
				}
				return util.CreateAPIHandleError(code, err)
			}

			if err := dbm.TenantServiceVolumeDaoTransactions(tx).DeleteModel(tsv.ServiceID, tsv.VolumeName); err != nil && err.Error() != gorm.ErrRecordNotFound.Error() {
				tx.Rollback()
				return util.CreateAPIHandleErrorFromDBError("delete volume", err)
			}

			if !skipGC {
				err = s.MQClient.SendBuilderTopic(gclient.TaskStruct{
					Topic:    gclient.WorkerTopic,
					TaskType: "volume_gc",
					TaskBody: map[string]interface{}{
						"tenant_id":   tenantID,
						"service_id":  volume.ServiceID,
						"volume_id":   volume.ID,
						"volume_path": volume.VolumePath,
					},
				})
				if err != nil {
					logrus.Errorf("send 'volume_gc' task: %v", err)
					tx.Rollback()
					return util.CreateAPIHandleErrorFromDBError("send 'volume_gc' task", err)
				}
			}
		} else {
			service, err := dbm.TenantServiceDaoTransactions(tx).GetServiceByID(tsv.ServiceID)
			if err != nil {
				tx.Rollback()
				return util.CreateAPIHandleErrorFromDBError("get service", err)
			}
			if service != nil && service.IsVM() {
				tx.Rollback()
				return util.CreateAPIHandleError(400, fmt.Errorf("虚拟机删除磁盘必须指定 volume_name，以便校验根盘与资源归属"))
			}
			if err := dbm.TenantServiceVolumeDaoTransactions(tx).DeleteByServiceIDAndVolumePath(tsv.ServiceID, tsv.VolumePath); err != nil && err.Error() != gorm.ErrRecordNotFound.Error() {
				tx.Rollback()
				return util.CreateAPIHandleErrorFromDBError("delete volume", err)
			}
		}
		if err := dbm.TenantServiceConfigFileDaoTransactions(tx).DelByVolumeID(tsv.ServiceID, tsv.VolumeName); err != nil {
			tx.Rollback()
			return util.CreateAPIHandleErrorFromDBError("error deleting config files", err)
		}
		// end transaction
		if err := tx.Commit().Error; err != nil {
			tx.Rollback()
			return util.CreateAPIHandleErrorFromDBError("error ending transaction", err)
		}
		if deletedVolume != nil && deletedVolume.VolumeType != dbmodel.ConfigFileVolumeType.String() {
			return nil
		}

		if err := s.syncVirtualMachineSpecAfterResourceUpdate(tsv.ServiceID); err != nil {
			return util.CreateAPIHandleError(500, fmt.Errorf("sync vm storage to virtualmachine: %w", err))
		}
	}
	return nil
}

// UpdVolume updates service volume.
func (s *ServiceAction) updVolumeLegacy(sid string, req *apimodel.UpdVolumeReq) error {
	dbm := s.getDBManager()
	tx := dbm.Begin()
	defer func() {
		if r := recover(); r != nil {
			logrus.Errorf("Unexpected panic occurred, rollback transaction: %v", r)
			tx.Rollback()
		}
	}()
	v, err := dbm.TenantServiceVolumeDaoTransactions(tx).GetVolumeByServiceIDAndName(sid, req.VolumeName)
	if err != nil {
		tx.Rollback()
		return err
	}
	if req.VolumeCapacity != nil && req.VolumeType != dbmodel.ConfigFileVolumeType.String() {
		if *req.VolumeCapacity < v.VolumeCapacity {
			tx.Rollback()
			return bcode.NewBadRequest("volume capacity can only be expanded, not reduced")
		}
		// An unchanged capacity accompanies ordinary path edits. Only retry
		// capacity reconciliation when the path is unchanged, or expand a new target.
		if s.kubeClient != nil && (*req.VolumeCapacity > v.VolumeCapacity || req.VolumePath == v.VolumePath) {
			service, serviceErr := dbm.TenantServiceDaoTransactions(tx).GetServiceByID(sid)
			if serviceErr != nil {
				tx.Rollback()
				return serviceErr
			}
			if expandErr := s.expandVolumeClaims(context.Background(), service, v, *req.VolumeCapacity); expandErr != nil {
				tx.Rollback()
				return expandErr
			}
		}
	}
	v.VolumePath = req.VolumePath
	if req.VolumeCapacity != nil {
		v.VolumeCapacity = *req.VolumeCapacity
	}
	v.Mode = req.Mode
	if err := dbm.TenantServiceVolumeDaoTransactions(tx).UpdateModel(v); err != nil {
		tx.Rollback()
		return err
	}
	if req.VolumeType == "config-file" {
		configfile, err := dbm.TenantServiceConfigFileDaoTransactions(tx).GetByVolumeName(sid, req.VolumeName)
		if err != nil {
			tx.Rollback()
			return err
		}
		configfile.FileContent = req.FileContent
		if err := dbm.TenantServiceConfigFileDaoTransactions(tx).UpdateModel(configfile); err != nil {
			tx.Rollback()
			return err
		}
	}
	if err := tx.Commit().Error; err != nil {
		tx.Rollback()
		return err
	}
	return s.syncVirtualMachineSpecAfterResourceUpdate(sid)
}

// GetVolumes 获取应用全部存储
func (s *ServiceAction) GetVolumes(serviceID string) ([]*apimodel.VolumeWithStatusStruct, *util.APIHandleError) {
	volumeWithStatusList := make([]*apimodel.VolumeWithStatusStruct, 0)
	vs, err := s.getDBManager().TenantServiceVolumeDao().GetTenantServiceVolumesByServiceID(serviceID)
	if err != nil && err.Error() != gorm.ErrRecordNotFound.Error() {
		return nil, util.CreateAPIHandleErrorFromDBError("get volumes", err)
	}

	var service *dbmodel.TenantServices
	if s.kubeClient != nil {
		service, err = s.getDBManager().TenantServiceDao().GetServiceByID(serviceID)
		if err != nil {
			return nil, util.CreateAPIHandleErrorFromDBError("get service", err)
		}
	}
	var consumer *vmVolumeConsumer
	var view vmrestore.BindingView
	observations := map[uint]vmrestore.ResolvedVolume{}
	if service != nil && service.IsVM() {
		consumer, err = s.vmVolumes(service)
		if err != nil {
			return nil, vmDiskAPIError(err)
		}
		view, err = consumer.resolver.ReadBindingView(context.Background(), consumer.scope)
		if err != nil {
			return nil, vmDiskAPIError(err)
		}
		for _, resolved := range view.Volumes {
			observations[resolved.VolumeID] = resolved
		}
	}
	volumeStatus := make(map[string]pb.ServiceVolumeStatus)
	if s.statusCli != nil {
		volumeStatusList, statusErr := s.statusCli.GetAppVolumeStatus(serviceID)
		if statusErr != nil {
			logrus.Warnf("get volume status error: %s", statusErr.Error())
		}
		if volumeStatusList != nil && volumeStatusList.GetStatus() != nil {
			volumeStatus = volumeStatusList.GetStatus()
		}
	}
	isMountedShareVolume := false
	mountStatus := pb.ServiceVolumeStatus_NOT_READY.String()

	for _, volume := range vs {
		vws := &apimodel.VolumeWithStatusStruct{
			ServiceID:          volume.ServiceID,
			Category:           volume.Category,
			VolumeType:         volume.VolumeType,
			VolumeName:         volume.VolumeName,
			HostPath:           volume.HostPath,
			VolumePath:         volume.VolumePath,
			IsReadOnly:         volume.IsReadOnly,
			VolumeCapacity:     volume.VolumeCapacity,
			AccessMode:         volume.AccessMode,
			SharePolicy:        volume.SharePolicy,
			BackupPolicy:       volume.BackupPolicy,
			ReclaimPolicy:      volume.ReclaimPolicy,
			AllowExpansion:     volume.AllowExpansion,
			VolumeProviderName: volume.VolumeProviderName,
			Mode:               volume.Mode,
		}
		if service != nil {
			expansion, _, inspectErr := s.inspectVolumeExpansion(context.Background(), service, volume)
			if inspectErr != nil {
				vws.AllowExpansion = false
				vws.ExpansionStatus = volumeExpansionFailed
				vws.ExpansionMessage = inspectErr.Error()
				logrus.Warnf("inspect volume %s expansion status error: %s", volume.VolumeName, inspectErr.Error())
			} else {
				vws.AllowExpansion = expansion.AllowExpansion
				vws.ActualCapacity = expansion.ActualCapacity
				vws.RequestedCapacity = expansion.RequestedCapacity
				vws.ExpansionStatus = expansion.Status
				vws.ExpansionMessage = expansion.Message
				vws.PVCCount = expansion.PVCCount
			}
		}
		volumeID := strconv.FormatInt(int64(volume.ID), 10)
		if phrase, ok := volumeStatus[volumeID]; ok {
			vws.Status = phrase.String()
			if os.Getenv("ENABLE_SUBPATH") == "true" && vws.VolumeType == "share-file" && strings.HasPrefix(vws.HostPath, "/grdata") {
				isMountedShareVolume = true
				mountStatus = vws.Status
			}
		} else {
			vws.Status = pb.ServiceVolumeStatus_NOT_READY.String()
			if isMountedShareVolume && strings.HasPrefix(vws.HostPath, "/grdata") {
				vws.Status = mountStatus
			}
		}
		if observed, ok := observations[volume.ID]; ok {
			vws.ActualCapacity = vmObservedGi(observed.CapacityBytes)
			vws.RequestedCapacity = vmObservedGi(observed.RequestedBytes)
			if observed.ActivePVC != nil {
				vws.PVCCount = 1
			} else {
				vws.PVCCount = 0
			}
			vws.Status = pb.ServiceVolumeStatus_NOT_READY.String()
			if observed.Provisioning == "bound" {
				vws.Status = pb.ServiceVolumeStatus_READY.String()
			}
		}

		volumeWithStatusList = append(volumeWithStatusList, vws)
	}

	if consumer != nil {
		latest, err := consumer.store.Read(consumer.scope, "")
		if err != nil {
			return nil, vmDiskAPIError(err)
		}
		if latest.State.ControlRevision != view.ControlRevision || latest.State.BindingGeneration != view.BindingGeneration {
			return nil, vmDiskAPIError(vmrestore.ErrConflict)
		}
	}

	return volumeWithStatusList, nil
}

// VolumeDependency VolumeDependency
func (s *ServiceAction) VolumeDependency(tsr *dbmodel.TenantServiceMountRelation, action string) *util.APIHandleError {
	switch action {
	case "add":
		if tsr.VolumeName != "" {
			handled, failure := s.addVMSourceRelation(tsr)
			if handled || failure != nil {
				return failure
			}
		}
		if tsr.VolumeName != "" {
			vm, err := s.getDBManager().TenantServiceVolumeDao().GetVolumeByServiceIDAndName(tsr.DependServiceID, tsr.VolumeName)
			if err != nil {
				return util.CreateAPIHandleErrorFromDBError("get volume", err)
			}
			tsr.HostPath = vm.HostPath
			if err := s.getDBManager().TenantServiceMountRelationDao().AddModel(tsr); err != nil {
				return util.CreateAPIHandleErrorFromDBError("add volume mount relation", err)
			}
		} else {
			if tsr.HostPath == "" {
				return util.CreateAPIHandleError(400, fmt.Errorf("host path can not be empty when create volume dependency in api v2"))
			}
			if err := s.getDBManager().TenantServiceMountRelationDao().AddModel(tsr); err != nil {
				return util.CreateAPIHandleErrorFromDBError("add volume mount relation", err)
			}
		}
	case "delete":
		if tsr.VolumeName != "" {
			if err := s.getDBManager().TenantServiceMountRelationDao().DeleteTenantServiceMountRelation(tsr.ServiceID, tsr.DependServiceID, tsr.VolumeName); err != nil {
				return util.CreateAPIHandleErrorFromDBError("delete mount relation", err)
			}
		} else {
			if err := s.getDBManager().TenantServiceMountRelationDao().DElTenantServiceMountRelationByDepService(tsr.ServiceID, tsr.DependServiceID); err != nil {
				return util.CreateAPIHandleErrorFromDBError("delete mount relation", err)
			}
		}
	}
	return nil
}

// GetDepVolumes 获取依赖存储
func (s *ServiceAction) GetDepVolumes(serviceID string) ([]*dbmodel.TenantServiceMountRelation, *util.APIHandleError) {
	dbManager := db.GetManager()
	mounts, err := dbManager.TenantServiceMountRelationDao().GetTenantServiceMountRelationsByService(serviceID)
	if err != nil {
		return nil, util.CreateAPIHandleErrorFromDBError("get dep volume", err)
	}
	return mounts, nil
}

// ServiceProbe ServiceProbe
func (s *ServiceAction) ServiceProbe(tsp *dbmodel.TenantServiceProbe, action string) error {
	switch action {
	case "add":
		if err := db.GetManager().ServiceProbeDao().AddModel(tsp); err != nil {
			return err
		}
	case "update":
		if err := db.GetManager().ServiceProbeDao().UpdateModel(tsp); err != nil {
			return err
		}
	case "delete":
		if err := db.GetManager().ServiceProbeDao().DeleteModel(tsp.ServiceID, tsp.ProbeID); err != nil {
			return err
		}
	}
	if err := s.syncVirtualMachineSpecAfterResourceUpdate(tsp.ServiceID); err != nil {
		return err
	}
	return nil
}

// RollBack RollBack
func (s *ServiceAction) RollBack(rs *apimodel.RollbackStruct) error {
	service, err := db.GetManager().TenantServiceDao().GetServiceByID(rs.ServiceID)
	if err != nil {
		return err
	}
	if service.TenantID != rs.TenantID {
		return fmt.Errorf("invalid rollback tenant")
	}
	if service.DeployVersion == rs.DeployVersion {
		return fmt.Errorf("current version is %v, don't need rollback", rs.DeployVersion)
	}
	previous, err := cleanupguard.SelectRollbackVersion(db.GetManager().Begin, service.TenantID, service.ServiceID, rs.DeployVersion, rs.EventID, service.DeployVersion)
	if err != nil {
		return err
	}
	startStopStruct := &apimodel.StartStopStruct{TenantID: service.TenantID, ServiceID: service.ServiceID, EventID: rs.EventID, TaskType: "rolling_upgrade"}
	if err := GetServiceManager().StartStopService(startStopStruct); err != nil {
		if _, restoreErr := cleanupguard.SelectRollbackVersion(db.GetManager().Begin, service.TenantID, service.ServiceID, previous, rs.EventID+"-undo", rs.DeployVersion); restoreErr != nil {
			logrus.Warnf("failed to restore previous rollback target for component %s", service.ServiceID)
		}
		return err
	}
	return nil
}

// GetStatus GetStatus
func (s *ServiceAction) GetStatus(serviceID string) (*apimodel.StatusList, error) {
	services, errS := db.GetManager().TenantServiceDao().GetServiceByID(serviceID)
	if errS != nil {
		return nil, errS
	}
	sl := &apimodel.StatusList{
		TenantID:      services.TenantID,
		ServiceID:     serviceID,
		ServiceAlias:  services.ServiceAlias,
		DeployVersion: services.DeployVersion,
		Replicas:      services.Replicas,
		ContainerMem:  services.ContainerMemory,
		ContainerCPU:  services.ContainerCPU,
		CurStatus:     services.CurStatus,
		StatusCN:      TransStatus(services.CurStatus),
	}
	// kubeblocks_component 的 workload 由 KubeBlocks 管理，Rainbond 不读取其运行状态
	if services.IsKubeBlocksComponent() {
		return sl, nil
	}
	status, deployInfo, deployInfoErr := fetchServiceRuntimeState(
		func() string {
			return s.statusCli.GetStatus(serviceID)
		},
		func() (*pb.DeployInfo, error) {
			return s.statusCli.GetServiceDeployInfo(serviceID)
		},
	)
	if status != "" {
		sl.CurStatus = status
		sl.StatusCN = TransStatus(status)
	}
	if services.IsVM() {
		vmStatus, ok, guest, selected := s.resolveVMServiceRuntimeStatusWithMedia(serviceID)
		sl.VMGuest = guest
		sl.VMInstallerMediaSelected = selected
		if ok {
			sl.CurStatus = vmStatus
			sl.StatusCN = TransStatus(vmStatus)
		}
		sl.VMRestore = s.resolveVMDataVolumeRestore(serviceID)
	}
	if deployInfoErr != nil {
		logrus.Warningf("service id: %s; failed to get deploy info: %v", serviceID, deployInfoErr)
	} else {
		sl.StartTime = deployInfo.GetStartTime()
	}
	return sl, nil
}

func fetchServiceRuntimeState(getStatus func() string,
	getDeployInfo func() (*pb.DeployInfo, error)) (string, *pb.DeployInfo, error) {
	statusResult := make(chan string, 1)
	type deployInfoResult struct {
		info *pb.DeployInfo
		err  error
	}
	deployResult := make(chan deployInfoResult, 1)

	go func() {
		statusResult <- getStatus()
	}()
	go func() {
		info, err := getDeployInfo()
		deployResult <- deployInfoResult{info: info, err: err}
	}()

	status := <-statusResult
	deploy := <-deployResult
	return status, deploy.info, deploy.err
}

// GetServicesStatus  获取一组应用状态，若 serviceIDs为空,获取租户所有应用状态
func (s *ServiceAction) GetServicesStatus(tenantID string, serviceIDs []string) []map[string]interface{} {
	var services []*dbmodel.TenantServices
	if len(serviceIDs) == 0 {
		tenantServices, _ := db.GetManager().TenantServiceDao().GetServicesByTenantID(tenantID)
		services = tenantServices
		for _, service := range tenantServices {
			serviceIDs = append(serviceIDs, service.ServiceID)
		}
	} else {
		tenantServices, err := db.GetManager().TenantServiceDao().GetServicesByServiceIDs(serviceIDs)
		if err != nil {
			logrus.Warningf("get services by service ids failed: %v", err)
		}
		services = tenantServices
	}
	if len(serviceIDs) == 0 {
		return []map[string]interface{}{}
	}
	statusList := map[string]string{}
	if s.statusCli != nil {
		statusList = s.statusCli.GetStatuss(strings.Join(serviceIDs, ","))
	}
	serviceMap := make(map[string]*dbmodel.TenantServices, len(services))
	for _, service := range services {
		serviceMap[service.ServiceID] = service
	}
	var info = make([]map[string]interface{}, 0)
	for _, serviceID := range serviceIDs {
		status := statusList[serviceID]
		service := serviceMap[serviceID]
		if status == "" && service != nil {
			status = service.CurStatus
		}
		if service != nil && service.IsVM() {
			if vmStatus, ok := s.resolveVMServiceRuntimeStatus(serviceID); ok {
				status = vmStatus
			}
		}
		if status == "" {
			continue
		}
		serviceInfo := map[string]interface{}{"service_id": serviceID, "status": status, "status_cn": TransStatus(status), "used_mem": 0}
		info = append(info, serviceInfo)
	}
	return info
}

// GetEnterpriseServicesStatus get services
func (s *ServiceAction) GetEnterpriseServicesStatus(enterpriseID string) (map[string]string, *util.APIHandleError) {
	var tenantIDs []string
	tenants, err := db.GetManager().EnterpriseDao().GetEnterpriseTenants(enterpriseID)
	if err != nil {
		logrus.Errorf("list tenant failed: %s", err.Error())
		return nil, util.CreateAPIHandleErrorFromDBError(fmt.Sprintf("enterprise[%s] get tenant failed", enterpriseID), err)
	}
	if len(tenants) == 0 {
		return nil, util.CreateAPIHandleErrorf(400, "enterprise[%s] has not tenants", enterpriseID)
	}
	for _, tenant := range tenants {
		tenantIDs = append(tenantIDs, tenant.UUID)
	}
	services, err := db.GetManager().TenantServiceDao().GetServicesByTenantIDs(tenantIDs)
	if err != nil {
		logrus.Errorf("list tenants service failed: %s", err.Error())
		return nil, util.CreateAPIHandleErrorf(500, "get enterprise[%s] service failed: %s", enterpriseID, err.Error())
	}
	var serviceIDs []string
	for _, svc := range services {
		serviceIDs = append(serviceIDs, svc.ServiceID)
	}
	statusList := s.statusCli.GetStatuss(strings.Join(serviceIDs, ","))
	return statusList, nil
}

// CreateTenant create tenant
func (s *ServiceAction) CreateTenant(t *dbmodel.Tenants, bindExisting bool) error {
	tenant, _ := db.GetManager().TenantDao().GetTenantIDByName(t.Name)
	if tenant != nil {
		return fmt.Errorf("tenant name %s is exist", t.Name)
	}
	labels := map[string]string{
		constants.ResourceManagedByLabel: constants.Rainbond,
	}
	return db.GetManager().DB().Transaction(func(tx *gorm.DB) error {
		if err := db.GetManager().TenantDaoTransactions(tx).AddModel(t); err != nil {
			if !strings.HasSuffix(err.Error(), "is exist") {
				return err
			}
		}
		if t.Namespace == "default" {
			exists, err := s.markExistingNamespaceManaged(context.Background(), t.Namespace)
			if err != nil {
				return err
			}
			if exists {
				return nil
			}
		}
		if _, err := s.kubeClient.CoreV1().Namespaces().Create(context.Background(), &corev1.Namespace{
			ObjectMeta: metav1.ObjectMeta{
				Name:   t.Namespace,
				Labels: labels,
			},
		}, metav1.CreateOptions{}); err != nil {
			if k8sErrors.IsAlreadyExists(err) {
				if bindExisting {
					// Bind mode: patch managed-by label onto existing namespace
					// Intentionally skip NetworkPolicy and RBAC blocks below
					_, updateErr := s.markExistingNamespaceManaged(context.Background(), t.Namespace)
					return updateErr
				}
				return bcode.ErrNamespaceExists
			}
			return err
		}

		if os.Getenv("USE_SAAS") == "true" {
			// 创建简化版 NetworkPolicy
			networkPolicy := &networkingv1.NetworkPolicy{
				ObjectMeta: metav1.ObjectMeta{
					Name:      t.Namespace,
					Namespace: t.Namespace, // 使用创建的命名空间
				},
				Spec: networkingv1.NetworkPolicySpec{
					PodSelector: metav1.LabelSelector{}, // 选择所有Pod
					Ingress: []networkingv1.NetworkPolicyIngressRule{
						{
							From: []networkingv1.NetworkPolicyPeer{
								{
									PodSelector: &metav1.LabelSelector{}, // 允许所有Pod的流量
								},
							},
						},
					},
					PolicyTypes: []networkingv1.PolicyType{
						networkingv1.PolicyTypeIngress,
					},
				},
			}

			// 创建 NetworkPolicy
			if _, err := s.kubeClient.NetworkingV1().NetworkPolicies(t.Namespace).Create(context.Background(), networkPolicy, metav1.CreateOptions{}); err != nil {
				return err
			}
		}

		// Create RBAC resources for rbd-plugins namespace
		if t.Namespace == "rbd-plugins" {
			if err := s.createPluginTeamRBAC(t.Namespace); err != nil {
				return err
			}
		}

		return nil
	})
}

func (s *ServiceAction) markExistingNamespaceManaged(ctx context.Context, namespace string) (bool, error) {
	ns, err := s.kubeClient.CoreV1().Namespaces().Get(ctx, namespace, metav1.GetOptions{})
	if err != nil {
		if k8sErrors.IsNotFound(err) {
			return false, nil
		}
		return false, err
	}
	if ns.Labels == nil {
		ns.Labels = make(map[string]string)
	}
	if ns.Labels[constants.ResourceManagedByLabel] == constants.Rainbond {
		return true, nil
	}
	ns.Labels[constants.ResourceManagedByLabel] = constants.Rainbond
	_, err = s.kubeClient.CoreV1().Namespaces().Update(ctx, ns, metav1.UpdateOptions{})
	return true, err
}

func (s *ServiceAction) syncManagedTenantNamespaceLabels(ctx context.Context) error {
	tenants, err := s.dbmanager.TenantDao().GetALLTenants("")
	if err != nil {
		return err
	}
	seen := make(map[string]struct{})
	for _, tenant := range tenants {
		namespace := strings.TrimSpace(tenant.Namespace)
		if namespace == "" {
			continue
		}
		if _, ok := seen[namespace]; ok {
			continue
		}
		seen[namespace] = struct{}{}
		if _, err := s.markExistingNamespaceManaged(ctx, namespace); err != nil {
			return err
		}
	}
	return nil
}

// createPluginTeamRBAC creates ClusterRole and ClusterRoleBinding for rbd-plugins namespace
func (s *ServiceAction) createPluginTeamRBAC(namespace string) error {
	ctx := context.Background()

	// Create ClusterRole
	clusterRole := &rbacv1.ClusterRole{
		ObjectMeta: metav1.ObjectMeta{
			Name: "default-cluster-admin",
			Labels: map[string]string{
				"created-by": "rainbond",
			},
		},
		Rules: []rbacv1.PolicyRule{
			{
				APIGroups: []string{"*"},
				Resources: []string{"*"},
				Verbs:     []string{"*"},
			},
		},
	}

	_, err := s.kubeClient.RbacV1().ClusterRoles().Create(ctx, clusterRole, metav1.CreateOptions{})
	if err != nil && !k8sErrors.IsAlreadyExists(err) {
		return fmt.Errorf("failed to create ClusterRole: %v", err)
	}

	// Create ClusterRoleBinding
	clusterRoleBinding := &rbacv1.ClusterRoleBinding{
		ObjectMeta: metav1.ObjectMeta{
			Name: "default-cluster-admin-binding",
			Labels: map[string]string{
				"created-by": "rainbond",
			},
		},
		RoleRef: rbacv1.RoleRef{
			APIGroup: "rbac.authorization.k8s.io",
			Kind:     "ClusterRole",
			Name:     "default-cluster-admin",
		},
		Subjects: []rbacv1.Subject{
			{
				Kind:      "ServiceAccount",
				Name:      "default",
				Namespace: namespace,
			},
		},
	}

	_, err = s.kubeClient.RbacV1().ClusterRoleBindings().Create(ctx, clusterRoleBinding, metav1.CreateOptions{})
	if err != nil && !k8sErrors.IsAlreadyExists(err) {
		return fmt.Errorf("failed to create ClusterRoleBinding: %v", err)
	}

	logrus.Infof("Successfully created RBAC resources for namespace %s", namespace)
	return nil
}

// CreateTenandIDAndName create tenant_id and tenant_name
func (s *ServiceAction) CreateTenandIDAndName(eid string) (string, string, error) {
	id := uuid.New().String()
	uid := strings.Replace(id, "-", "", -1)
	name := strings.Split(id, "-")[0]
	logrus.Debugf("uuid is %v, name is %v", uid, name)
	return uid, name, nil
}

// K8sPodInfos -
type K8sPodInfos struct {
	NewPods []*K8sPodInfo `json:"new_pods"`
	OldPods []*K8sPodInfo `json:"old_pods"`
}

// K8sPodInfo for api
type K8sPodInfo struct {
	PodName   string                       `json:"pod_name"`
	PodIP     string                       `json:"pod_ip"`
	PodStatus string                       `json:"pod_status"`
	ServiceID string                       `json:"service_id"`
	Container map[string]map[string]string `json:"container"`
}

// GetPods get pods
func (s *ServiceAction) GetPods(serviceID string) (*K8sPodInfos, error) {
	// kubeblocks_component 的 workload 由 KubeBlocks 管理，Rainbond 不查询其 Pods
	svc, _ := db.GetManager().TenantServiceDao().GetServiceByID(serviceID)
	if svc != nil && svc.IsKubeBlocksComponent() {
		return &K8sPodInfos{NewPods: []*K8sPodInfo{}, OldPods: []*K8sPodInfo{}}, nil
	}
	pods, err := s.getServicePods(serviceID)
	if err != nil && !strings.Contains(err.Error(), server.ErrAppServiceNotFound.Error()) &&
		!strings.Contains(err.Error(), server.ErrPodNotFound.Error()) {
		logrus.Error("GetPodByService Error:", err)
		return nil, err
	}
	if pods == nil {
		return nil, nil
	}
	convpod := func(pods []*pb.ServiceAppPod) []*K8sPodInfo {
		var podsInfoList []*K8sPodInfo
		for _, v := range pods {
			var podInfo K8sPodInfo
			podInfo.PodName = v.PodName
			podInfo.PodIP = v.PodIp
			podInfo.PodStatus = v.PodStatus
			podInfo.ServiceID = serviceID
			containerInfos := make(map[string]map[string]string, 10)
			for _, container := range v.Containers {
				containerInfos[container.ContainerName] = map[string]string{
					"memory_limit": fmt.Sprintf("%d", container.MemoryLimit),
					"memory_usage": "0",
				}
			}
			podInfo.Container = containerInfos
			podsInfoList = append(podsInfoList, &podInfo)
		}
		return podsInfoList
	}
	newpods := convpod(pods.NewPods)
	oldpods := convpod(pods.OldPods)
	namespace := ""
	if svc != nil {
		tenantNamespace := ""
		if (svc.Namespace == "" || svc.Namespace == svc.TenantID) && s.resolveTenantNamespaceHook != nil {
			var tenantErr error
			tenantNamespace, tenantErr = s.resolveTenantNamespaceHook(svc.TenantID)
			if tenantErr != nil {
				logrus.Warnf("get tenant namespace for pod metrics failed, tenant id: %s, error: %v", svc.TenantID, tenantErr)
			}
		}
		namespace = resolvePodMetricsNamespace(svc.Namespace, svc.TenantID, tenantNamespace)
	}
	s.populatePodContainerMemory(namespace, append(newpods, oldpods...))
	if svc != nil && svc.IsVM() {
		excluded := s.cleanupCompletedVMLauncherPods(serviceID)
		newpods = filterK8sPodInfos(newpods, excluded)
		oldpods = filterK8sPodInfos(oldpods, excluded)
	}
	return &K8sPodInfos{
		NewPods: newpods,
		OldPods: oldpods,
	}, nil
}

// GetMultiServicePods get pods
func (s *ServiceAction) GetMultiServicePods(serviceIDs []string) (*K8sPodInfos, error) {
	mpods, err := s.statusCli.GetMultiServicePods(serviceIDs)
	if err != nil && !strings.Contains(err.Error(), server.ErrAppServiceNotFound.Error()) &&
		!strings.Contains(err.Error(), server.ErrPodNotFound.Error()) {
		logrus.Error("GetPodByService Error:", err)
		return nil, err
	}
	if mpods == nil {
		return nil, nil
	}
	convpod := func(serviceID string, pods []*pb.ServiceAppPod) []*K8sPodInfo {
		var podsInfoList []*K8sPodInfo
		for _, v := range pods {
			var podInfo K8sPodInfo
			podInfo.PodName = v.PodName
			podInfo.PodIP = v.PodIp
			podInfo.PodStatus = v.PodStatus
			podInfo.ServiceID = serviceID
			podsInfoList = append(podsInfoList, &podInfo)
		}
		return podsInfoList
	}
	var re K8sPodInfos
	for serviceID, pods := range mpods.ServicePods {
		if pods != nil {
			re.NewPods = append(re.NewPods, convpod(serviceID, pods.NewPods)...)
			re.OldPods = append(re.OldPods, convpod(serviceID, pods.OldPods)...)
		}
	}
	return &re, nil
}

// GetComponentPodNums get pods
func (s *ServiceAction) GetComponentPodNums(ctx context.Context, componentIDs []string) (map[string]int32, error) {
	if logrus.IsLevelEnabled(logrus.DebugLevel) {
		defer core_util.Elapsed(fmt.Sprintf("[AppRuntimeSyncClient] [GetComponentPodNums] component nums: %d", len(componentIDs)))()
	}

	podNums, err := s.statusCli.GetComponentPodNums(ctx, componentIDs)
	if err != nil {
		return nil, errors.Wrap(err, "get component nums")
	}

	return podNums, nil
}

// GetPodContainerMemory Use Prometheus to query memory resources
func (s *ServiceAction) GetPodContainerMemory(podNames []string) (map[string]map[string]string, error) {
	return s.getPodContainerMemory("", podNames)
}

func resolvePodMetricsNamespace(serviceNamespace, tenantID, tenantNamespace string) string {
	if serviceNamespace != "" && serviceNamespace != tenantID {
		return serviceNamespace
	}
	return tenantNamespace
}

func buildExactPrometheusLabelMatcher(label string, values []string) string {
	if len(values) == 1 {
		return fmt.Sprintf(`%s=%q`, label, values[0])
	}
	matchers := make([]string, 0, len(values))
	for _, value := range values {
		matchers = append(matchers, regexp.QuoteMeta(value))
	}
	return fmt.Sprintf(`%s=~"^(%s)$"`, label, strings.Join(matchers, "|"))
}

func (s *ServiceAction) getPodContainerMemory(namespace string, podNames []string) (map[string]map[string]string, error) {
	memoryUsageMap := make(map[string]map[string]string, 10)
	uniquePodNames := make(map[string]struct{}, len(podNames))
	for _, podName := range podNames {
		if podName != "" {
			uniquePodNames[podName] = struct{}{}
		}
	}
	if len(uniquePodNames) == 0 {
		return memoryUsageMap, nil
	}
	rawPodNames := make([]string, 0, len(uniquePodNames))
	for podName := range uniquePodNames {
		rawPodNames = append(rawPodNames, podName)
	}
	sort.Strings(rawPodNames)
	podMatcher := buildExactPrometheusLabelMatcher("pod", rawPodNames)
	labels := []string{podMatcher}
	if namespace != "" {
		labels = append([]string{fmt.Sprintf(`namespace=%q`, namespace)}, labels...)
	}
	queryMetric := func(queryLabels []string) (prometheus.Metric, error) {
		query := fmt.Sprintf(`max(container_memory_rss{%s}) by (pod,container)`, strings.Join(queryLabels, ","))
		metric := s.prometheusCli.GetMetric(query, time.Now())
		if metric.Error != "" {
			return metric, fmt.Errorf("query pod container memory: %s", metric.Error)
		}
		return metric, nil
	}
	metric, err := queryMetric(labels)
	if err != nil {
		return memoryUsageMap, err
	}
	if namespace != "" && len(metric.MetricData.MetricValues) == 0 {
		metric, err = queryMetric([]string{podMatcher})
		if err != nil {
			return memoryUsageMap, err
		}
	}

	for _, re := range metric.MetricData.MetricValues {
		var containerName = re.Metadata["container"]
		var podName = re.Metadata["pod"]
		var valuesBytes string
		if re.Sample != nil {
			valuesBytes = fmt.Sprintf("%d", int(re.Sample.Value()))
		}
		if _, ok := memoryUsageMap[podName]; ok {
			memoryUsageMap[podName][containerName] = valuesBytes
		} else {
			memoryUsageMap[podName] = map[string]string{
				containerName: valuesBytes,
			}
		}
	}
	return memoryUsageMap, nil
}

func (s *ServiceAction) populatePodContainerMemory(namespace string, pods []*K8sPodInfo) {
	podNames := make([]string, 0, len(pods))
	for _, pod := range pods {
		if pod != nil {
			podNames = append(podNames, pod.PodName)
		}
	}
	containerMemInfo, err := s.getPodContainerMemory(namespace, podNames)
	if err != nil {
		logrus.Warnf("get pod container memory failed, namespace: %s, error: %v", namespace, err)
		return
	}
	for _, pod := range pods {
		if pod == nil {
			continue
		}
		for containerName := range pod.Container {
			if info, exists := containerMemInfo[pod.PodName][containerName]; exists {
				pod.Container[containerName]["memory_usage"] = info
			}
		}
	}
}

// TransServieToDelete trans service info to delete table
func (s *ServiceAction) TransServieToDelete(ctx context.Context, tenantID, serviceID string) error {
	component, err := db.GetManager().TenantServiceDao().GetServiceByID(serviceID)
	if err != nil && gorm.ErrRecordNotFound == err {
		logrus.Infof("service[%s] of tenant[%s] do not exist, ignore it", serviceID, tenantID)
		return nil
	}

	body, err := s.gcTaskBody(tenantID, serviceID, component.ServiceAlias)
	if err != nil {
		return fmt.Errorf("GC task body: %v", err)
	}

	// let rbd-chaos remove related persistent data
	logrus.Info("let rbd-chaos remove related persistent data")
	topic := gclient.WorkerTopic
	if err := s.MQClient.SendBuilderTopic(gclient.TaskStruct{
		Topic:    topic,
		TaskType: "service_gc",
		TaskBody: body,
	}); err != nil {
		logrus.Warningf("send gc task: %v", err)
	}

	if err := s.delServiceMetadata(ctx, serviceID); err != nil {
		return fmt.Errorf("delete service-related metadata: %v", err)
	}

	return nil
}

// isServiceClosed checks if the service has been closed according to the serviceID.
func (s *ServiceAction) isServiceClosed(serviceID string) error {
	service, err := db.GetManager().TenantServiceDao().GetServiceByID(serviceID)
	if err != nil {
		return err
	}
	var status string
	if s.statusCli != nil {
		status = s.statusCli.GetStatus(serviceID)
	}
	if service.IsVM() {
		if vmStatus, ok := s.resolveVMServiceRuntimeStatus(serviceID); ok {
			status = vmStatus
		}
	}
	if service.Kind != dbmodel.ServiceKindThirdParty.String() {
		if !s.statusCli.IsClosedStatus(status) {
			return ErrServiceNotClosed
		}
	}
	return nil
}

func (s *ServiceAction) deleteComponent(tx *gorm.DB, service *dbmodel.TenantServices) error {
	delService := service.ChangeDelete()
	delService.ID = 0
	if err := db.GetManager().TenantServiceDeleteDaoTransactions(tx).AddModel(delService); err != nil {
		return err
	}
	var deleteServicePropertyFunc = []func(serviceID string) error{
		db.GetManager().CodeCheckResultDaoTransactions(tx).DeleteByServiceID,
		db.GetManager().TenantServiceEnvVarDaoTransactions(tx).DELServiceEnvsByServiceID,
		db.GetManager().TenantPluginVersionConfigDaoTransactions(tx).DeletePluginConfigByServiceID,
		db.GetManager().TenantServicePluginRelationDaoTransactions(tx).DeleteALLRelationByServiceID,
		db.GetManager().TenantServicesStreamPluginPortDaoTransactions(tx).DeleteAllPluginMappingPortByServiceID,
		db.GetManager().TenantServiceDaoTransactions(tx).DeleteServiceByServiceID,
		db.GetManager().TenantServicesPortDaoTransactions(tx).DELPortsByServiceID,
		db.GetManager().TenantServiceRelationDaoTransactions(tx).DELRelationsByServiceID,
		db.GetManager().TenantServiceMountRelationDaoTransactions(tx).DELTenantServiceMountRelationByServiceID,
		db.GetManager().TenantServiceVolumeDaoTransactions(tx).DeleteTenantServiceVolumesByServiceID,
		db.GetManager().TenantServiceConfigFileDaoTransactions(tx).DelByServiceID,
		db.GetManager().EndpointsDaoTransactions(tx).DeleteByServiceID,
		db.GetManager().ThirdPartySvcDiscoveryCfgDaoTransactions(tx).DeleteByServiceID,
		db.GetManager().TenantServiceLabelDaoTransactions(tx).DeleteLabelByServiceID,
		db.GetManager().VersionInfoDaoTransactions(tx).DeleteVersionByServiceID,
		db.GetManager().TenantPluginVersionENVDaoTransactions(tx).DeleteEnvByServiceID,
		db.GetManager().ServiceProbeDaoTransactions(tx).DELServiceProbesByServiceID,
		db.GetManager().ServiceEventDaoTransactions(tx).DelEventByServiceID,
		db.GetManager().TenantServiceMonitorDaoTransactions(tx).DeleteServiceMonitorByServiceID,
		db.GetManager().AppConfigGroupServiceDaoTransactions(tx).DeleteEffectiveServiceByServiceID,
	}
	if err := GetGatewayHandler().DeleteTCPRuleByServiceIDWithTransaction(service.ServiceID, tx); err != nil {
		return err
	}
	if err := GetGatewayHandler().DeleteHTTPRuleByServiceIDWithTransaction(service.ServiceID, tx); err != nil {
		return err
	}
	for _, del := range deleteServicePropertyFunc {
		if err := del(service.ServiceID); err != nil {
			if err != gorm.ErrRecordNotFound {
				return err
			}
		}
	}
	return nil
}

// delServiceMetadata deletes service-related metadata in the database.
func (s *ServiceAction) delServiceMetadata(ctx context.Context, serviceID string) error {
	service, err := db.GetManager().TenantServiceDao().GetServiceByID(serviceID)
	if err != nil {
		return err
	}
	if db.GetManager().DB().Dialect().GetName() == "sqlite3" {
		if err := s.deleteThirdComponent(ctx, service); err != nil {
			return err
		}
		return s.deleteComponent(db.GetManager().DB(), service)
	}
	logrus.Infof("delete service %s %s", serviceID, service.ServiceAlias)
	return db.GetManager().DB().Transaction(func(tx *gorm.DB) error {
		if err := s.deleteThirdComponent(ctx, service); err != nil {
			return err
		}
		return s.deleteComponent(tx, service)
	})
}

func (s *ServiceAction) deleteThirdComponent(ctx context.Context, component *dbmodel.TenantServices) error {
	if component.Kind != "third_party" {
		return nil
	}
	tenant, err := db.GetManager().TenantDao().GetTenantByUUID(component.TenantID)
	if err != nil {
		return err
	}
	thirdPartySvcDiscoveryCfg, err := db.GetManager().ThirdPartySvcDiscoveryCfgDao().GetByServiceID(component.ServiceID)
	if err != nil {
		return err
	}
	if thirdPartySvcDiscoveryCfg == nil {
		return nil
	}
	if thirdPartySvcDiscoveryCfg.Type != string(dbmodel.DiscorveryTypeKubernetes) {
		return nil
	}

	newCtx, cancel := context.WithTimeout(ctx, 3*time.Second)
	defer cancel()

	err = s.rainbondClient.RainbondV1alpha1().ThirdComponents(tenant.Namespace).Delete(newCtx, component.ServiceID, metav1.DeleteOptions{})
	if err != nil && !k8sErrors.IsNotFound(err) {
		return err
	}
	return nil
}

func (s *ServiceAction) gcTaskBody(tenantID, serviceID, serviceAlias string) (map[string]interface{}, error) {
	events, err := db.GetManager().ServiceEventDao().ListByTargetID(serviceID)
	if err != nil {
		logrus.Errorf("list events based on serviceID: %v", err)
	}
	var eventIDs []string
	for _, event := range events {
		eventIDs = append(eventIDs, event.EventID)
	}

	return map[string]interface{}{
		"tenant_id":     tenantID,
		"service_id":    serviceID,
		"event_ids":     eventIDs,
		"service_alias": serviceAlias,
	}, nil
}

// GetServiceDeployInfo get service deploy info
func (s *ServiceAction) GetServiceDeployInfo(tenantID, serviceID string) (*pb.DeployInfo, *util.APIHandleError) {
	info, err := s.statusCli.GetServiceDeployInfo(serviceID)
	if err != nil {
		return nil, util.CreateAPIHandleError(500, err)
	}
	return info, nil
}

// ListVersionInfo lists version info
func (s *ServiceAction) ListVersionInfo(serviceID string) (*apimodel.BuildListRespVO, error) {
	versionInfos, err := db.GetManager().VersionInfoDao().GetAllVersionByServiceID(serviceID)
	if err != nil && err != gorm.ErrRecordNotFound {
		logrus.Errorf("error getting all version by service id: %v", err)
		return nil, fmt.Errorf("error getting all version by service id: %v", err)
	}
	svc, err := db.GetManager().TenantServiceDao().GetServiceByID(serviceID)
	if err != nil {
		logrus.Errorf("error getting service by uuid: %v", err)
		return nil, fmt.Errorf("error getting service by uuid: %v", err)
	}
	b, err := json.Marshal(versionInfos)
	if err != nil {
		return nil, fmt.Errorf("error marshaling version infos: %v", err)
	}
	var bversions []*apimodel.BuildVersion
	if err := json.Unmarshal(b, &bversions); err != nil {
		return nil, fmt.Errorf("error unmarshaling version infos: %v", err)
	}
	for idx := range bversions {
		bv := bversions[idx]
		if bv.Kind == "build_from_image" || bv.Kind == "build_from_market_image" {
			image := parser.ParseImageName(bv.RepoURL)
			bv.ImageDomain = image.GetDomain()
			bv.ImageRepo = image.GetRepostory()
			bv.ImageTag = image.GetTag()
		}
	}
	result := &apimodel.BuildListRespVO{
		DeployVersion: svc.DeployVersion,
		List:          bversions,
	}
	// Legacy rows remain visible if inspection fails, but no retirement evidence is advertised.
	if inspection, inspectErr := cleanupguard.InspectVersions(db.GetManager().Begin, serviceID); inspectErr == nil && inspection.CurrentVersion == svc.DeployVersion {
		result.Retirement = inspection
	}
	return result, nil
}

// EventBuildVersion -
func (s *ServiceAction) EventBuildVersion(serviceID, buildVersion string) (*apimodel.BuildListRespVO, error) {
	versionInfo, err := db.GetManager().VersionInfoDao().GetVersionByDeployVersion(buildVersion, serviceID)
	if err != nil && err != gorm.ErrRecordNotFound {
		logrus.Errorf("error getting all version by service id: %v", err)
		return nil, fmt.Errorf("error getting all version by service id: %v", err)
	}
	b, err := json.Marshal(versionInfo)
	if err != nil {
		return nil, fmt.Errorf("error marshaling version infos: %v", err)
	}
	var bversion *apimodel.BuildVersion
	if err := json.Unmarshal(b, &bversion); err != nil {
		return nil, fmt.Errorf("error unmarshaling version infos: %v", err)
	}

	result := &apimodel.BuildListRespVO{
		DeployVersion: buildVersion,
		List:          bversion,
	}
	return result, nil
}

// AddAutoscalerRule -
func (s *ServiceAction) AddAutoscalerRule(req *apimodel.AutoscalerRuleReq) error {
	tx := db.GetManager().Begin()
	defer db.GetManager().EnsureEndTransactionFunc()

	r := &dbmodel.TenantServiceAutoscalerRules{
		RuleID:      req.RuleID,
		ServiceID:   req.ServiceID,
		Enable:      req.Enable,
		XPAType:     req.XPAType,
		MinReplicas: req.MinReplicas,
		MaxReplicas: req.MaxReplicas,
	}
	if err := db.GetManager().TenantServceAutoscalerRulesDaoTransactions(tx).AddModel(r); err != nil {
		tx.Rollback()
		return err
	}

	for _, metric := range req.Metrics {
		m := &dbmodel.TenantServiceAutoscalerRuleMetrics{
			RuleID:            req.RuleID,
			MetricsType:       metric.MetricsType,
			MetricsName:       metric.MetricsName,
			MetricTargetType:  metric.MetricTargetType,
			MetricTargetValue: metric.MetricTargetValue,
		}
		if err := db.GetManager().TenantServceAutoscalerRuleMetricsDaoTransactions(tx).AddModel(m); err != nil {
			tx.Rollback()
			return err
		}
	}

	taskbody := map[string]interface{}{
		"service_id": r.ServiceID,
		"rule_id":    r.RuleID,
	}
	if err := s.MQClient.SendBuilderTopic(gclient.TaskStruct{
		TaskType: "refreshhpa",
		TaskBody: taskbody,
		Topic:    gclient.WorkerTopic,
	}); err != nil {
		logrus.Errorf("send 'refreshhpa' task: %v", err)
		return err
	}
	logrus.Infof("rule id: %s; successfully send 'refreshhpa' task.", r.RuleID)

	return tx.Commit().Error
}

// UpdAutoscalerRule -
func (s *ServiceAction) UpdAutoscalerRule(req *apimodel.AutoscalerRuleReq) error {
	rule, err := db.GetManager().TenantServceAutoscalerRulesDao().GetByRuleID(req.RuleID)
	if err != nil {
		return err
	}

	rule.Enable = req.Enable
	rule.XPAType = req.XPAType
	rule.MinReplicas = req.MinReplicas
	rule.MaxReplicas = req.MaxReplicas

	tx := db.GetManager().Begin()
	defer db.GetManager().EnsureEndTransactionFunc()

	if err := db.GetManager().TenantServceAutoscalerRulesDaoTransactions(tx).UpdateModel(rule); err != nil {
		tx.Rollback()
		return err
	}

	// delete metrics
	if err := db.GetManager().TenantServceAutoscalerRuleMetricsDaoTransactions(tx).DeleteByRuleID(req.RuleID); err != nil {
		tx.Rollback()
		return err
	}

	for _, metric := range req.Metrics {
		m := &dbmodel.TenantServiceAutoscalerRuleMetrics{
			RuleID:            req.RuleID,
			MetricsType:       metric.MetricsType,
			MetricsName:       metric.MetricsName,
			MetricTargetType:  metric.MetricTargetType,
			MetricTargetValue: metric.MetricTargetValue,
		}
		if err := db.GetManager().TenantServceAutoscalerRuleMetricsDaoTransactions(tx).AddModel(m); err != nil {
			tx.Rollback()
			return err
		}
	}

	taskbody := map[string]interface{}{
		"service_id": rule.ServiceID,
		"rule_id":    rule.RuleID,
	}
	if err := s.MQClient.SendBuilderTopic(gclient.TaskStruct{
		TaskType: "refreshhpa",
		TaskBody: taskbody,
		Topic:    gclient.WorkerTopic,
	}); err != nil {
		logrus.Errorf("send 'refreshhpa' task: %v", err)
		return err
	}
	logrus.Infof("rule id: %s; successfully send 'refreshhpa' task.", rule.RuleID)

	return tx.Commit().Error
}

// ListScalingRecords -
func (s *ServiceAction) ListScalingRecords(serviceID string, page, pageSize int) ([]*dbmodel.TenantServiceScalingRecords, int, error) {
	records, err := db.GetManager().TenantServiceScalingRecordsDao().ListByServiceID(serviceID, (page-1)*pageSize, pageSize)
	if err != nil {
		return nil, 0, err
	}

	count, err := db.GetManager().TenantServiceScalingRecordsDao().CountByServiceID(serviceID)
	if err != nil {
		return nil, 0, err
	}

	return records, count, nil
}

// SyncComponentBase -
func (s *ServiceAction) SyncComponentBase(tx *gorm.DB, app *dbmodel.Application, components []*apimodel.Component) error {
	var (
		componentIDs []string
		dbComponents []*dbmodel.TenantServices
	)
	for _, component := range components {
		componentIDs = append(componentIDs, component.ComponentBase.ComponentID)
	}
	oldComponents, err := db.GetManager().TenantServiceDaoTransactions(tx).GetServiceByIDs(componentIDs)
	if err != nil {
		return err
	}
	existComponents := make(map[string]*dbmodel.TenantServices)
	for _, oc := range oldComponents {
		existComponents[oc.ServiceID] = oc
	}
	for _, component := range components {
		var deployVersion string
		if oldComponent, ok := existComponents[component.ComponentBase.ComponentID]; ok {
			deployVersion = oldComponent.DeployVersion
		}
		dbComponents = append(dbComponents, component.ComponentBase.DbModel(app.TenantID, app.AppID, deployVersion))
	}
	if err := db.GetManager().TenantServiceDaoTransactions(tx).DeleteByComponentIDs(app.TenantID, app.AppID, componentIDs); err != nil {
		return err
	}
	return db.GetManager().TenantServiceDaoTransactions(tx).CreateOrUpdateComponentsInBatch(dbComponents)
}

// SyncComponentRelations -
func (s *ServiceAction) SyncComponentRelations(tx *gorm.DB, app *dbmodel.Application, components []*apimodel.Component) error {
	var (
		componentIDs []string
		relations    []*dbmodel.TenantServiceRelation
	)
	for _, component := range components {
		if component.Relations == nil {
			continue
		}
		componentIDs = append(componentIDs, component.ComponentBase.ComponentID)
		for _, relation := range component.Relations {
			relations = append(relations, relation.DbModel(app.TenantID, component.ComponentBase.ComponentID))
		}
	}
	if err := db.GetManager().TenantServiceRelationDaoTransactions(tx).DeleteByComponentIDs(componentIDs); err != nil {
		return err
	}
	return db.GetManager().TenantServiceRelationDaoTransactions(tx).CreateOrUpdateRelationsInBatch(relations)
}

// SyncComponentEnvs -
func (s *ServiceAction) SyncComponentEnvs(tx *gorm.DB, app *dbmodel.Application, components []*apimodel.Component) error {
	var (
		componentIDs []string
		envs         []*dbmodel.TenantServiceEnvVar
	)
	for _, component := range components {
		if component.Envs == nil {
			continue
		}
		componentIDs = append(componentIDs, component.ComponentBase.ComponentID)
		for _, env := range component.Envs {
			envs = append(envs, env.DbModel(app.TenantID, component.ComponentBase.ComponentID))
		}
	}
	if err := db.GetManager().TenantServiceEnvVarDaoTransactions(tx).DeleteByComponentIDs(componentIDs); err != nil {
		return err
	}
	return db.GetManager().TenantServiceEnvVarDaoTransactions(tx).CreateOrUpdateEnvsInBatch(envs)
}

// SyncComponentVolumeRels -
func (s *ServiceAction) SyncComponentVolumeRels(tx *gorm.DB, app *dbmodel.Application, components []*apimodel.Component) error {
	var (
		componentIDs []string
		volRels      []*dbmodel.TenantServiceMountRelation
	)
	// Get the storage of all components under the application
	appComponents, err := db.GetManager().TenantServiceDaoTransactions(tx).ListByAppID(app.AppID)
	if err != nil {
		return err
	}
	volumeComponentIDs := make(map[string]struct{})
	for _, ac := range appComponents {
		volumeComponentIDs[ac.ServiceID] = struct{}{}
	}
	// A component can mount a shared volume owned by a component in another
	// application. Resolve those providers first so only components belonging
	// to the same tenant are included when existing volumes are queried.
	externalProviderIDs := make(map[string]struct{})
	for _, component := range components {
		for _, volumeRelation := range component.VolumeRelations {
			providerID := volumeRelation.DependServiceID
			if providerID == "" {
				continue
			}
			if _, ok := volumeComponentIDs[providerID]; !ok {
				externalProviderIDs[providerID] = struct{}{}
			}
		}
	}
	if len(externalProviderIDs) > 0 {
		providerIDs := make([]string, 0, len(externalProviderIDs))
		for providerID := range externalProviderIDs {
			providerIDs = append(providerIDs, providerID)
		}
		providers, err := db.GetManager().TenantServiceDaoTransactions(tx).GetServiceByIDs(providerIDs)
		if err != nil {
			return err
		}
		for _, provider := range providers {
			if _, requested := externalProviderIDs[provider.ServiceID]; requested && provider.TenantID == app.TenantID {
				volumeComponentIDs[provider.ServiceID] = struct{}{}
			}
		}
	}
	componentIDsForVolumes := make([]string, 0, len(volumeComponentIDs))
	for componentID := range volumeComponentIDs {
		componentIDsForVolumes = append(componentIDsForVolumes, componentID)
	}
	existVolume, err := s.getExistVolumes(tx, componentIDsForVolumes)
	if err != nil {
		return err
	}
	// Get the storage that needs to be newly created
	for _, component := range components {
		componentID := component.ComponentBase.ComponentID
		if component.Volumes == nil {
			continue
		}
		for _, vol := range component.Volumes {
			if _, ok := existVolume[vol.Key(componentID)]; !ok {
				existVolume[vol.Key(componentID)] = vol.DbModel(componentID)
			}
		}
	}

	for _, component := range components {
		if component.VolumeRelations == nil {
			continue
		}
		componentIDs = append(componentIDs, component.ComponentBase.ComponentID)
		//The hostpath attribute should not be recorded in the mount relationship table,
		//and should be processed when the worker takes effect
		for _, volumeRelation := range component.VolumeRelations {
			if vol, ok := existVolume[volumeRelation.Key()]; ok {
				volRels = append(volRels, volumeRelation.DbModel(app.TenantID, component.ComponentBase.ComponentID, vol.HostPath, vol.VolumeType))
			}
		}
	}
	if err := db.GetManager().TenantServiceMountRelationDaoTransactions(tx).DeleteByComponentIDs(componentIDs); err != nil {
		return err
	}
	return db.GetManager().TenantServiceMountRelationDaoTransactions(tx).CreateOrUpdateVolumeRelsInBatch(volRels)
}

// SyncComponentVolumes -
func (s *ServiceAction) SyncComponentVolumes(tx *gorm.DB, components []*apimodel.Component) error {
	var (
		componentIDs []string
		volumes      []*dbmodel.TenantServiceVolume
	)
	for _, component := range components {
		if component.Volumes == nil {
			continue
		}
		componentIDs = append(componentIDs, component.ComponentBase.ComponentID)
		for _, volume := range component.Volumes {
			volumes = append(volumes, volume.DbModel(component.ComponentBase.ComponentID))
		}
	}
	existVolumes, err := s.getExistVolumes(tx, componentIDs)
	if err != nil {
		return err
	}
	deleteVolumeIDs := s.getDeleteVolumeIDs(existVolumes, volumes)
	createOrUpdates := s.getCreateOrUpdateVolumes(existVolumes, volumes)
	if err := db.GetManager().TenantServiceVolumeDaoTransactions(tx).DeleteByVolumeIDs(deleteVolumeIDs); err != nil {
		return err
	}
	return db.GetManager().TenantServiceVolumeDaoTransactions(tx).CreateOrUpdateVolumesInBatch(createOrUpdates)
}

func (s *ServiceAction) getExistVolumes(tx *gorm.DB, componentIDs []string) (existVolumes map[string]*dbmodel.TenantServiceVolume, err error) {
	existVolumes = make(map[string]*dbmodel.TenantServiceVolume)
	var volumes []*dbmodel.TenantServiceVolume
	if tx != nil {
		volumes, err = db.GetManager().TenantServiceVolumeDaoTransactions(tx).ListVolumesByComponentIDs(componentIDs)
	} else {
		volumes, err = db.GetManager().TenantServiceVolumeDao().ListVolumesByComponentIDs(componentIDs)
	}
	if err != nil {
		return nil, err
	}
	for _, volume := range volumes {
		existVolumes[volume.Key()] = volume
	}
	return existVolumes, nil
}

func (s *ServiceAction) getCreateOrUpdateVolumes(existVolumes map[string]*dbmodel.TenantServiceVolume, incomeVolumes []*dbmodel.TenantServiceVolume) (volumes []*dbmodel.TenantServiceVolume) {
	for _, incomeVolume := range incomeVolumes {
		if _, ok := existVolumes[incomeVolume.Key()]; ok {
			incomeVolume.ID = existVolumes[incomeVolume.Key()].ID
		}
		volumes = append(volumes, incomeVolume)
	}
	return volumes
}

func (s *ServiceAction) getDeleteVolumeIDs(existVolumes map[string]*dbmodel.TenantServiceVolume, incomeVolumes []*dbmodel.TenantServiceVolume) (deleteVolumeIDs []uint) {
	newVolumes := make(map[string]struct{})
	for _, volume := range incomeVolumes {
		newVolumes[volume.Key()] = struct{}{}
	}
	for existKey, existVolume := range existVolumes {
		if _, ok := newVolumes[existKey]; !ok {
			deleteVolumeIDs = append(deleteVolumeIDs, existVolume.ID)
		}
	}
	return deleteVolumeIDs
}

// SyncComponentConfigFiles -
func (s *ServiceAction) SyncComponentConfigFiles(tx *gorm.DB, components []*apimodel.Component) error {
	var (
		componentIDs []string
		configFiles  []*dbmodel.TenantServiceConfigFile
	)
	for _, component := range components {
		if component.ConfigFiles == nil {
			continue
		}
		componentIDs = append(componentIDs, component.ComponentBase.ComponentID)
		for _, configFile := range component.ConfigFiles {
			configFiles = append(configFiles, configFile.DbModel(component.ComponentBase.ComponentID))
		}
	}
	if err := db.GetManager().TenantServiceConfigFileDaoTransactions(tx).DeleteByComponentIDs(componentIDs); err != nil {
		return err
	}
	return db.GetManager().TenantServiceConfigFileDaoTransactions(tx).CreateOrUpdateConfigFilesInBatch(configFiles)
}

// SyncComponentProbes -
func (s *ServiceAction) SyncComponentProbes(tx *gorm.DB, components []*apimodel.Component) error {
	var (
		componentIDs []string
		probes       []*dbmodel.TenantServiceProbe
	)
	for _, component := range components {
		componentIDs = append(componentIDs, component.ComponentBase.ComponentID)
		modes := make(map[string]struct{})
		for _, probe := range component.Probes {
			_, ok := modes[probe.Mode]
			if ok {
				continue
			}
			probes = append(probes, probe.DbModel(component.ComponentBase.ComponentID))
			modes[probe.Mode] = struct{}{}
		}
	}
	if err := db.GetManager().ServiceProbeDaoTransactions(tx).DeleteByComponentIDs(componentIDs); err != nil {
		return err
	}
	return db.GetManager().ServiceProbeDaoTransactions(tx).CreateOrUpdateProbesInBatch(probes)
}

// SyncComponentLabels -
func (s *ServiceAction) SyncComponentLabels(tx *gorm.DB, components []*apimodel.Component) error {
	var (
		componentIDs []string
		labels       []*dbmodel.TenantServiceLable
	)
	for _, component := range components {
		if component.Labels == nil {
			continue
		}
		componentIDs = append(componentIDs, component.ComponentBase.ComponentID)
		for _, label := range component.Labels {
			labels = append(labels, label.DbModel(component.ComponentBase.ComponentID))
		}
	}
	if err := db.GetManager().TenantServiceLabelDaoTransactions(tx).DeleteByComponentIDs(componentIDs); err != nil {
		return err
	}
	return db.GetManager().TenantServiceLabelDaoTransactions(tx).CreateOrUpdateLabelsInBatch(labels)
}

// SyncComponentPlugins -
func (s *ServiceAction) SyncComponentPlugins(tx *gorm.DB, app *dbmodel.Application, components []*apimodel.Component) error {
	var (
		componentIDs           []string
		portConfigComponentIDs []string
		envComponentIDs        []string
		pluginRelations        []*dbmodel.TenantServicePluginRelation
		pluginVersionEnvs      []*dbmodel.TenantPluginVersionEnv
		pluginVersionConfigs   []*dbmodel.TenantPluginVersionDiscoverConfig
		pluginStreamPorts      []*dbmodel.TenantServicesStreamPluginPort
	)
	for _, component := range components {
		if component.Plugins == nil {
			continue
		}
		componentIDs = append(componentIDs, component.ComponentBase.ComponentID)
		for _, plugin := range component.Plugins {
			pluginRelations = append(pluginRelations, plugin.DbModel(component.ComponentBase.ComponentID))
			if plugin.ConfigEnvs.NormalEnvs != nil {
				envComponentIDs = append(envComponentIDs, component.ComponentBase.ComponentID)
				for _, versionEnv := range plugin.ConfigEnvs.NormalEnvs {
					pluginVersionEnvs = append(pluginVersionEnvs, versionEnv.DbModel(component.ComponentBase.ComponentID, plugin.PluginID))
				}
			}

			if configs := plugin.ConfigEnvs.ComplexEnvs; configs != nil {
				portConfigComponentIDs = append(portConfigComponentIDs, component.ComponentBase.ComponentID)
				if configs.BasePorts != nil && checkPluginHaveInbound(plugin.PluginModel) {
					psPorts := s.handlePluginMappingPort(app.TenantID, component.ComponentBase.ComponentID, plugin.PluginModel, configs.BasePorts)
					pluginStreamPorts = append(pluginStreamPorts, psPorts...)
				}
				config, err := ffjson.Marshal(configs)
				if err != nil {
					return err
				}
				pluginVersionConfigs = append(pluginVersionConfigs, &dbmodel.TenantPluginVersionDiscoverConfig{
					PluginID:  plugin.PluginID,
					ServiceID: component.ComponentBase.ComponentID,
					ConfigStr: string(config),
				})
			}
		}
	}

	if err := db.GetManager().TenantServicesStreamPluginPortDaoTransactions(tx).DeleteByComponentIDs(portConfigComponentIDs); err != nil {
		return err
	}
	if err := db.GetManager().TenantPluginVersionConfigDaoTransactions(tx).DeleteByComponentIDs(portConfigComponentIDs); err != nil {
		return err
	}
	if err := db.GetManager().TenantServicePluginRelationDaoTransactions(tx).DeleteByComponentIDs(componentIDs); err != nil {
		return err
	}
	if err := db.GetManager().TenantPluginVersionENVDaoTransactions(tx).DeleteByComponentIDs(envComponentIDs); err != nil {
		return err
	}

	if err := db.GetManager().TenantServicePluginRelationDaoTransactions(tx).CreateOrUpdatePluginRelsInBatch(pluginRelations); err != nil {
		return err
	}
	if err := db.GetManager().TenantPluginVersionENVDaoTransactions(tx).CreateOrUpdatePluginVersionEnvsInBatch(pluginVersionEnvs); err != nil {
		return err
	}
	if err := db.GetManager().TenantServicesStreamPluginPortDaoTransactions(tx).CreateOrUpdateStreamPluginPortsInBatch(pluginStreamPorts); err != nil {
		return err
	}
	return db.GetManager().TenantPluginVersionConfigDaoTransactions(tx).CreateOrUpdatePluginVersionConfigsInBatch(pluginVersionConfigs)
}

// handlePluginMappingPort -
func (s *ServiceAction) handlePluginMappingPort(tenantID, componentID, pluginModel string, ports []*apimodel.BasePort) []*dbmodel.TenantServicesStreamPluginPort {
	existPorts := make(map[int]struct{})
	for _, port := range ports {
		existPorts[port.Port] = struct{}{}
	}

	minPort := 65301
	var newPorts []*dbmodel.TenantServicesStreamPluginPort
	for _, port := range ports {
		newPort := &dbmodel.TenantServicesStreamPluginPort{
			TenantID:      tenantID,
			ServiceID:     componentID,
			PluginModel:   pluginModel,
			ContainerPort: port.Port,
		}
		if _, ok := existPorts[minPort]; ok {
			minPort = minPort + 1
		}
		newPluginPort := minPort
		if _, ok := existPorts[newPluginPort]; ok {
			minPort = minPort + 1
			newPluginPort = minPort
		}

		existPorts[newPluginPort] = struct{}{}
		port.ListenPort = newPluginPort
		newPort.PluginPort = newPluginPort
		newPorts = append(newPorts, newPort)
	}
	return newPorts
}

// SyncComponentScaleRules -
func (s *ServiceAction) SyncComponentScaleRules(tx *gorm.DB, components []*apimodel.Component) error {
	var (
		componentIDs         []string
		autoScaleRuleIDs     []string
		autoScaleRules       []*dbmodel.TenantServiceAutoscalerRules
		autoScaleRuleMetrics []*dbmodel.TenantServiceAutoscalerRuleMetrics
	)
	for _, component := range components {
		componentIDs = append(componentIDs, component.ComponentBase.ComponentID)
		autoScaleRuleIDs = append(autoScaleRuleIDs, component.AutoScaleRule.RuleID)
		autoScaleRules = append(autoScaleRules, component.AutoScaleRule.DbModel(component.ComponentBase.ComponentID))

		for _, metric := range component.AutoScaleRule.RuleMetrics {
			autoScaleRuleMetrics = append(autoScaleRuleMetrics, metric.DbModel(component.AutoScaleRule.RuleID))
		}
	}
	if err := db.GetManager().TenantServceAutoscalerRulesDaoTransactions(tx).DeleteByComponentIDs(componentIDs); err != nil {
		return err
	}
	if err := db.GetManager().TenantServceAutoscalerRuleMetricsDaoTransactions(tx).DeleteByRuleIDs(autoScaleRuleIDs); err != nil {
		return err
	}
	if err := db.GetManager().TenantServceAutoscalerRulesDaoTransactions(tx).CreateOrUpdateScaleRulesInBatch(autoScaleRules); err != nil {
		return err
	}
	return db.GetManager().TenantServceAutoscalerRuleMetricsDaoTransactions(tx).CreateOrUpdateScaleRuleMetricsInBatch(autoScaleRuleMetrics)
}

// SyncComponentEndpoints -
func (s *ServiceAction) SyncComponentEndpoints(tx *gorm.DB, components []*apimodel.Component) error {
	var (
		componentIDs               []string
		thirdPartySvcDiscoveryCfgs []*dbmodel.ThirdPartySvcDiscoveryCfg
	)
	for _, component := range components {
		if component.Endpoint == nil {
			continue
		}
		componentIDs = append(componentIDs, component.ComponentBase.ComponentID)
		if component.Endpoint.Kubernetes != nil {
			thirdPartySvcDiscoveryCfgs = append(thirdPartySvcDiscoveryCfgs, component.Endpoint.DbModel(component.ComponentBase.ComponentID))
		}
	}

	if err := db.GetManager().ThirdPartySvcDiscoveryCfgDaoTransactions(tx).DeleteByComponentIDs(componentIDs); err != nil {
		return err
	}
	return db.GetManager().ThirdPartySvcDiscoveryCfgDaoTransactions(tx).CreateOrUpdate3rdSvcDiscoveryCfgInBatch(thirdPartySvcDiscoveryCfgs)
}

// SyncComponentK8sAttributes -
func (s *ServiceAction) SyncComponentK8sAttributes(tx *gorm.DB, app *dbmodel.Application, components []*apimodel.Component) error {
	if app == nil {
		return vmrestore.ErrCorrupt
	}
	for _, component := range components {
		if component == nil {
			return vmrestore.ErrCorrupt
		}
		// Preserve the existing nil/empty semantics; only nonempty public sets replace.
		if len(component.ComponentK8sAttributes) == 0 {
			continue
		}
		scope := vmrestore.Scope{TenantID: app.TenantID, ServiceID: component.ComponentBase.ComponentID}
		attrs := make([]*dbmodel.ComponentK8sAttributes, 0, len(component.ComponentK8sAttributes))
		for _, attribute := range component.ComponentK8sAttributes {
			if err := vmrestore.CheckPublicAttribute(attribute.Name); err != nil {
				return err
			}
			attrs = append(attrs, attribute.DbModel(scope.TenantID, scope.ServiceID))
		}
		if err := vmrestore.ReplacePublicAttributesTx(tx, scope, attrs); err != nil {
			return err
		}
	}
	return nil
}

// Log returns the logs reader for a container in a pod, a pod or a component.
func (s *ServiceAction) Log(w http.ResponseWriter, r *http.Request, component *dbmodel.TenantServices, podName, containerName string, follow bool) error {
	// If podName and containerName is missing, return the logs reader for the component
	// If containerName is missing, return the logs reader for the pod.
	if podName == "" || containerName == "" {
		// Only support return the logs reader for a container now.
		return errors.WithStack(bcode.NewBadRequest("the field 'podName' and 'containerName' is required"))
	}
	tenant, err := db.GetManager().TenantDao().GetTenantByUUID(component.TenantID)
	if err != nil {
		return fmt.Errorf("get tenant info failure %s", err.Error())
	}
	request := s.kubeClient.CoreV1().Pods(tenant.Namespace).GetLogs(podName, &corev1.PodLogOptions{
		Container: containerName,
		Follow:    follow,
	})

	out, err := request.Stream(context.TODO())
	if err != nil {
		if k8sErrors.IsNotFound(err) {
			return errors.Wrap(bcode.ErrPodNotFound, "get pod log")
		}
		return errors.Wrap(err, "get stream from request")
	}
	defer out.Close()

	w.Header().Set("Transfer-Encoding", "chunked")
	w.WriteHeader(http.StatusOK)

	// Flush headers, if possible
	if flusher, ok := w.(http.Flusher); ok {
		flusher.Flush()
	}

	writer := flushwriter.Wrap(w)

	_, err = io.Copy(writer, out)
	if err != nil {
		if strings.HasSuffix(err.Error(), "write: broken pipe") {
			return nil
		}
		logrus.Warningf("write stream to response: %v", err)
	}
	return nil
}

// TransStatus trans service status
func TransStatus(eStatus string) string {
	switch eStatus {
	case "starting":
		return "启动中"
	case "waiting":
		return "等待运行"
	case "abnormal":
		return "运行异常"
	case "upgrade":
		return "升级中"
	case "building":
		return "构建中"
	case "closed":
		return "已关闭"
	case "stopped":
		return "已关闭"
	case "stopping":
		return "关闭中"
	case "checking":
		return "检测中"
	case "unusual":
		return "运行异常"
	case "running":
		return "运行中"
	case "failure":
		return "未知"
	case "undeploy":
		return "未部署"
	case "deployed":
		return "已部署"
	case "succeeded":
		return "已完成"
	case "paused":
		return "挂起"
	}
	return ""
}

// FileManageInfo lists files at a path in the component's selected container.
func (s *ServiceAction) FileManageInfo(serviceID, podName, tarPath, containerName, namespace string) ([]apimodel.FileInfo, error) {
	service, err := s.getDBManager().TenantServiceDao().GetServiceByID(serviceID)
	if err != nil {
		return nil, err
	}
	if service == nil {
		return nil, ErrFileTargetForbidden
	}
	if containerName == "" {
		containerName = service.K8sComponentName
	}
	scope, err := s.ResolveFileVolume(context.Background(), serviceID, service.TenantID, podName, namespace, containerName, "", tarPath)
	if err != nil {
		return nil, err
	}
	manager := filemanager.Manager{Scope: *scope, Run: func(ctx context.Context, command []string, _ io.Reader, output, _ io.Writer) error {
		stdout, _, exitCode, truncated, err := s.ExecCommand(podName, namespace, containerName, command, PodExecDefaultTimeoutSeconds)
		if err != nil {
			return err
		}
		if truncated {
			return filemanager.ErrLimit
		}
		if exitCode != 0 {
			return fmt.Errorf("file listing failed with exit code %d", exitCode)
		}
		_, err = io.WriteString(output, stdout)
		return err
	}}
	entries, err := manager.List(context.Background())
	if err != nil {
		return nil, err
	}
	infos := make([]apimodel.FileInfo, 0, len(entries))
	for _, entry := range entries {
		infos = append(infos, apimodel.FileInfo{Title: entry.Name, IsLeaf: entry.Type == "directory"})
	}
	return infos, nil
}

func buildFileManageListCommand(tarPath string) []string {
	return []string{"ls", "-1", "-p", "--", tarPath}
}

func wrapFileManageExecError(action string, command []string, stderr string, execErr error) error {
	if execErr == nil {
		return nil
	}

	commandText := strings.Join(command, " ")
	stderr = strings.TrimSpace(stderr)
	switch {
	case commandText != "" && stderr != "":
		return fmt.Errorf("%s failed (command: %s, stderr: %s): %w", action, commandText, stderr, execErr)
	case commandText != "":
		return fmt.Errorf("%s failed (command: %s): %w", action, commandText, execErr)
	case stderr != "":
		return fmt.Errorf("%s failed (stderr: %s): %w", action, stderr, execErr)
	default:
		return fmt.Errorf("%s failed: %w", action, execErr)
	}
}

const (
	// PodExecMaxOutputBytes caps stdout and stderr each at 1 MiB. Output
	// exceeding this is truncated and the result is flagged as truncated.
	PodExecMaxOutputBytes = 1 << 20
	// PodExecDefaultTimeoutSeconds is the default exec timeout when the
	// caller does not specify one (or specifies a non-positive value).
	PodExecDefaultTimeoutSeconds = 30
	// PodExecMaxTimeoutSeconds is the upper bound on exec timeout regardless
	// of the caller-supplied value.
	PodExecMaxTimeoutSeconds = 120
)

// ErrContainerNotRunning indicates the target container is not in the Running
// state, so an exec attempt cannot succeed. Callers can distinguish this case
// and fall back to previous-container logs for crash diagnosis.
var ErrContainerNotRunning = errors.New("container not running")

// capBuffer is an io.Writer that records up to a fixed number of bytes and
// flags whether the cap was exceeded. Bytes beyond the cap are discarded.
type capBuffer struct {
	buf       bytes.Buffer
	limit     int
	truncated bool
}

func newCapBuffer(limit int) *capBuffer {
	return &capBuffer{limit: limit}
}

func (c *capBuffer) Write(p []byte) (int, error) {
	if remaining := c.limit - c.buf.Len(); remaining > 0 {
		if len(p) > remaining {
			c.buf.Write(p[:remaining])
			c.truncated = true
		} else {
			c.buf.Write(p)
		}
	} else if len(p) > 0 {
		c.truncated = true
	}
	// Always report the full length as written so the executor keeps
	// streaming; we intentionally drop the overflow.
	return len(p), nil
}

func (c *capBuffer) String() string {
	return c.buf.String()
}

// clampExecTimeout normalizes the caller-supplied timeout into a sane bounded
// duration.
func clampExecTimeout(timeoutSeconds int) time.Duration {
	if timeoutSeconds <= 0 {
		timeoutSeconds = PodExecDefaultTimeoutSeconds
	}
	if timeoutSeconds > PodExecMaxTimeoutSeconds {
		timeoutSeconds = PodExecMaxTimeoutSeconds
	}
	return time.Duration(timeoutSeconds) * time.Second
}

// checkContainerRunning verifies the named container of the pod is in the
// Running state. It returns ErrContainerNotRunning (wrapped with context) when
// it is not, so the caller can fall back to previous-container logs.
func (s *ServiceAction) checkContainerRunning(podName, namespace, containerName string) error {
	pod, err := s.kubeClient.CoreV1().Pods(namespace).Get(context.Background(), podName, metav1.GetOptions{})
	if err != nil {
		return err
	}
	statuses := pod.Status.ContainerStatuses
	if containerName == "" {
		// No specific container requested: require the pod itself to be
		// running and at least one container running.
		for _, cs := range statuses {
			if cs.State.Running != nil {
				return nil
			}
		}
		if len(statuses) == 0 {
			return fmt.Errorf("%w: pod %s has no container statuses", ErrContainerNotRunning, podName)
		}
		return fmt.Errorf("%w: no running container in pod %s", ErrContainerNotRunning, podName)
	}
	for _, cs := range statuses {
		if cs.Name == containerName {
			if cs.State.Running != nil {
				return nil
			}
			reason := ""
			switch {
			case cs.State.Waiting != nil:
				reason = cs.State.Waiting.Reason
			case cs.State.Terminated != nil:
				reason = cs.State.Terminated.Reason
			}
			if reason != "" {
				return fmt.Errorf("%w: container %s state reason %s", ErrContainerNotRunning, containerName, reason)
			}
			return fmt.Errorf("%w: container %s", ErrContainerNotRunning, containerName)
		}
	}
	return fmt.Errorf("%w: container %s not found in pod %s", ErrContainerNotRunning, containerName, podName)
}

// ExecCommand runs a one-shot, non-interactive command in a pod container and
// returns the captured stdout, stderr, the container exit code, and whether the
// output was truncated. A non-zero exit code is a valid result (returned with a
// nil error), not a transport failure. The exec is bounded by timeout and an
// output cap. When the target container is not running, it returns
// ErrContainerNotRunning so callers can fall back to previous-container logs.
func (s *ServiceAction) ExecCommand(podName, namespace, containerName string, command []string, timeoutSeconds int) (stdout, stderr string, exitCode int, truncated bool, err error) {
	if len(command) == 0 {
		return "", "", 0, false, fmt.Errorf("exec command must not be empty")
	}

	// Cheap pre-check so the not-running case is distinguishable from a
	// genuine exec transport error.
	if cerr := s.checkContainerRunning(podName, namespace, containerName); cerr != nil {
		return "", "", 0, false, cerr
	}

	req := s.kubeClient.CoreV1().RESTClient().Post().
		Resource("pods").
		Name(podName).
		Namespace(namespace).
		SubResource("exec")
	req.VersionedParams(&corev1.PodExecOptions{
		Container: containerName,
		Command:   command,
		Stdin:     false,
		Stdout:    true,
		Stderr:    true,
		TTY:       false,
	}, scheme.ParameterCodec)

	executor, err := remotecommand.NewSPDYExecutor(s.config, "POST", req.URL())
	if err != nil {
		return "", "", 0, false, err
	}

	ctx, cancel := context.WithTimeout(context.Background(), clampExecTimeout(timeoutSeconds))
	defer cancel()

	stdoutBuf := newCapBuffer(PodExecMaxOutputBytes)
	stderrBuf := newCapBuffer(PodExecMaxOutputBytes)
	streamErr := executor.StreamWithContext(ctx, remotecommand.StreamOptions{
		Stdout: stdoutBuf,
		Stderr: stderrBuf,
	})

	stdout = stdoutBuf.String()
	stderr = stderrBuf.String()
	truncated = stdoutBuf.truncated || stderrBuf.truncated

	if streamErr != nil {
		// A non-zero container exit code surfaces as a CodeExitError; treat
		// it as a valid result rather than a transport error.
		var codeErr k8sexec.CodeExitError
		if errors.As(streamErr, &codeErr) {
			return stdout, stderr, codeErr.ExitStatus(), truncated, nil
		}
		if errors.Is(ctx.Err(), context.DeadlineExceeded) {
			return stdout, stderr, 0, truncated, fmt.Errorf("exec command timed out after %s", clampExecTimeout(timeoutSeconds))
		}
		return stdout, stderr, 0, truncated, wrapFileManageExecError("exec command", command, stderr, streamErr)
	}

	return stdout, stderr, 0, truncated, nil
}

func (s *ServiceAction) executeCommand(podName, namespace, containerName string, command []string) (string, error) {
	stdout, _, _, _, err := s.ExecCommand(podName, namespace, containerName, command, PodExecDefaultTimeoutSeconds)
	if err != nil {
		return "", err
	}
	// 返回输出结果
	return strings.TrimSpace(stdout), nil
}

// checkChaosHealth 检查 chaos 服务健康状态，如果服务未就绪则重试
func (s *ServiceAction) checkChaosHealth() error {
	builderAPI := configs.Default().APIConfig.BuilderAPI
	if len(builderAPI) == 0 {
		logrus.Warn("builder API is not configured, skip health check")
		return nil
	}

	// 使用第一个 builder API 地址
	builderAddr := builderAPI[0]
	healthURL := fmt.Sprintf("http://%s/v2/builder/health", builderAddr)

	// 重试配置：最多重试 5 次，每次等待 2 秒
	maxRetries := 5
	retryInterval := 2 * time.Second

	for i := 0; i < maxRetries; i++ {
		if i > 0 {
			logrus.Infof("chaos service not ready, retrying (%d/%d)...", i, maxRetries)
			time.Sleep(retryInterval)
		}

		client := &http.Client{
			Timeout: 5 * time.Second,
		}
		resp, err := client.Get(healthURL)
		if err != nil {
			logrus.Warnf("failed to check chaos health: %v", err)
			continue
		}
		defer resp.Body.Close()

		if resp.StatusCode == 200 {
			logrus.Info("chaos service is ready")
			return nil
		} else if resp.StatusCode == 503 {
			// 服务正在启动中
			body, _ := io.ReadAll(resp.Body)
			logrus.Warnf("chaos service is starting: %s", string(body))
			continue
		} else {
			// 其他错误
			body, _ := io.ReadAll(resp.Body)
			logrus.Warnf("chaos health check failed with status %d: %s", resp.StatusCode, string(body))
			continue
		}
	}

	return errors.New("chaos service is not ready after multiple retries, please try again later")
}
