package apigateway

import (
	"context"
	"encoding/json"
	"fmt"
	"net/http"
	"sort"

	"github.com/go-chi/chi"
	apimodel "github.com/goodrain/rainbond/api/model"
	ctxutil "github.com/goodrain/rainbond/api/util/ctx"
	"github.com/goodrain/rainbond/db"
	dbmodel "github.com/goodrain/rainbond/db/model"
	"github.com/goodrain/rainbond/pkg/component/k8s"
	httputil "github.com/goodrain/rainbond/util/http"
	"github.com/goodrain/rainbond/util/portprotocol"
	"github.com/goodrain/rainbond/util/trafficpolicy"
	"github.com/sirupsen/logrus"
	corev1 "k8s.io/api/core/v1"
	discoveryv1 "k8s.io/api/discovery/v1"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/client-go/util/retry"
)

type tcpTrafficPolicyRequest struct {
	ExternalTrafficPolicy *string `json:"externalTrafficPolicy"`
}

// ConfigureTCPRouteTrafficPolicy persists the policy before changing an owned NodePort.
func (g Struct) ConfigureTCPRouteTrafficPolicy(w http.ResponseWriter, r *http.Request) {
	var request tcpTrafficPolicyRequest
	if err := json.NewDecoder(http.MaxBytesReader(w, r.Body, 4096)).Decode(&request); err != nil || request.ExternalTrafficPolicy == nil || !trafficpolicy.Valid(*request.ExternalTrafficPolicy) {
		httputil.ReturnError(r, w, 400, "externalTrafficPolicy must be Local or Cluster")
		return
	}
	tenant := r.Context().Value(ctxutil.ContextKey("tenant")).(*dbmodel.Tenants)
	services := k8s.Default().Clientset.CoreV1().Services(tenant.Namespace)
	svc, err := services.Get(r.Context(), chi.URLParam(r, "name"), metav1.GetOptions{})
	if err != nil {
		httputil.ReturnError(r, w, 404, "TCP mapping not found")
		return
	}
	if svc.Labels["creator"] != "Rainbond" || svc.Labels["tcp"] != "true" || svc.Labels["outer"] != "true" || svc.Spec.Type != corev1.ServiceTypeNodePort || len(svc.Spec.Ports) == 0 || svc.Labels["service_id"] == "" {
		httputil.ReturnError(r, w, 404, "TCP mapping not found")
		return
	}
	component, err := db.GetManager().TenantServiceDao().GetServiceByID(svc.Labels["service_id"])
	if err != nil || component == nil || component.TenantID != tenant.UUID || (r.URL.Query().Get("appID") != "" && (r.URL.Query().Get("appID") != svc.Labels["app_id"] || r.URL.Query().Get("appID") != component.AppID)) {
		httputil.ReturnError(r, w, 404, "TCP mapping not found")
		return
	}
	policy := *request.ExternalTrafficPolicy
	if component.Kind == string(dbmodel.ServiceKindThirdParty) || (component.IsVM() && policy != "Local") {
		httputil.ReturnError(r, w, 400, "traffic policy is not supported for this component")
		return
	}
	port := svc.Spec.Ports[0]
	rules, err := db.GetManager().TCPRuleDao().ListByIPAndPort("0.0.0.0", int(port.NodePort))
	if err != nil {
		httputil.ReturnError(r, w, 500, "failed to read TCP policy")
		return
	}
	var saved *dbmodel.TCPRule
	for _, rule := range rules {
		if rule.ServiceID != component.ServiceID || rule.ContainerPort != int(port.Port) || saved != nil {
			httputil.ReturnError(r, w, 409, "TCP mapping records conflict")
			return
		}
		copy := *rule
		saved = &copy
	}
	if saved == nil {
		protocols := []corev1.Protocol{}
		for _, p := range svc.Spec.Ports {
			protocols = append(protocols, p.Protocol)
		}
		saved = &dbmodel.TCPRule{UUID: fmt.Sprintf("%s-%d", component.ServiceID, port.NodePort), ServiceID: component.ServiceID, ContainerPort: int(port.Port), Port: int(port.NodePort), IP: "0.0.0.0", Protocol: portprotocol.Canonical(protocols), ExternalTrafficPolicy: policy}
		err = db.GetManager().TCPRuleDao().AddModel(saved)
	} else {
		saved.ExternalTrafficPolicy = policy
		err = db.GetManager().TCPRuleDao().UpdateModel(saved)
	}
	if err != nil {
		logrus.Errorf("save TCP policy for %s/%s: %v", tenant.Namespace, svc.Name, err)
		httputil.ReturnError(r, w, 500, "failed to save TCP policy")
		return
	}
	err = retry.RetryOnConflict(retry.DefaultRetry, func() error {
		current, getErr := services.Get(r.Context(), svc.Name, metav1.GetOptions{})
		if getErr != nil {
			return getErr
		}
		if current.UID != svc.UID || current.Labels["service_id"] != component.ServiceID || tcpRouteServiceNodePort(current) != port.NodePort {
			return fmt.Errorf("TCP mapping identity changed")
		}
		// Refresh from storage so a queued operation cannot reapply an obsolete policy.
		if err := trafficpolicy.Refresh(current); err != nil {
			return err
		}
		updated, updateErr := services.Update(r.Context(), current, metav1.UpdateOptions{})
		if updateErr == nil {
			svc = updated
		}
		return updateErr
	})
	if err != nil {
		logrus.Errorf("apply saved TCP policy for %s/%s: %v", tenant.Namespace, svc.Name, err)
		httputil.ReturnError(r, w, 503, "配置已保存，尚未生效，请重试 / policy saved but not applied")
		return
	}
	items := []apimodel.TCPRouteServicePort{streamRouteSummary(*svc)}
	enrichTCPTrafficPolicies(r.Context(), tenant.Namespace, items)
	httputil.ReturnSuccess(r, w, items[0])
}

func enrichTCPTrafficPolicies(ctx context.Context, namespace string, items []apimodel.TCPRouteServicePort) {
	if len(items) == 0 || db.GetManager() == nil {
		return
	}
	rules, err := db.GetManager().TCPRuleDao().GetUsedPortsByIP("0.0.0.0")
	if err != nil {
		logrus.Warnf("read TCP traffic policies: %v", err)
		return
	}
	components := map[string]*dbmodel.TenantServices{}
	needsNodes := false
	for i := range items {
		item := &items[i]
		item.PolicyInfoAvailable = true
		component, known := components[item.ServiceID]
		if !known && db.GetManager().TenantServiceDao() != nil {
			component, _ = db.GetManager().TenantServiceDao().GetServiceByID(item.ServiceID)
			components[item.ServiceID] = component
		}
		if component != nil {
			item.TrafficPolicySupported = component.Kind != string(dbmodel.ServiceKindThirdParty)
			item.TrafficPolicyLocked = component.IsVM()
		}

		for _, rule := range rules {
			if rule.ServiceID == item.ServiceID && rule.ContainerPort == int(item.ContainerPort) && rule.Port == int(item.NodePort) {
				item.ConfiguredExternalTrafficPolicy = rule.ExternalTrafficPolicy
				if rule.ExternalTrafficPolicy != "" {
					applied := rule.ExternalTrafficPolicy == string(item.ExternalTrafficPolicy)
					item.PolicyApplied = &applied
				}
			}
		}
		if item.ExternalTrafficPolicy == corev1.ServiceExternalTrafficPolicyLocal || item.ConfiguredExternalTrafficPolicy == "Local" {
			needsNodes = true
		}
	}
	if !needsNodes {
		return
	}
	slices, err := k8s.Default().Clientset.DiscoveryV1().EndpointSlices(namespace).List(ctx, metav1.ListOptions{})
	if err != nil {
		logrus.Warnf("read TCP EndpointSlices: %v", err)
		return
	}
	nodes, err := k8s.Default().Clientset.CoreV1().Nodes().List(ctx, metav1.ListOptions{})
	if err != nil {
		logrus.Warnf("read TCP backend nodes: %v", err)
		return
	}
	for i := range items {
		if items[i].ExternalTrafficPolicy != corev1.ServiceExternalTrafficPolicyLocal && items[i].ConfiguredExternalTrafficPolicy != "Local" {
			continue
		}
		items[i].NodeInfoAvailable = true
		items[i].ReadyNodes = readyTCPNodes(items[i].ServiceName, slices.Items, nodes.Items)
	}
}

func readyTCPNodes(serviceName string, slices []discoveryv1.EndpointSlice, nodes []corev1.Node) []apimodel.TCPReadyNode {
	wanted := map[string]bool{}
	for _, slice := range slices {
		if slice.Labels[discoveryv1.LabelServiceName] != serviceName {
			continue
		}
		for _, endpoint := range slice.Endpoints {
			if endpoint.NodeName != nil && endpoint.Conditions.Ready != nil && *endpoint.Conditions.Ready {
				wanted[*endpoint.NodeName] = true
			}
		}
	}
	result := []apimodel.TCPReadyNode{}
	for _, node := range nodes {
		if !wanted[node.Name] {
			continue
		}
		ready := false
		for _, c := range node.Status.Conditions {
			if c.Type == corev1.NodeReady && c.Status == corev1.ConditionTrue {
				ready = true
			}
		}
		if !ready {
			continue
		}
		entry := apimodel.TCPReadyNode{Name: node.Name}
		for _, address := range node.Status.Addresses {
			if address.Type == corev1.NodeInternalIP {
				entry.InternalIP = address.Address
			}
			if address.Type == corev1.NodeExternalIP {
				entry.ExternalIP = address.Address
			}
		}
		result = append(result, entry)
	}
	sort.Slice(result, func(i, j int) bool { return result[i].Name < result[j].Name })
	return result
}
