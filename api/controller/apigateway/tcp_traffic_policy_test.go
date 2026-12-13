package apigateway

import (
	"context"
	"errors"
	"net/http/httptest"
	"strings"
	"testing"

	"github.com/go-chi/chi"
	ctxutil "github.com/goodrain/rainbond/api/util/ctx"
	"github.com/goodrain/rainbond/db"
	dbmodel "github.com/goodrain/rainbond/db/model"
	"github.com/goodrain/rainbond/pkg/component/k8s"
	corev1 "k8s.io/api/core/v1"
	discoveryv1 "k8s.io/api/discovery/v1"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
)

type trafficPolicyTestDAO struct {
	*tcpRouteRuleDao
	saveErr   error
	listErr   error
	afterSave func()
}

func (d *trafficPolicyTestDAO) UpdateModel(m dbmodel.Interface) error {
	if d.saveErr != nil {
		return d.saveErr
	}
	rule := m.(*dbmodel.TCPRule)
	for i, old := range d.rules {
		if old.ID == rule.ID {
			d.rules[i] = rule
		}
	}
	if d.afterSave != nil {
		d.afterSave()
	}
	return nil
}

func (d *trafficPolicyTestDAO) AddModel(m dbmodel.Interface) error {
	if d.saveErr != nil {
		return d.saveErr
	}
	d.rules = append(d.rules, m.(*dbmodel.TCPRule))
	return nil
}
func (d *trafficPolicyTestDAO) ListByIPAndPort(ip string, port int) ([]*dbmodel.TCPRule, error) {
	if d.listErr != nil {
		return nil, d.listErr
	}
	return d.tcpRouteRuleDao.ListByIPAndPort(ip, port)
}

// capability_id: rainbond.gateway.configure-tcp-traffic-policy
func TestConfigureTCPRouteTrafficPolicy(t *testing.T) {
	for _, tc := range []struct {
		name, body, owner, kind                           string
		noRule, duplicate, unmanaged, readFails, replaced bool
		dbFails                                           bool
		want                                              int
	}{
		{name: "enable", body: `{"externalTrafficPolicy":"Local"}`, want: 200},
		{name: "disable", body: `{"externalTrafficPolicy":"Cluster"}`, want: 200},
		{name: "missing", body: `{}`, want: 400},
		{name: "invalid", body: `{"externalTrafficPolicy":"local"}`, want: 400},
		{name: "null", body: `{"externalTrafficPolicy":null}`, want: 400},
		{name: "foreign tenant", body: `{"externalTrafficPolicy":"Local"}`, owner: "other", want: 404},
		{name: "third party", body: `{"externalTrafficPolicy":"Local"}`, kind: "third_party", want: 400},
		{name: "adopt legacy service", body: `{"externalTrafficPolicy":"Local"}`, noRule: true, want: 200},
		{name: "conflicting records", body: `{"externalTrafficPolicy":"Local"}`, duplicate: true, want: 409},
		{name: "unmanaged service", body: `{"externalTrafficPolicy":"Local"}`, unmanaged: true, want: 404},
		{name: "database read unavailable", body: `{"externalTrafficPolicy":"Local"}`, readFails: true, want: 500},
		{name: "save succeeds but service replaced", body: `{"externalTrafficPolicy":"Local"}`, replaced: true, want: 503},
		{name: "database unavailable", body: `{"externalTrafficPolicy":"Local"}`, dbFails: true, want: 500},
	} {
		t.Run(tc.name, func(t *testing.T) {
			svc := &corev1.Service{ObjectMeta: metav1.ObjectMeta{Name: "example-30005", Namespace: "default", Labels: map[string]string{"creator": "Rainbond", "tcp": "true", "outer": "true", "service_id": "component", "port": "9870"}}, Spec: corev1.ServiceSpec{Type: corev1.ServiceTypeNodePort, ExternalTrafficPolicy: corev1.ServiceExternalTrafficPolicyCluster, Ports: []corev1.ServicePort{{Port: 9870, NodePort: 30005, Protocol: corev1.ProtocolTCP}}}}
			if tc.unmanaged {
				delete(svc.Labels, "outer")
			}
			services := map[string]*corev1.Service{svc.Name: svc}
			client, closeServer := newTCPRouteTestClientset(t, services)
			defer closeServer()
			k8s.New().Clientset = client
			owner := "tenant"
			if tc.owner != "" {
				owner = tc.owner
			}
			dao := &trafficPolicyTestDAO{tcpRouteRuleDao: &tcpRouteRuleDao{rules: []*dbmodel.TCPRule{{Model: dbmodel.Model{ID: 1}, UUID: "rule", ServiceID: "component", ContainerPort: 9870, Port: 30005, IP: "0.0.0.0"}}}}
			if tc.noRule {
				dao.rules = nil
			}
			if tc.duplicate {
				dao.rules = append(dao.rules, dao.rules[0])
			}
			if tc.readFails {
				dao.listErr = errors.New("read failed")
			}
			if tc.replaced {
				dao.afterSave = func() { replacement := svc.DeepCopy(); replacement.UID = "replaced"; services[svc.Name] = replacement }
			}
			if tc.dbFails {
				dao.saveErr = errors.New("database unavailable")
			}
			db.SetTestManager(tcpRouteTestManager{tcpRuleDao: dao, tenantServiceDao: &tcpRouteTenantServiceDao{servicesByID: map[string]*dbmodel.TenantServices{"component": {ServiceID: "component", TenantID: owner, Kind: tc.kind}}}})
			defer db.SetTestManager(nil)
			r := httptest.NewRequest("POST", "/", strings.NewReader(tc.body))
			rctx := chi.NewRouteContext()
			rctx.URLParams.Add("name", svc.Name)
			r = r.WithContext(context.WithValue(context.WithValue(r.Context(), chi.RouteCtxKey, rctx), ctxutil.ContextKey("tenant"), &dbmodel.Tenants{UUID: "tenant", Namespace: "default"}))
			w := httptest.NewRecorder()
			Struct{}.ConfigureTCPRouteTrafficPolicy(w, r)
			if w.Code != tc.want {
				t.Fatalf("status %d want %d: %s", w.Code, tc.want, w.Body.String())
			}
			if tc.want != 200 && services[svc.Name].Spec.ExternalTrafficPolicy != corev1.ServiceExternalTrafficPolicyCluster {
				t.Fatal("rejected request changed Service")
			}
			if tc.want == 503 && dao.rules[0].ExternalTrafficPolicy != "Local" {
				t.Fatal("failed apply lost persisted policy")
			}
			if tc.want == 200 && !strings.Contains(w.Body.String(), `"trafficPolicySupported":true`) {
				t.Fatalf("missing supported-policy metadata: %s", w.Body.String())
			}
			if tc.want == 200 && string(services[svc.Name].Spec.ExternalTrafficPolicy) != dao.rules[0].ExternalTrafficPolicy {
				t.Fatal("saved and applied policy differ")
			}
		})
	}
	t.Run("creation persists requested Local policy", func(t *testing.T) {
		services := map[string]*corev1.Service{"backend": {ObjectMeta: metav1.ObjectMeta{Name: "backend", Labels: map[string]string{"service_id": "component"}}, Spec: corev1.ServiceSpec{Ports: []corev1.ServicePort{{Port: 9870, Protocol: corev1.ProtocolTCP}}}}}
		client, closeServer := newTCPRouteTestClientset(t, services)
		defer closeServer()
		k8s.New().Clientset = client
		dao := &tcpRouteRuleDao{}
		db.SetTestManager(tcpRouteTestManager{tcpRuleDao: dao, tenantServiceDao: &tcpRouteTenantServiceDao{servicesByID: map[string]*dbmodel.TenantServices{"component": {ServiceID: "component", ServiceAlias: "example", TenantID: "tenant"}}}})
		defer db.SetTestManager(nil)
		r := httptest.NewRequest("POST", "/?service_id=component", strings.NewReader(`{"protocol":"tcp","match":{"ingressPort":30005},"backend":{"serviceName":"backend","servicePort":9870},"externalTrafficPolicy":"Local"}`))
		r = r.WithContext(context.WithValue(r.Context(), ctxutil.ContextKey("tenant"), &dbmodel.Tenants{UUID: "tenant", Namespace: "default"}))
		w := httptest.NewRecorder()
		Struct{}.CreateTCPRoute(w, r)
		if w.Code != 200 {
			t.Fatalf("create policy failed: %d %s", w.Code, w.Body.String())
		}
		if dao.replaced == nil || dao.replaced.ExternalTrafficPolicy != "Local" {
			t.Fatal("create request lost persisted policy")
		}
		if services["backend-30005"].Spec.ExternalTrafficPolicy != "Local" {
			t.Fatal("create request lost applied policy")
		}
	})
}

// capability_id: rainbond.gateway.configure-tcp-traffic-policy
func TestReadyTCPNodesOnlyIncludesReadyLocalBackends(t *testing.T) {
	yes, no := true, false
	a, b, c := "a", "b", "c"
	slices := []discoveryv1.EndpointSlice{
		{ObjectMeta: metav1.ObjectMeta{Labels: map[string]string{discoveryv1.LabelServiceName: "example"}}, Endpoints: []discoveryv1.Endpoint{
			{NodeName: &a, Conditions: discoveryv1.EndpointConditions{Ready: &yes}},
			{NodeName: &a, Conditions: discoveryv1.EndpointConditions{Ready: &yes}},
			{NodeName: &b, Conditions: discoveryv1.EndpointConditions{Ready: &no}},
			{NodeName: &c, Conditions: discoveryv1.EndpointConditions{Ready: &yes}},
		}},
	}
	nodes := []corev1.Node{{ObjectMeta: metav1.ObjectMeta{Name: a}, Status: corev1.NodeStatus{Conditions: []corev1.NodeCondition{{Type: corev1.NodeReady, Status: corev1.ConditionTrue}}, Addresses: []corev1.NodeAddress{{Type: corev1.NodeInternalIP, Address: "192.0.2.10"}}}}, {ObjectMeta: metav1.ObjectMeta{Name: c}}}
	got := readyTCPNodes("example", slices, nodes)
	if len(got) != 1 || got[0].Name != "a" || got[0].InternalIP != "192.0.2.10" || got[0].ExternalIP != "" {
		t.Fatalf("unexpected nodes: %#v", got)
	}
	if len(readyTCPNodes("other", slices, nodes)) != 0 {
		t.Fatal("returned another service's nodes")
	}
}
