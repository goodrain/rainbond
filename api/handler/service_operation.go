// RAINBOND, Application Management Platform
// Copyright (C) 2014-2019 Goodrain Co., Ltd.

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
	"fmt"
	"strings"
	"time"

	"github.com/goodrain/rainbond/pkg/component/mq"

	"github.com/goodrain/rainbond/api/model"
	"github.com/goodrain/rainbond/api/util/bcode"
	ctxutil "github.com/goodrain/rainbond/api/util/ctx"
	"github.com/goodrain/rainbond/db"
	dbmodel "github.com/goodrain/rainbond/db/model"
	"github.com/goodrain/rainbond/event"
	gclient "github.com/goodrain/rainbond/mq/client"
	cleanupguard "github.com/goodrain/rainbond/pkg/cleanup"
	"github.com/goodrain/rainbond/pkg/vmrestore"
	"github.com/goodrain/rainbond/util"
	dmodel "github.com/goodrain/rainbond/worker/discover/model"
	"github.com/jinzhu/gorm"
	"github.com/pkg/errors"
	"github.com/sirupsen/logrus"
)

// OperationHandler operation handler
type OperationHandler struct {
	mqCli     gclient.MQClient
	dryRun    bool
	helmChart *model.HelmChart
	eventIDs  []string
	end       bool
}

// OperationResult batch operation result
type OperationResult struct {
	ServiceID     string `json:"service_id"`
	Operation     string `json:"operation"`
	EventID       string `json:"event_id"`
	Status        string `json:"status"`
	ErrMsg        string `json:"err_message"`
	DeployVersion string `json:"deploy_version"`
}

// CreateOperationHandler create  operation handler
func CreateOperationHandler() *OperationHandler {
	return &OperationHandler{
		mqCli: mq.Default().MqClient,
	}
}

// SetHelmParameter pass the helm parameter
func (o *OperationHandler) SetHelmParameter(dryRun bool, helmChart *model.HelmChart, eventIDs []string, end bool) {
	o.helmChart = helmChart
	o.dryRun = dryRun
	o.eventIDs = eventIDs
	o.end = end
}

// Build service build,will create new version
// if deploy version not define, will create by time
func (o *OperationHandler) Build(batchOpReq model.ComponentOpReq) (*model.ComponentOpResult, error) {
	res := batchOpReq.BatchOpFailureItem()
	if err := o.build(batchOpReq); err != nil {
		res.ErrMsg = err.Error()
	} else {
		res.Success()
	}
	return res, nil
}

func (o *OperationHandler) build(batchOpReq model.ComponentOpReq) error {
	if logrus.IsLevelEnabled(logrus.DebugLevel) {
		util.Elapsed(fmt.Sprintf("build component(%s)", batchOpReq.GetComponentID()))()
	}

	service, err := db.GetManager().TenantServiceDao().GetServiceByID(batchOpReq.GetComponentID())
	if err != nil {
		return err
	}
	if dbmodel.ServiceKind(service.Kind) == dbmodel.ServiceKindThirdParty {
		return nil
	}

	buildReq := batchOpReq.(*model.ComponentBuildReq)
	buildReq.DeployVersion = util.CreateVersionByTime()

	version := dbmodel.VersionInfo{
		EventID:      buildReq.GetEventID(),
		ServiceID:    buildReq.ServiceID,
		RepoURL:      buildReq.CodeInfo.RepoURL,
		Kind:         buildReq.Kind,
		BuildVersion: buildReq.DeployVersion,
		Cmd:          buildReq.ImageInfo.Cmd,
		Author:       buildReq.Operator,
		FinishTime:   time.Now(),
		PlanVersion:  buildReq.PlanVersion,
	}
	if buildReq.CodeInfo.Cmd != "" && buildReq.CodeInfo.BuildType != "cnb" {
		version.Cmd = buildReq.CodeInfo.Cmd
	}
	if err = db.GetManager().VersionInfoDao().AddModel(&version); err != nil {
		return err
	}

	switch buildReq.Kind {
	case model.FromImageBuildKing:
		if err := o.buildFromImage(buildReq, service); err != nil {
			return err
		}
	case model.FromCodeBuildKing:
		if err := o.buildFromSourceCode(buildReq, service); err != nil {
			return err
		}
	case model.FromMarketImageBuildKing:
		if err := o.buildFromImage(buildReq, service); err != nil {
			return err
		}
	case model.FromMarketSlugBuildKing:
		if err := o.buildFromMarketSlug(buildReq, service); err != nil {
			return err
		}
	case model.ExportHelmChart:
		version.DeliveredType = "image"
		version.DeliveredPath = buildReq.ImageInfo.ImageURL
		version.ImageName = buildReq.ImageInfo.ImageURL
		version.RepoURL = buildReq.ImageInfo.ImageURL
		version.FinalStatus = "success"
		version.FinishTime = time.Now()
		err = db.GetManager().TenantServiceDao().UpdateDeployVersion(buildReq.ServiceID, buildReq.DeployVersion)
		if err != nil {
			return err
		}
		err = db.GetManager().VersionInfoDao().UpdateModel(&version)
		if err != nil {
			return err
		}
		if err = o.exportHelmChart(buildReq, service); err != nil {
			return err
		}
	case model.FromVMBuildKing:
		if buildReq.ImageInfo.ImageURL == "" || buildReq.DeployVersion == "" {
			return failVMBuildBeforeDispatch(version, fmt.Errorf("build from vm failure: image destination or build version is missing"))
		}
		insertedVersion := version
		version.ImageName = buildReq.ImageInfo.ImageURL
		if err := db.GetManager().VersionInfoDao().UpdateModel(&version); err != nil {
			return failVMBuildBeforeDispatch(insertedVersion, err)
		}
		if err := o.buildFromVM(buildReq, service); err != nil {
			return err
		}
	case model.FromKubeBlocksBuildKind:
		// kubeblocks_component 构建不产出任何 workload，仅用于触发后续 K8s 资源部署
		// 因此在成功派发任务后，直接将构建事件标记为完成
		if err := o.buildFromKubeBlocks(buildReq, service); err != nil {
			return err
		}
		version.FinalStatus = "success"
		version.FinishTime = time.Now()
		err = db.GetManager().VersionInfoDao().UpdateModel(&version)
		if err != nil {
			return err
		}
		// 直接写入“最后一步成功”日志，闭环本次构建事件，避免前端长期显示“进行中”
		logger := event.GetManager().GetLogger(buildReq.GetEventID())
		defer event.GetManager().ReleaseLogger(logger)
		logger.Info("Build success", map[string]string{"step": "last", "status": "success"})
	default:
		return errors.New("unsupported build kind: " + buildReq.Kind)
	}
	return nil
}

// Stop service stop
func (o *OperationHandler) Stop(ctx context.Context, batchOpReq model.ComponentOpReq) error {
	service, err := db.GetManager().TenantServiceDao().GetServiceByID(batchOpReq.GetComponentID())
	if err != nil {
		return err
	}
	if service.IsVM() {
		// VM deletion garbage-collects DataVolumeTemplate disks. Batch power
		// operations must use the same non-destructive path as single-VM stop.
		ctx, err = vmBatchOperationContext(ctx, batchOpReq, service)
		if err != nil {
			return err
		}
		manager := GetServiceManager()
		if manager == nil {
			return vmBatchOperationResult(ctx, errors.New("VM power handler is unavailable"))
		}
		return vmBatchOperationResult(ctx, manager.StopVM(ctx, service.ServiceID))
	}
	body := batchOpReq.TaskBody(service)
	err = o.mqCli.SendBuilderTopic(gclient.TaskStruct{
		TaskType: "stop",
		TaskBody: body,
		Topic:    gclient.WorkerTopic,
	})
	if err != nil {
		return err
	}
	return nil
}

// Start service start
func (o *OperationHandler) Start(ctx context.Context, batchOpReq model.ComponentOpReq) error {
	service, err := db.GetManager().TenantServiceDao().GetServiceByID(batchOpReq.GetComponentID())
	if err != nil {
		return err
	}
	if service.IsVM() {
		ctx, err = vmBatchOperationContext(ctx, batchOpReq, service)
		if err != nil {
			return err
		}
		manager := GetServiceManager()
		if manager == nil {
			return vmBatchOperationResult(ctx, errors.New("VM power handler is unavailable"))
		}
		return vmBatchOperationResult(ctx, manager.StartOrCreateVM(ctx, &model.StartStopStruct{
			TenantID: service.TenantID, ServiceID: service.ServiceID,
			EventID: batchOpReq.GetEventID(), TaskType: "start",
		}, service.DeployVersion))
	}

	body := batchOpReq.TaskBody(service)
	err = o.mqCli.SendBuilderTopic(gclient.TaskStruct{
		TaskType: "start",
		TaskBody: body,
		Topic:    gclient.WorkerTopic,
	})
	if err != nil {
		return err
	}
	return nil
}

func vmBatchOperationContext(ctx context.Context, req model.ComponentOpReq, service *dbmodel.TenantServices) (context.Context, error) {
	operationEvent, err := db.GetManager().ServiceEventDao().GetEventByEventID(req.GetEventID())
	if err != nil {
		return nil, err
	}
	if operationEvent == nil || operationEvent.TenantID != service.TenantID || operationEvent.TargetID != service.ServiceID || operationEvent.ServiceID != service.ServiceID || operationEvent.OptType != req.OpType() {
		return nil, errors.New("VM power event does not match the component operation")
	}
	return context.WithValue(ctx, ctxutil.ContextKey("event"), operationEvent), nil
}

func vmBatchOperationResult(ctx context.Context, err error) error {
	if err == nil {
		return nil
	}
	var accepted *bcode.Code
	var submitted *vmPowerSubmittedError
	if errors.Is(err, vmrestore.ErrRestoreUnknown) || errors.As(err, &submitted) || errors.As(err, &accepted) && accepted.Status == 202 && accepted.Message == "vm_power_pending" {
		// Batch success means accepted, just like a queued container operation.
		// The runtime observer owns event completion, including uncertain writes.
		return nil
	}
	// A raw pending error can describe a previous admission, before this
	// request was accepted. Only close the current request's scoped event.
	if eventErr := markDirectVMOperationEvent(ctx, dbmodel.EventStatusFailure); eventErr != nil {
		return errors.Wrap(eventErr, "close failed VM batch power event")
	}
	return err
}

// Upgrade service upgrade
func (o *OperationHandler) Upgrade(batchOpReq model.ComponentOpReq) (*model.ComponentOpResult, error) {
	res := batchOpReq.BatchOpFailureItem()
	if err := o.upgrade(batchOpReq); err != nil {
		res.ErrMsg = err.Error()
	} else {
		res.Success()
	}
	return res, nil
}
func (o *OperationHandler) upgrade(batchOpReq model.ComponentOpReq) error {
	component, err := db.GetManager().TenantServiceDao().GetServiceByID(batchOpReq.GetComponentID())
	if err != nil {
		return err
	}
	explicitVersion := batchOpReq.GetVersion() != ""
	batchOpReq.SetVersion(component.DeployVersion)
	version, err := db.GetManager().VersionInfoDao().GetVersionByDeployVersion(batchOpReq.GetVersion(), batchOpReq.GetComponentID())
	if err != nil && (!errors.Is(err, gorm.ErrRecordNotFound) || explicitVersion) {
		return err
	}
	if explicitVersion && version == nil {
		return gorm.ErrRecordNotFound
	}
	previous := component.DeployVersion
	selected := false
	eventID := batchOpReq.GetEventID()
	if version != nil {
		if version.FinalStatus != "success" {
			if explicitVersion && batchOpReq.GetVersion() != component.DeployVersion {
				return cleanupguard.ErrVersionProtected
			}
			logrus.Warnf("deploy version %s is not build success,can not change deploy version in this upgrade event", batchOpReq.GetVersion())
		} else {
			// Selection and retirement serialize against the same service/version rows.
			previous, err = cleanupguard.SelectRollbackVersion(db.GetManager().Begin, component.TenantID, component.ServiceID, batchOpReq.GetVersion(), eventID, component.DeployVersion)
			if err != nil {
				return err
			}
			selected = true
			component.DeployVersion = batchOpReq.GetVersion()
		}
	}
	err = o.mqCli.SendBuilderTopic(gclient.TaskStruct{TaskBody: batchOpReq.TaskBody(component), TaskType: "rolling_upgrade", Topic: gclient.WorkerTopic})
	if err != nil {
		if selected {
			if _, restoreErr := cleanupguard.SelectRollbackVersion(db.GetManager().Begin, component.TenantID, component.ServiceID, previous, eventID+"-undo", batchOpReq.GetVersion()); restoreErr != nil {
				logrus.Warnf("failed to restore previous upgrade target for component %s", component.ServiceID)
			}
		}
		return err
	}
	return nil
}

// RollBack service rollback
func (o *OperationHandler) RollBack(rollback model.RollbackInfoRequestStruct) (re OperationResult) {
	re.Operation = "rollback"
	re.ServiceID = rollback.ServiceID
	re.EventID = rollback.EventID
	re.Status = "failure"
	service, err := db.GetManager().TenantServiceDao().GetServiceByID(rollback.ServiceID)
	if err != nil {
		logrus.Errorf("find service %s failure %s", rollback.ServiceID, err.Error())
		re.ErrMsg = fmt.Sprintf("find service %s failure", rollback.ServiceID)
		return
	}
	if dbmodel.ServiceKind(service.Kind) == dbmodel.ServiceKindThirdParty {
		re.ErrMsg = fmt.Sprintf("service %s is thirdpart service", rollback.ServiceID)
		return
	}
	if service.IsKubeBlocksComponent() {
		re.ErrMsg = fmt.Sprintf("service %s is kubeblocks component", rollback.ServiceID)
		return
	}
	oldDeployVersion := service.DeployVersion
	var rollbackFunc = func() {
		// Do not overwrite a newer operation if enqueueing this rollback failed.
		if _, restoreErr := cleanupguard.SelectRollbackVersion(db.GetManager().Begin, service.TenantID,
			service.ServiceID, oldDeployVersion, rollback.EventID+"-undo", rollback.RollBackVersion); restoreErr != nil {
			logrus.Warnf("failed to restore previous rollback target for component %s", service.ServiceID)
		}
	}

	if service.DeployVersion == rollback.RollBackVersion {
		logrus.Warningf("rollback version is same of current version")
	}
	previousVersion, err := cleanupguard.SelectRollbackVersion(db.GetManager().Begin, service.TenantID, service.ServiceID, rollback.RollBackVersion, rollback.EventID, oldDeployVersion)
	if err != nil {
		if errors.Is(err, gorm.ErrRecordNotFound) || errors.Is(err, cleanupguard.ErrVersionProtected) || errors.Is(err, cleanupguard.ErrStateChanged) {
			re.ErrMsg = "rollback version is no longer available"
		} else {
			logrus.WithError(err).Errorf("select rollback version failed for component %s", service.ServiceID)
			re.ErrMsg = "failed to select rollback version"
		}
		return
	}
	oldDeployVersion = previousVersion
	service.DeployVersion = rollback.RollBackVersion

	err = o.mqCli.SendBuilderTopic(gclient.TaskStruct{
		TaskBody: dmodel.RollingUpgradeTaskBody{
			TenantID:         service.TenantID,
			ServiceID:        service.ServiceID,
			NewDeployVersion: rollback.RollBackVersion,
			EventID:          rollback.EventID,
		},
		TaskType: "rolling_upgrade",
		Topic:    gclient.WorkerTopic,
	})
	if err != nil {
		rollbackFunc()
		logrus.Errorf("equque rollback message error, %v", err)
		re.ErrMsg = fmt.Sprintf("send service %s rollback message failure", rollback.ServiceID)
		return
	}
	re.Status = "success"
	return
}

func (o *OperationHandler) buildFromMarketSlug(r *model.ComponentBuildReq, service *dbmodel.TenantServices) error {
	body := make(map[string]interface{})
	body["deploy_version"] = r.DeployVersion
	body["event_id"] = r.GetEventID()
	body["action"] = r.Action
	body["tenant_name"] = r.TenantName
	body["tenant_id"] = service.TenantID
	body["service_id"] = service.ServiceID
	body["service_alias"] = service.ServiceAlias
	body["slug_info"] = r.SlugInfo
	body["configs"] = r.Configs
	return o.sendBuildTopic(service.ServiceID, "build_from_market_slug", body, r.Arch)
}
func (o *OperationHandler) sendBuildTopic(serviceID, taskType string, body map[string]interface{}, arch string) error {
	if err := checkOfflineBuildAdmission(context.Background()); err != nil {
		return err
	}

	topic := gclient.BuilderTopic
	if o.isWindowsService(serviceID) {
		topic = gclient.WindowsBuilderTopic
	}
	return o.mqCli.SendBuilderTopic(gclient.TaskStruct{
		Topic:    topic,
		TaskType: taskType,
		TaskBody: body,
		Arch:     arch,
	})
}

func (o *OperationHandler) exportHelmChart(r *model.ComponentBuildReq, service *dbmodel.TenantServices) error {
	body := dmodel.RollingUpgradeTaskBody{
		TenantID:         service.TenantID,
		ServiceID:        service.ServiceID,
		NewDeployVersion: r.DeployVersion,
		EventID:          "",
		Configs:          r.Configs,
		AppVersion:       o.helmChart.AppVersion,
		AppName:          o.helmChart.AppName,
		DryRun:           o.dryRun,
		EventIDs:         o.eventIDs,
		End:              o.end,
	}
	return o.mqCli.SendBuilderTopic(gclient.TaskStruct{
		Topic:    gclient.WorkerTopic,
		TaskType: "rolling_upgrade", // TODO(huangrh 20190816): Separate from build
		TaskBody: body,
	})
}

func (o *OperationHandler) buildFromImage(r *model.ComponentBuildReq, service *dbmodel.TenantServices) error {
	if logrus.IsLevelEnabled(logrus.DebugLevel) {
		util.Elapsed(fmt.Sprintf("[buildFromImage] build component(%s)", r.GetComponentID()))()
	}

	if r.ImageInfo.ImageURL == "" || r.DeployVersion == "" {
		return fmt.Errorf("build from image failure, args error")
	}
	body := make(map[string]interface{})
	body["image"] = r.ImageInfo.ImageURL
	body["service_id"] = service.ServiceID
	body["deploy_version"] = r.DeployVersion
	body["namespace"] = service.Namespace
	body["event_id"] = r.GetEventID()
	body["tenant_name"] = r.TenantName
	body["service_alias"] = service.ServiceAlias
	body["action"] = r.Action
	body["code_from"] = "image_manual"
	if r.ImageInfo.User != "" && r.ImageInfo.Password != "" {
		body["user"] = r.ImageInfo.User
		body["password"] = r.ImageInfo.Password
	}
	body["configs"] = r.Configs
	return o.sendBuildTopic(service.ServiceID, "build_from_image", body, r.Arch)
}

func (o *OperationHandler) buildFromSourceCode(r *model.ComponentBuildReq, service *dbmodel.TenantServices) error {
	if r.CodeInfo.RepoURL == "" || r.CodeInfo.Branch == "" || r.DeployVersion == "" {
		logrus.Infof("r.CodeInfo.RepoURL:%v, r.CodeInfo.Branch:%v, r.DeployVersion:%v", r.CodeInfo.RepoURL, r.CodeInfo.Branch, r.DeployVersion)
		return fmt.Errorf("build from code failure, args error")
	}
	body := make(map[string]interface{})
	body["tenant_id"] = service.TenantID
	body["service_id"] = service.ServiceID
	body["repo_url"] = r.CodeInfo.RepoURL
	body["action"] = r.Action
	body["lang"] = r.CodeInfo.Lang
	body["runtime"] = r.CodeInfo.Runtime
	body["deploy_version"] = r.DeployVersion
	body["event_id"] = r.GetEventID()
	body["envs"] = r.BuildENVs
	body["tenant_name"] = r.TenantName
	body["branch"] = r.CodeInfo.Branch
	body["server_type"] = r.CodeInfo.ServerType
	body["service_alias"] = service.ServiceAlias
	if r.CodeInfo.User != "" && r.CodeInfo.Password != "" {
		body["user"] = r.CodeInfo.User
		body["password"] = r.CodeInfo.Password
	}
	// 传递 dockerfile_path 到构建任务
	if r.CodeInfo.DockerfilePath != "" {
		body["dockerfile_path"] = r.CodeInfo.DockerfilePath
	}
	buildStrategy := strings.TrimSpace(r.CodeInfo.BuildStrategy)
	if buildStrategy == "" {
		buildStrategy = strings.TrimSpace(r.CodeInfo.BuildType)
	}
	// 传递 build_type 到构建任务 (cnb 或 slug)
	if r.CodeInfo.BuildType != "" {
		body["build_type"] = r.CodeInfo.BuildType
	}
	if buildStrategy != "" {
		body["build_strategy"] = buildStrategy
	}
	if strings.EqualFold(buildStrategy, "cnb") {
		if err := freezeCNBEnvironment(context.Background(), body); err != nil {
			return err
		}
	}
	if r.CodeInfo.CNBVersionPolicy != nil {
		body["cnb_version_policy"] = r.CodeInfo.CNBVersionPolicy
	}
	body["expire"] = 180
	body["configs"] = r.Configs
	return o.sendBuildTopic(service.ServiceID, "build_from_source_code", body, r.Arch)
}

func (o *OperationHandler) isWindowsService(serviceID string) bool {
	label, err := db.GetManager().TenantServiceLabelDao().GetLabelByNodeSelectorKey(serviceID, "windows")
	if label == nil || err != nil {
		return false
	}
	return true
}

// failVMBuildBeforeDispatch closes only a version inserted by this call, before
// any queue send. Queue errors must not enter this path: acceptance may be unknown.
func failVMBuildBeforeDispatch(version dbmodel.VersionInfo, cause error) error {
	version.FinalStatus = "failure"
	version.FinishTime = time.Now()
	persistErr := db.GetManager().VersionInfoDao().UpdateModel(&version)
	message := "VM build request failed before dispatch"
	if persistErr != nil {
		message += "; version failure status could not be recorded"
	}
	eventErr := db.GetManager().ServiceEventDao().FinalizeVMPredispatchFailure(version, message, version.FinishTime)
	if eventErr == nil {
		// This callback is display compatibility only. Its transport can lose a
		// message on reconnect; the scoped DAO write above owns the terminal state.
		if manager := event.GetManager(); manager != nil {
			logger := manager.GetLogger(version.EventID)
			defer manager.ReleaseLogger(logger)
			logger.Error(message, event.GetCallbackLoggerOption())
		}
	}
	result := cause
	if persistErr != nil {
		result = fmt.Errorf("%w; record VM build failure status: %w", result, persistErr)
	}
	if eventErr != nil {
		result = fmt.Errorf("%w; record VM build event failure status: %w", result, eventErr)
	}
	return result
}

func (o *OperationHandler) buildFromVM(r *model.ComponentBuildReq, service *dbmodel.TenantServices) error {
	if logrus.IsLevelEnabled(logrus.DebugLevel) {
		util.Elapsed(fmt.Sprintf("[buildFromImage] build component(%s)", r.GetComponentID()))()
	}

	if r.ImageInfo.ImageURL == "" || r.DeployVersion == "" {
		return fmt.Errorf("build from image failure, args error")
	}
	body := make(map[string]interface{})
	body["arch"] = r.Arch
	body["vm_image_source"] = r.ImageInfo.VMImageSource
	body["service_id"] = r.ServiceID
	body["deploy_version"] = r.DeployVersion
	body["tenant_id"] = service.TenantID
	body["configs"] = r.Configs
	body["action"] = r.Action
	body["event_id"] = r.EventID
	body["image"] = r.ImageInfo.ImageURL
	return o.sendBuildTopic(service.ServiceID, "build_from_vm", body, r.Arch)
}

func (o *OperationHandler) buildFromKubeBlocks(r *model.ComponentBuildReq, service *dbmodel.TenantServices) error {
	if logrus.IsLevelEnabled(logrus.DebugLevel) {
		util.Elapsed(fmt.Sprintf("[buildFromKubeBlocks] build component(%s)", r.GetComponentID()))()
	}

	if r.DeployVersion == "" || service.ServiceID == "" {
		return fmt.Errorf("build from kubeblocks failure, args error")
	}

	body := make(map[string]interface{})
	body["service_id"] = service.ServiceID
	body["deploy_version"] = r.DeployVersion
	body["namespace"] = service.Namespace
	body["event_id"] = r.GetEventID()
	body["tenant_name"] = r.TenantName
	body["tenant_id"] = service.TenantID
	body["service_alias"] = service.ServiceAlias
	body["action"] = r.Action
	body["configs"] = r.Configs
	return o.sendBuildTopic(service.ServiceID, "build_from_kubeblocks", body, r.Arch)
}
