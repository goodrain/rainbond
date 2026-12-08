package apigateway

import (
	"context"
	"encoding/json"
	"fmt"
	"net"
	"net/http"
	"reflect"
	"regexp"
	"strconv"
	"strings"
	"time"

	"github.com/goodrain/rainbond/util/trafficpolicy"

	apisixclientv2 "github.com/apache/apisix-ingress-controller/pkg/kube/apisix/client/clientset/versioned/typed/config/v2"
	v13 "github.com/cert-manager/cert-manager/pkg/apis/acme/v1"
	cmapi "github.com/cert-manager/cert-manager/pkg/apis/certmanager/v1"
	v12 "github.com/cert-manager/cert-manager/pkg/apis/meta/v1"
	kbutil "github.com/goodrain/rainbond/util/kubeblocks"
	"k8s.io/apimachinery/pkg/labels"
	"k8s.io/apimachinery/pkg/runtime"
	"sigs.k8s.io/controller-runtime/pkg/client"
	"sigs.k8s.io/controller-runtime/pkg/client/config"

	v2 "github.com/apache/apisix-ingress-controller/pkg/kube/apisix/apis/config/v2"
	"github.com/go-chi/chi"
	"github.com/goodrain/rainbond/api/handler"
	apimodel "github.com/goodrain/rainbond/api/model"
	"github.com/goodrain/rainbond/api/util"
	"github.com/goodrain/rainbond/api/util/bcode"
	ctxutil "github.com/goodrain/rainbond/api/util/ctx"
	"github.com/goodrain/rainbond/db"
	dbmodel "github.com/goodrain/rainbond/db/model"
	"github.com/goodrain/rainbond/pkg/component/k8s"
	httputil "github.com/goodrain/rainbond/util/http"
	"github.com/goodrain/rainbond/util/portprotocol"
	"github.com/sirupsen/logrus"
	corev1 "k8s.io/api/core/v1"
	"k8s.io/apiextensions-apiserver/pkg/client/clientset/clientset"
	"k8s.io/apimachinery/pkg/api/errors"
	k8sErrors "k8s.io/apimachinery/pkg/api/errors"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	v1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	typedcorev1 "k8s.io/client-go/kubernetes/typed/core/v1"
	"sigs.k8s.io/yaml"
)

const defaultHTTPRouteRuleName = "default"

func stableHTTPRouteRuleName(route *v2.ApisixRoute) string {
	if route != nil && len(route.Spec.HTTP) > 0 && route.Spec.HTTP[0].Name != "" {
		return route.Spec.HTTP[0].Name
	}
	return defaultHTTPRouteRuleName
}

func applyHTTPRouteRule(route *v2.ApisixRoute, rule v2.ApisixRouteHTTP) {
	rule.Name = stableHTTPRouteRuleName(route)
	if len(route.Spec.HTTP) == 0 {
		route.Spec.HTTP = append(route.Spec.HTTP, rule)
		return
	}
	route.Spec.HTTP[0] = rule
}

func httpRouteCreateFailure(err error) (updateExisting bool, responseErr error) {
	if errors.IsAlreadyExists(err) {
		return true, nil
	}
	return false, bcode.ErrRouteCreate
}

func normalizeHTTPRouteRemoteAddrs(addrs []string) ([]string, error) {
	var normalized []string
	for _, addr := range addrs {
		addr = strings.TrimSpace(addr)
		if addr == "" {
			continue
		}
		if net.ParseIP(addr) == nil {
			if _, _, err := net.ParseCIDR(addr); err != nil {
				return nil, fmt.Errorf("invalid source IP %q: must be an IPv4 address, IPv6 address or CIDR", addr)
			}
		}
		normalized = append(normalized, addr)
	}
	return normalized, nil
}

func httpRouteResourceName(route *v2.ApisixRouteHTTP) (string, error) {
	if route == nil || len(route.Match.Hosts) == 0 || strings.TrimSpace(route.Match.Hosts[0]) == "" {
		return "", fmt.Errorf("route host is required")
	}
	if len(route.Match.Paths) == 0 || strings.TrimSpace(route.Match.Paths[0]) == "" {
		return "", fmt.Errorf("route path is required")
	}

	routeName := strings.ToLower(strings.ReplaceAll(route.Match.Hosts[0], "*", "wildcard") + route.Match.Paths[0])
	routeName = strings.ReplaceAll(routeName, "/", "p-p")
	routeName = strings.ReplaceAll(routeName, "*", "s-s")
	routeName = strings.ReplaceAll(routeName, "_", "")
	return routeName, nil
}

// OpenOrCloseDomains -
func (g Struct) OpenOrCloseDomains(w http.ResponseWriter, r *http.Request) {
	c := k8s.Default().ApiSixClient.ApisixV2()
	tenant := r.Context().Value(ctxutil.ContextKey("tenant")).(*dbmodel.Tenants)
	serviceAlias := r.URL.Query().Get("service_alias")
	// Only keep the value before the comma
	if idx := strings.Index(serviceAlias, ","); idx != -1 {
		serviceAlias = serviceAlias[:idx]
	}
	list, err := c.ApisixRoutes(tenant.Namespace).List(r.Context(), v1.ListOptions{
		LabelSelector: serviceAlias + "=service_alias" + ",port=" + r.URL.Query().Get("port"),
	})
	if err != nil {
		httputil.ReturnBcodeError(r, w, bcode.ErrRouteNotFound)
		return
	}
	for _, itemL := range list.Items {
		item := itemL
		if len(item.Spec.HTTP) == 0 {
			continue
		}
		var plugins = item.Spec.HTTP[0].Plugins
		var newPlugins = make([]v2.ApisixRoutePlugin, 0)
		for _, plugin := range plugins {
			if plugin.Name != util.ResponseRewrite {
				newPlugins = append(newPlugins, plugin)
			}
		}

		if r.URL.Query().Get("act") == "close" {
			newPlugins = append(newPlugins, v2.ApisixRoutePlugin{
				Name:   util.ResponseRewrite,
				Enable: true,
				Config: map[string]interface{}{
					"status_code": 404,
					"body":        "请打开对外访问",
				},
			})
		}
		item.Spec.HTTP[0].Plugins = newPlugins
		item.Status = v2.ApisixStatus{}
		_, err := c.ApisixRoutes(tenant.Namespace).Update(r.Context(), &item, v1.UpdateOptions{})
		if err != nil {
			logrus.Errorf("update route %v failure: %v", item.Name, err)
			httputil.ReturnBcodeError(r, w, bcode.ErrRouteUpdate)
			return
		}
	}
	httputil.ReturnSuccess(r, w, nil)
}

// GetHTTPBindDomains -
func (g Struct) GetHTTPBindDomains(w http.ResponseWriter, r *http.Request) {
	c := k8s.Default().ApiSixClient.ApisixV2()
	tenant := r.Context().Value(ctxutil.ContextKey("tenant")).(*dbmodel.Tenants)

	serviceAlias := r.URL.Query().Get("service_alias")
	// Only keep the value before the comma
	if idx := strings.Index(serviceAlias, ","); idx != -1 {
		serviceAlias = serviceAlias[:idx]
	}
	list, err := c.ApisixRoutes(tenant.Namespace).List(r.Context(), v1.ListOptions{
		LabelSelector: serviceAlias + "=service_alias" + ",port=" + r.URL.Query().Get("port"),
	})
	if err != nil {
		logrus.Errorf("get route error %s", err.Error())
		httputil.ReturnBcodeError(r, w, bcode.ErrRouteNotFound)
		return
	}

	var hosts = make([]string, 0)
	for _, item := range list.Items {
		var has bool
		for _, plugin := range item.Spec.HTTP[0].Plugins {
			if plugin.Name == util.ResponseRewrite {
				has = true
				break
			}
		}
		if !has {
			hosts = append(hosts, item.Spec.HTTP[0].Match.Hosts[0])
		}
	}
	httputil.ReturnSuccess(r, w, hosts)
}

// GetTCPBindDomains returns the NodePorts bound to a component's TCP routes.
func (g Struct) GetTCPBindDomains(w http.ResponseWriter, r *http.Request) {
	tenant := r.Context().Value(ctxutil.ContextKey("tenant")).(*dbmodel.Tenants)

	k := k8s.Default().Clientset.CoreV1()
	serviceAlias := r.URL.Query().Get("service_alias")
	port := r.URL.Query().Get("port")
	// Only keep the value before the comma
	if idx := strings.Index(serviceAlias, ","); idx != -1 {
		serviceAlias = serviceAlias[:idx]
	}
	labelSelector := fmt.Sprintf("tcp=true,service_alias=%v,outer=true", serviceAlias)

	// If port is specified, filter by port label to get only the specific port's NodePort
	if port != "" {
		labelSelector = fmt.Sprintf("tcp=true,service_alias=%v,outer=true,port=%v", serviceAlias, port)
	}

	list, err := k.Services(tenant.Namespace).List(r.Context(), v1.ListOptions{
		LabelSelector: labelSelector,
	})
	if err != nil {
		httputil.ReturnBcodeError(r, w, bcode.ErrRouteNotFound)
		return
	}
	if r.URL.Query().Get("details") == "true" {
		resp := make([]apimodel.TCPRouteServicePort, 0, len(list.Items))
		for _, service := range list.Items {
			if len(service.Spec.Ports) > 0 {
				resp = append(resp, streamRouteSummary(service))
			}
		}
		enrichTCPTrafficPolicies(r.Context(), tenant.Namespace, resp)
		httputil.ReturnSuccess(r, w, resp)
		return
	}
	resp := make([]int32, 0, len(list.Items))
	for _, service := range list.Items {
		if len(service.Spec.Ports) > 0 {
			resp = append(resp, service.Spec.Ports[0].NodePort)
		}
	}
	httputil.ReturnSuccess(r, w, resp)
}

// GetHTTPAPIRoute -
func (g Struct) GetHTTPAPIRoute(w http.ResponseWriter, r *http.Request) {
	tenant := r.Context().Value(ctxutil.ContextKey("tenant")).(*dbmodel.Tenants)

	type routeResponse struct {
		*v2.ApisixRouteHTTP
		Enabled     bool                          `json:"enabled"`
		RegionAppID string                        `json:"region_app_id"`
		MTLS        []*apimodel.GatewayDomainMTLS `json:"mtls"`
	}

	var resp = make([]*routeResponse, 0)

	c := k8s.Default().ApiSixClient.ApisixV2()
	appID := r.URL.Query().Get("appID")
	labelSelector := ""
	if appID != "" {
		labelSelector = "app_id=" + appID
	}
	list, err := c.ApisixRoutes(tenant.Namespace).List(r.Context(), v1.ListOptions{
		LabelSelector: labelSelector,
	})
	if err != nil {
		logrus.Errorf("get route error %s", err.Error())
		httputil.ReturnBcodeError(r, w, bcode.ErrRouteNotFound)
		return
	}
	allDomains := make([]string, 0)
	seenDomains := make(map[string]struct{})
	for i := range list.Items {
		if len(list.Items[i].Spec.HTTP) == 0 {
			continue
		}
		for _, domain := range list.Items[i].Spec.HTTP[0].Match.Hosts {
			if _, seen := seenDomains[domain]; seen {
				continue
			}
			seenDomains[domain] = struct{}{}
			allDomains = append(allDomains, domain)
		}
	}
	mtlsStatuses, err := handler.GetGatewayHandler().GetGatewayDomainMTLS(tenant.Namespace, allDomains)
	if err != nil {
		logrus.Errorf("get gateway domain mTLS status: %v", err)
		httputil.ReturnError(r, w, http.StatusInternalServerError, "failed to get gateway domain mTLS status")
		return
	}
	mtlsByDomain := make(map[string]*apimodel.GatewayDomainMTLS, len(mtlsStatuses))
	for _, status := range mtlsStatuses {
		mtlsByDomain[status.Domain] = status
	}

	for _, v := range list.Items {
		if len(v.Spec.HTTP) == 0 {
			continue
		}
		httpRoute := v.Spec.HTTP[0].DeepCopy()
		labels := v.Labels
		serviceAliases := ""
		regionAppID := ""
		enabled := false // Default to enabled if not specified
		for labelK, labelV := range labels {
			if labelV == "service_alias" {
				serviceAliases = serviceAliases + "-" + labelK
			}
			if labelK == "app_id" {
				regionAppID = labelV
			}
			if labelK == "cert-manager-enabled" {
				enabled = labelV == "true"
			}
		}
		httpRoute.Name = regionAppID + "|" + v.Name + "|" + serviceAliases
		routeMTLS := make([]*apimodel.GatewayDomainMTLS, 0, len(httpRoute.Match.Hosts))
		for _, domain := range httpRoute.Match.Hosts {
			if status := mtlsByDomain[domain]; status != nil {
				routeMTLS = append(routeMTLS, status)
			} else {
				routeMTLS = append(routeMTLS, &apimodel.GatewayDomainMTLS{Domain: domain})
			}
		}
		resp = append(resp, &routeResponse{
			ApisixRouteHTTP: httpRoute,
			Enabled:         enabled,
			RegionAppID:     regionAppID,
			MTLS:            routeMTLS,
		})
	}
	httputil.ReturnSuccess(r, w, resp)
}

// ConfigureHTTPRouteMTLS enables or updates inbound mTLS for one HTTPS domain.
func (g Struct) ConfigureHTTPRouteMTLS(w http.ResponseWriter, r *http.Request) {
	tenant := r.Context().Value(ctxutil.ContextKey("tenant")).(*dbmodel.Tenants)
	var req apimodel.GatewayDomainMTLS
	if !httputil.ValidatorRequestStructAndErrorResponse(r, w, &req, nil) {
		return
	}
	if req.ClientCASecretName == "" {
		httputil.ReturnError(r, w, http.StatusBadRequest, "client CA is required")
		return
	}
	if err := handler.GetGatewayHandler().ConfigureGatewayDomainMTLS(tenant.Namespace, &req); err != nil {
		logrus.Errorf("configure gateway domain mTLS: %v", err)
		httputil.ReturnError(r, w, http.StatusBadRequest, err.Error())
		return
	}
	httputil.ReturnSuccess(r, w, &apimodel.GatewayDomainMTLS{
		Domain: req.Domain, Enabled: true, ClientCASecretName: req.ClientCASecretName,
	})
}

// DisableHTTPRouteMTLS disables inbound mTLS for one HTTPS domain.
func (g Struct) DisableHTTPRouteMTLS(w http.ResponseWriter, r *http.Request) {
	tenant := r.Context().Value(ctxutil.ContextKey("tenant")).(*dbmodel.Tenants)
	domain := r.URL.Query().Get("domain")
	if domain == "" {
		httputil.ReturnError(r, w, http.StatusBadRequest, "domain is required")
		return
	}
	if err := handler.GetGatewayHandler().DisableGatewayDomainMTLS(tenant.Namespace, domain); err != nil {
		logrus.Errorf("disable gateway domain mTLS: %v", err)
		httputil.ReturnError(r, w, http.StatusBadRequest, err.Error())
		return
	}
	httputil.ReturnSuccess(r, w, &apimodel.GatewayDomainMTLS{Domain: domain})
}

// UpdateHTTPAPIRoute -
func (g Struct) UpdateHTTPAPIRoute(w http.ResponseWriter, r *http.Request) {
	panic("implement me")
}

func addResponseRewritePlugin(apisixRouteHTTP v2.ApisixRouteHTTP) v2.ApisixRouteHTTP {
	for _, v := range apisixRouteHTTP.Plugins {
		if v.Name == util.ResponseRewrite {
			return apisixRouteHTTP
		}
	}
	apisixRouteHTTP.Plugins = append(apisixRouteHTTP.Plugins, v2.ApisixRoutePlugin{
		Name:   util.ResponseRewrite,
		Enable: false,
		Config: map[string]interface{}{
			"status_code": 404,
		},
	})
	return apisixRouteHTTP
}

func httpAPIRouteLabels(tenant *dbmodel.Tenants, r *http.Request, serviceAlias string) map[string]string {
	labels := map[string]string{
		"creator":        "Rainbond",
		"port":           r.URL.Query().Get("port"),
		"component_sort": serviceAlias,
	}
	if tenant != nil {
		if tenant.UUID != "" {
			labels["tenant_id"] = tenant.UUID
		}
		if tenant.Name != "" {
			labels["tenant_name"] = tenant.Name
		}
	}
	if appID := r.URL.Query().Get("appID"); appID != "" {
		labels["app_id"] = appID
	}
	if serviceID := r.URL.Query().Get("service_id"); serviceID != "" {
		labels["service_id"] = serviceID
	}
	if serviceAlias != "" {
		labels["service_alias"] = serviceAlias
		labels[serviceAlias] = "service_alias"
	}
	return labels
}

// CreateHTTPAPIRoute -
func (g Struct) CreateHTTPAPIRoute(w http.ResponseWriter, r *http.Request) {

	tenant := r.Context().Value(ctxutil.ContextKey("tenant")).(*dbmodel.Tenants)
	var apisixRouteHTTP v2.ApisixRouteHTTP
	if !httputil.ValidatorRequestStructAndErrorResponse(r, w, &apisixRouteHTTP, nil) {
		return
	}
	var err error
	apisixRouteHTTP.Match.RemoteAddrs, err = normalizeHTTPRouteRemoteAddrs(apisixRouteHTTP.Match.RemoteAddrs)
	if err != nil {
		httputil.ReturnError(r, w, http.StatusBadRequest, err.Error())
		return
	}
	sa := r.URL.Query().Get("service_alias")
	// Only keep the value before the comma
	if idx := strings.Index(sa, ","); idx != -1 {
		sa = sa[:idx]
	}
	labels := httpAPIRouteLabels(tenant, r, sa)
	defaultDomain := r.URL.Query().Get("default") == "true"

	routeName, err := httpRouteResourceName(&apisixRouteHTTP)
	if err != nil {
		httputil.ReturnError(r, w, http.StatusBadRequest, err.Error())
		return
	}
	c := k8s.Default().ApiSixClient.ApisixV2()
	//name := r.URL.Query().Get("name")

	for _, host := range apisixRouteHTTP.Match.Hosts {
		safeHost := sanitizeLabelKey(host)
		labels[safeHost] = "host"
		//labelSelector := host + "=host"
		//roueList, err := c.ApisixRoutes(tenant.Namespace).List(r.Context(), v1.ListOptions{
		//	LabelSelector: labelSelector,
		//})
		//if err != nil {
		//	logrus.Errorf("list check route failure: %v", err)
		//	httputil.ReturnBcodeError(r, w, bcode.ErrRouteNotFound)
		//	return
		//}
		//parts := strings.Split(name, "-")
		//bName := strings.Join(parts[:len(parts)-1], "-")
		//if roueList != nil && len(roueList.Items) > 0 && r.URL.Query().Get("intID")+roueList.Items[0].Name != bName && !defaultDomain {
		//	logrus.Errorf("list check route failure: %v", err)
		//	httputil.ReturnBcodeError(r, w, bcode.ErrRouteExist)
		//	return
		//}
	}

	apisixRoute := &v2.ApisixRoute{
		TypeMeta: v1.TypeMeta{
			Kind:       util.ApisixRoute,
			APIVersion: util.APIVersion,
		},
		ObjectMeta: v1.ObjectMeta{
			Labels:       labels,
			Name:         routeName,
			GenerateName: "rbd",
		},
		Spec: v2.ApisixRouteSpec{
			IngressClassName: "apisix",
		},
	}
	applyHTTPRouteRule(apisixRoute, apisixRouteHTTP)
	route, err := c.ApisixRoutes(tenant.Namespace).Create(r.Context(), apisixRoute, v1.CreateOptions{})
	if err == nil {
		name := r.URL.Query().Get("name")
		if name != "" {
			name = removeLeadingDigits(name)
			err = c.ApisixRoutes(tenant.Namespace).Delete(r.Context(), name, v1.DeleteOptions{})
			if err != nil {
				logrus.Errorf("delete route %v failure: %v", name, err)
				httputil.ReturnBcodeError(r, w, bcode.ErrRouteNotFound)
				return
			}
		}
		httputil.ReturnSuccess(r, w, marshalApisixRoute(route))
		return
	}
	updateExisting, responseErr := httpRouteCreateFailure(err)
	if !updateExisting {
		logrus.Errorf("create route error %s", err.Error())
		httputil.ReturnBcodeError(r, w, responseErr)
		return
	}
	logrus.Warnf("route already exists, will update route: %s", routeName)
	// 创建失败去更新路由
	get, err := c.ApisixRoutes(tenant.Namespace).Get(r.Context(), routeName, v1.GetOptions{})
	if err != nil {
		logrus.Errorf("get route error %s", err.Error())
		httputil.ReturnBcodeError(r, w, bcode.ErrRouteNotFound)
		return
	}
	if defaultDomain {
		httputil.ReturnSuccess(r, w, marshalApisixRoute(get))
		return
	}
	applyHTTPRouteRule(get, apisixRouteHTTP)
	if get.ObjectMeta.Labels["cert-manager-enabled"] == "true" {
		labels["cert-manager-enabled"] = "true"
	}
	get.ObjectMeta.Labels = labels

	update, err := c.ApisixRoutes(tenant.Namespace).Update(r.Context(), get, v1.UpdateOptions{})
	if err != nil {
		logrus.Errorf("update route error %s", err.Error())
		httputil.ReturnBcodeError(r, w, bcode.ErrRouteUpdate)
		return
	}
	httputil.ReturnSuccess(r, w, marshalApisixRoute(update))
}

func marshalApisixRoute(r *v2.ApisixRoute) map[string]interface{} {
	r.TypeMeta.Kind = util.ApisixRoute
	r.TypeMeta.APIVersion = util.APIVersion

	r.ObjectMeta.ManagedFields = nil
	resp := make(map[string]interface{})
	contentBytes, _ := yaml.Marshal(r)
	resp["name"] = r.Name
	resp["kind"] = r.TypeMeta.Kind
	resp["content"] = string(contentBytes)
	return resp
}

// DeleteHTTPAPIRoute -
func (g Struct) DeleteHTTPAPIRoute(w http.ResponseWriter, r *http.Request) {

	var deleteName = make([]string, 0)
	tenant := r.Context().Value(ctxutil.ContextKey("tenant")).(*dbmodel.Tenants)
	name := chi.URLParam(r, "name")
	name = certManagerRouteName(name)
	c := k8s.Default().ApiSixClient.ApisixV2()
	route, err := c.ApisixRoutes(tenant.Namespace).Get(r.Context(), name, v1.GetOptions{})
	if err != nil {
		logrus.Errorf("get route %s before delete error: %v", name, err)
		httputil.ReturnBcodeError(r, w, bcode.ErrRouteDelete)
		return
	}
	certManagerEnabled := route.Labels["cert-manager-enabled"] == "true"

	err = c.ApisixRoutes(tenant.Namespace).Delete(r.Context(), name, v1.DeleteOptions{})
	if err == nil {
		if certManagerEnabled {
			certificateClient, clientErr := newCertManagerCertificateClient()
			if clientErr != nil {
				logrus.Errorf("create cert-manager client after deleting route %s error: %v", name, clientErr)
				httputil.ReturnError(r, w, 500, fmt.Sprintf("create cert-manager client error: %v", clientErr))
				return
			}
			if clientErr = deleteCertManagerResources(r.Context(), certificateClient, c, tenant.Namespace, name); clientErr != nil {
				logrus.Errorf("delete cert-manager resources for route %s error: %v", name, clientErr)
				httputil.ReturnError(r, w, 500, fmt.Sprintf("delete cert-manager resources error: %v", clientErr))
				return
			}
		}
		deleteName = append(deleteName, name)
		httputil.ReturnSuccess(r, w, deleteName)
		return
	}
	logrus.Errorf("delete route error %s", err.Error())
	httputil.ReturnBcodeError(r, w, bcode.ErrRouteDelete)
}

// GetTCPRoute -
func (g Struct) GetTCPRoute(w http.ResponseWriter, r *http.Request) {

	tenant := r.Context().Value(ctxutil.ContextKey("tenant")).(*dbmodel.Tenants)

	k := k8s.Default().Clientset.CoreV1()

	appID := r.URL.Query().Get("appID")
	labelSelector := "tcp=true"
	if appID != "" {
		labelSelector += ",app_id=" + appID
	}

	list, err := k.Services(tenant.Namespace).List(r.Context(), v1.ListOptions{
		LabelSelector: labelSelector,
	})
	if err != nil {
		httputil.ReturnBcodeError(r, w, bcode.ErrRouteNotFound)
		return
	}
	resp := make([]apimodel.TCPRouteServicePort, 0, len(list.Items))
	for _, service := range list.Items {
		if len(service.Spec.Ports) > 0 {
			resp = append(resp, streamRouteSummary(service))
		}
	}
	enrichTCPTrafficPolicies(r.Context(), tenant.Namespace, resp)
	httputil.ReturnSuccess(r, w, resp)
}

// CreateTCPRoute -
func (g Struct) CreateTCPRoute(w http.ResponseWriter, r *http.Request) {
	tenant := r.Context().Value(ctxutil.ContextKey("tenant")).(*dbmodel.Tenants)
	serviceID := r.URL.Query().Get("service_id")
	k := k8s.Default().Clientset.CoreV1()

	var apisixRouteStream apimodel.TCPRouteRequest
	if !httputil.ValidatorRequestStructAndErrorResponse(r, w, &apisixRouteStream, nil) {
		return
	}

	requestedPolicy := ""
	if len(apisixRouteStream.ExternalTrafficPolicy) > 0 {
		if err := json.Unmarshal(apisixRouteStream.ExternalTrafficPolicy, &requestedPolicy); err != nil || !trafficpolicy.Valid(requestedPolicy) {
			httputil.ReturnError(r, w, 400, "externalTrafficPolicy must be Local or Cluster")
			return
		}
	}
	protocol := strings.ToLower(strings.TrimSpace(apisixRouteStream.Protocol))
	if protocol != "tcp" && protocol != "udp" && protocol != "tcp+udp" {
		httputil.ReturnError(r, w, 400, "unsupported transport protocol")
		return
	}
	if apisixRouteStream.Backend.ServicePort.Type != 0 || apisixRouteStream.Backend.ServicePort.IntVal < 1 || apisixRouteStream.Backend.ServicePort.IntVal > 65535 {
		httputil.ReturnError(r, w, 400, "invalid backend port")
		return
	}
	routeName := r.URL.Query().Get("route_name")

	serviceName := apisixRouteStream.Backend.ServiceName
	serviceAlias := serviceName
	resolvedServiceID := serviceID
	autoAllocatePort := apisixRouteStream.Match.IngressPort == 0
	logrus.Infof("apisixRouteStream.Match.IngressPort is %v", apisixRouteStream.Match.IngressPort)
	if autoAllocatePort {
		logrus.Infof("change ingressPort")
		h := handler.GetGatewayHandler()
		res, err := h.GetAvailablePort("0.0.0.0", true)
		if err != nil {
			logrus.Errorf("GetAvailablePort error %s", err.Error())
			httputil.ReturnBcodeError(r, w, bcode.ErrPortExists)
			return
		}
		apisixRouteStream.Match.IngressPort = int32(res)
	}
	name := fmt.Sprintf("%v-%v", serviceName, apisixRouteStream.Match.IngressPort)
	spec := corev1.ServiceSpec{
		Ports: streamPorts(protocol, apisixRouteStream.Backend.ServicePort.IntVal, apisixRouteStream.Backend.ServicePort, apisixRouteStream.Match.IngressPort),
		Type:  corev1.ServiceTypeNodePort,
	}
	if routeName != "" {
		name = routeName
	}

	isThirdParty := r.URL.Query().Get("service_type") == "third_party"
	// kubeblocks_component should use specific selector
	// Try to get service by service_id first, if not provided, try by service_alias and tenant_id
	var rbdService *dbmodel.TenantServices
	var err error

	if serviceID != "" {
		rbdService, err = db.GetManager().TenantServiceDao().GetServiceByID(serviceID)
		if err != nil {
			logrus.Errorf("get service by id %s error: %v", serviceID, err)
			httputil.ReturnBcodeError(r, w, bcode.ErrRouteUpdate)
			return
		}
	} else {
		// If service_id is not provided, try to find by service_alias and tenant_id
		rbdService, err = db.GetManager().TenantServiceDao().GetServiceByTenantIDAndServiceAlias(tenant.UUID, serviceName)
		if err != nil {
			logrus.Warnf("get service by tenant_id %s and service_alias %s error: %v, will use default selector", tenant.UUID, serviceName, err)
		}
	}

	if rbdService != nil && rbdService.TenantID != tenant.UUID {
		httputil.ReturnBcodeError(r, w, bcode.ErrRouteNotFound)
		return
	}

	if rbdService != nil {
		serviceAlias = rbdService.ServiceAlias
		if resolvedServiceID == "" {
			resolvedServiceID = rbdService.ServiceID
		}
		if rbdService.IsVM() {
			spec.ExternalTrafficPolicy = corev1.ServiceExternalTrafficPolicyLocal
		}
	}

	{
		if backendService, err := k.Services(tenant.Namespace).Get(r.Context(), serviceName, v1.GetOptions{}); err == nil {
			if !backendSupportsStream(backendService, apisixRouteStream.Backend.ServicePort.IntVal, protocol) {
				httputil.ReturnError(r, w, 400, "protocol is not supported by the component port")
				return
			}
			if resolvedServiceID != "" && backendService.Labels["service_id"] != "" && backendService.Labels["service_id"] != resolvedServiceID {
				httputil.ReturnBcodeError(r, w, bcode.ErrRouteNotFound)
				return
			}

			if alias := backendService.Labels["service_alias"]; alias != "" && serviceAlias == serviceName {
				serviceAlias = alias
			}
			if resolvedServiceID == "" {
				resolvedServiceID = backendService.Labels["service_id"]
			}
		} else if r.URL.Query().Get("action") == "create" || routeName != "" {
			httputil.ReturnError(r, w, 400, "backend service is unavailable for protocol validation")
			return
		} else if !errors.IsNotFound(err) {
			logrus.Warnf("get backend service %s in namespace %s error: %v", serviceName, tenant.Namespace, err)
		}

		if rbdService == nil && resolvedServiceID != "" {
			rbdService, err = db.GetManager().TenantServiceDao().GetServiceByID(resolvedServiceID)
			if err != nil {
				logrus.Warnf("get service by resolved service_id %s error: %v", resolvedServiceID, err)
			} else if rbdService != nil {
				serviceAlias = rbdService.ServiceAlias
			}
		}

		if rbdService != nil {
			if rbdService.TenantID != tenant.UUID {
				httputil.ReturnBcodeError(r, w, bcode.ErrRouteNotFound)
				return
			}
			isThirdParty = rbdService.Kind == string(dbmodel.ServiceKindThirdParty)
		}
		if !isThirdParty {
			spec.Selector = map[string]string{"service_alias": serviceAlias}
		}
	}

	if requestedPolicy != "" && rbdService != nil && r.URL.Query().Get("appID") != "" && rbdService.AppID != r.URL.Query().Get("appID") {
		httputil.ReturnError(r, w, 404, "component is not in the requested application")
		return
	}
	// If we got the service and it's a kubeblocks component, use special selector
	if rbdService != nil && rbdService.ExtendMethod == "kubeblocks_component" {
		spec.Selector = kbutil.GenerateKubeBlocksSelector(rbdService.K8sComponentName)
		logrus.Infof("Using KubeBlocks selector for service %s (k8s_component_name: %s)", serviceName, rbdService.K8sComponentName)
	}
	if requestedPolicy != "" && ((isThirdParty && requestedPolicy == "Local") || (rbdService != nil && rbdService.IsVM() && requestedPolicy != "Local")) {
		httputil.ReturnError(r, w, 400, "traffic policy is not supported for this component")
		return
	}
	// Try to get the existing service first
	service, err := k.Services(tenant.Namespace).Get(r.Context(), name, v1.GetOptions{})
	if err == nil && requestedPolicy == "" {
		spec.ExternalTrafficPolicy = service.Spec.ExternalTrafficPolicy
	}
	if requestedPolicy != "" {
		spec.ExternalTrafficPolicy = corev1.ServiceExternalTrafficPolicyType(requestedPolicy)
	}
	if err == nil || errors.IsNotFound(err) {
		candidate := &corev1.Service{ObjectMeta: metav1.ObjectMeta{Labels: map[string]string{"creator": "Rainbond", "tcp": "true", "outer": "true", "service_id": resolvedServiceID}}, Spec: spec}
		if requestedPolicy == "" {
			if policyErr := trafficpolicy.Refresh(candidate); policyErr != nil {
				httputil.ReturnError(r, w, 500, "failed to read TCP policy")
				return
			}
			spec.ExternalTrafficPolicy = candidate.Spec.ExternalTrafficPolicy
		}
	}
	if rbdService != nil && rbdService.IsVM() {
		spec.ExternalTrafficPolicy = corev1.ServiceExternalTrafficPolicyLocal
	}
	mappingCreated := false
	if err != nil {
		if !errors.IsNotFound(err) {
			logrus.Errorf("get route error %s", err.Error())
			httputil.ReturnBcodeError(r, w, bcode.ErrPortExists)
			return
		}
		if routeName != "" {
			httputil.ReturnBcodeError(r, w, bcode.ErrRouteNotFound)
			return
		}
		// Service doesn't exist, create a new one
		logrus.Infof("Service %s does not exist, creating a new service", name)
		labels := make(map[string]string)
		labels["creator"] = "Rainbond"
		labels["tcp"] = "true"
		labels["app_id"] = r.URL.Query().Get("appID")
		labels["service_id"] = resolvedServiceID
		labels["service_alias"] = serviceAlias
		labels["outer"] = "true"
		labels["port"] = apisixRouteStream.Backend.ServicePort.String()
		service = &corev1.Service{
			ObjectMeta: v1.ObjectMeta{
				Labels:      labels,
				Annotations: map[string]string{"rainbond.com/backend-service": serviceName},
				Name:        name,
			},
			Spec: spec,
		}
		const maxRetries = 100
		serviceCreated := false
		for retryCount := 0; retryCount < maxRetries; retryCount++ {
			// 设置服务的 NodePort
			nodePort := service.Spec.Ports[0].NodePort
			// 创建服务
			createdService, createErr := k.Services(tenant.Namespace).Create(r.Context(), service, v1.CreateOptions{})
			err = createErr
			if err != nil {
				if strings.Contains(err.Error(), "provided port is already allocated") {
					if !autoAllocatePort {
						httputil.ReturnBcodeError(r, w, bcode.ErrPortExists)
						return
					}
					// 如果端口已被占用，增加端口号并重新尝试
					logrus.Infof("NodePort %d is already allocated, trying next port...", nodePort)
					nodePort++
					// Update the NodePort in the service spec before retrying
					for i := range service.Spec.Ports {
						service.Spec.Ports[i].NodePort = nodePort
					}
					// Update the service name to include new port
					service.ObjectMeta.Name = fmt.Sprintf("%v-%v", serviceName, nodePort)
					// Port names stay stable when retrying a NodePort allocation.
					continue // 重新尝试创建服务
				} else {
					// 其他错误，返回失败
					logrus.Errorf("create tcp rule func, create svc failure: %s", err.Error())
					httputil.ReturnBcodeError(r, w, &bcode.Code{
						Status:  bcode.ErrServiceCreate.GetStatus(),
						Code:    bcode.ErrServiceCreate.GetCode(),
						Message: fmt.Sprintf("%s: %s", bcode.ErrServiceCreate.Error(), err.Error()),
					})
					return
				}
			}
			service = createdService
			mappingCreated = true
			apisixRouteStream.Match.IngressPort = service.Spec.Ports[0].NodePort
			// 如果创建成功，退出循环
			logrus.Infof("Service created successfully with NodePort %d", nodePort)
			serviceCreated = true
			break
		}
		if !serviceCreated {
			logrus.Errorf("failed to create TCP route after %d retries", maxRetries)
			httputil.ReturnBcodeError(r, w, bcode.ErrPortExists)
			return
		}
	} else {
		// Service exists, update it
		if r.URL.Query().Get("action") == "create" {
			httputil.ReturnBcodeError(r, w, bcode.ErrPortExists)
			return
		}
		if routeName != "" && (resolvedServiceID == "" || service.Labels["tcp"] != "true" || service.Spec.Type != corev1.ServiceTypeNodePort) {
			httputil.ReturnBcodeError(r, w, bcode.ErrRouteNotFound)
			return
		}
		if routeName != "" && (len(service.Spec.Ports) == 0 || service.Spec.Ports[0].NodePort != apisixRouteStream.Match.IngressPort || service.Spec.Ports[0].Port != apisixRouteStream.Backend.ServicePort.IntVal || service.Labels["service_alias"] != serviceAlias) {
			httputil.ReturnError(r, w, 400, "editing a rule cannot change its target or external port")
			return
		}

		if resolvedServiceID != "" && service.Labels["service_id"] != resolvedServiceID {
			logrus.Warnf("refusing to update TCP route Service %s owned by service %q for requested service %q",
				name, service.Labels["service_id"], resolvedServiceID)
			httputil.ReturnBcodeError(r, w, bcode.ErrPortExists)
			return
		}
		logrus.Infof("Service %s already exists, updating it", name)
		spec.ClusterIP = service.Spec.ClusterIP
		spec.ClusterIPs = service.Spec.ClusterIPs
		spec.IPFamilies = service.Spec.IPFamilies
		spec.IPFamilyPolicy = service.Spec.IPFamilyPolicy
		service.Spec = spec
		if service.Annotations == nil {
			service.Annotations = map[string]string{}
		}
		service.Annotations["rainbond.com/backend-service"] = serviceName
		service, err = k.Services(tenant.Namespace).Update(r.Context(), service, v1.UpdateOptions{})
		if err != nil {
			logrus.Errorf("update route error %s", err.Error())
			httputil.ReturnBcodeError(r, w, bcode.ErrPortExists)
			return
		}
		apisixRouteStream.Match.IngressPort = service.Spec.Ports[0].NodePort
	}

	// Add or update the TCP rule in the database
	tcpRule := &dbmodel.TCPRule{
		UUID:                  fmt.Sprintf("%s-%d", resolvedServiceID, apisixRouteStream.Match.IngressPort),
		ExternalTrafficPolicy: string(trafficpolicy.Resolve(string(service.Spec.ExternalTrafficPolicy), rbdService != nil && rbdService.IsVM(), "")),
		Protocol:              portprotocol.Canonical(portprotocol.Transports(protocol)),
		ServiceID:             resolvedServiceID,
		ContainerPort:         int(apisixRouteStream.Backend.ServicePort.IntVal),
		IP:                    "0.0.0.0",
		Port:                  int(apisixRouteStream.Match.IngressPort),
	}
	if err := db.GetManager().TCPRuleDao().ReplaceByIPAndPort(tcpRule); err != nil {
		if mappingCreated {
			uid := service.UID
			if cleanupErr := k.Services(tenant.Namespace).Delete(r.Context(), service.Name, v1.DeleteOptions{Preconditions: &v1.Preconditions{UID: &uid}}); cleanupErr != nil {
				logrus.Errorf("cleanup unsaved TCP mapping %s: %v", service.Name, cleanupErr)
			}
		}
		logrus.Errorf("reconcile tcp rule: %s", err.Error())
		httputil.ReturnBcodeError(r, w, bcode.ErrPortExists)
		return
	}

	if isThirdParty {
		components, err := k8s.Default().RainbondClient.RainbondV1alpha1().ThirdComponents(tenant.Namespace).List(r.Context(), v1.ListOptions{LabelSelector: "service_id=" + resolvedServiceID})
		if err != nil {
			httputil.ReturnBcodeError(r, w, bcode.ErrRouteUpdate)
			return
		}
		for _, component := range components.Items {
			changed := false
			for _, port := range component.Spec.Ports {
				if port.Port == int(apisixRouteStream.Backend.ServicePort.IntVal) && !port.OpenOuter {
					port.OpenOuter = true
					changed = true
				}
			}
			if changed {
				if _, err := k8s.Default().RainbondClient.RainbondV1alpha1().ThirdComponents(tenant.Namespace).Update(r.Context(), &component, v1.UpdateOptions{}); err != nil {
					httputil.ReturnBcodeError(r, w, bcode.ErrRouteUpdate)
					return
				}
			}
		}
	}
	// Return success response with NodePort
	httputil.ReturnSuccess(r, w, service.Spec.Ports[0].NodePort)
	return
}

// UpdateTCPRoute -
func (g Struct) UpdateTCPRoute(w http.ResponseWriter, r *http.Request) {
	//TODO implement me
	panic("implement me")
}

// DeleteTCPRoute -
func (g Struct) DeleteTCPRoute(w http.ResponseWriter, r *http.Request) {
	tenant := r.Context().Value(ctxutil.ContextKey("tenant")).(*dbmodel.Tenants)
	name := chi.URLParam(r, "name")
	requestedName := name
	requestedServiceID := r.URL.Query().Get("service_id")

	k := k8s.Default().Clientset.CoreV1()

	// Get the Service first to verify it exists and log its labels for debugging
	service, err := k.Services(tenant.Namespace).Get(r.Context(), name, v1.GetOptions{})
	if err != nil {
		if errors.IsNotFound(err) {
			service, err = findTCPRouteServiceByNodePort(r.Context(), k.Services(tenant.Namespace), name)
			if err != nil {
				logrus.Errorf("failed to find tcp route service by node port for %s: %v", name, err)
				httputil.ReturnBcodeError(r, w, bcode.ErrRouteDelete)
				return
			}
			if service == nil {
				if err := releaseAbsentTCPRouteRules(requestedName, requestedServiceID); err != nil {
					logrus.Errorf("release already deleted TCP route %s rules: %v", requestedName, err)
					httputil.ReturnBcodeError(r, w, bcode.ErrRouteDelete)
					return
				}
				logrus.Infof("Service %s not found, treating as already deleted", name)
				httputil.ReturnSuccess(r, w, name)
				return
			}
			if requestedServiceID != "" && service.Labels["service_id"] != requestedServiceID {
				if err := releaseAbsentTCPRouteRules(requestedName, requestedServiceID); err != nil {
					logrus.Errorf("release replaced TCP route %s rules: %v", requestedName, err)
					httputil.ReturnBcodeError(r, w, bcode.ErrRouteDelete)
					return
				}
				logrus.Infof("TCP route Service %s now belongs to another service, treating %s as already deleted", service.Name, requestedName)
				httputil.ReturnSuccess(r, w, requestedName)
				return
			}
			logrus.Infof("Service %s not found, fallback to TCP route Service %s by NodePort", name, service.Name)
			name = service.Name
		} else {
			logrus.Errorf("failed to get service %s: %v", name, err)
			httputil.ReturnBcodeError(r, w, bcode.ErrRouteDelete)
			return
		}
	}
	if requestedServiceID != "" && service.Labels["service_id"] != requestedServiceID {
		if err := releaseAbsentTCPRouteRules(requestedName, requestedServiceID); err != nil {
			logrus.Errorf("release replaced TCP route %s rules: %v", requestedName, err)
			httputil.ReturnBcodeError(r, w, bcode.ErrRouteDelete)
			return
		}
		logrus.Infof("TCP route Service %s belongs to another service, treating %s as already deleted", service.Name, requestedName)
		httputil.ReturnSuccess(r, w, requestedName)
		return
	}

	resolvedServiceID := requestedServiceID
	if resolvedServiceID == "" {
		resolvedServiceID = service.Labels["service_id"]
	}
	nodePort := tcpRouteServiceNodePort(service)
	capturedRuleIDs, err := captureTCPRouteRuleIDs(nodePort, "")
	if err != nil {
		logrus.Errorf("capture TCP route %s rules for service %s: %v", name, resolvedServiceID, err)
		httputil.ReturnBcodeError(r, w, bcode.ErrRouteDelete)
		return
	}

	// Log the Service details for debugging
	logrus.Infof("Deleting TCP route Service: %s, labels: %v, port: %v",
		name, service.Labels, service.Spec.Ports[0].Port)

	// Delete the Service
	serviceUID := service.UID
	err = k.Services(tenant.Namespace).Delete(r.Context(), name, v1.DeleteOptions{
		Preconditions: &v1.Preconditions{UID: &serviceUID},
	})
	if err != nil && !errors.IsNotFound(err) {
		logrus.Errorf("delete route error %s", err.Error())
		httputil.ReturnBcodeError(r, w, bcode.ErrRouteDelete)
		return
	}
	if err := db.GetManager().TCPRuleDao().DeleteByRecordIDs(capturedRuleIDs); err != nil {
		logrus.Errorf("release captured TCP route %s rules: %v", name, err)
		httputil.ReturnBcodeError(r, w, bcode.ErrRouteDelete)
		return
	}

	logrus.Infof("Successfully deleted TCP route Service: %s", name)
	httputil.ReturnSuccess(r, w, name)
}

func releaseAbsentTCPRouteRules(routeName, serviceID string) error {
	if serviceID == "" {
		// Old clients do not identify the former owner. Once a NodePort is reused,
		// deleting by port alone could remove the new owner's rule.
		return nil
	}
	nodePort, ok := nodePortFromTCPRouteName(routeName)
	if !ok {
		return nil
	}
	ruleIDs, err := captureTCPRouteRuleIDs(nodePort, serviceID)
	if err != nil {
		return err
	}
	return db.GetManager().TCPRuleDao().DeleteByRecordIDs(ruleIDs)
}

func captureTCPRouteRuleIDs(nodePort int32, serviceID string) ([]uint, error) {
	if nodePort == 0 {
		return nil, nil
	}
	rules, err := db.GetManager().TCPRuleDao().ListByIPAndPort("0.0.0.0", int(nodePort))
	if err != nil {
		return nil, err
	}
	ruleIDs := make([]uint, 0, len(rules))
	for _, rule := range rules {
		if serviceID != "" && rule.ServiceID != serviceID {
			continue
		}
		ruleIDs = append(ruleIDs, rule.ID)
	}
	return ruleIDs, nil
}

func tcpRouteServiceNodePort(service *corev1.Service) int32 {
	for _, port := range service.Spec.Ports {
		if port.NodePort != 0 {
			return port.NodePort
		}
	}
	return 0
}

func findTCPRouteServiceByNodePort(ctx context.Context, services typedcorev1.ServiceInterface, routeName string) (*corev1.Service, error) {
	nodePort, ok := nodePortFromTCPRouteName(routeName)
	if !ok {
		return nil, nil
	}
	list, err := services.List(ctx, v1.ListOptions{
		LabelSelector: "tcp=true,outer=true",
	})
	if err != nil {
		return nil, err
	}
	for i := range list.Items {
		service := &list.Items[i]
		for _, port := range service.Spec.Ports {
			if port.NodePort == nodePort {
				return service.DeepCopy(), nil
			}
		}
	}
	return nil, nil
}

func nodePortFromTCPRouteName(routeName string) (int32, bool) {
	idx := strings.LastIndex(routeName, "-")
	if idx == -1 || idx == len(routeName)-1 {
		return 0, false
	}
	port, err := strconv.ParseInt(routeName[idx+1:], 10, 64)
	if err != nil || port < 1 || port > 65535 {
		return 0, false
	}
	return int32(port), true
}

func removeLeadingDigits(name string) string {
	// 使用正则表达式移除开头的数字
	re := regexp.MustCompile(`^\d+`)
	name = re.ReplaceAllString(name, "")

	// 按照 "-" 切割
	parts := strings.Split(name, "-")

	// 如果切割后长度小于等于1，直接返回空字符串
	if len(parts) <= 1 {
		return ""
	}

	// 如果最后一个部分是 "s"，直接返回整个字符串
	if parts[len(parts)-1] == "s" {
		return name
	}

	// 移除最后一个部分并重新拼接
	return strings.Join(parts[:len(parts)-1], "-")
}

func certManagerRouteName(name string) string {
	parts := strings.SplitN(name, "|", 3)
	if len(parts) >= 2 && parts[1] != "" {
		return parts[1]
	}
	return removeLeadingDigits(name)
}

func newCertManagerCertificateClient() (client.Client, error) {
	scheme := runtime.NewScheme()
	if err := cmapi.AddToScheme(scheme); err != nil {
		return nil, err
	}
	return client.New(config.GetConfigOrDie(), client.Options{Scheme: scheme})
}

func certManagerResourcesForRoute(route *v2.ApisixRoute, appID string, domains []string) (*cmapi.Certificate, *v2.ApisixTls) {
	resourceLabels := map[string]string{"app_id": appID}
	ownerReferences := []v1.OwnerReference{{
		APIVersion: util.APIVersion,
		Kind:       util.ApisixRoute,
		Name:       route.Name,
		UID:        route.UID,
	}}
	certificate := &cmapi.Certificate{
		ObjectMeta: v1.ObjectMeta{
			Name:            route.Name,
			Namespace:       route.Namespace,
			Labels:          resourceLabels,
			OwnerReferences: ownerReferences,
		},
		Spec: cmapi.CertificateSpec{
			DNSNames:   append([]string(nil), domains...),
			SecretName: route.Name,
			IssuerRef: v12.ObjectReference{
				Kind: "ClusterIssuer",
				Name: "letsencrypt-http",
			},
		},
	}
	hosts := make([]v2.HostType, len(domains))
	for i, domain := range domains {
		hosts[i] = v2.HostType(domain)
	}
	tls := &v2.ApisixTls{
		TypeMeta: v1.TypeMeta{
			Kind:       util.ApisixTLS,
			APIVersion: util.APIVersion,
		},
		ObjectMeta: v1.ObjectMeta{
			Name:            route.Name,
			Namespace:       route.Namespace,
			Labels:          map[string]string{"app_id": appID},
			OwnerReferences: append([]v1.OwnerReference(nil), ownerReferences...),
		},
		Spec: &v2.ApisixTlsSpec{
			IngressClassName: "apisix",
			Hosts:            hosts,
			Secret: v2.ApisixSecret{
				Name:      route.Name,
				Namespace: route.Namespace,
			},
		},
	}
	return certificate, tls
}

func mergeResourceLabels(current, desired map[string]string) map[string]string {
	merged := make(map[string]string, len(current)+len(desired))
	for key, value := range current {
		merged[key] = value
	}
	for key, value := range desired {
		merged[key] = value
	}
	return merged
}

func reconcileRouteOwnerReference(current []v1.OwnerReference, desired v1.OwnerReference) []v1.OwnerReference {
	reconciled := make([]v1.OwnerReference, 0, len(current)+1)
	for _, owner := range current {
		if owner.APIVersion == desired.APIVersion && owner.Kind == desired.Kind && owner.Name == desired.Name {
			continue
		}
		reconciled = append(reconciled, owner)
	}
	return append(reconciled, desired)
}

func ensureCertManagerResources(ctx context.Context, certificateClient client.Client, c versionedApisixV2,
	certificate *cmapi.Certificate, tls *v2.ApisixTls) error {
	if err := certificateClient.Create(ctx, certificate); err != nil {
		if !errors.IsAlreadyExists(err) {
			return err
		}
		current := &cmapi.Certificate{}
		if err = certificateClient.Get(ctx, client.ObjectKeyFromObject(certificate), current); err != nil {
			return err
		}
		labels := mergeResourceLabels(current.Labels, certificate.Labels)
		ownerReferences := reconcileRouteOwnerReference(current.OwnerReferences, certificate.OwnerReferences[0])
		spec := *certificate.Spec.DeepCopy()
		if !reflect.DeepEqual(current.Labels, labels) ||
			!reflect.DeepEqual(current.OwnerReferences, ownerReferences) ||
			!reflect.DeepEqual(current.Spec, spec) {
			current.Labels = labels
			current.OwnerReferences = ownerReferences
			current.Spec = spec
			if err = certificateClient.Update(ctx, current); err != nil {
				return err
			}
		}
	}

	if _, err := c.ApisixTlses(tls.Namespace).Create(ctx, tls, v1.CreateOptions{}); err != nil {
		if !errors.IsAlreadyExists(err) {
			return err
		}
		current, getErr := c.ApisixTlses(tls.Namespace).Get(ctx, tls.Name, v1.GetOptions{})
		if getErr != nil {
			return getErr
		}
		labels := mergeResourceLabels(current.Labels, tls.Labels)
		ownerReferences := reconcileRouteOwnerReference(current.OwnerReferences, tls.OwnerReferences[0])
		spec := tls.Spec.DeepCopy()
		if current.Spec != nil && current.Spec.Client != nil && spec.Client == nil {
			spec.Client = current.Spec.Client.DeepCopy()
		}
		if !reflect.DeepEqual(current.Labels, labels) ||
			!reflect.DeepEqual(current.OwnerReferences, ownerReferences) ||
			!reflect.DeepEqual(current.Spec, spec) {
			current.Labels = labels
			current.OwnerReferences = ownerReferences
			current.Spec = spec
			if _, err = c.ApisixTlses(tls.Namespace).Update(ctx, current, v1.UpdateOptions{}); err != nil {
				return err
			}
		}
	}
	return nil
}

func deleteCertManagerResources(ctx context.Context, certificateClient client.Client, c versionedApisixV2,
	namespace, name string) error {
	certificate := &cmapi.Certificate{ObjectMeta: v1.ObjectMeta{Name: name, Namespace: namespace}}
	if err := certificateClient.Delete(ctx, certificate); err != nil && !errors.IsNotFound(err) {
		return err
	}
	if err := c.ApisixTlses(namespace).Delete(ctx, name, v1.DeleteOptions{}); err != nil && !errors.IsNotFound(err) {
		return err
	}
	return nil
}

// CheckCertManager reports whether the cert-manager Certificate CRD is installed.
func (g Struct) CheckCertManager(w http.ResponseWriter, r *http.Request) {
	// 创建 Kubernetes 客户端
	kubeConfig := config.GetConfigOrDie()
	apiextensionsClient, err := clientset.NewForConfig(kubeConfig)
	if err != nil {
		logrus.Errorf("failed to create apiextensions client: %v", err)
		httputil.ReturnError(r, w, 500, fmt.Sprintf("failed to create apiextensions client: %v", err))
		return
	}

	// 检查 certificates.cert-manager.io CRD 是否存在
	crdName := "certificates.cert-manager.io"
	_, err = apiextensionsClient.ApiextensionsV1().CustomResourceDefinitions().Get(r.Context(), crdName, metav1.GetOptions{})
	if err != nil {
		if k8sErrors.IsNotFound(err) {
			// CRD 不存在
			httputil.ReturnSuccess(r, w, map[string]interface{}{
				"exists":  false,
				"message": "Certificate CRD not found. cert-manager may not be installed.",
			})
			return
		}
		// 其他错误
		logrus.Errorf("error checking Certificate CRD: %v", err)
		httputil.ReturnError(r, w, 500, fmt.Sprintf("error checking Certificate CRD: %v", err))
		return
	}

	// CRD 存在
	httputil.ReturnSuccess(r, w, map[string]interface{}{
		"exists":  true,
		"message": "Certificate CRD exists. cert-manager is installed.",
	})
}

// CreateCertManager creates cert-manager resources and updates apisix route labels
func (g Struct) CreateCertManager(w http.ResponseWriter, r *http.Request) {
	tenant := r.Context().Value(ctxutil.ContextKey("tenant")).(*dbmodel.Tenants)
	// Parse request body
	var req struct {
		RouteName   string   `json:"route_name"`
		Domains     []string `json:"domains"`
		RegionAppID string   `json:"region_app_id"`
	}
	if err := httputil.ReadEntity(r, &req); err != nil {
		httputil.ReturnError(r, w, 400, err.Error())
		return
	}
	// Validate request
	if len(req.Domains) == 0 {
		httputil.ReturnError(r, w, 400, "domains cannot be empty")
		return
	}
	req.RouteName = certManagerRouteName(req.RouteName)
	c := k8s.Default().ApiSixClient.ApisixV2()
	route, err := c.ApisixRoutes(tenant.Namespace).Get(r.Context(), req.RouteName, v1.GetOptions{})
	if err != nil {
		logrus.Errorf("get apisix route error: %v", err)
		httputil.ReturnError(r, w, 500, fmt.Sprintf("get apisix route error: %v", err))
		return
	}
	if routeAppID := route.Labels["app_id"]; routeAppID != "" && routeAppID != req.RegionAppID {
		httputil.ReturnError(r, w, http.StatusConflict, "route belongs to another application")
		return
	}

	hosts := make([]v2.HostType, len(req.Domains))
	for i, domain := range req.Domains {
		hosts[i] = v2.HostType(domain)
	}

	// Check for domain conflicts across all namespaces
	if err := util.CheckDomainConflict(r.Context(), hosts, tenant.Namespace, req.RouteName); err != nil {
		logrus.Errorf("domain conflict detected: %s", err.Error())
		httputil.ReturnError(r, w, http.StatusConflict, fmt.Sprintf("domain conflict: %v", err))
		return
	}

	certificateClient, err := newCertManagerCertificateClient()
	if err != nil {
		logrus.Errorf("failed to create cert-manager client: %v", err)
		httputil.ReturnError(r, w, 500, fmt.Sprintf("failed to create cert-manager client: %v", err))
		return
	}
	certificate, tls := certManagerResourcesForRoute(route, req.RegionAppID, req.Domains)
	if err = ensureCertManagerResources(r.Context(), certificateClient, c, certificate, tls); err != nil {
		logrus.Errorf("reconcile cert-manager resources error: %v", err)
		httputil.ReturnError(r, w, 500, fmt.Sprintf("reconcile cert-manager resources error: %v", err))
		return
	}

	// Add or update cert-manager label
	if route.Labels == nil {
		route.Labels = make(map[string]string)
	}
	route.Labels["cert-manager-enabled"] = "true"

	// Update the route
	_, err = c.ApisixRoutes(tenant.Namespace).Update(r.Context(), route, v1.UpdateOptions{})
	if err != nil {
		logrus.Errorf("update apisix route error: %v", err)
		httputil.ReturnError(r, w, 500, fmt.Sprintf("update apisix route error: %v", err))
		return
	}

	httputil.ReturnSuccess(r, w, nil)
}

// GetCertManager 获取证书管理器信息
func (g Struct) GetCertManager(w http.ResponseWriter, r *http.Request) {
	tenant := r.Context().Value(ctxutil.ContextKey("tenant")).(*dbmodel.Tenants)

	// 定义响应结构
	type CertificateInfo struct {
		Domains     []string  `json:"domains"`      // 域名列表
		Status      string    `json:"status"`       // 签发状态
		ExpiryDate  time.Time `json:"expiry_date"`  // 过期时间
		AutoRenew   bool      `json:"auto_renew"`   // 自动续签
		IssueDetail string    `json:"issue_detail"` // 签发详情
		Name        string    `json:"name"`         // 证书名称
	}

	// 设置 scheme
	scheme := runtime.NewScheme()
	if err := cmapi.AddToScheme(scheme); err != nil {
		logrus.Errorf("failed to add cert-manager scheme: %v", err)
		httputil.ReturnError(r, w, 500, fmt.Sprintf("failed to add cert-manager scheme: %v", err))
		return
	}
	// 添加 ACME scheme
	if err := v13.AddToScheme(scheme); err != nil {
		logrus.Errorf("failed to add acme scheme: %v", err)
		httputil.ReturnError(r, w, 500, fmt.Sprintf("failed to add acme scheme: %v", err))
		return
	}

	// 创建 k8s 客户端
	kubeConfig := config.GetConfigOrDie()
	k8sClient, err := client.New(kubeConfig, client.Options{Scheme: scheme})
	if err != nil {
		logrus.Errorf("failed to create k8s client: %v", err)
		httputil.ReturnError(r, w, 500, fmt.Sprintf("failed to create k8s client: %v", err))
		return
	}

	// 获取 app_id 参数
	appID := r.URL.Query().Get("region_app_id")
	if appID == "" {
		httputil.ReturnError(r, w, 400, "region_app_id is required")
		return
	}

	selector, _ := labels.Parse(labels.FormatLabels(map[string]string{
		"app_id": appID,
	}))

	// 获取证书列表
	certList := &cmapi.CertificateList{}
	err = k8sClient.List(r.Context(), certList, &client.ListOptions{
		Namespace:     tenant.Namespace,
		LabelSelector: selector,
	})

	if err != nil {
		logrus.Errorf("list certificates error: %v", err)
		httputil.ReturnError(r, w, 500, fmt.Sprintf("list certificates error: %v", err))
		return
	}

	// 获取所有的 Challenge 资源
	challengeList := &v13.ChallengeList{}
	err = k8sClient.List(r.Context(), challengeList, &client.ListOptions{
		Namespace: tenant.Namespace,
	})
	if err != nil {
		logrus.Errorf("list challenges error: %v", err)
		httputil.ReturnError(r, w, 500, fmt.Sprintf("list challenges error: %v", err))
		return
	}

	// 创建 Challenge 映射表
	challengeMap := make(map[string]*v13.Challenge)
	for i := range challengeList.Items {
		challenge := &challengeList.Items[i]
		// 提取基础名称（去除后缀）
		baseName := extractBaseName(challenge.Name)
		challengeMap[baseName] = challenge
	}

	// 构建响应信息列表
	var certInfoList []CertificateInfo
	for _, cert := range certList.Items {
		certInfo := CertificateInfo{
			Name:      cert.Name,
			Domains:   cert.Spec.DNSNames,
			AutoRenew: true, // cert-manager 默认会自动续签
		}

		// 获取证书状态
		if len(cert.Status.Conditions) > 0 {
			for _, condition := range cert.Status.Conditions {
				if condition.Type == cmapi.CertificateConditionReady {
					certInfo.Status = string(condition.Status)
					certInfo.IssueDetail = condition.Message
					break
				}
			}
		}

		// 获取过期时间
		if cert.Status.NotAfter != nil {
			certInfo.ExpiryDate = cert.Status.NotAfter.Time
		}

		// 查找对应的 Challenge 并补充详细信息
		if challenge, exists := challengeMap[cert.Name]; exists {
			// 如果证书未就绪，使用 Challenge 的状态信息
			if certInfo.Status != "True" {
				certInfo.IssueDetail = fmt.Sprintf("%s: %s",
					challenge.Status.State,
					challenge.Status.Reason)

				// 如果有详细错误信息，添加到详情中
				if challenge.Status.Processing {
					certInfo.IssueDetail = fmt.Sprintf("%v\nProcessing: %v", certInfo.IssueDetail, challenge.Status.Presented)
				}
			}
		}

		certInfoList = append(certInfoList, certInfo)
	}

	httputil.ReturnSuccess(r, w, certInfoList)
}

// DeleteCertManager deletes cert-manager resources for a route or domain set.
func (g Struct) DeleteCertManager(w http.ResponseWriter, r *http.Request) {
	// 从上下文中获取租户信息
	tenant := r.Context().Value(ctxutil.ContextKey("tenant")).(*dbmodel.Tenants)

	// 解析请求参数
	RouteName := r.URL.Query().Get("route_name")
	regionAppID := r.URL.Query().Get("region_app_id")
	domains := parseCertManagerDomains(r.URL.Query().Get("domains"))

	// 验证请求参数
	if RouteName == "" && len(domains) == 0 {
		httputil.ReturnError(r, w, 400, "route_name or domains is required")
		return
	}
	if len(domains) > 0 && regionAppID == "" {
		httputil.ReturnError(r, w, 400, "region_app_id is required")
		return
	}

	if RouteName != "" {
		RouteName = certManagerRouteName(RouteName)
	}

	// 删除 Certificate 资源
	scheme := runtime.NewScheme()
	_ = cmapi.AddToScheme(scheme)
	kubeConfig := config.GetConfigOrDie()
	k8sClient, err := client.New(kubeConfig, client.Options{Scheme: scheme})
	if err != nil {
		logrus.Errorf("failed to create k8s client: %v", err)
		httputil.ReturnError(r, w, 500, fmt.Sprintf("failed to create k8s client: %v", err))
		return
	}

	c := k8s.Default().ApiSixClient.ApisixV2()
	if len(domains) > 0 {
		if err = deleteCertificatesByDomains(r.Context(), k8sClient, c, tenant.Namespace, regionAppID, domains); err != nil {
			logrus.Errorf("delete certificate by domains error: %v", err)
			httputil.ReturnError(r, w, 500, fmt.Sprintf("delete certificate by domains error: %v", err))
			return
		}
		if err = clearCertManagerLabelsByDomains(r.Context(), c, tenant.Namespace, domains); err != nil {
			logrus.Errorf("clear route cert-manager labels error: %v", err)
			httputil.ReturnError(r, w, 500, fmt.Sprintf("clear route cert-manager labels error: %v", err))
			return
		}
		httputil.ReturnSuccess(r, w, nil)
		return
	}

	// 删除 Certificate
	cert := &cmapi.Certificate{
		ObjectMeta: v1.ObjectMeta{
			Name:      RouteName,
			Namespace: tenant.Namespace,
		},
	}
	err = k8sClient.Delete(r.Context(), cert)
	if err != nil && !errors.IsNotFound(err) {
		logrus.Errorf("delete certificate error: %v", err)
		httputil.ReturnError(r, w, 500, fmt.Sprintf("delete certificate error: %v", err))
		return
	}

	// 删除 ApisixTls 资源
	err = c.ApisixTlses(tenant.Namespace).Delete(r.Context(), RouteName, v1.DeleteOptions{})
	if err != nil && !errors.IsNotFound(err) {
		logrus.Errorf("delete apisix tls error: %v", err)
		httputil.ReturnError(r, w, 500, fmt.Sprintf("delete apisix tls error: %v", err))
		return
	}

	// 更新 ApisixRoute，移除 cert-manager 标签
	route, err := c.ApisixRoutes(tenant.Namespace).Get(r.Context(), RouteName, v1.GetOptions{})
	if err != nil {
		if errors.IsNotFound(err) {
			// 如果路由不存在，返回成功
			httputil.ReturnSuccess(r, w, nil)
			return
		}
		logrus.Errorf("get apisix route error: %v", err)
		httputil.ReturnError(r, w, 500, fmt.Sprintf("get apisix route error: %v", err))
		return
	}

	// 移除 cert-manager 标签
	if route.Labels != nil {
		delete(route.Labels, "cert-manager-enabled")

		// 更新路由
		_, err = c.ApisixRoutes(tenant.Namespace).Update(r.Context(), route, v1.UpdateOptions{})
		if err != nil {
			logrus.Errorf("update apisix route error: %v", err)
			httputil.ReturnError(r, w, 500, fmt.Sprintf("update apisix route error: %v", err))
			return
		}
	}

	httputil.ReturnSuccess(r, w, nil)
}

// extractBaseName 从 Challenge 名称中提取基础名称
func extractBaseName(challengeName string) string {
	// 按照 "-" 分割
	parts := strings.Split(challengeName, "-")

	// 如果部分数量小于4，返回原始名称
	if len(parts) < 4 {
		return challengeName
	}

	// 移除最后三个部分（数字后缀）
	return strings.Join(parts[:len(parts)-3], "-")
}

func parseCertManagerDomains(raw string) []string {
	if raw == "" {
		return nil
	}
	parts := strings.Split(raw, ",")
	domains := make([]string, 0, len(parts))
	for _, part := range parts {
		domain := strings.TrimSpace(part)
		if domain == "" {
			continue
		}
		domains = append(domains, domain)
	}
	return domains
}

func hasMatchingCertManagerDomain(certDomains []string, routeDomains []string) bool {
	for _, certDomain := range certDomains {
		for _, routeDomain := range routeDomains {
			if certManagerDomainsConflict(certDomain, routeDomain) {
				return true
			}
		}
	}
	return false
}

func certManagerDomainsConflict(domain1, domain2 string) bool {
	return domain1 == domain2
}

func routeMatchesCertManagerDomains(route *v2.ApisixRoute, domains []string) bool {
	if route == nil || len(domains) == 0 {
		return false
	}
	for _, httpRoute := range route.Spec.HTTP {
		if hasMatchingCertManagerDomain(httpRoute.Match.Hosts, domains) {
			return true
		}
	}
	return false
}

func deleteCertificatesByDomains(ctx context.Context, k8sClient client.Client, c versionedApisixV2, namespace, regionAppID string, domains []string) error {
	selector, _ := labels.Parse(labels.FormatLabels(map[string]string{
		"app_id": regionAppID,
	}))
	certList := &cmapi.CertificateList{}
	if err := k8sClient.List(ctx, certList, &client.ListOptions{
		Namespace:     namespace,
		LabelSelector: selector,
	}); err != nil {
		return err
	}

	for i := range certList.Items {
		cert := &certList.Items[i]
		if !hasMatchingCertManagerDomain(cert.Spec.DNSNames, domains) {
			continue
		}
		if err := k8sClient.Delete(ctx, cert); err != nil && !errors.IsNotFound(err) {
			return err
		}
		if err := c.ApisixTlses(namespace).Delete(ctx, cert.Name, v1.DeleteOptions{}); err != nil && !errors.IsNotFound(err) {
			return err
		}
	}
	return nil
}

func clearCertManagerLabelsByDomains(ctx context.Context, c versionedApisixV2, namespace string, domains []string) error {
	routeList, err := c.ApisixRoutes(namespace).List(ctx, v1.ListOptions{})
	if err != nil {
		return err
	}
	for i := range routeList.Items {
		route := &routeList.Items[i]
		if !routeMatchesCertManagerDomains(route, domains) || route.Labels == nil {
			continue
		}
		if _, ok := route.Labels["cert-manager-enabled"]; !ok {
			continue
		}
		delete(route.Labels, "cert-manager-enabled")
		if _, err := c.ApisixRoutes(namespace).Update(ctx, route, v1.UpdateOptions{}); err != nil {
			return err
		}
	}
	return nil
}

type versionedApisixV2 = apisixclientv2.ApisixV2Interface

// 新增：label key 合法化函数
func sanitizeLabelKey(key string) string {
	// 这里将 * 替换为 wildcard
	key = strings.ReplaceAll(key, "*", "wildcard")
	return key
}
