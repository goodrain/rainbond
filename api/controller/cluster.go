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

package controller

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net/http"
	"net/url"
	"os"
	"path"
	"path/filepath"
	"sort"
	"strconv"
	"strings"

	"github.com/distribution/reference"
	"github.com/go-chi/chi"
	"github.com/goodrain/rainbond-operator/api/v1alpha1"
	"github.com/goodrain/rainbond-operator/util/constants"
	"github.com/goodrain/rainbond/api/handler"
	"github.com/goodrain/rainbond/api/model"
	"github.com/goodrain/rainbond/builder/parser/code"
	"github.com/goodrain/rainbond/config/configs"
	"github.com/goodrain/rainbond/db"
	dbmodel "github.com/goodrain/rainbond/db/model"
	"github.com/goodrain/rainbond/pkg/component/k8s"
	"github.com/goodrain/rainbond/pkg/upgradepreflight"
	"github.com/goodrain/rainbond/pkg/upgradesupervisor"
	utils "github.com/goodrain/rainbond/util"
	"github.com/goodrain/rainbond/util/cnbruntime"
	"github.com/jinzhu/gorm"
	"github.com/sirupsen/logrus"
	"k8s.io/apimachinery/pkg/types"
	"k8s.io/apimachinery/pkg/util/validation"
	"k8s.io/client-go/kubernetes"
	k8sclient "sigs.k8s.io/controller-runtime/pkg/client"

	httputil "github.com/goodrain/rainbond/util/http"
)

// ClusterController -
type ClusterController struct {
	upgradeClient             k8sclient.Client
	upgradeClientset          kubernetes.Interface
	upgradePreflight          func(context.Context, k8sclient.Client, string) error
	readOnlyPreflight         func(context.Context, k8sclient.Client, string, map[string]string) *upgradepreflight.PreflightReport
	upgradeSupervisorLauncher func(context.Context, k8sclient.Client, kubernetes.Interface, string, upgradesupervisor.WatchdogLaunchRequest) (*upgradesupervisor.WatchdogLaunchResult, error)
	upgradeStatusHandler      handler.ClusterHandler
}

// GetClusterInfo -
func (c *ClusterController) GetClusterInfo(w http.ResponseWriter, r *http.Request) {
	nodes, err := handler.GetClusterHandler().GetClusterInfo(r.Context())
	if err != nil {
		logrus.Errorf("get cluster info: %v", err)
		httputil.ReturnError(r, w, 500, err.Error())
		return
	}

	httputil.ReturnSuccess(r, w, nodes)
}

// MavenSettingList maven setting list
func (c *ClusterController) MavenSettingList(w http.ResponseWriter, r *http.Request) {
	httputil.ReturnSuccess(r, w, handler.GetClusterHandler().MavenSettingList(r.Context()))
}

// MavenSettingAdd maven setting add
func (c *ClusterController) MavenSettingAdd(w http.ResponseWriter, r *http.Request) {
	var set handler.MavenSetting
	if ok := httputil.ValidatorRequestStructAndErrorResponse(r, w, &set, nil); !ok {
		return
	}
	if err := handler.GetClusterHandler().MavenSettingAdd(r.Context(), &set); err != nil {
		err.Handle(r, w)
		return
	}
	httputil.ReturnSuccess(r, w, &set)
}

// MavenSettingUpdate maven setting file update
func (c *ClusterController) MavenSettingUpdate(w http.ResponseWriter, r *http.Request) {
	type SettingUpdate struct {
		Content string `json:"content" validate:"required"`
	}
	var su SettingUpdate
	if ok := httputil.ValidatorRequestStructAndErrorResponse(r, w, &su, nil); !ok {
		return
	}
	set := &handler.MavenSetting{
		Name:    chi.URLParam(r, "name"),
		Content: su.Content,
	}
	if err := handler.GetClusterHandler().MavenSettingUpdate(r.Context(), set); err != nil {
		err.Handle(r, w)
		return
	}
	httputil.ReturnSuccess(r, w, set)
}

// MavenSettingDelete maven setting file delete
func (c *ClusterController) MavenSettingDelete(w http.ResponseWriter, r *http.Request) {
	err := handler.GetClusterHandler().MavenSettingDelete(r.Context(), chi.URLParam(r, "name"))
	if err != nil {
		err.Handle(r, w)
		return
	}
	httputil.ReturnSuccess(r, w, nil)
}

// MavenSettingDetail maven setting file delete
func (c *ClusterController) MavenSettingDetail(w http.ResponseWriter, r *http.Request) {
	setting, err := handler.GetClusterHandler().MavenSettingDetail(r.Context(), chi.URLParam(r, "name"))
	if err != nil {
		err.Handle(r, w)
		return
	}
	httputil.ReturnSuccess(r, w, setting)
}

// BatchGetGateway batch get resource gateway
func (c *ClusterController) BatchGetGateway(w http.ResponseWriter, r *http.Request) {
	ns, err := handler.GetClusterHandler().BatchGetGateway(r.Context())
	if err != nil {
		logrus.Error(err)
		err.Handle(r, w)
		return
	}
	httputil.ReturnSuccess(r, w, ns)
}

// GetNamespace Get the unconnected namespaces under the current cluster
func (c *ClusterController) GetNamespace(w http.ResponseWriter, r *http.Request) {
	content := r.FormValue("content")
	format := r.FormValue("format")
	if format == "detail" {
		ns, err := handler.GetClusterHandler().GetNamespaceDetail(r.Context(), content)
		if err != nil {
			err.Handle(r, w)
			return
		}
		httputil.ReturnSuccess(r, w, ns)
		return
	}
	ns, err := handler.GetClusterHandler().GetNamespace(r.Context(), content)
	if err != nil {
		err.Handle(r, w)
		return
	}
	httputil.ReturnSuccess(r, w, ns)
}

// GetNamespaceResource Get all resources in the current namespace
func (c *ClusterController) GetNamespaceResource(w http.ResponseWriter, r *http.Request) {
	content := r.FormValue("content")
	namespace := r.FormValue("namespace")
	rs, err := handler.GetClusterHandler().GetNamespaceSource(r.Context(), content, namespace)
	if err != nil {
		err.Handle(r, w)
		return
	}
	httputil.ReturnSuccess(r, w, rs)
}

// ConvertResource Get the resources under the current namespace to the rainbond platform
func (c *ClusterController) ConvertResource(w http.ResponseWriter, r *http.Request) {
	content := r.FormValue("content")
	namespace := r.FormValue("namespace")
	rs, err := handler.GetClusterHandler().GetNamespaceSource(r.Context(), content, namespace)
	if err != nil {
		err.Handle(r, w)
		return
	}
	appsServices, err := handler.GetClusterHandler().ConvertResource(r.Context(), namespace, rs)
	if err != nil {
		err.Handle(r, w)
		return
	}
	httputil.ReturnSuccess(r, w, appsServices)
}

// ResourceImport Import the converted k8s resources into recognition
func (c *ClusterController) ResourceImport(w http.ResponseWriter, r *http.Request) {
	content := r.FormValue("content")
	namespace := r.FormValue("namespace")
	eid := r.FormValue("eid")
	rs, err := handler.GetClusterHandler().GetNamespaceSource(r.Context(), content, namespace)
	if err != nil {
		err.Handle(r, w)
		return
	}
	appsServices, err := handler.GetClusterHandler().ConvertResource(r.Context(), namespace, rs)
	if err != nil {
		err.Handle(r, w)
		return
	}
	rri, err := handler.GetClusterHandler().ResourceImport(namespace, appsServices, eid)
	if err != nil {
		err.Handle(r, w)
		return
	}
	httputil.ReturnSuccess(r, w, rri)
}

// GetResource -
func (c *ClusterController) GetResource(w http.ResponseWriter, r *http.Request) {
	var hr model.HandleResource
	if ok := httputil.ValidatorRequestStructAndErrorResponse(r, w, &hr, nil); !ok {
		return
	}
	rri, err := handler.GetClusterHandler().GetAppK8SResource(r.Context(), hr.Namespace, hr.AppID, hr.Name, hr.ResourceYaml, hr.Kind)
	if err != nil {
		err.Handle(r, w)
		return
	}
	httputil.ReturnSuccess(r, w, rri)
}

// AddResource -
func (c *ClusterController) AddResource(w http.ResponseWriter, r *http.Request) {
	var hr model.AddHandleResource
	if ok := httputil.ValidatorRequestStructAndErrorResponse(r, w, &hr, nil); !ok {
		return
	}
	rri, err := handler.GetClusterHandler().AddAppK8SResource(r.Context(), hr.Namespace, hr.AppID, hr.ResourceYaml)
	if err != nil {
		err.Handle(r, w)
		return
	}
	httputil.ReturnSuccess(r, w, rri)
}

// UpdateResource -
func (c *ClusterController) UpdateResource(w http.ResponseWriter, r *http.Request) {
	var hr model.HandleResource
	if ok := httputil.ValidatorRequestStructAndErrorResponse(r, w, &hr, nil); !ok {
		return
	}
	rri, err := handler.GetClusterHandler().UpdateAppK8SResource(r.Context(), hr.Namespace, hr.AppID, hr.Name, hr.ResourceYaml, hr.Kind)
	if err != nil {
		err.Handle(r, w)
		return
	}
	httputil.ReturnSuccess(r, w, rri)
}

// DeleteResource -
func (c *ClusterController) DeleteResource(w http.ResponseWriter, r *http.Request) {
	var hr model.HandleResource
	if ok := httputil.ValidatorRequestStructAndErrorResponse(r, w, &hr, nil); !ok {
		return
	}
	result, err := handler.GetClusterHandler().DeleteK8SResources(r.Context(), &model.K8sResourceDeletionRequest{
		AppID:        hr.AppID,
		CascadeCRD:   hr.CascadeCRD,
		K8sResources: []model.HandleResource{hr},
	})
	if err != nil {
		err.Handle(r, w)
		return
	}
	httputil.ReturnSuccess(r, w, result)
}

// PreviewDeleteResources returns the cluster-wide effect of deleting application resources.
func (c *ClusterController) PreviewDeleteResources(w http.ResponseWriter, r *http.Request) {
	var req model.K8sResourceDeletionRequest
	if ok := httputil.ValidatorRequestStructAndErrorResponse(r, w, &req, nil); !ok {
		return
	}
	impact, err := handler.GetClusterHandler().PreviewK8SResourceDeletion(r.Context(), &req)
	if err != nil {
		err.Handle(r, w)
		return
	}
	httputil.ReturnSuccess(r, w, impact)
}

// BatchDeleteResource -
func (c *ClusterController) BatchDeleteResource(w http.ResponseWriter, r *http.Request) {
	var req model.K8sResourceDeletionRequest
	if ok := httputil.ValidatorRequestStructAndErrorResponse(r, w, &req, nil); !ok {
		return
	}
	result, err := handler.GetClusterHandler().DeleteK8SResources(r.Context(), &req)
	if err != nil {
		err.Handle(r, w)
		return
	}
	httputil.ReturnSuccess(r, w, result)
}

// ReconcileResources removes metadata for resources confirmed absent from Kubernetes.
func (c *ClusterController) ReconcileResources(w http.ResponseWriter, r *http.Request) {
	var req model.K8sResourceReconcileRequest
	if ok := httputil.ValidatorRequestStructAndErrorResponse(r, w, &req, nil); !ok {
		return
	}
	result, err := handler.GetClusterHandler().ReconcileK8SResources(r.Context(), &req)
	if err != nil {
		err.Handle(r, w)
		return
	}
	httputil.ReturnSuccess(r, w, result)
}

// SyncResource -
func (c *ClusterController) SyncResource(w http.ResponseWriter, r *http.Request) {
	var req model.SyncResources
	if ok := httputil.ValidatorRequestStructAndErrorResponse(r, w, &req, nil); !ok {
		return
	}
	resources, err := handler.GetClusterHandler().SyncAppK8SResources(r.Context(), &req)
	if err != nil {
		err.Handle(r, w)
		return
	}
	httputil.ReturnSuccess(r, w, resources)
}

// YamlResourceName -
func (c *ClusterController) YamlResourceName(w http.ResponseWriter, r *http.Request) {
	var yr model.YamlResource
	if ok := httputil.ValidatorRequestStructAndErrorResponse(r, w, &yr, nil); !ok {
		return
	}
	h, err := handler.GetClusterHandler().AppYamlResourceName(yr)
	if err != nil {
		err.Handle(r, w)
		return
	}
	httputil.ReturnSuccess(r, w, h)
}

// YamlResourceDetailed -
func (c *ClusterController) YamlResourceDetailed(w http.ResponseWriter, r *http.Request) {
	var yr model.YamlResource
	if ok := httputil.ValidatorRequestStructAndErrorResponse(r, w, &yr, nil); !ok {
		return
	}
	h, err := handler.GetClusterHandler().AppYamlResourceDetailed(yr, false)
	if err != nil {
		err.Handle(r, w)
		return
	}
	httputil.ReturnSuccess(r, w, h)
}

// YamlResourceImport -
func (c *ClusterController) YamlResourceImport(w http.ResponseWriter, r *http.Request) {
	var yr model.YamlResource
	if ok := httputil.ValidatorRequestStructAndErrorResponse(r, w, &yr, nil); !ok {
		return
	}
	ar, err := handler.GetClusterHandler().AppYamlResourceDetailed(yr, true)
	if err != nil {
		err.Handle(r, w)
		return
	}
	ac, err := handler.GetClusterHandler().AppYamlResourceImport(yr.Namespace, yr.TenantID, yr.AppID, ar)
	if err != nil {
		err.Handle(r, w)
		return
	}
	httputil.ReturnSuccess(r, w, ac)
}

// CreateShellPod -
func (c *ClusterController) CreateShellPod(w http.ResponseWriter, r *http.Request) {
	var sp model.ShellPod
	if ok := httputil.ValidatorRequestStructAndErrorResponse(r, w, &sp, nil); !ok {
		return
	}
	pod, err := handler.GetClusterHandler().CreateShellPod(sp.RegionName)
	if err != nil {
		logrus.Error("create shell pod error:", err)
		return
	}
	httputil.ReturnSuccess(r, w, pod)
}

// DeleteShellPod -
func (c *ClusterController) DeleteShellPod(w http.ResponseWriter, r *http.Request) {
	var sp model.ShellPod
	if ok := httputil.ValidatorRequestStructAndErrorResponse(r, w, &sp, nil); !ok {
		return
	}
	err := handler.GetClusterHandler().DeleteShellPod(sp.PodName)
	if err != nil {
		logrus.Error("delete shell pod error:", err)
		return
	}
	httputil.ReturnSuccess(r, w, "")
}

// RbdLog -
func (c *ClusterController) RbdLog(w http.ResponseWriter, r *http.Request) {
	podName := r.URL.Query().Get("pod_name")
	follow, _ := strconv.ParseBool(r.URL.Query().Get("follow"))
	err := handler.GetClusterHandler().RbdLog(w, r, podName, follow)

	if err != nil {
		httputil.ReturnBcodeError(r, w, err)
		return
	}
	return
}

// GetRbdPods -
func (c *ClusterController) GetRbdPods(w http.ResponseWriter, r *http.Request) {
	res, err := handler.GetClusterHandler().GetRbdPods()
	if err != nil {
		httputil.ReturnBcodeError(r, w, err)
		return
	}
	httputil.ReturnSuccess(r, w, res)
}

// ListRainbondComponents -
func (c *ClusterController) ListRainbondComponents(w http.ResponseWriter, r *http.Request) {
	components, err := handler.GetClusterHandler().ListRainbondComponents(r.Context())
	if err != nil {
		logrus.Errorf("get rainbond components error: %v", err)
		httputil.ReturnError(r, w, 500, err.Error())
		return
	}
	httputil.ReturnSuccess(r, w, components)
}

// Upgrade changes the requested component images. Accepted does not mean rolled out.
func (c *ClusterController) Upgrade(w http.ResponseWriter, r *http.Request) {
	var targets map[string]string
	decoder := json.NewDecoder(http.MaxBytesReader(w, r.Body, 64*1024))
	if err := decoder.Decode(&targets); err != nil {
		httputil.ReturnError(r, w, http.StatusBadRequest, "invalid upgrade targets")
		return
	}
	var extra interface{}
	if err := decoder.Decode(&extra); err != io.EOF || validateUpgradeTargets(targets) != nil {
		httputil.ReturnError(r, w, http.StatusBadRequest, "invalid upgrade targets")
		return
	}
	cli := c.upgradeClient
	if cli == nil {
		cli = k8s.Default().K8sClient
	}
	namespace := utils.GetenvDefault("RBD_NAMESPACE", constants.Namespace)
	if configuration := configs.Default(); configuration != nil && configuration.PublicConfig != nil && configuration.PublicConfig.RbdNamespace != "" {
		namespace = configuration.PublicConfig.RbdNamespace
	}
	names := make([]string, 0, len(targets))
	for name := range targets {
		names = append(names, name)
	}
	sort.Strings(names)
	result := model.UpgradeResult{Success: true, Components: make([]model.UpgradeComponentResult, 0, len(names))}
	legacyErrors := make([]string, 0)
	preflight := c.upgradePreflight
	if preflight == nil {
		preflight = upgradepreflight.CheckUpgradePreflight
	}
	// Inspect the current installation once before any requested image is changed.
	if err := preflight(r.Context(), cli, namespace); err != nil {
		message := "Upgrade preflight failed; verify the platform registry coordination configuration before retrying"
		var coordinationError *upgradepreflight.RegistryCoordinationError
		if errors.As(err, &coordinationError) {
			message = coordinationError.Message
			result.PreflightCode = coordinationError.Code
		}
		result.Success = false
		for _, name := range names {
			result.Components = append(result.Components, model.UpgradeComponentResult{Name: name, TargetImage: targets[name], Status: "Failed", Message: message})
			legacyErrors = append(legacyErrors, fmt.Sprintf("%s: %s", name, message))
		}
		httputil.Return(r, w, http.StatusConflict, httputil.ResponseBody{Bean: result, List: legacyErrors})
		return
	}

	// The broker holds queued work in memory. A paused consumer or a legacy zero
	// metric cannot prove that replacing it is safe. Never roll MQ from this API.
	var retainedMQ *v1alpha1.RbdComponent
	if image, requested := targets[handler.ComponentRBDMQ]; requested {
		var current v1alpha1.RbdComponent
		if err := cli.Get(r.Context(), types.NamespacedName{Namespace: namespace, Name: handler.ComponentRBDMQ}, &current); err != nil {
			refuseUpgradeTargets(w, r, names, targets, http.StatusBadGateway, "MQ_INSPECTION_FAILED", "Cannot inspect the current MQ image; no component images were changed")
			return
		}
		if !sameUpgradeImageReference(current.Spec.Image, image) {
			refuseUpgradeTargets(w, r, names, targets, http.StatusConflict, "MQ_REPLACEMENT_REQUIRES_MAINTENANCE", "Online replacement of in-memory MQ is blocked. Keep the current rbd-mq image while upgrading other components; MQ replacement requires a separate reviewed maintenance procedure with independently verified drain evidence. Consumer pause and the 6.12 queue metric cannot prove safety")
			return
		}
		retainedMQ = &current
	}
	// When supervised mode is active (default whenever the cluster Kubernetes Clientset is available,
	// or explicitly requested via ?supervised=true), launch the independent watchdog Job so candidate
	// verification, cutover patching, real HTTP/login observation, and automatic rollback execute
	// independently of Console, rbd-api, and the user's browser.
	cs := c.upgradeClientset
	if cs == nil && k8s.Default() != nil && k8s.Default().Clientset != nil {
		cs = k8s.Default().Clientset
	}
	supervisedParam := strings.ToLower(strings.TrimSpace(r.URL.Query().Get("supervised")))
	useSupervisor := supervisedParam == "true" ||
		(supervisedParam != "false" && strings.ToLower(strings.TrimSpace(os.Getenv("RBD_UPGRADE_SUPERVISOR_ENABLED"))) != "false" &&
			(c.upgradeSupervisorLauncher != nil || cs != nil))

	if useSupervisor {
		previousImages := make(map[string]string, len(names))
		var watchdogImage string
		for _, name := range names {
			if name == handler.ComponentRBDMQ && retainedMQ != nil {
				previousImages[name] = retainedMQ.Spec.Image
				continue
			}
			var comp v1alpha1.RbdComponent
			if err := cli.Get(r.Context(), types.NamespacedName{Namespace: namespace, Name: name}, &comp); err != nil {
				refuseUpgradeTargets(w, r, names, targets, http.StatusBadGateway, "COMPONENT_INSPECTION_FAILED", fmt.Sprintf("Cannot inspect component %s before launching upgrade supervisor: %v", name, err))
				return
			}
			previousImages[name] = comp.Spec.Image
			if name == handler.ComponentRBDAPI {
				watchdogImage = comp.Spec.Image
			}
		}
		if watchdogImage == "" {
			var apiComp v1alpha1.RbdComponent
			if err := cli.Get(r.Context(), types.NamespacedName{Namespace: namespace, Name: handler.ComponentRBDAPI}, &apiComp); err == nil {
				watchdogImage = apiComp.Spec.Image
			}
		}
		if watchdogImage == "" {
			watchdogImage = targets[handler.ComponentRBDAPI]
		}
		launcher := c.upgradeSupervisorLauncher
		if launcher == nil {
			launcher = upgradesupervisor.LaunchWatchdogJob
		}
		var probeAuth *upgradesupervisor.ProbeAuthMaterial
		if tok := strings.TrimSpace(r.Header.Get("X-Upgrade-Probe-Token")); tok != "" {
			probeAuth = &upgradesupervisor.ProbeAuthMaterial{ProbeJWT: tok}
		}
		upgradeID := upgradesupervisor.NewUpgradeID()
		launched, err := launcher(r.Context(), cli, cs, namespace, upgradesupervisor.WatchdogLaunchRequest{
			TargetSpec: upgradesupervisor.UpgradeTargetSpec{
				UpgradeID:      upgradeID,
				Namespace:      namespace,
				Targets:        targets,
				PreviousImages: previousImages,
			},
			WatchdogImage:      watchdogImage,
			ServiceAccountName: utils.GetenvDefault("SERVICE_ACCOUNT_NAME", "rainbond-operator"),
			ConsoleBase:        strings.TrimSpace(os.Getenv("UPGRADE_VERIFY_CONSOLE_BASE")),
			CoreAPIHealth:      strings.TrimSpace(os.Getenv("UPGRADE_VERIFY_CORE_API")),
			ProbeAuth:          probeAuth,
			RequireCandidate:   strings.ToLower(strings.TrimSpace(os.Getenv("RBD_UPGRADE_REQUIRE_CANDIDATE"))) != "false",
		})
		if err != nil {
			refuseUpgradeTargets(w, r, names, targets, http.StatusBadGateway, "SUPERVISOR_LAUNCH_FAILED", fmt.Sprintf("Failed to start independent upgrade watchdog; live components were not modified: %v", err))
			return
		}
		result.UpgradeID = launched.UpgradeID
		result.WatchdogStatus = "launched"
		result.WatchdogJob = launched.JobName
		for _, name := range names {
			result.Components = append(result.Components, model.UpgradeComponentResult{
				Name:          name,
				TargetImage:   targets[name],
				PreviousImage: previousImages[name],
				Status:        "Accepted",
				Message:       fmt.Sprintf("Supervised by independent watchdog job %s", launched.JobName),
			})
		}
		httputil.Return(r, w, http.StatusOK, httputil.ResponseBody{Bean: result, List: legacyErrors})
		return
	}

	for _, name := range names {
		target := model.UpgradeComponentResult{Name: name, TargetImage: targets[name], Status: "Accepted"}

		if name == handler.ComponentRBDMQ && retainedMQ != nil {
			// Preserve the exact stored spelling: even a normalized alias rewrite can
			// trigger a Pod restart and discard volatile queued messages.
			target.PreviousImage = retainedMQ.Spec.Image
			target.Generation = retainedMQ.Generation
			result.Components = append(result.Components, target)
			continue
		}
		var component v1alpha1.RbdComponent
		err := cli.Get(r.Context(), types.NamespacedName{Namespace: namespace, Name: name}, &component)
		if err == nil {
			original := component.DeepCopy()
			target.PreviousImage = original.Spec.Image
			component.Spec.Image = targets[name]
			// Merge patch preserves fields absent from the vendored CRD type.
			err = cli.Patch(r.Context(), &component, k8sclient.MergeFrom(original))
			target.Generation = component.Generation
		}
		if err != nil {
			result.Success = false
			target.Status = "Failed"
			target.Message = err.Error()
			legacyErrors = append(legacyErrors, fmt.Sprintf("%s: %s", name, target.Message))
		}
		result.Components = append(result.Components, target)
	}
	code := http.StatusOK
	if !result.Success {
		code = http.StatusBadGateway
	}
	httputil.Return(r, w, code, httputil.ResponseBody{Bean: result, List: legacyErrors})
}

func refuseUpgradeTargets(w http.ResponseWriter, r *http.Request, names []string, targets map[string]string, status int, code, message string) {
	result := model.UpgradeResult{Success: false, PreflightCode: code, Components: make([]model.UpgradeComponentResult, 0, len(names))}
	failures := make([]string, 0, len(names))
	for _, name := range names {
		result.Components = append(result.Components, model.UpgradeComponentResult{Name: name, TargetImage: targets[name], Status: "Failed", Message: message})
		failures = append(failures, fmt.Sprintf("%s: %s", name, message))
	}
	httputil.Return(r, w, status, httputil.ResponseBody{Bean: result, List: failures})
}

func sameUpgradeImageReference(current, target string) bool {
	a, err := reference.ParseNormalizedNamed(current)
	if err != nil {
		return false
	}
	b, err := reference.ParseNormalizedNamed(target)
	if err != nil {
		return false
	}
	if digest, ok := a.(reference.Digested); ok {
		other, ok := b.(reference.Digested)
		return ok && reference.TrimNamed(a).String() == reference.TrimNamed(b).String() && digest.Digest() == other.Digest()
	}
	return reference.TagNameOnly(a).String() == reference.TagNameOnly(b).String()
}

func validateUpgradeTargets(targets map[string]string) error {
	if len(targets) == 0 || len(targets) > 32 {
		return fmt.Errorf("expected component image map")
	}
	for name, image := range targets {
		if len(validation.IsDNS1123Label(name)) != 0 || strings.TrimSpace(image) != image || image == "" || len(image) > 2048 {
			return fmt.Errorf("invalid component target")
		}
		if _, err := reference.ParseNormalizedNamed(image); err != nil {
			return fmt.Errorf("invalid image reference")
		}
	}
	return nil
}

// ListUpgradeStatus preserves the legacy route and accepts the original image map
// so failed patches or a newer, unrelated rollout cannot satisfy this request.
func (c *ClusterController) ListUpgradeStatus(w http.ResponseWriter, r *http.Request) {
	query, err := url.ParseQuery(r.URL.RawQuery)
	if err != nil {
		httputil.ReturnError(r, w, http.StatusBadRequest, "invalid upgrade status query")
		return
	}
	planningRequested := false
	if values, ok := query["planning"]; ok {
		if len(values) != 1 || (values[0] != "true" && values[0] != "false") {
			httputil.ReturnError(r, w, http.StatusBadRequest, "invalid upgrade planning flag")
			return
		}
		planningRequested = values[0] == "true"
	}
	var targets map[string]string
	if values, ok := query["targets"]; ok {
		if len(values) != 1 || len(values[0]) > 64*1024 || json.Unmarshal([]byte(values[0]), &targets) != nil || validateUpgradeTargets(targets) != nil {
			httputil.ReturnError(r, w, http.StatusBadRequest, "invalid upgrade targets")
			return
		}
	}
	cluster := c.upgradeStatusHandler
	if cluster == nil {
		cluster = handler.GetClusterHandler()
	}
	var planning *model.UpgradeTargetPlanning
	if planningRequested {
		var err error
		planning, err = cluster.GetUpgradeTargetPlanning(r.Context(), targets)
		if err != nil || planning == nil {
			httputil.ReturnError(r, w, http.StatusBadGateway, "unable to observe upgrade target planning")
			return
		}
	}
	status, err := cluster.ListUpgradeStatus(targets)
	if err != nil {
		if planningRequested {
			httputil.ReturnError(r, w, http.StatusBadGateway, "unable to observe upgrade status")
		} else {
			httputil.ReturnBcodeError(r, w, err)
		}
		return
	}
	if planningRequested {
		var preflightReport *model.UpgradePreflightReport
		cli := c.upgradeClient
		if cli == nil && k8s.Default() != nil {
			cli = k8s.Default().K8sClient
		}
		if cli != nil || c.readOnlyPreflight != nil {
			preflightFn := c.readOnlyPreflight
			if preflightFn == nil {
				preflightFn = func(ctx context.Context, client k8sclient.Client, ns string, reqTargets map[string]string) *upgradepreflight.PreflightReport {
					return upgradepreflight.EvaluateReadOnlyPreflight(ctx, client, ns, reqTargets, defaultCoreDBPreflightCheck)
				}
			}
			if report := preflightFn(r.Context(), cli, planning.Namespace, targets); report != nil {
				preflightReport = toModelPreflightReport(report)
			}
		}
		var supervisorState *upgradesupervisor.SupervisorState
		if cli != nil {
			if st, stErr := upgradesupervisor.ReadSupervisorState(r.Context(), cli, planning.Namespace); stErr == nil && st != nil {
				supervisorState = st
				// During pre-cutover CandidateVerifying, live RbdComponents intentionally still run
				// the old image! Do NOT let old !desiredMatches checks falsely report Failed!
				if st.Phase == upgradesupervisor.PhaseCandidateVerifying {
					for i := range status {
						if status[i].Status == "Failed" && strings.Contains(status[i].Message, "does not match") {
							status[i].Status = "Upgrading"
							status[i].Message = "候选版本隔离验证中，旧版本保持正常运行"
						}
					}
				}
			}
		}
		httputil.Return(r, w, http.StatusOK, httputil.ResponseBody{
			List: status,
			Bean: model.UpgradeStatusPlanningBean{
				TargetPlanning:  planning,
				Preflight:       preflightReport,
				SupervisorState: supervisorState,
			},
		})
		return
	}
	httputil.ReturnSuccess(r, w, status)
}

// GetUpgradeSupervisorState returns the latest cluster-side upgrade watchdog state
// persisted in the namespace ConfigMap so Console and UI can observe candidate
// verification, rollout watching, and automatic rollback even across restarts.
func (c *ClusterController) GetUpgradeSupervisorState(w http.ResponseWriter, r *http.Request) {
	cli := c.upgradeClient
	if cli == nil && k8s.Default() != nil {
		cli = k8s.Default().K8sClient
	}
	namespace := utils.GetenvDefault("RBD_NAMESPACE", constants.Namespace)
	if configuration := configs.Default(); configuration != nil && configuration.PublicConfig != nil && configuration.PublicConfig.RbdNamespace != "" {
		namespace = configuration.PublicConfig.RbdNamespace
	}
	if cli == nil {
		httputil.ReturnError(r, w, http.StatusServiceUnavailable, "kubernetes client unavailable")
		return
	}
	state, err := upgradesupervisor.ReadSupervisorState(r.Context(), cli, namespace)
	if err != nil {
		httputil.ReturnError(r, w, http.StatusBadGateway, err.Error())
		return
	}
	httputil.ReturnSuccess(r, w, state)
}

func defaultCoreDBPreflightCheck(ctx context.Context) upgradepreflight.PreflightCheckResult {
	mgr := db.GetManager()
	if mgr == nil || mgr.DB() == nil {
		return upgradepreflight.PreflightCheckResult{
			Name:    "database_writable",
			Status:  upgradepreflight.PreflightStatusUnknown,
			Code:    "DB_UNCHECKED",
			Message: "Core database manager is not initialized in this process.",
		}
	}
	if sqlDB := mgr.DB().DB(); sqlDB != nil {
		if err := sqlDB.PingContext(ctx); err != nil {
			return upgradepreflight.PreflightCheckResult{
				Name:    "database_writable",
				Status:  upgradepreflight.PreflightStatusFail,
				Code:    "DATABASE_UNHEALTHY",
				Message: fmt.Sprintf("Core database ping failed: %v", err),
			}
		}
	}
	if mgr.DB().Dialect().GetName() == "sqlite3" {
		sqlitePath := os.Getenv("SQLITE_DB_PATH")
		if sqlitePath == "" {
			sqlitePath = "/db/region.sqlite3"
		}
		return upgradepreflight.CheckSQLiteStorageHealth(sqlitePath, 0)
	}
	if sqlDB := mgr.DB().DB(); sqlDB != nil {
		var readOnly int
		if err := sqlDB.QueryRowContext(ctx, "SELECT @@read_only").Scan(&readOnly); err != nil {
			return upgradepreflight.PreflightCheckResult{
				Name:    "database_writable",
				Status:  upgradepreflight.PreflightStatusUnknown,
				Code:    "MYSQL_WRITABILITY_UNCHECKED",
				Message: fmt.Sprintf("Database ping passed, but @@read_only could not be queried: %v", err),
			}
		}
		if readOnly != 0 {
			return upgradepreflight.PreflightCheckResult{
				Name:    "database_writable",
				Status:  upgradepreflight.PreflightStatusFail,
				Code:    "DATABASE_READ_ONLY",
				Message: "Core MySQL database is in read_only mode; enable writes before upgrading.",
			}
		}
		var superReadOnly int
		if err := sqlDB.QueryRowContext(ctx, "SELECT @@super_read_only").Scan(&superReadOnly); err == nil && superReadOnly != 0 {
			return upgradepreflight.PreflightCheckResult{
				Name:    "database_writable",
				Status:  upgradepreflight.PreflightStatusFail,
				Code:    "DATABASE_READ_ONLY",
				Message: "Core MySQL database is in super_read_only mode; enable writes before upgrading.",
			}
		}
	}
	return upgradepreflight.PreflightCheckResult{
		Name:    "database_writable",
		Status:  upgradepreflight.PreflightStatusPass,
		Message: "Core database connection is healthy and writable (read_only=0).",
	}
}

func toModelPreflightReport(report *upgradepreflight.PreflightReport) *model.UpgradePreflightReport {
	if report == nil {
		return nil
	}
	checks := make([]model.UpgradePreflightCheck, 0, len(report.Checks))
	for _, item := range report.Checks {
		checks = append(checks, model.UpgradePreflightCheck{
			Name:    item.Name,
			Status:  item.Status,
			Code:    item.Code,
			Message: item.Message,
		})
	}
	return &model.UpgradePreflightReport{
		Ready:   report.Ready,
		Status:  report.Status,
		Code:    report.Code,
		Message: report.Message,
		Checks:  checks,
	}
}

// ListPlugins -
func (c *ClusterController) ListPlugins(w http.ResponseWriter, r *http.Request) {
	official, _ := strconv.ParseBool(r.URL.Query().Get("official"))
	res, err := handler.GetClusterHandler().ListPlugins(r.Context(), official)
	if err != nil {
		httputil.ReturnBcodeError(r, w, err)
		return
	}
	httputil.ReturnSuccess(r, w, res)
}

// PluginExists is a lightweight probe that reports whether an official plugin
// with the given name exists in the cluster. It avoids the heavy enrichment in
// ListPlugins so callers that only need existence (e.g. edition detection) stay
// fast even when the worker/status service is slow.
func (c *ClusterController) PluginExists(w http.ResponseWriter, r *http.Request) {
	name := r.URL.Query().Get("name")
	exist, err := handler.GetClusterHandler().PluginExists(name)
	if err != nil {
		httputil.ReturnBcodeError(r, w, err)
		return
	}
	httputil.ReturnSuccess(r, w, map[string]bool{"exist": exist})
}

// CreateRBDPlugin creates an RBDPlugin CR
func (c *ClusterController) CreateRBDPlugin(w http.ResponseWriter, r *http.Request) {
	var req model.CreateRBDPluginReq
	if ok := httputil.ValidatorRequestStructAndErrorResponse(r, w, &req, nil); !ok {
		return
	}
	if err := handler.GetClusterHandler().CreatePlugin(&req); err != nil {
		httputil.ReturnBcodeError(r, w, err)
		return
	}
	httputil.ReturnSuccess(r, w, nil)
}

// ListAbilities -
func (c *ClusterController) ListAbilities(w http.ResponseWriter, r *http.Request) {
	res, err := handler.GetClusterHandler().ListAbilities()
	if err != nil {
		httputil.ReturnError(r, w, 400, err.Error())
		return
	}
	var abilities []model.AbilityResp
	for _, ability := range res {
		abilities = append(abilities, model.AbilityResp{
			Name:       ability.GetName(),
			Kind:       ability.GetKind(),
			APIVersion: ability.GetAPIVersion(),
			AbilityID:  handler.GetClusterHandler().GenerateAbilityID(&ability),
		})
	}
	httputil.ReturnSuccess(r, w, abilities)
}

// GetAbility -
func (c *ClusterController) GetAbility(w http.ResponseWriter, r *http.Request) {
	abilityID := chi.URLParam(r, "ability_id")
	res, err := handler.GetClusterHandler().GetAbility(abilityID)
	if err != nil {
		httputil.ReturnError(r, w, 400, err.Error())
		return
	}
	httputil.ReturnSuccess(r, w, res)
}

// UpdateAbility -
func (c *ClusterController) UpdateAbility(w http.ResponseWriter, r *http.Request) {
	abilityID := chi.URLParam(r, "ability_id")
	var req model.UpdateAbilityReq
	if ok := httputil.ValidatorRequestStructAndErrorResponse(r, w, &req, nil); !ok {
		return
	}
	if err := handler.GetClusterHandler().UpdateAbility(abilityID, req.Object); err != nil {
		httputil.ReturnError(r, w, 400, err.Error())
		return
	}
	httputil.ReturnSuccess(r, w, nil)
}

// GetLangVersion Get the unconnected namespaces under the current cluster
func (c *ClusterController) GetLangVersion(w http.ResponseWriter, r *http.Request) {
	// language：查询的语言
	// show：版本信息
	language := r.URL.Query().Get("language")
	show := r.URL.Query().Get("show")
	buildStrategy := normalizeLongVersionBuildStrategy(r.URL.Query().Get("build_strategy"))
	if buildStrategy == dbmodel.LongVersionBuildStrategyCNB {
		selection, err := cnbruntime.CurrentSelection()
		if err != nil {
			httputil.ReturnError(r, w, 503, "build environment is not ready: "+err.Error())
			return
		}
		response := selectionLangVersionResponses(selection, language, show, r.URL.Query().Get("architecture"))
		httputil.ReturnSuccess(r, w, response)
		return
	}
	// 获取版本列表
	versions, err := db.GetManager().LongVersionDao().ListVersionByLanguageAndStrategy(language, show, buildStrategy)
	if err != nil {
		httputil.ReturnBcodeError(r, w, fmt.Errorf("update lang version failure: %v", err))
		return
	}
	response := languageVersionResponsesForSnapshot(versions, nil, nil)
	httputil.ReturnSuccess(r, w, response)
}

// languageVersionResponse adds runtime inventory only to the response; the
// embedded database model and its existing JSON field names remain unchanged.
type languageVersionResponse struct {
	*dbmodel.EnterpriseLanguageVersion
	IsAvailable            *bool                `json:"is_available,omitempty"`
	SupportedArchitectures *[]string            `json:"supported_architectures,omitempty"`
	CNBRuntime             *cnbruntime.Language `json:"cnb_runtime,omitempty"`
}

func languageVersionResponses(versions []*dbmodel.EnterpriseLanguageVersion) []*languageVersionResponse {
	snapshot, err := cnbruntime.CurrentSnapshot()
	return languageVersionResponsesForSnapshot(versions, snapshot, err)
}

func languageVersionResponsesForSnapshot(versions []*dbmodel.EnterpriseLanguageVersion, snapshot *cnbruntime.Snapshot, loadErr error) []*languageVersionResponse {
	catalog := cnbruntime.CompiledCatalog()
	if snapshot != nil {
		catalog = snapshot.Catalog()
	}
	if loadErr != nil {
		catalog = map[string]cnbruntime.Language{}
	}
	if versions == nil {
		return nil
	}
	result := make([]*languageVersionResponse, len(versions))
	for i, version := range versions {
		if version == nil {
			continue
		}
		entry := &languageVersionResponse{EnterpriseLanguageVersion: version}
		if strings.EqualFold(strings.TrimSpace(version.BuildStrategy), dbmodel.LongVersionBuildStrategyCNB) {
			available := false
			for _, runtime := range catalog[cnbLanguageKey(version.Lang)].Versions {
				if runtime.Version == version.Version {
					available = true
					break
				}
			}
			entry.IsAvailable = &available
			architectures := append([]string{}, catalog[cnbLanguageKey(version.Lang)].SupportedArchitectures...)
			entry.SupportedArchitectures = &architectures
		}
		result[i] = entry
	}
	return result
}

func cnbArchitecturesForLanguage(language string) []string {
	return cnbruntime.CatalogArchitectures(cnbLanguageKey(language))
}

func cnbLanguageKey(language string) string {
	for _, part := range strings.Split(strings.ToLower(language), ",") {
		var key string
		switch strings.TrimSpace(part) {
		case "nodejs", "node", "node.js", "static":
			key = "nodejs"
		case "java", "openjdk", "java-maven", "java-war", "java-jar", "gradle", "java-gradle", "javagradle":
			key = "java"
		case "go", "golang":
			key = "golang"
		case "python":
			key = "python"
		case "dotnet", "netcore", ".net", ".netcore":
			key = "dotnet"
		case "php":
			key = "php"
		}
		if key != "" {
			return key
		}
	}
	return ""
}

const errCNBLangVersionReadOnly = "CNB language versions are managed automatically by the build environment and are read-only"

func isExplicitCNBBuildStrategy(buildStrategy *string) bool {
	return buildStrategy != nil && strings.EqualFold(strings.TrimSpace(*buildStrategy), dbmodel.LongVersionBuildStrategyCNB)
}

// UpdateLangVersion -
func (c *ClusterController) UpdateLangVersion(w http.ResponseWriter, r *http.Request) {
	var lang model.UpdateLangVersion
	if ok := httputil.ValidatorRequestStructAndErrorResponse(r, w, &lang, nil); !ok {
		httputil.ReturnError(r, w, 400, "failed to parse parameters")
		return
	}
	if isExplicitCNBBuildStrategy(lang.BuildStrategy) {
		httputil.ReturnError(r, w, 400, errCNBLangVersionReadOnly)
		return
	}
	existing, err := getExistingLongVersion(&lang)
	if err != nil {
		httputil.ReturnError(r, w, 400, fmt.Sprintf("get lang version failure: %v", err))
		return
	}
	updatedVersion := buildLangVersionForUpdate(existing, &lang)
	if strings.EqualFold(strings.TrimSpace(updatedVersion.BuildStrategy), dbmodel.LongVersionBuildStrategyCNB) {
		httputil.ReturnError(r, w, 400, errCNBLangVersionReadOnly)
		return
	}
	// 更新默认语言版本
	result, err := db.GetManager().LongVersionDao().DefaultLangVersion(updatedVersion.Lang, updatedVersion.Version, updatedVersion.BuildStrategy, updatedVersion.Show, updatedVersion.FirstChoice, &updatedVersion.IsAllowed)
	if err != nil {
		httputil.ReturnError(r, w, 400, fmt.Sprintf("update lang version failure: %v", err))
		return
	}
	httputil.ReturnSuccess(r, w, result)
}

// CreateLangVersion -
func (c *ClusterController) CreateLangVersion(w http.ResponseWriter, r *http.Request) {
	var lang model.UpdateLangVersion
	if ok := httputil.ValidatorRequestStructAndErrorResponse(r, w, &lang, nil); !ok {
		httputil.ReturnError(r, w, 400, "failed to parse parameters")
		return
	}
	if isExplicitCNBBuildStrategy(lang.BuildStrategy) {
		httputil.ReturnError(r, w, 400, errCNBLangVersionReadOnly)
		return
	}
	newVersion := buildLangVersionForCreate(&lang)
	// 根据语言标识和版本号，获取语言版本信息。
	existing, err := db.GetManager().LongVersionDao().GetVersionByLanguageAndVersionAndStrategy(newVersion.Lang, newVersion.Version, newVersion.BuildStrategy)
	if err != nil && err != gorm.ErrRecordNotFound {
		httputil.ReturnError(r, w, 400, fmt.Sprintf("get lang version failure: %v", err))
		return
	}
	if err == gorm.ErrRecordNotFound {
		// 创建新的语言版本记录。
		created, err := db.GetManager().LongVersionDao().CreateLangVersion(newVersion.Lang, newVersion.Version, newVersion.EventID, newVersion.FileName, newVersion.BuildStrategy, newVersion.Show, newVersion.IsAllowed)
		if err != nil {
			httputil.ReturnError(r, w, 400, fmt.Sprintf("create lang version failure: %v", err))
			return
		}
		if created.EventID != "" {
			sourceDir := path.Join(LSUploadPath, created.EventID)
			destinationDir := path.Join(BaseUploadPath, created.EventID)
			err = copyDirectory(sourceDir, destinationDir)
			if err != nil {
				httputil.ReturnError(r, w, 400, fmt.Sprintf("rename lang version failure: %v", err))
				return
			}
		}
		httputil.ReturnSuccess(r, w, created)
		return
	}
	_ = existing
	httputil.ReturnSuccess(r, w, "exist")
	return
}

// DeleteLangVersion -
func (c *ClusterController) DeleteLangVersion(w http.ResponseWriter, r *http.Request) {
	var lang model.UpdateLangVersion
	if ok := httputil.ValidatorRequestStructAndErrorResponse(r, w, &lang, nil); !ok {
		httputil.ReturnError(r, w, 400, "failed to parse parameters")
		return
	}
	if isExplicitCNBBuildStrategy(lang.BuildStrategy) {
		httputil.ReturnError(r, w, 400, errCNBLangVersionReadOnly)
		return
	}
	// 根据语言标识和版本号，删除该语言版本
	eventID, err := db.GetManager().LongVersionDao().DeleteLangVersion(lang.Lang, lang.Version, normalizeLongVersionBuildStrategyPtr(lang.BuildStrategy))
	if err != nil {
		httputil.ReturnError(r, w, 400, fmt.Sprintf("delete lang version failure: %v", err))
		return
	}
	// 删除本地文件
	if eventID != "" {
		err = os.RemoveAll(path.Join(BaseUploadPath, eventID))
		if err != nil {
			httputil.ReturnError(r, w, 400, fmt.Sprintf("delete lang version pack failure: %v", err))
			return
		}
	}
	httputil.ReturnSuccess(r, w, "删除成功")
}

func getExistingLongVersion(req *model.UpdateLangVersion) (*dbmodel.EnterpriseLanguageVersion, error) {
	return db.GetManager().LongVersionDao().GetVersionByLanguageAndVersionAndStrategy(req.Lang, req.Version, normalizeLongVersionBuildStrategyPtr(req.BuildStrategy))
}

func buildLangVersionForCreate(req *model.UpdateLangVersion) *dbmodel.EnterpriseLanguageVersion {
	return &dbmodel.EnterpriseLanguageVersion{
		Lang:          req.Lang,
		Version:       req.Version,
		EventID:       req.EventID,
		FileName:      req.FileName,
		Show:          req.Show,
		FirstChoice:   req.FirstChoice,
		BuildStrategy: normalizeLongVersionBuildStrategyPtr(req.BuildStrategy),
		IsAllowed:     normalizeLongVersionIsAllowed(req.IsAllowed, true),
	}
}

func buildLangVersionForUpdate(existing *dbmodel.EnterpriseLanguageVersion, req *model.UpdateLangVersion) *dbmodel.EnterpriseLanguageVersion {
	version := *existing
	version.Show = req.Show
	version.FirstChoice = req.FirstChoice
	version.BuildStrategy = normalizeLongVersionBuildStrategy(version.BuildStrategy)
	if req.BuildStrategy != nil {
		version.BuildStrategy = normalizeLongVersionBuildStrategyPtr(req.BuildStrategy)
	}
	version.IsAllowed = normalizeLongVersionIsAllowed(req.IsAllowed, version.IsAllowed)
	return &version
}

func normalizeLongVersionBuildStrategyPtr(buildStrategy *string) string {
	if buildStrategy == nil {
		return dbmodel.LongVersionBuildStrategySlug
	}
	return normalizeLongVersionBuildStrategy(*buildStrategy)
}

func normalizeLongVersionBuildStrategy(buildStrategy string) string {
	buildStrategy = strings.TrimSpace(buildStrategy)
	if buildStrategy == "" {
		return dbmodel.LongVersionBuildStrategySlug
	}
	if strings.EqualFold(buildStrategy, dbmodel.LongVersionBuildStrategyCNB) {
		return dbmodel.LongVersionBuildStrategyCNB
	}
	if strings.EqualFold(buildStrategy, dbmodel.LongVersionBuildStrategySlug) {
		return dbmodel.LongVersionBuildStrategySlug
	}
	return buildStrategy
}

func normalizeLongVersionIsAllowed(isAllowed *bool, defaultValue bool) bool {
	if isAllowed == nil {
		return defaultValue
	}
	return *isAllowed
}

func copyFile(src, dst string) error {
	sourceFile, err := os.Open(src)
	if err != nil {
		return err
	}
	defer sourceFile.Close()

	destinationFile, err := os.Create(dst)
	if err != nil {
		return err
	}
	defer destinationFile.Close()
	_, err = io.Copy(destinationFile, sourceFile)
	if err != nil {
		return err
	}
	err = destinationFile.Sync()
	if err != nil {
		return err
	}
	return nil
}

func copyDirectory(srcDir, dstDir string) error {
	err := os.MkdirAll(dstDir, os.ModePerm)
	if err != nil {
		return err
	}
	err = filepath.Walk(srcDir, func(path string, info os.FileInfo, err error) error {
		if err != nil {
			return err
		}
		relativePath, err := filepath.Rel(srcDir, path)
		if err != nil {
			return err
		}
		dstPath := filepath.Join(dstDir, relativePath)
		if info.IsDir() {
			return os.MkdirAll(dstPath, info.Mode())
		}
		if info.Mode()&os.ModeSymlink != 0 {
			return fmt.Errorf("skipping symbolic link: %s", path)
		}
		return copyFile(path, dstPath)
	})
	return err
}

// GetRegionStatus returns the region status after validating the Helm request.
func (c *ClusterController) GetRegionStatus(w http.ResponseWriter, r *http.Request) {
	token := chi.URLParam(r, "token")
	if token != os.Getenv("HELM_TOKEN") {
		httputil.ReturnError(r, w, 400, "failed to verify token")
		return
	}
	regionInfo, err := handler.GetClusterHandler().GetClusterRegionStatus()
	if err != nil {
		httputil.ReturnError(r, w, 400, err.Error())
		return
	}
	httputil.ReturnSuccess(r, w, regionInfo)
}

// SetOverScore updates the cluster resource overcommit rate.
func (c *ClusterController) SetOverScore(w http.ResponseWriter, r *http.Request) {
	var overScore model.OverScore
	if ok := httputil.ValidatorRequestStructAndErrorResponse(r, w, &overScore, nil); !ok {
		httputil.ReturnError(r, w, 400, "failed to parse parameters")
		return
	}
	// 根据语言标识和版本号，获取语言版本信息。
	err := db.GetManager().OverScoreDao().UpdateOverScoreRat(overScore.OverScoreRate)
	if err != nil {
		httputil.ReturnError(r, w, 400, fmt.Sprintf("update over score failure: %v", err))
		return
	}
	return
}

// ListCNBFrameworks returns the supported CNB build frameworks for a given language.
func (c *ClusterController) ListCNBFrameworks(w http.ResponseWriter, r *http.Request) {
	lang := r.URL.Query().Get("lang")
	if lang == "" {
		lang = "nodejs"
	}
	frameworks := code.GetSupportedFrameworks(lang)
	httputil.ReturnSuccess(r, w, frameworks)
}

// RegionReadiness returns whether the region API is ready to serve requests.
// The console can probe this endpoint to detect unavailability before making
// API calls, receiving structured errors instead of raw stack traces.
func (c *ClusterController) RegionReadiness(w http.ResponseWriter, r *http.Request) {
	result, err := handler.GetClusterHandler().CheckReadiness(r.Context())
	if err != nil {
		httputil.ReturnError(r, w, 500, fmt.Sprintf("readiness check failed: %v", err))
		return
	}
	if !result.Ready {
		httputil.ReturnError(r, w, 503, result.Message)
		return
	}
	httputil.ReturnSuccess(r, w, result)
}

// BootstrapAgentKubeconfig creates a ServiceAccount-backed kubeconfig for rainbond-agent.
func (c *ClusterController) BootstrapAgentKubeconfig(w http.ResponseWriter, r *http.Request) {
	var req handler.AgentKubeconfigBootstrapRequest
	if ok := httputil.ValidatorRequestStructAndErrorResponse(r, w, &req, nil); !ok {
		return
	}
	result, err := handler.GetClusterHandler().BootstrapAgentKubeconfig(r.Context(), &req)
	if err != nil {
		returnAgentKubeconfigBootstrapError(r, w, err)
		return
	}
	httputil.ReturnSuccess(r, w, result)
}

func returnAgentKubeconfigBootstrapError(r *http.Request, w http.ResponseWriter, err error) {
	if _, ok := err.(httputil.ErrBadRequest); ok {
		httputil.ReturnError(r, w, http.StatusBadRequest, err.Error())
		return
	}
	httputil.ReturnError(r, w, http.StatusInternalServerError, err.Error())
}
