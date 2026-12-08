package trafficpolicy

import (
	"errors"
	"testing"

	"github.com/goodrain/rainbond/db"
	"github.com/goodrain/rainbond/db/dao"
	"github.com/goodrain/rainbond/db/model"
	corev1 "k8s.io/api/core/v1"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
)

type testManager struct {
	db.Manager
	rules *testRules
}

func (m testManager) TCPRuleDao() dao.TCPRuleDao { return m.rules }

type testRules struct {
	dao.TCPRuleDao
	items []*model.TCPRule
	err   error
}

func (d *testRules) ListByIPAndPort(string, int) ([]*model.TCPRule, error) { return d.items, d.err }

// capability_id: rainbond.gateway.latest-tcp-traffic-policy
func TestResolveTrafficPolicyDefaults(t *testing.T) {
	for _, tc := range []struct {
		configured     string
		vm             bool
		existing, want corev1.ServiceExternalTrafficPolicyType
	}{
		{"", false, "", "Cluster"}, {"", false, "Local", "Local"}, {"Local", false, "Cluster", "Local"},
		{"Cluster", false, "Local", "Cluster"}, {"", true, "", "Local"}, {"Cluster", true, "", "Local"},
	} {
		if got := Resolve(tc.configured, tc.vm, tc.existing); got != tc.want {
			t.Fatalf("Resolve(%#v)=%s", tc, got)
		}
	}
	if Valid("") || Valid("local") || Valid("invalid") {
		t.Fatal("accepted invalid traffic policy")
	}
}

// capability_id: rainbond.gateway.latest-tcp-traffic-policy
func TestRefreshTrafficPolicyReadsLatestOwnedMapping(t *testing.T) {
	defer db.SetTestManager(nil)
	for _, tc := range []struct {
		name, owner, policy                    string
		port                                   int
		readErr, wantErr, unmanaged, clusterIP bool
		want                                   string
	}{
		{name: "latest Local", owner: "component", policy: "Local", port: 9870, want: "Local"},
		{name: "latest Cluster", owner: "component", policy: "Cluster", port: 9870, want: "Cluster"},
		{name: "other owner", owner: "other", policy: "Local", port: 9870, want: "Cluster"},
		{name: "other backend", owner: "component", policy: "Local", port: 8080, want: "Cluster"},
		{name: "legacy setting", owner: "component", port: 9870, want: "Cluster"},
		{name: "corrupt policy", owner: "component", policy: "bad", port: 9870, wantErr: true, want: "Cluster"},
		{name: "read failure", readErr: true, wantErr: true, want: "Cluster"},
		{name: "unmanaged", unmanaged: true, want: "Cluster"},
		{name: "internal Service", clusterIP: true, want: "Cluster"},
	} {
		t.Run(tc.name, func(t *testing.T) {
			rules := &testRules{items: []*model.TCPRule{{ServiceID: tc.owner, ContainerPort: tc.port, ExternalTrafficPolicy: tc.policy}}}
			if tc.readErr {
				rules.err = errors.New("read failure")
			}
			db.SetTestManager(testManager{rules: rules})
			svc := &corev1.Service{ObjectMeta: metav1.ObjectMeta{Labels: map[string]string{"creator": "Rainbond", "tcp": "true", "outer": "true", "service_id": "component"}}, Spec: corev1.ServiceSpec{Type: corev1.ServiceTypeNodePort, ExternalTrafficPolicy: "Cluster", Ports: []corev1.ServicePort{{Port: 9870, NodePort: 30005}}}}
			if tc.unmanaged {
				delete(svc.Labels, "creator")
			}
			if tc.clusterIP {
				svc.Spec.Type = corev1.ServiceTypeClusterIP
			}
			err := Refresh(svc)
			if (err != nil) != tc.wantErr {
				t.Fatalf("unexpected error: %v", err)
			}
			if string(svc.Spec.ExternalTrafficPolicy) != tc.want {
				t.Fatalf("got %s want %s", svc.Spec.ExternalTrafficPolicy, tc.want)
			}
		})
	}
}
