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

package middleware

import (
	"bytes"
	"context"
	"encoding/json"
	"fmt"
	"io"
	"io/ioutil"
	"net/http"
	"strings"

	"github.com/go-chi/chi"
	"github.com/goodrain/rainbond/api/handler"
	"github.com/goodrain/rainbond/api/util"
	ctxutil "github.com/goodrain/rainbond/api/util/ctx"
	"github.com/goodrain/rainbond/db"
	dbmodel "github.com/goodrain/rainbond/db/model"
	"github.com/goodrain/rainbond/event"
	"github.com/goodrain/rainbond/pkg/component/k8s"
	"github.com/goodrain/rainbond/pkg/recoveryguard"
	rutil "github.com/goodrain/rainbond/util"
	httputil "github.com/goodrain/rainbond/util/http"
	"github.com/jinzhu/gorm"
	"github.com/sirupsen/logrus"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
)

var pool []string

func init() {
	pool = []string{
		"services_status",
	}
}

// InitTenant 实现中间件
func InitTenant(next http.Handler) http.Handler {
	fn := func(w http.ResponseWriter, r *http.Request) {
		debugRequestBody(r)

		tenantName := chi.URLParam(r, "tenant_name")
		if tenantName == "" {
			httputil.ReturnError(r, w, 404, "cant find tenant")
			return
		}
		tenant, err := db.GetManager().TenantDao().GetTenantIDByName(tenantName)
		if err != nil {
			logrus.Errorf("get tenant by tenantName error: %s %v", tenantName, err)
			if err.Error() == gorm.ErrRecordNotFound.Error() {
				httputil.ReturnError(r, w, 404, "cant find tenant")
				return
			}
			httputil.ReturnError(r, w, 500, "get assign tenant uuid failed")
			return
		}

		if err := checkRecoveryRequest(db.GetManager().DB(), r, recoveryguard.Subject{TenantID: tenant.UUID}); err != nil {
			writeRecoveryAdmissionError(w, r, err)
			return
		}
		ctx := context.WithValue(r.Context(), ctxutil.ContextKey("tenant_name"), tenantName)
		ctx = context.WithValue(ctx, ctxutil.ContextKey("tenant_id"), tenant.UUID)
		ctx = context.WithValue(ctx, ctxutil.ContextKey("tenant"), tenant)
		next.ServeHTTP(w, r.WithContext(ctx))
	}
	return http.HandlerFunc(fn)
}

// InitService 实现serviceinit中间件
func InitService(next http.Handler) http.Handler {
	fn := func(w http.ResponseWriter, r *http.Request) {
		serviceAlias := chi.URLParam(r, "service_alias")
		if serviceAlias == "" {
			httputil.ReturnError(r, w, 404, "cant find service alias")
			return
		}

		tenantID := r.Context().Value(ctxutil.ContextKey("tenant_id"))

		service, err := db.GetManager().TenantServiceDao().GetServiceByTenantIDAndServiceAlias(tenantID.(string), serviceAlias)
		if err != nil {
			if err.Error() == gorm.ErrRecordNotFound.Error() {
				httputil.ReturnError(r, w, 404, "cant find service")
				return
			}
			logrus.Errorf("get service by tenant & service alias error, %v", err)
			httputil.ReturnError(r, w, 500, "get service id error")
			return
		}
		serviceID := service.ServiceID
		if err := checkRecoveryRequest(db.GetManager().DB(), r, recoveryguard.Subject{TenantID: service.TenantID, ApplicationID: service.AppID, ServiceID: serviceID}); err != nil {
			writeRecoveryAdmissionError(w, r, err)
			return
		}
		// Cleanup is a side effect and must happen only after live admission.
		if r.Method == "DELETE" && r.URL.Path == "/v2/tenants/"+chi.URLParam(r, "tenant_name")+"/services/"+serviceAlias+"/" {
			if err := cleanupKubernetesResources(tenantID.(string), serviceAlias); err != nil {
				logrus.Errorf("cleanup kubernetes resources error: %v", err)
			}
		}
		ctx := context.WithValue(r.Context(), ctxutil.ContextKey("service_alias"), serviceAlias)
		ctx = context.WithValue(ctx, ctxutil.ContextKey("service_id"), serviceID)
		ctx = context.WithValue(ctx, ctxutil.ContextKey("service"), service)
		next.ServeHTTP(w, r.WithContext(ctx))
	}
	return http.HandlerFunc(fn)
}

// cleanupKubernetesResources 清理与已删除服务相关的 K8s 资源
func cleanupKubernetesResources(tenantID, serviceAlias string) error {
	tenant, err := db.GetManager().TenantDao().GetTenantByUUID(tenantID)
	if err != nil {
		logrus.Errorf("get tenant by id error: %v", err)
		return err
	}

	namespace := tenant.Namespace
	if namespace == "" {
		namespace = tenantID // fallback to tenantID as namespace
	}

	// 清理 ApisixRoute 资源
	if err := cleanupApisixRoutes(namespace, serviceAlias); err != nil {
		logrus.Errorf("cleanup apisix routes error: %v", err)
	}

	// 清理 Service 资源
	if err := cleanupServices(namespace, serviceAlias); err != nil {
		logrus.Errorf("cleanup services error: %v", err)
	}

	logrus.Infof("cleanup kubernetes resources for service %s in namespace %s completed", serviceAlias, namespace)
	return nil
}

// cleanupApisixRoutes 清理 ApisixRoute 资源
func cleanupApisixRoutes(namespace, serviceAlias string) error {
	ctx := context.Background()

	// 直接删除与该组件相关的所有 ApisixRoute
	err := k8s.Default().ApiSixClient.ApisixV2().ApisixRoutes(namespace).DeleteCollection(
		ctx,
		metav1.DeleteOptions{},
		metav1.ListOptions{
			LabelSelector: "component_sort=" + serviceAlias,
		},
	)
	if err != nil {
		logrus.Errorf("delete apisix routes for component %s error: %v", serviceAlias, err)
		return err
	}

	logrus.Infof("deleted apisix routes for component %s in namespace %s", serviceAlias, namespace)
	return nil
}

// cleanupServices 清理 Service 资源
func cleanupServices(namespace, serviceAlias string) error {
	ctx := context.Background()

	// 先列出与该组件相关的所有 Service
	serviceList, err := k8s.Default().Clientset.CoreV1().Services(namespace).List(
		ctx,
		metav1.ListOptions{
			LabelSelector: "service_alias=" + serviceAlias,
		},
	)
	if err != nil {
		logrus.Errorf("list services for component %s error: %v", serviceAlias, err)
		return err
	}

	// 逐个删除 Service
	for _, svc := range serviceList.Items {
		if err := k8s.Default().Clientset.CoreV1().Services(namespace).Delete(
			ctx,
			svc.Name,
			metav1.DeleteOptions{},
		); err != nil {
			logrus.Warningf("delete service(%s): %v", svc.GetName(), err)
		} else {
			logrus.Infof("deleted service: %s", svc.GetName())
		}
	}

	logrus.Infof("cleanup services for component %s in namespace %s completed", serviceAlias, namespace)
	return nil
}

// InitApplication -
func InitApplication(next http.Handler) http.Handler {
	fn := func(w http.ResponseWriter, r *http.Request) {
		appID := chi.URLParam(r, "app_id")
		tenantApp, err := handler.GetApplicationHandler().GetAppByID(appID)
		if err != nil {
			httputil.ReturnBcodeError(r, w, err)
			return
		}

		if err := checkRecoveryRequest(db.GetManager().DB(), r, recoveryguard.Subject{TenantID: tenantApp.TenantID, ApplicationID: tenantApp.AppID}); err != nil {
			writeRecoveryAdmissionError(w, r, err)
			return
		}
		ctx := context.WithValue(r.Context(), ctxutil.ContextKey("app_id"), tenantApp.AppID)
		ctx = context.WithValue(ctx, ctxutil.ContextKey("application"), tenantApp)
		next.ServeHTTP(w, r.WithContext(ctx))
	}
	return http.HandlerFunc(fn)
}

// InitPlugin 实现plugin init中间件
func InitPlugin(next http.Handler) http.Handler {
	fn := func(w http.ResponseWriter, r *http.Request) {
		debugRequestBody(r)

		pluginID := chi.URLParam(r, "plugin_id")
		tenantID := r.Context().Value(ctxutil.ContextKey("tenant_id")).(string)
		if pluginID == "" {
			httputil.ReturnError(r, w, 404, "need plugin id")
			return
		}
		_, err := db.GetManager().TenantPluginDao().GetPluginByID(pluginID, tenantID)
		if err != nil {
			if err.Error() == gorm.ErrRecordNotFound.Error() {
				httputil.ReturnError(r, w, 404, "cant find plugin")
				return
			}
			logrus.Errorf("get plugin error, %v", err)
			httputil.ReturnError(r, w, 500, "get plugin error")
			return
		}
		ctx := context.WithValue(r.Context(), ctxutil.ContextKey("plugin_id"), pluginID)
		next.ServeHTTP(w, r.WithContext(ctx))
	}
	return http.HandlerFunc(fn)
}

// SetLog SetLog
func SetLog(next http.Handler) http.Handler {
	fn := func(w http.ResponseWriter, r *http.Request) {
		eventID := chi.URLParam(r, "event_id")
		if eventID != "" {
			logger := event.GetManager().GetLogger(eventID)
			ctx := context.WithValue(r.Context(), ctxutil.ContextKey("logger"), logger)
			next.ServeHTTP(w, r.WithContext(ctx))
		}
	}
	return http.HandlerFunc(fn)
}

// Proxy 反向代理中间件
func Proxy(next http.Handler) http.Handler {
	fn := func(w http.ResponseWriter, r *http.Request) {
		if strings.HasPrefix(r.RequestURI, "/v2/nodes") {
			handler.GetNodeProxy().Proxy(w, r)
			return
		}
		if strings.HasPrefix(r.RequestURI, "/v2/cluster/service-health") {
			handler.GetNodeProxy().Proxy(w, r)
			return
		}
		if strings.HasPrefix(r.RequestURI, "/v2/builder") {
			handler.GetBuilderProxy().Proxy(w, r)
			return
		}
		if strings.HasPrefix(r.RequestURI, "/v2/tasks") {
			handler.GetNodeProxy().Proxy(w, r)
			return
		}
		if strings.HasPrefix(r.RequestURI, "/v2/tasktemps") {
			handler.GetNodeProxy().Proxy(w, r)
			return
		}
		if strings.HasPrefix(r.RequestURI, "/v2/taskgroups") {
			handler.GetNodeProxy().Proxy(w, r)
			return
		}
		if strings.HasPrefix(r.RequestURI, "/v2/configs") {
			handler.GetNodeProxy().Proxy(w, r)
			return
		}
		//if strings.HasPrefix(r.RequestURI, "/v2/rules") {
		//	handler.GetMonitorProxy().Proxy(w, r)
		//	return
		//}
		if strings.HasPrefix(r.RequestURI, "/kubernetes/dashboard") {
			proxy := handler.GetKubernetesDashboardProxy()
			r.URL.Path = strings.Replace(r.URL.Path, "/kubernetes/dashboard", "", 1)
			proxy.Proxy(w, r)
			return
		}
		if strings.HasPrefix(r.RequestURI, "/v2/container_disk") {
			handler.GetNodeProxy().Proxy(w, r)
			return
		}
		next.ServeHTTP(w, r)
	}
	return http.HandlerFunc(fn)
}

func apiExclude(r *http.Request) bool {
	if r.Method == "GET" {
		return true
	}
	for _, item := range pool {
		if strings.Contains(r.RequestURI, item) {
			return true
		}
	}
	return false
}

type resWriter struct {
	origWriter http.ResponseWriter
	statusCode int
}

func (w *resWriter) Header() http.Header {
	return w.origWriter.Header()
}
func (w *resWriter) Write(p []byte) (int, error) {
	return w.origWriter.Write(p)
}
func (w *resWriter) WriteHeader(statusCode int) {
	w.statusCode = statusCode
	w.origWriter.WriteHeader(statusCode)
}

// WrapEL wrap eventlog, handle event log before and after process
func WrapEL(f http.HandlerFunc, target, optType string, synType int, resourceValidation bool) http.HandlerFunc {
	return func(w http.ResponseWriter, r *http.Request) {
		err := LicenseVerification(r, resourceValidation)
		if err != nil {
			err.Handle(r, w)
			return
		}
		var (
			serviceKind string
		)
		serviceObj := r.Context().Value(ctxutil.ContextKey("service"))
		if serviceObj != nil {
			service := serviceObj.(*dbmodel.TenantServices)
			serviceKind = service.Kind
		}

		if r.Method != "GET" {
			body, err := io.ReadAll(r.Body)
			if err != nil {
				logrus.Warningf("error reading request body: %v", err)
			} else {
				safeBody := redactVMLoginRequestBody(body, isVMLoginSensitiveRoute(r.URL.Path, optType))
				logrus.Debugf("method: %s; uri: %s; body: %s", r.Method, r.RequestURI, string(safeBody))
			}
			// set a new body, which will simulate the same data we read
			r.Body = ioutil.NopCloser(bytes.NewBuffer(body))
			var reqData map[string]interface{}
			var targetID string
			var ok bool
			if targetID, ok = r.Context().Value(ctxutil.ContextKey("service_id")).(string); !ok {
				if err = json.Unmarshal(body, &reqData); err != nil {
					httputil.ReturnError(r, w, 400, "操作对象未指定")
					return
				}

				if targetID, ok = reqData["service_id"].(string); !ok {
					httputil.ReturnError(r, w, 400, "操作对象未指定")
					return
				}
			}
			if reqData == nil {
				reqData = map[string]interface{}{}
				_ = json.Unmarshal(body, &reqData)
			}

			//eventLog check the latest event

			if !util.CanDoEvent(optType, synType, target, targetID, serviceKind) {
				logrus.Errorf("operation too frequently. uri: %s; target: %s; target id: %s", r.RequestURI, target, targetID)
				httputil.ReturnError(r, w, 409, "操作过于频繁，请稍后再试") // status code 409 conflict
				return
			}

			// handle operator
			var operator string
			if operatorI := reqData["operator"]; operatorI != nil {
				if operatorString, ok := operatorI.(string); ok {
					operator = operatorString
				}
			}

			// tenantID can not null
			tenantID := r.Context().Value(ctxutil.ContextKey("tenant_id")).(string)
			var ctx context.Context

			// Check if this is a source code build operation that might need source scanning
			// Only defer event creation for source code builds, not image builds
			skipEventCreation := false
			buildKind := ""
			if kindI, ok := reqData["kind"]; ok {
				buildKind, _ = kindI.(string)
			}
			if optType == "build-service" && buildKind == "build_from_source_code" && shouldDeferBuildEvent() {
				logrus.Infof("Source-scan plugin detected for source code build, deferring build-service event creation until after scan")
				skipEventCreation = true
			}

			if skipEventCreation {
				// Generate event ID but don't create event yet
				eventID := rutil.NewUUID()
				ctx = context.WithValue(r.Context(), ctxutil.ContextKey("event_id"), eventID)
				ctx = context.WithValue(ctx, ctxutil.ContextKey("deferred_event"), true)
				// Store event creation parameters in context for later use
				ctx = context.WithValue(ctx, ctxutil.ContextKey("deferred_event_params"), map[string]interface{}{
					"target":   target,
					"optType":  optType,
					"targetID": targetID,
					"tenantID": tenantID,
					"body":     string(redactVMLoginRequestBody(body, isVMLoginSensitiveRoute(r.URL.Path, optType))),
					"operator": operator,
					"synType":  synType,
				})
				rw := &resWriter{origWriter: w}
				f(rw, r.WithContext(ctx))
			} else {
				// Normal flow: create event immediately
				eventBody := redactVMLoginRequestBody(body, isVMLoginSensitiveRoute(r.URL.Path, optType))
				event, err := util.CreateEvent(target, optType, targetID, tenantID, string(eventBody), operator, "", "", synType)
				if err != nil {
					logrus.Error("create event error : ", err)
					httputil.ReturnError(r, w, 500, "操作失败")
					return
				}
				ctx = context.WithValue(r.Context(), ctxutil.ContextKey("event"), event)
				ctx = context.WithValue(ctx, ctxutil.ContextKey("event_id"), event.EventID)
				rw := &resWriter{origWriter: w}
				f(rw, r.WithContext(ctx))
				if synType == dbmodel.SYNEVENTTYPE || (synType == dbmodel.ASYNEVENTTYPE && rw.statusCode >= 400) { // status code 2XX/3XX all equal to success
					util.UpdateEvent(event.EventID, rw.statusCode)
				}
			}
		}
	}
}

// shouldDeferBuildEvent checks if build event creation should be deferred due to source scanning
func shouldDeferBuildEvent() bool {
	// Check if source-scan plugin is installed
	ctx := context.Background()
	plugin, err := k8s.Default().RainbondClient.RainbondV1alpha1().RBDPlugins(metav1.NamespaceAll).Get(ctx, "rainbond-sourcescan", metav1.GetOptions{})
	if err != nil {
		logrus.Debugf("Source-scan plugin not found: %v", err)
		return false
	}

	// Check if plugin has a backend configured
	if plugin.Spec.BackendService == "" {
		logrus.Debug("Source-scan plugin found but BackendService is empty")
		return false
	}

	logrus.Infof("Source-scan plugin active with backend: %s, deferring build event creation", plugin.Spec.BackendService)
	return true
}

func debugRequestBody(r *http.Request) {
	if !apiExclude(r) {
		body, err := ioutil.ReadAll(r.Body)
		if err != nil {
			logrus.Warningf("error reading request body: %v", err)
		}
		safeBody := redactVMLoginRequestBody(body, isVMLoginSensitiveRoute(r.URL.Path, ""))
		logrus.Debugf("method: %s; uri: %s; body: %s", r.Method, r.RequestURI, string(safeBody))

		// set a new body, which will simulate the same data we read
		r.Body = io.NopCloser(bytes.NewBuffer(body))
	}
}

func isVMLoginSensitiveRoute(path, optType string) bool {
	switch optType {
	case "create-service", "create-component-k8s-attributes", "update-component-k8s-attributes":
		return true
	}
	path = strings.TrimSuffix(strings.SplitN(path, "?", 2)[0], "/")
	return strings.HasSuffix(path, "/services") || strings.HasSuffix(path, "/k8s-attributes")
}

func redactVMLoginRequestBody(body []byte, sensitiveRoute bool) []byte {
	decoder := json.NewDecoder(bytes.NewReader(body))
	decoder.UseNumber()
	var value any
	if err := decoder.Decode(&value); err != nil {
		if sensitiveRoute {
			return []byte("[REDACTED malformed VM login request]")
		}
		return body
	}
	var extra any
	if err := decoder.Decode(&extra); err != io.EOF {
		if sensitiveRoute {
			return []byte("[REDACTED malformed VM login request]")
		}
		return body
	}
	if !redactVMLoginJSONValue(value) {
		return body
	}
	safeBody, err := json.Marshal(value)
	if err != nil {
		return []byte("[REDACTED VM login request]")
	}
	return safeBody
}

func redactVMLoginJSONValue(value any) bool {
	switch node := value.(type) {
	case map[string]any:
		changed := false
		if name, _ := node["name"].(string); isVMLoginSensitiveAttribute(name) {
			for _, key := range []string{"attribute_value", "value"} {
				if _, exists := node[key]; exists {
					node[key] = "[REDACTED]"
					changed = true
				}
			}
		}
		for key, child := range node {
			switch key {
			case "login_password", "login_password_hash", "vm_login_password", "vm_login_password_hash", "ssh_public_key", "vm_ssh_authorized_key":
				if child != nil {
					node[key] = "[REDACTED]"
					changed = true
				}
			default:
				if redactVMLoginJSONValue(child) {
					changed = true
				}
			}
		}
		return changed
	case []any:
		changed := false
		for _, child := range node {
			if redactVMLoginJSONValue(child) {
				changed = true
			}
		}
		return changed
	default:
		return false
	}
}

func isVMLoginSensitiveAttribute(name string) bool {
	switch name {
	case "login_password", "login_password_hash", "vm_login_password", "vm_login_password_hash", "ssh_public_key", "vm_ssh_authorized_key":
		return true
	default:
		return false
	}
}

// LicenseVerification verification Information
func LicenseVerification(r *http.Request, resourceValidation bool) *util.APIHandleError {
	if !resourceValidation {
		return nil
	}
	_, err := k8s.Default().RainbondClient.RainbondV1alpha1().RBDPlugins(metav1.NamespaceNone).Get(context.TODO(), "rainbond-enterprise-base", metav1.GetOptions{})
	if err != nil {
		// If the plugin does not exist, it is considered an open source version and returned directly without License verification.
		return nil
	}

	if verifyRSALicense() {
		return nil
	}
	return util.CreateAPIHandleError(412, fmt.Errorf("authorize_cluster_lack_of_license"))
}
