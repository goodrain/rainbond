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

// 文件说明：
// 该文件包含与 Kubernetes 资源相关的服务构建功能，包括服务、Ingress 和 Secret 的创建和应用。
// 它定义了 `AppServiceBuild` 类型及其方法，用于根据服务 ID 和其他信息构建和配置 Kubernetes 服务。
// 文件中提供的功能包括服务、Ingress 和 Secret 的创建、规则应用、插件端口映射等。
// 主要的类型和函数如下：
// - `AppServiceBuild`：服务构建器类型，包含构建 Kubernetes 资源所需的属性和方法。
// - `AppServiceBuilder`：用于创建 `AppServiceBuild` 实例的工厂方法。
// - `Build`：构建 Kubernetes 服务、Ingress 和 Secret 的方法。
// - `ApplyRules`：应用 HTTP 和 TCP 规则的方法。
// - `CreateUpstreamPluginMappingPort`：检查和创建插件端口映射的方法。
// - `CreateUpstreamPluginMappingService`：在服务中添加插件映射标签的方法。
// - `BuildOnPort`：在指定端口上创建服务的方法。
// - `createServiceAnnotations`：创建服务注释的方法。
// 本文件还包含对服务、Ingress 和 Secret 的创建、配置及其与 HTTP/TCP 规则的应用逻辑。

package conversion

import (
	"context"
	"fmt"
	"os"
	"sort"
	"strconv"
	"strings"

	v2 "github.com/apache/apisix-ingress-controller/pkg/kube/apisix/apis/config/v2"
	"github.com/goodrain/rainbond/api/util"
	k8s2 "github.com/goodrain/rainbond/pkg/component/k8s"
	kbutil "github.com/goodrain/rainbond/util/kubeblocks"
	"github.com/goodrain/rainbond/util/portprotocol"
	"github.com/goodrain/rainbond/util/trafficpolicy"
	"github.com/google/uuid"

	"github.com/goodrain/rainbond/db"
	"github.com/goodrain/rainbond/db/model"
	v1 "github.com/goodrain/rainbond/worker/appm/types/v1"
	"github.com/sirupsen/logrus"
	corev1 "k8s.io/api/core/v1"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/apimachinery/pkg/util/intstr"
)

// createDefaultDomain create default domain
func createDefaultDomain(tenantName, serviceAlias string, servicePort int) string {
	exDomain := os.Getenv("EX_DOMAIN")
	if exDomain == "" {
		return ""
	}
	if strings.Contains(exDomain, ":") {
		exDomain = strings.Split(exDomain, ":")[0]
	}
	if exDomain[0] == '.' {
		exDomain = exDomain[1:]
	}
	exDomain = strings.TrimSpace(exDomain)
	return fmt.Sprintf("%d.%s.%s.%s", servicePort, serviceAlias, tenantName, exDomain)
}

func outerServiceExternalTrafficPolicy(service *model.TenantServices) corev1.ServiceExternalTrafficPolicy {
	if service != nil && service.IsVM() {
		return corev1.ServiceExternalTrafficPolicyLocal
	}
	return corev1.ServiceExternalTrafficPolicyCluster
}

// TenantServiceRegist conv inner and outer service regist
func TenantServiceRegist(as *v1.AppService, dbmanager db.Manager) error {
	builder, err := AppServiceBuilder(as.ServiceID, string(as.ServiceType), dbmanager, as)
	if err != nil {
		logrus.Error("create k8s service builder error.", err.Error())
		return err
	}

	k8s, err := builder.Build(as)
	if err != nil {
		logrus.Error("error creating app service: ", err.Error())
		return err
	}
	if k8s == nil {
		return nil
	}
	for _, service := range k8s.Services {
		as.SetService(service)
	}
	for _, ing := range k8s.Ingresses {
		as.SetIngress(ing)
	}
	for _, sec := range k8s.Secrets {
		as.SetSecret(sec)
	}
	for _, route := range k8s.APISixRoute {
		_, createErr := k8s2.Default().ApiSixClient.ApisixV2().
			ApisixRoutes(as.GetNamespace()).
			Create(context.Background(), route, metav1.CreateOptions{})
		if createErr != nil {
			logrus.Errorf("failed to create ApisixRoute %s: %v\n", route.Name, createErr)
		} else {
			logrus.Infof("successfully created ApisixRoute %s.\n", route.Name)
		}
	}
	return nil
}

// AppServiceBuild has the ability to build k8s service, ingress and secret
type AppServiceBuild struct {
	serviceID, eventID string
	tenant             *model.Tenants
	service            *model.TenantServices
	appService         *v1.AppService
	replicationType    string
	dbmanager          db.Manager
}

// AppServiceBuilder returns a AppServiceBuild
func AppServiceBuilder(serviceID, replicationType string, dbmanager db.Manager, as *v1.AppService) (*AppServiceBuild, error) {
	service, err := dbmanager.TenantServiceDao().GetServiceByID(serviceID)
	if err != nil {
		return nil, fmt.Errorf("find service error. %v", err.Error())
	}
	if service == nil {
		return nil, fmt.Errorf("did not find the TenantService corresponding to ServiceID(%s)", serviceID)
	}

	tenant, err := dbmanager.TenantDao().GetTenantByUUID(service.TenantID)
	if err != nil {
		return nil, fmt.Errorf("find tenant error. %v", err.Error())
	}
	if tenant == nil {
		return nil, fmt.Errorf("did not find the Tenant corresponding to ServiceID(%s)", serviceID)
	}

	return &AppServiceBuild{
		serviceID:       serviceID,
		dbmanager:       dbmanager,
		service:         service,
		tenant:          tenant,
		replicationType: replicationType,
		appService:      as,
	}, nil
}

// Build builds service, ingress and secret for each port
func (a *AppServiceBuild) Build(as *v1.AppService) (*v1.K8sResources, error) {
	ports, err := a.dbmanager.TenantServicesPortDao().GetPortsByServiceID(a.serviceID)
	if err != nil {
		return nil, fmt.Errorf("find service port from db error %s", err.Error())
	}
	crt, err := checkUpstreamPluginRelation(a.serviceID, a.dbmanager)
	if err != nil {
		return nil, fmt.Errorf("get service upstream plugin relation error, %s", err.Error())
	}
	pp := make(map[int32]int)
	if crt {
		pluginPorts, err := a.dbmanager.TenantServicesStreamPluginPortDao().GetPluginMappingPorts(
			a.serviceID)
		if err != nil {
			return nil, fmt.Errorf("find upstream plugin mapping port error, %s", err.Error())
		}
		ports, pp, err = a.CreateUpstreamPluginMappingPort(ports, pluginPorts)
		if err != nil {
			logrus.Errorf("create mapping port failure %s", err.Error())
		}
	}

	var services []*corev1.Service
	var ingresses []interface{}
	var apiSixRoutes []*v2.ApisixRoute
	var secrets []*corev1.Secret
	var innerService []*model.TenantServicesPort

	if len(ports) > 0 {
		for i := range ports {
			port := ports[i]
			if *port.IsInnerService {
				innerService = append(innerService, port)
			}
			{ // Persisted gateway mappings are independent of the component default switch.
				route, svc := a.generateOuterDomain(as, port)
				if route != nil {
					apiSixRoutes = append(apiSixRoutes, route)
				}
				if svc != nil {
					services = append(services, svc...)
				}
			}
		}
	}
	if len(innerService) > 0 {
		services = append(services, a.createInnerService(innerService))
	}
	// build stateful service
	if a.replicationType == model.TypeStatefulSet {
		services = append(services, a.createStatefulService(ports))
	}
	if crt {
		services, _ = a.CreateUpstreamPluginMappingService(services, pp)
	}

	return &v1.K8sResources{
		Services:    services,
		Secrets:     secrets,
		Ingresses:   ingresses,
		APISixRoute: apiSixRoutes,
	}, nil
}

// CreateUpstreamPluginMappingPort 检查是否存在upstream插件，接管入口网络
func (a *AppServiceBuild) CreateUpstreamPluginMappingPort(
	ports []*model.TenantServicesPort,
	pluginPorts []*model.TenantServicesStreamPluginPort,
) (
	[]*model.TenantServicesPort,
	map[int32]int,
	error) {
	//start from 65301
	pp := make(map[int32]int)
	for i := range ports {
		port := ports[i]
		for _, pport := range pluginPorts {
			if pport.ContainerPort == port.ContainerPort {
				pp[int32(pport.PluginPort)] = port.ContainerPort
				port.ContainerPort = pport.PluginPort
				port.MappingPort = pport.PluginPort
			}
		}
	}
	return ports, pp, nil
}

// CreateUpstreamPluginMappingService 增加service plugin mapport 标签
func (a *AppServiceBuild) CreateUpstreamPluginMappingService(services []*corev1.Service,
	pp map[int32]int) ([]*corev1.Service, error) {
	for _, service := range services {
		logrus.Debugf("map is %v, port is %v, origin_port is %d",
			pp,
			service.Spec.Ports[0].Port,
			pp[service.Spec.Ports[0].Port])
		service.Labels["origin_port"] = fmt.Sprintf("%d", pp[service.Spec.Ports[0].Port])
	}
	return services, nil
}

// BuildOnPort 指定端口创建Service
func (a *AppServiceBuild) BuildOnPort(p int, isOut bool) (*corev1.Service, error) {
	port, err := a.dbmanager.TenantServicesPortDao().GetPort(a.serviceID, p)
	if err != nil {
		return nil, fmt.Errorf("find service port from db error %s", err.Error())
	}
	if port != nil {
		if !isOut && *port.IsInnerService {
			return a.createInnerService([]*model.TenantServicesPort{port}), nil
		}
	}
	return nil, fmt.Errorf("tenant service port %d is not exist", p)
}

// createServiceAnnotations create service annotation
func (a *AppServiceBuild) createServiceAnnotations() map[string]string {
	var annotations = make(map[string]string)
	if a.service.Replicas <= 1 {
		annotations["rainbond.com/tolerate-unready-endpoints"] = "true"
	}
	return annotations
}

func (a *AppServiceBuild) createInnerService(ports []*model.TenantServicesPort) *corev1.Service {
	var service corev1.Service
	service.Name = ports[0].K8sServiceName
	service.Namespace = a.appService.GetNamespace()
	service.Labels = a.appService.GetCommonLabels(map[string]string{
		"service_type": "inner",
		"name":         a.service.ServiceAlias + "Service",
		"version":      a.service.DeployVersion,
	})
	if a.service.Replicas <= 1 {
		service.Labels["rainbond.com/tolerate-unready-endpoints"] = "true"
	}
	service.Annotations = a.createServiceAnnotations()
	var servicePorts []corev1.ServicePort
	for _, port := range ports {
		mappingPort := port.MappingPort
		if mappingPort == 0 {
			mappingPort = port.ContainerPort
		}
		for _, transport := range portprotocol.Transports(port.Protocol) {
			nameProtocol := port.Protocol
			if len(portprotocol.Transports(port.Protocol)) > 1 {
				nameProtocol = strings.ToLower(string(transport))
			}
			servicePorts = append(servicePorts, corev1.ServicePort{
				Name:     generateSVCPortName(nameProtocol, port.ContainerPort),
				Protocol: transport, Port: int32(mappingPort), TargetPort: intstr.FromInt(port.ContainerPort),
			})
		}
		service.Labels[fmt.Sprintf("port_protocol_%v", mappingPort)] = strings.ReplaceAll(port.Protocol, "+", "-")
	}
	spec := corev1.ServiceSpec{
		Ports: servicePorts,
	}
	if a.appService.ServiceKind != model.ServiceKindThirdParty {
		spec.Selector = map[string]string{"name": a.service.ServiceAlias}
		// check if service type is kubeblocks, if is, generate kubeblocks selector
		if a.appService.ServiceType == v1.TypeKubeBlocks {
			spec.Selector = kbutil.GenerateKubeBlocksSelector(a.service.K8sComponentName)
		}
	}
	service.Spec = spec
	return &service
}

func (a *AppServiceBuild) createStatefulService(ports []*model.TenantServicesPort) *corev1.Service {
	var service corev1.Service
	service.Name = a.appService.GetK8sWorkloadName()
	service.Namespace = a.appService.GetNamespace()
	service.Labels = a.appService.GetCommonLabels(map[string]string{
		"service_type": "stateful",
		"name":         a.service.ServiceAlias + "ServiceStateful",
	})
	var serviceports []corev1.ServicePort
	for _, p := range ports {
		mappingPort := p.MappingPort
		if mappingPort == 0 {
			mappingPort = p.ContainerPort
		}
		for _, transport := range portprotocol.Transports(p.Protocol) {
			serviceports = append(serviceports, corev1.ServicePort{
				Name:     generateSVCPortName(strings.ToLower(string(transport)), p.ContainerPort),
				Protocol: transport, Port: int32(mappingPort), TargetPort: intstr.FromInt(p.ContainerPort),
			})
		}
	}
	spec := corev1.ServiceSpec{
		Ports:                    serviceports,
		Selector:                 map[string]string{"name": a.service.ServiceAlias},
		ClusterIP:                "None",
		PublishNotReadyAddresses: true,
	}
	service.Spec = spec
	service.Annotations = map[string]string{"service.alpha.kubernetes.io/tolerate-unready-endpoints": "true"}
	return &service
}

func (a *AppServiceBuild) createSecret(rule *model.HTTPRule, name, namespace string, labels map[string]string) (*corev1.Secret, error) {
	if rule.CertificateID == "" {
		return nil, nil
	}
	cert, err := a.dbmanager.CertificateDao().GetCertificateByID(rule.CertificateID)
	if err != nil {
		return nil, fmt.Errorf("cant not get certificate by id(%s): %v", rule.CertificateID, err)
	}
	if cert == nil || strings.TrimSpace(cert.Certificate) == "" || strings.TrimSpace(cert.PrivateKey) == "" {
		return nil, fmt.Errorf("rule id: %s; certificate not found", rule.UUID)
	}
	return &corev1.Secret{
		ObjectMeta: createIngressMeta(name, namespace, labels),
		Data: map[string][]byte{
			"tls.crt": []byte(cert.Certificate),
			"tls.key": []byte(cert.PrivateKey),
		},
		Type: corev1.SecretTypeOpaque,
	}, nil
}

func createIngressMeta(name, namespace string, labels map[string]string) metav1.ObjectMeta {
	return metav1.ObjectMeta{
		Name:      name,
		Namespace: namespace,
		Labels:    labels,
	}
}

func generateSVCPortName(protocol string, containerPort int) string {
	protocols := map[string]struct{}{
		"http":  {},
		"https": {},
		"tcp":   {},
		"grpc":  {},
		"udp":   {},
		"mysql": {},
	}
	if _, ok := protocols[strings.ToLower(protocol)]; !ok {
		protocol = "tcp"
	}
	return fmt.Sprintf("%s-%d", strings.ToLower(protocol), containerPort)
}

func generatedHTTPRouteLabels(as *v1.AppService, containerPort int, domain string) map[string]string {
	labels := as.GetCommonLabels(map[string]string{
		"port":           strconv.Itoa(containerPort),
		"component_sort": as.ServiceAlias,
	})
	labels[as.ServiceAlias] = "service_alias"
	labels[domain] = "host"
	return labels
}

func (a *AppServiceBuild) generateOuterDomain(as *v1.AppService, port *model.TenantServicesPort) (outerRoutes *v2.ApisixRoute, outerSVC []*corev1.Service) {
	httpRules, err := a.dbmanager.HTTPRuleDao().GetHTTPRuleByServiceIDAndContainerPort(as.ServiceID, port.ContainerPort)
	if err != nil {
		logrus.Infof("Can't get HTTPRule corresponding to ServiceID(%s): %v", as.ServiceID, err)
	}
	tcpRules, err := a.dbmanager.TCPRuleDao().GetTCPRuleByServiceIDAndContainerPort(as.ServiceID, port.ContainerPort)
	if err != nil {
		logrus.Infof("Can't get HTTPRule corresponding to ServiceID(%s): %v", as.ServiceID, err)
	}
	// create http ingresses
	logrus.Debugf("find %d count http rule", len(httpRules))
	if len(httpRules) > 0 && port.Protocol == "http" && port.IsOuterService != nil && *port.IsOuterService {
		httpRule := httpRules[0]
		routes, err := k8s2.Default().ApiSixClient.ApisixV2().ApisixRoutes(as.GetNamespace()).List(
			context.Background(),
			metav1.ListOptions{
				LabelSelector: as.ServiceAlias + "=service_alias" + ",port=" + strconv.Itoa(port.ContainerPort),
			},
		)
		if err != nil {
			logrus.Errorf("generate outer domain list apisixRoute failure: %v", err)
		} else {
			if routes != nil && len(routes.Items) > 0 {
				logrus.Infof("%v route num > 0, not create", as.ServiceAlias)
			} else {
				ruleConfigs, _ := db.GetManager().GwRuleConfigDao().ListByRuleID(httpRule.UUID)
				webSocket := false
				if ruleConfigs != nil {
					for _, ruleConfig := range ruleConfigs {
						if ruleConfig.Key == "set-header-WebSocket" && ruleConfig.Value == "True" {
							webSocket = true
						}
					}
				}
				labels := generatedHTTPRouteLabels(as, port.ContainerPort, httpRule.Domain)

				routeName := httpRule.Domain + "/*"
				routeName = strings.ReplaceAll(routeName, "/", "p-p")
				routeName = strings.ReplaceAll(routeName, "*", "s-s")
				weight := 100
				apisixRouteHTTP := v2.ApisixRouteHTTP{
					Name: uuid.New().String()[0:8],
					Match: v2.ApisixRouteHTTPMatch{
						Paths: []string{"/*"},
						Hosts: []string{httpRule.Domain},
					},
					Backends: []v2.ApisixRouteHTTPBackend{
						{
							ServiceName: port.K8sServiceName,
							ServicePort: intstr.FromInt(port.ContainerPort),
							Weight:      &weight,
						},
					},
					Authentication: v2.ApisixRouteAuthentication{
						Enable:  false,
						Type:    "basicAuth",
						KeyAuth: v2.ApisixRouteAuthenticationKeyAuth{},
					},
					Websocket: webSocket,
				}
				outerRoutes = &v2.ApisixRoute{
					TypeMeta: metav1.TypeMeta{
						Kind:       util.ApisixRoute,
						APIVersion: util.APIVersion,
					},
					ObjectMeta: metav1.ObjectMeta{
						Labels:       labels,
						Name:         routeName,
						GenerateName: "rbd",
					},
					Spec: v2.ApisixRouteSpec{
						IngressClassName: "apisix",
						HTTP: []v2.ApisixRouteHTTP{
							apisixRouteHTTP,
						},
					},
				}
			}
		}
	}
	if len(tcpRules) > 0 {
		existing, err := k8s2.Default().Clientset.CoreV1().Services(as.GetNamespace()).List(context.Background(), metav1.ListOptions{
			LabelSelector: "tcp=true,service_alias=" + as.ServiceAlias + ",port=" + strconv.Itoa(port.ContainerPort),
		})
		if err != nil {
			logrus.Errorf("list external mappings: %v", err)
			return
		}
		for _, rule := range tcpRules {
			found := false
			for _, service := range existing.Items {
				for _, sp := range service.Spec.Ports {
					if int(sp.NodePort) == rule.Port && service.Labels["service_id"] == as.ServiceID {
						if rule.ExternalTrafficPolicy != "" {
							desired := service.DeepCopy()
							desired.Spec.ExternalTrafficPolicy = trafficpolicy.Resolve(rule.ExternalTrafficPolicy, a.service != nil && a.service.IsVM(), service.Spec.ExternalTrafficPolicy)
							outerSVC = append(outerSVC, desired)
						}
						found = true
						break
					}
				}
				if found {
					break
				}
			}
			if found {
				continue
			}
			name := nodePortServiceName(as.ServiceAlias, port.K8sServiceName, rule.Port)
			if err := a.reassignTCPRuleNodePort(as.GetNamespace(), name, rule); err != nil {
				logrus.Errorf("reassign node port: %v", err)
				continue
			}
			outerSVC = append(outerSVC, a.nodePortService(as, port, rule))
		}
	}
	return
}

func (a *AppServiceBuild) reassignTCPRuleNodePort(namespace, serviceName string, tcpRule *model.TCPRule) error {
	if tcpRule == nil {
		return nil
	}
	services, err := k8s2.Default().Clientset.CoreV1().Services("").List(context.Background(), metav1.ListOptions{})
	if err != nil {
		return err
	}
	nodePort, changed := reassignAllocatedNodePort(tcpRule.Port, namespace, serviceName, services.Items)
	if !changed {
		return nil
	}
	oldPort := tcpRule.Port
	tcpRule.Port = nodePort
	if err := a.dbmanager.TCPRuleDao().UpdateModel(tcpRule); err != nil {
		tcpRule.Port = oldPort
		return err
	}
	logrus.Infof("tcp rule nodePort %d for service %s is already allocated, reassign to %d", oldPort, tcpRule.ServiceID, nodePort)
	return nil
}

func reassignAllocatedNodePort(requestedPort int, namespace, serviceName string, services []corev1.Service) (int, bool) {
	if requestedPort <= 0 {
		return requestedPort, false
	}
	usedPorts := make(map[int]struct{})
	for _, service := range services {
		if service.Namespace == namespace && service.Name == serviceName {
			continue
		}
		for _, port := range service.Spec.Ports {
			if port.NodePort <= 0 {
				continue
			}
			usedPorts[int(port.NodePort)] = struct{}{}
		}
	}
	if _, exists := usedPorts[requestedPort]; !exists {
		return requestedPort, false
	}
	nodePort := selectAvailableNodePort(usedPorts)
	if nodePort == 0 {
		return requestedPort, false
	}
	return nodePort, true
}

func selectAvailableNodePort(usedPorts map[int]struct{}) int {
	maxPort, _ := strconv.Atoi(os.Getenv("MAX_LB_PORT"))
	minPort, _ := strconv.Atoi(os.Getenv("MIN_LB_PORT"))
	if minPort == 0 {
		minPort = 30000
	}
	if maxPort == 0 {
		maxPort = 65535
	}
	used := make([]int, 0, len(usedPorts))
	for port := range usedPorts {
		used = append(used, port)
	}
	sort.Ints(used)

	selectedPort := minPort
	for _, port := range used {
		if port < minPort {
			continue
		}
		if port == selectedPort {
			selectedPort++
			continue
		}
		if port > selectedPort {
			if selectedPort <= maxPort {
				return selectedPort
			}
			break
		}
	}
	if selectedPort <= maxPort {
		return selectedPort
	}
	return 0
}

func nodePortServiceName(serviceAlias, k8sServiceName string, nodePort int) string {
	if k8sServiceName == "" {
		k8sServiceName = serviceAlias
	}
	return fmt.Sprintf("%s-%d", k8sServiceName, nodePort)
}

// nodePortService restores one mapping; multiple transports belong to the same Service.
func (a *AppServiceBuild) nodePortService(as *v1.AppService, port *model.TenantServicesPort, rule *model.TCPRule) *corev1.Service {
	name := nodePortServiceName(as.ServiceAlias, port.K8sServiceName, rule.Port)
	spec := corev1.ServiceSpec{
		Type:                  corev1.ServiceTypeNodePort,
		ExternalTrafficPolicy: trafficpolicy.Resolve(rule.ExternalTrafficPolicy, a.service != nil && a.service.IsVM(), ""),
		Selector:              map[string]string{"service_alias": as.ServiceAlias},
	}
	for _, transport := range portprotocol.Transports(rule.Protocol) {
		spec.Ports = append(spec.Ports, corev1.ServicePort{
			Protocol: transport, Name: generateSVCPortName(strings.ToLower(string(transport)), rule.ContainerPort),
			Port: int32(rule.ContainerPort), TargetPort: intstr.FromInt(rule.ContainerPort), NodePort: int32(rule.Port),
		})
	}
	if a.appService.ServiceType == v1.TypeKubeBlocks {
		spec.Selector = kbutil.GenerateKubeBlocksSelector(a.service.K8sComponentName)
	}
	return &corev1.Service{ObjectMeta: metav1.ObjectMeta{
		Name: name, Namespace: as.GetNamespace(),
		Annotations: map[string]string{"rainbond.com/backend-service": port.K8sServiceName},
		Labels: map[string]string{"creator": "Rainbond", "tcp": "true", "app_id": as.AppID, "service_id": as.ServiceID,
			"service_alias": as.ServiceAlias, "outer": "true", "port": strconv.Itoa(rule.ContainerPort)},
	}, Spec: spec}
}
